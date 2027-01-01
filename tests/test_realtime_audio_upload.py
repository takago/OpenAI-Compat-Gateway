import asyncio
import base64
import json
import io
import wave
import httpx
import pytest
from realtime import chat_messages, MAX_ITEM_AUDIO_BYTES
from test_realtime_vision import session as base_session, image, text, PNG, P as BASE_P
P={**BASE_P,"audio_enabled":True}
def session(events,client=None,profile=None,store=None):
    return base_session(events,client,profile or P.copy(),store)
def check_audio(part,expected=None):
    assert part["type"]=="input_audio"
    assert part["input_audio"]["format"]=="wav"
    with wave.open(io.BytesIO(base64.b64decode(part["input_audio"]["data"]))) as w:
        assert (w.getframerate(),w.getnchannels(),w.getsampwidth())==(24000,1,2)
        assert w.readframes(w.getnframes())==(PCM if expected is None else expected)
from test_mcp import stream

PCM=b'\x00\x00'*2400

def audio(id='recording',raw=PCM):
    return {'type':'conversation.item.create','event_id':'event_'+id,'item':{'id':id,'type':'message','role':'user','content':[{'type':'input_audio','audio':base64.b64encode(raw).decode()}]}}

@pytest.mark.asyncio
async def test_upload_then_question_and_delete():
    events=[]; requests=[]
    def upstream(req):
        requests.append(req)
        body=json.loads(req.content)
        assert body['messages'][0]['content'][0]['image_url']['url']==PNG
        check_audio(body['messages'][0]['content'][1])
        assert body['messages'][0]['content'][2]['text']=='question'
        return stream({'content':'answer'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client);s.buffer.extend(b'\x01\x02'); await s.handle(image());await s.handle(audio())
        assert s.task is None and len(requests)==0 and s.buffer==b'\x01\x02' and s.turn==0
        assert [e['type'] for e in events[-2:]]==['conversation.item.added','conversation.item.done']
        assert events[-1]['item']['content']==audio()['item']['content']
        await s.handle(text());await s.handle({'type':'response.create'});await s.task
        assert len(requests)==1 and events[-1]['response']['status']=='completed'
        await s.handle({'type':'conversation.item.delete','item_id':'recording'});assert not any(h['id']=='recording' for h in s.history)

@pytest.mark.asyncio
async def test_audio_independent_of_vision_and_mixed_order():
    events=[];s=session(events,profile={**P,'vision_enabled':False})
    async def recognize(raw,transcription=None): return 'speech'
    s.recognize=recognize;await s.handle(audio());check_audio(chat_messages(s.history)[0]['content'][0])
    s=session([],profile=P.copy());s.recognize=recognize;e=audio();e['item']['content'].insert(0,{'type':'input_text','text':'before '});e['item']['content'].append({'type':'input_image','image_url':PNG});await s.handle(e)
    assert [p['type'] for p in s.history[0]['content']]==['text','input_audio','image_url']
    check_audio(s.history[0]['content'][1])

@pytest.mark.asyncio
@pytest.mark.parametrize('raw',[b'',b'\0'*4799,b'\0'*4801,b'\0'*(MAX_ITEM_AUDIO_BYTES+2)])
async def test_invalid_audio(raw):
    events=[];s=session(events);await s.handle(audio(raw=raw));assert events[-1]['type']=='error' and not s.history
    assert events[-1]['error']['event_id']=='event_recording'

@pytest.mark.asyncio
async def test_disabled_audio():
    events=[];s=session(events,profile={**P,'audio_enabled':False});await s.handle(audio());assert events[-1]['type']=='error' and not s.history

@pytest.mark.asyncio
async def test_no_stt_even_if_enabled():
    events=[];s=session(events)
    async def recognize(raw,transcription=None): raise AssertionError('STT must not be called')
    s.recognize=recognize;await s.handle(audio());assert events[-1]['type']=='conversation.item.done' and s.task is None

@pytest.mark.asyncio
async def test_explicit_insertion_and_multiple_audio_parts():
    events=[];s=session(events);await s.handle(text());e=audio();e['previous_item_id']='root';e['item']['content'].append(e['item']['content'][0].copy());await s.handle(e)
    assert len(s.history[0]['content'])==2
    for part in s.history[0]['content']:check_audio(part)
    assert not any(x['type']=='conversation.item.input_audio_transcription.completed' for x in events)

@pytest.mark.asyncio
async def test_session_limit_and_delete(monkeypatch):
    import realtime
    monkeypatch.setattr(realtime,'MAX_SESSION_AUDIO_BYTES',len(PCM))
    events=[];s=session(events);await s.handle(audio());await s.handle(audio('second'));assert events[-1]['type']=='error' and len(s.history)==1
    await s.handle({'type':'conversation.item.delete','item_id':'recording'});await s.handle(audio('second'));assert events[-1]['type']=='conversation.item.done'

@pytest.mark.asyncio
async def test_audio_mcp_roundtrip(tmp_path,monkeypatch):
    from test_mcp import registry, install_mocks, call
    store,p,_=registry(tmp_path);p['audio_enabled']=True;events=[];executed=[];requests=[];install_mocks(monkeypatch,executed)
    def upstream(req):
        b=json.loads(req.content);requests.append(b);check_audio(b['messages'][0]['content'][0]);return stream(call()) if len(requests)==1 else stream({'content':'done'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client,p,store);await s.handle(audio());await s.handle(text());await s.handle({'type':'response.create'});await s.task
        assert len(requests)==2 and len(executed)==1 and events[-1]['response']['status']=='completed'
