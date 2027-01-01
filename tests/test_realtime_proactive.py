import asyncio
import json
import httpx
import pytest
from test_realtime_vision import session, image, text, PNG
from test_mcp import stream, registry, install_mocks, call


def create(**kwargs):
    return {'type':'response.create','response':kwargs}


@pytest.mark.asyncio
async def test_proactive_and_custom_context():
    events=[]; bodies=[]
    def upstream(req):
        bodies.append(json.loads(req.content)); return stream({'content':'notice'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client); s.config['instructions']='original'
        await s.handle(create(instructions='timer expired',output_modalities=['text'],tool_choice='none'))
        await s.task
        assert bodies[0]['messages'][0]=={'role':'system','content':'timer expired'}
        assert bodies[0]['messages'][1]['role']=='user'
        assert s.config['instructions']=='original' and s.history[-1]['content']=='notice'
        await s.handle(create(conversation='auto',input=[],instructions='fresh'))
        await s.task
        assert bodies[1]['messages'][0]=={'role':'system','content':'fresh'}
        assert bodies[1]['messages'][1]['role']=='user'
        assert len(s.history)==2
        await s.close()


@pytest.mark.asyncio
async def test_independent_image_and_reference():
    events=[]; bodies=[]
    def upstream(req):
        bodies.append(json.loads(req.content)); return stream({'content':'analysis'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client); await s.handle(image()); await s.handle(text())
        before=list(s.history)
        await s.handle(create(conversation='none',input=[{'type':'item_reference','id':'im'},text('private')['item']],metadata={'purpose':'vision'},output_modalities=['text'],tool_choice='none'))
        await asyncio.gather(*(c.task for c in list(s.independent.values())))
        assert s.history==before
        assert bodies[0]['messages'][0]['content'][0]['image_url']['url']==PNG
        done=events[-1]['response']; assert done['status']=='completed' and done['conversation_id'] is None and done['metadata']=={'purpose':'vision'}
        await s.handle(create(conversation='none',input=[image('direct')['item']]))
        await asyncio.gather(*(c.task for c in list(s.independent.values())))
        assert bodies[1]['messages'][0]['content'][0]['image_url']['url']==PNG and s.history==before
        await s.close()


@pytest.mark.asyncio
async def test_parallel_cancel_by_id_and_recovery():
    events=[]; gates={}; bodies=[]
    class Slow(httpx.AsyncByteStream):
        def __init__(self,gate): self.gate=gate
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
            await self.gate.wait()
            yield b'data: {"choices":[{"delta":{"content":"last"}}]}\n\ndata: [DONE]\n\n'
    def upstream(req):
        body=json.loads(req.content); bodies.append(body); name=body['messages'][0]['content']; gate=gates.setdefault(name,asyncio.Event())
        return httpx.Response(200,stream=Slow(gate))
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client)
        await s.handle(create(instructions='normal')); normal=s.active_response_id
        await s.handle(create(conversation='none',instructions='private',input=[])); private=next(iter(s.independent))
        assert normal!=private
        for _ in range(100):
            if len([e for e in events if e['type']=='response.output_text.delta'])==2:break
            await asyncio.sleep(.001)
        await s.handle(create(instructions='duplicate')); assert events[-1]['type']=='error'
        await s.handle({'type':'response.cancel','response_id':private}); assert not s.task.done()
        assert any(e['type']=='response.done' and e['response']['id']==private and e['response']['status']=='cancelled' for e in events)
        await s.handle({'type':'response.cancel','response_id':normal})
        gates.setdefault('new',asyncio.Event()).set(); await s.handle(create(instructions='new')); await s.task
        new=s.active_response_id
        assert events[-1]['response']['status']=='completed'
        index=next(i for i,e in enumerate(events) if e['type']=='response.created' and e['response']['id']==new)
        assert all(e.get('response_id',new)==new for e in events[index:])
        await s.handle({'type':'response.cancel'}); assert events[-1]['type']=='error'
        await s.close()


@pytest.mark.asyncio
async def test_truncate_validation_and_audio_history(monkeypatch):
    monkeypatch.setattr("realtime.voice_body",lambda store,body,model:body)
    events=[]
    def upstream(req):
        if req.url.path.endswith('speech'): return httpx.Response(200,content=b'\0\0'*2400)
        return stream({'content':'notice.'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client); s.p['tts_rate']=24000
        await s.handle(create(output_modalities=['audio'],instructions='speak')); await s.task
        iid=events[-1]['response']['output'][0]['id']; assert s.audio_items[iid]['bytes']==4800
        await s.handle({'type':'conversation.item.truncate','item_id':iid,'content_index':0,'audio_end_ms':101}); assert events[-1]['type']=='error'
        await s.handle({'type':'conversation.item.truncate','item_id':iid,'content_index':0,'audio_end_ms':50}); assert events[-1]['type']=='conversation.item.truncated'
        assert s.history[-1]['id']==iid and s.history[-1]['content'] is None
        from realtime import chat_messages
        assert chat_messages(s.history)==[]
        await s.close()


@pytest.mark.asyncio
async def test_independent_mcp_and_no_history_leak(tmp_path,monkeypatch):
    store,p,_=registry(tmp_path); events=[]; bodies=[]; executed=[]; install_mocks(monkeypatch,executed)
    def upstream(req):
        bodies.append(json.loads(req.content)); return stream(call()) if len(bodies)==1 else stream({'content':'done'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client,p,store)
        await s.handle(create(conversation='none',input=[text()['item']],tool_choice='auto'))
        await asyncio.gather(*(c.task for c in list(s.independent.values())))
        assert len(executed)==1 and len(bodies)==2 and not s.history and not s.pending_client_calls
        assert events[-1]['response']['status']=='completed'
        assert not any(e['type']=='conversation.item.added' for e in events)
        await s.close()


@pytest.mark.asyncio
async def test_invalid_request_and_failed_response_recover():
    events=[]; n=0
    def upstream(req):
        nonlocal n
        n+=1
        return httpx.Response(500) if n==1 else stream({'content':'ok'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client)
        await s.handle(create(conversation='none',input=[{'type':'item_reference','id':'unknown'}])); assert events[-1]['type']=='error'
        await s.handle(create(instructions='one')); await s.task; assert events[-1]['response']['status']=='failed'
        await s.handle(create(instructions='two')); await s.task; assert events[-1]['response']['status']=='completed'
        await s.close()


@pytest.mark.asyncio
async def test_cancel_audio_tts_no_stale_data(monkeypatch):
    monkeypatch.setattr('realtime.voice_body',lambda store,body,model:body)
    events=[]; tts_entered=asyncio.Event(); release=asyncio.Event()
    async def upstream(req):
        if req.url.path.endswith('speech'):
            body=json.loads(req.content)
            if body['input']=='old．':
                tts_entered.set(); await release.wait()
            return httpx.Response(200,content=b'\0\0'*2400)
        body=json.loads(req.content)
        return stream({'content':body['messages'][0]['content']+'．'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client); s.p['tts_rate']=24000
        await s.handle(create(instructions='old',output_modalities=['audio']))
        await asyncio.wait_for(tts_entered.wait(),2); old=s.active_response_id
        await s.handle({'type':'response.cancel','response_id':old})
        release.set()
        await s.handle(create(instructions='new',output_modalities=['audio'])); await s.task
        new=s.active_response_id
        assert any(e['type']=='response.done' and e['response']['id']==old and e['response']['status']=='cancelled' for e in events)
        assert {e['response_id'] for e in events if e['type']=='response.output_audio.delta'}=={new}
        await s.close()


@pytest.mark.asyncio
async def test_vad_auto_response_does_not_cancel_independent():
    events=[]; wait=asyncio.Event()
    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"vision"}}]}\n\n'
            await wait.wait()
            yield b'data: [DONE]\n\n'
    def upstream(req):
        b=json.loads(req.content)
        if b['messages'][0]['content']=='background': return httpx.Response(200,stream=Slow())
        return stream({'content':'normal'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client)
        async def recognize(raw,transcription=None):return 'spoken'
        s.recognize=recognize
        await s.handle(create(conversation='none',instructions='background',input=[])); rid=next(iter(s.independent))
        await s.transcribe(b'\0\0'*2400,'spoken',True); await s.task
        assert rid in s.independent and not s.independent[rid].task.done()
        assert [h['content'] for h in s.history]==['spoken','normal']
        wait.set(); await asyncio.gather(*(c.task for c in list(s.independent.values())))
        assert [h['content'] for h in s.history]==['spoken','normal']; await s.close()


@pytest.mark.asyncio
async def test_explicit_tools_clear_and_forced_mcp(tmp_path,monkeypatch):
    store,p,_=registry(tmp_path); events=[]; bodies=[]; executed=[]; install_mocks(monkeypatch,executed)
    def upstream(req):
        b=json.loads(req.content); bodies.append(b)
        if len(bodies)==2:
            assert b['tool_choice']=={'type':'function','function':{'name':'demo__echo'}}
            return stream(call())
        return stream({'content':'done'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client,p,store)
        await s.handle(create(instructions='no tools',tools=[])); await s.task
        assert 'tools' not in bodies[0] and not executed
        await s.handle(create(instructions='use tool',tool_choice={'type':'mcp','server_label':'demo','name':'echo'})); await s.task
        assert len(executed)==1 and len(bodies)==3 and events[-1]['response']['status']=='completed'
        await s.close()


@pytest.mark.asyncio
async def test_independent_function_continuation_with_explicit_input():
    events=[]; bodies=[]
    def upstream(req):
        b=json.loads(req.content); bodies.append(b)
        if len(bodies)==1:return stream(call(name='lookup',cid='client_call'))
        assert b['messages'][-1]['role']=='tool' and b['messages'][-1]['content']=='result'
        return stream({'content':'done'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client)
        tools=[{'type':'function','name':'lookup','parameters':{'type':'object'}}]
        await s.handle(create(conversation='none',input=[text()['item']],tools=tools,tool_choice={'type':'function','name':'lookup'}))
        await asyncio.gather(*(c.task for c in list(s.independent.values())))
        item=events[-1]['response']['output'][0]
        assert item['type']=='function_call' and not s.history and not s.pending_client_calls
        assert bodies[0]['tool_choice']=={'type':'function','function':{'name':'lookup'}}
        await s.handle(create(conversation='none',input=[text()['item'],item,{'type':'function_call_output','call_id':item['call_id'],'output':'result'}],tool_choice='none'))
        await asyncio.gather(*(c.task for c in list(s.independent.values())))
        assert not s.history and events[-1]['response']['status']=='completed'
        await s.close()
