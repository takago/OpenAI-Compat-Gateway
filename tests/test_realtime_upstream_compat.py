import json
import httpx
import pytest
from realtime import llm_body
from test_realtime_vision import session, text
from test_realtime_proactive import create
from test_mcp import registry, install_mocks, stream


def test_normal_messages_unchanged():
    messages=[{'role':'system','content':'persona'},{'role':'user','content':'hello'},{'role':'assistant','content':'hi'}]
    assert llm_body({},'m',messages)['messages']==messages
    assert llm_body({},'m',[])['messages'][0]['role']=='user'


@pytest.mark.asyncio
async def test_proactive_strict_template_audio(monkeypatch):
    monkeypatch.setattr('realtime.voice_body',lambda store,body,model:body)
    bodies=[]; events=[]
    def upstream(req):
        if req.url.path.endswith('/audio/speech'):
            return httpx.Response(200,content=b'\0\0'*2400)
        b=json.loads(req.content); bodies.append(b)
        if not any(m['role']=='user' for m in b['messages']):
            return httpx.Response(400,json={'error':{'message':'No user query found in messages.'}})
        assert 'tools' not in b and 'tool_choice' not in b
        return stream({'content':'notice．'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client); s.p['tts_rate']=24000
        s.config['instructions']='persona'; s.config['tools']=[{'type':'function','name':'unused'}]
        for instruction in ('timer','task complete'):
            await s.handle(create(instructions=instruction,output_modalities=['audio'],tool_choice='none')); await s.task
            assert events[-1]['response']['status']=='completed'
        assert [b['messages'][0]['content'] for b in bodies]==['timer','task complete']
        assert s.config['instructions']=='persona'
        assert all(h['role']=='assistant' for h in s.history)
        assert not any(e['type']=='conversation.item.added' and e.get('item',{}).get('role')=='user' for e in events)
        assert any(e['type']=='response.output_audio.delta' for e in events)
        await s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('server_tools',[False,True])
async def test_upstream_error_detail_and_recovery(server_tools,tmp_path,monkeypatch,caplog):
    events=[]; bodies=[]; detail='No user query found in messages.'
    monkeypatch.delenv('REALTIME_LOG_UPSTREAM_ERRORS',raising=False)
    store=p=None
    if server_tools:
        store,p,_=registry(tmp_path); install_mocks(monkeypatch,[])
    def upstream(req):
        bodies.append(json.loads(req.content))
        if len(bodies)==1:return httpx.Response(400,json={'error':{'message':detail}})
        return stream({'content':'ok'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client,p,store)
        await s.handle({**create(instructions='private prompt'), 'event_id':'test_event'}); await s.task
        errors=[e for e in events if e['type']=='error']; assert errors[-1]['error']['event_id']=='test_event'
        assert detail in errors[-1]['error']['message']
        assert events[-1]['response']['status']=='failed'
        assert detail in events[-1]['response']['status_details']['error']['message']
        assert detail in caplog.text and 'request structure' in caplog.text
        assert 'private prompt' not in caplog.text
        await s.handle(text()); await s.handle(create(tool_choice='none')); await s.task
        assert events[-1]['response']['status']=='completed'
        assert bodies[-1]['messages']==[{'role':'user','content':'question'}]
        await s.close()
