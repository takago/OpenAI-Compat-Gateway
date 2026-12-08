import asyncio
import base64
import copy
import json
from types import SimpleNamespace
import httpx
import pytest
from realtime import Session, chat_messages
from test_mcp import registry, install_mocks, stream, call

PNG='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII='
P=dict(id='rt',llm='llm',tts='tts',stt='stt',voice='v',threshold=.5,silence_ms=400,prefix_ms=300,vision_enabled=True)
def image(id='im',url=PNG):
    return {'type':'conversation.item.create','item':{'id':id,'type':'message','role':'user','content':[{'type':'input_image','image_url':url,'detail':'low'}]}}
def text(id='q'):
    return {'type':'conversation.item.create','item':{'id':id,'type':'message','role':'user','content':[{'type':'input_text','text':'question'}]}}
def session(events,client=None,profile=None,store=None):
    async def send(e): events.append(copy.deepcopy(e))
    s=Session(SimpleNamespace(state=SimpleNamespace(client=client)),store,None,profile or P.copy(),send)
    s.upstream=lambda *a:('http://llm/v1','llm',{})
    s.config['output_modalities']=['text'];return s

def test_image_registration_delete_and_order():
    async def run():
        events=[];s=session(events)
        await s.handle(image());assert s.task is None
        assert [e['type'] for e in events]==['conversation.item.added','conversation.item.done']
        await s.handle(text());assert chat_messages(s.history)==[{'role':'user','content':[{'type':'image_url','image_url':{'url':PNG,'detail':'low'}},{'type':'text','text':'question'}]}]
        await s.handle({**image('second'),'previous_item_id':'root'});assert s.history[0]['id']=='second'
        await s.handle({'type':'conversation.item.delete','item_id':'im'});assert len(s.history)==2
        await s.handle({'type':'conversation.item.delete','item_id':'second'});assert chat_messages(s.history)==[{'role':'user','content':'question'}]
    asyncio.run(run())

@pytest.mark.parametrize('url',['https://example.org/image.png','data:image/png;base64,!!!','data:image/jpeg;base64,AAAA'])
def test_invalid_images(url):
    async def run():
        events=[];s=session(events);await s.handle(image(url=url));assert events[-1]['type']=='error' and not s.history
    asyncio.run(run())

def test_limits_and_disabled():
    async def run():
        events=[];s=session(events,profile={**P,'vision_enabled':False});await s.handle(image());assert events[-1]['type']=='error'
        s=session(events,profile={**P,'vision_max_images':1});await s.handle(image());await s.handle(image('im2'));assert events[-1]['type']=='error' and len(s.history)==1
        await s.handle({'type':'conversation.item.delete','item_id':'im'});await s.handle(image('im2'));assert events[-1]['type']=='conversation.item.done'
    asyncio.run(run())

def test_image_audio_and_function_roundtrip():
    async def run():
        events=[];requests=[]
        def upstream(req):
            if req.url.path.endswith('/audio/transcriptions'):return httpx.Response(200,json={'text':'spoken question'})
            b=json.loads(req.content);requests.append(b)
            assert b['messages'][0]['content'][0]['image_url']['url']==PNG
            assert b['messages'][0]['content'][1]['text']=='spoken question'
            if len(requests)==1:return stream(call(name='lookup',cid='client_call'))
            assert b['messages'][-1]['role']=='tool';return stream({'content':'answer'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            s=session(events,client);s.config['tools']=[{'type':'function','name':'lookup','parameters':{'type':'object'}}]
            await s.handle(image());assert not requests
            await s.transcribe(b'\0\0'*2400,'audio_item',True);await s.task
            assert events[-1]['response']['status']=='completed'
            await s.handle({'type':'conversation.item.create','item':{'type':'function_call_output','call_id':'client_call','output':'result'}})
            await s.handle({'type':'response.create'});await s.task
            assert len(requests)==2 and events[-1]['response']['status']=='completed'
    asyncio.run(run())

@pytest.mark.asyncio
async def test_image_mcp_roundtrip(tmp_path,monkeypatch):
    store,p,_=registry(tmp_path);p['vision_enabled']=True;events=[];executed=[];requests=[];install_mocks(monkeypatch,executed)
    def upstream(req):
        b=json.loads(req.content);requests.append(b);assert b['messages'][0]['content'][0]['image_url']['url']==PNG
        return stream(call()) if len(requests)==1 else stream({'content':'done'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client,p,store);await s.handle(image());await s.handle(text());await s.handle({'type':'response.create'});await s.task
        assert len(requests)==2 and len(executed)==1 and events[-1]['response']['status']=='completed'

def test_mixed_images_and_unsupported_audio():
    async def run():
        events=[];s=session(events);e=image();e['item']['content'] += [{'type':'input_text','text':'test'},{'type':'input_image','image_url':PNG}];await s.handle(e);assert len(s.history[0]['content'])==3
        e=text();e['item']['content'].append({'type':'input_audio','audio':'AA==' });await s.handle(e);assert 'input_audio' in events[-1]['error']['message'] and len(s.history)==1
    asyncio.run(run())
