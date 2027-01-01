"""An explicit response must never block the WebSocket receive loop on STT."""
import asyncio
import base64
import json
import threading

import httpx
import pytest
from fastapi.testclient import TestClient
from test_mcp import registry, install_mocks, stream
from test_realtime_vision import session, P, text
from test_realtime_transcription_lifecycle import commit, PCM, PREFIX
from test_realtime_standard_interrupt import Vad, VOICE, QUIET


def created(events):
    return [e['response'] for e in events if e['type']=='response.created']


def done(events):
    return [e['response'] for e in events if e['type']=='response.done']


@pytest.mark.asyncio
@pytest.mark.parametrize('mcp', [False, True])
async def test_cancel_waiting_response_does_not_cancel_asr_or_start_llm(tmp_path, monkeypatch, mcp):
    events=[]; bodies=[]; started=asyncio.Event(); release=asyncio.Event()
    store,p=(None,P.copy())
    if mcp:
        store,p,_=registry(tmp_path); install_mocks(monkeypatch,[])
    def upstream(req):
        bodies.append(json.loads(req.content)); return stream({'content':'answer'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client,p,store); s.config['audio']['input']['turn_detection']=None
        async def recognize(raw,transcription=None):
            started.set(); await release.wait(); return 'spoken'
        s.recognize=recognize
        iid=await commit(s); await asyncio.wait_for(started.wait(),1)
        await asyncio.wait_for(s.handle({'type':'response.create'}),1)
        rid=created(events)[0]['id']; task=s.task
        assert not bodies and not task.done()
        await asyncio.wait_for(s.handle({'type':'response.create','event_id':'dup'}),1)
        assert events[-1]['error']['event_id']=='dup'
        await asyncio.wait_for(s.handle({'type':'response.cancel','response_id':rid}),1)
        assert task.done() and not bodies and not s.asr_task.done() and s.response_asr_wait is None
        assert [(r['id'],r['status']) for r in done(events)]==[(rid,'cancelled')]
        release.set(); await asyncio.wait_for(s.asr_task,1)
        assert any(e['type']==PREFIX+'completed' and e['item_id']==iid for e in events)
        assert not bodies
        await s.handle({'type':'response.create'}); await asyncio.wait_for(s.task,1)
        assert bodies[0]['messages'][-1]['content']=='spoken' and done(events)[-1]['status']=='completed'
        await s.close()


@pytest.mark.asyncio
async def test_wait_only_for_already_committed_audio_and_allow_independent_response():
    events=[]; bodies=[]; gates=[asyncio.Event(),asyncio.Event()]; entered=[asyncio.Event(),asyncio.Event()]; calls=[]
    def upstream(req):
        bodies.append(json.loads(req.content)); return stream({'content':'answer'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client); s.config['audio']['input']['turn_detection']=None
        async def recognize(raw,transcription=None):
            i=len(calls); calls.append(i); entered[i].set(); await gates[i].wait(); return f'spoken {i}'
        s.recognize=recognize
        await commit(s); await entered[0].wait(); await s.handle({'type':'response.create'})
        default=s.task
        await asyncio.wait_for(commit(s),1)
        await asyncio.wait_for(s.handle({'type':'response.create','response':{'conversation':'none','input':[],'instructions':'independent'}}),1)
        await asyncio.wait_for(asyncio.gather(*(c.task for c in list(s.independent.values()))),1)
        assert len(bodies)==1 and bodies[0]['messages'][0]['content']=='independent' and not default.done()
        gates[0].set(); await asyncio.wait_for(entered[1].wait(),1); await asyncio.wait_for(default,1)
        assert not gates[1].is_set() and bodies[1]['messages'][-1]['content']=='spoken 0'
        gates[1].set(); await asyncio.wait_for(s.asr_task,1); await s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy',[False,True])
async def test_explicit_response_claims_pending_auto_turn(legacy):
    events=[]; bodies=[]; release=asyncio.Event(); started=asyncio.Event()
    def upstream(req):
        bodies.append(json.loads(req.content)); return stream({'content':'answer'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client); s.vad_factory=Vad
        if legacy:s.config['audio']['input']['turn_detection']['speech_start_ms']=160
        async def recognize(raw,transcription=None):
            started.set(); await release.wait(); return 'spoken'
        s.recognize=recognize
        await s.audio(VOICE*5+QUIET*13); await started.wait()
        await asyncio.wait_for(s.handle({'type':'response.create'}),1); task=s.task
        release.set(); await asyncio.wait_for(s.asr_task,1); await asyncio.wait_for(task,1)
        assert len(bodies)==len(created(events))==len(done(events))==1
        assert done(events)[0]['status']=='completed' and bodies[0]['messages'][-1]['content']=='spoken'
        await s.close()


@pytest.mark.asyncio
async def test_new_vad_onset_cancels_waiting_explicit_response_and_recovers():
    events=[]; bodies=[]; release=asyncio.Event(); started=asyncio.Event(); calls=[]
    def upstream(req):
        bodies.append(json.loads(req.content)); return stream({'content':'answer'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client,profile={**P,'speech_start_ms':64}); s.vad_factory=Vad
        async def recognize(raw,transcription=None):
            calls.append(raw)
            if len(calls)==1:started.set(); await release.wait(); return 'old'
            return 'new'
        s.recognize=recognize
        await s.audio(VOICE*2+QUIET*13); await started.wait(); await s.handle({'type':'response.create'})
        await asyncio.wait_for(s.audio(VOICE*2),1)
        assert done(events)[0]['status']=='cancelled' and not bodies
        await s.audio(QUIET*13); release.set(); await asyncio.wait_for(s.asr_task,1); await asyncio.wait_for(s.task,1)
        assert len(bodies)==1 and bodies[0]['messages'][-1]['content']=='new'
        assert [r['status'] for r in done(events)]==['cancelled','completed']
        await s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('terminal',['failed','deleted','empty','disconnect'])
async def test_waiting_response_terminal_paths(terminal):
    events=[]; bodies=[]; started=asyncio.Event(); release=asyncio.Event(); stopped=asyncio.Event()
    def upstream(req):
        bodies.append(json.loads(req.content)); return stream({'content':'answer'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client); s.config['audio']['input']['turn_detection']=None
        await s.handle(text())
        async def recognize(raw,transcription=None):
            started.set()
            try:
                await release.wait()
                if terminal=='failed':raise RuntimeError('STT unavailable')
                return ''
            finally:stopped.set()
        s.recognize=recognize
        iid=await commit(s); await started.wait(); await s.handle({'type':'response.create'}); task=s.task
        if terminal=='disconnect':
            await asyncio.wait_for(s.close(),1)
            assert stopped.is_set() and task.done() and not s.asr_jobs and s.response_asr_wait is None and not bodies
            return
        if terminal=='deleted':await asyncio.wait_for(s.handle({'type':'conversation.item.delete','item_id':iid}),1)
        else:release.set()
        await asyncio.wait_for(s.asr_task,1); await asyncio.wait_for(task,1)
        assert not s.asr_items and s.response_asr_wait is None and stopped.is_set()
        assert len(bodies)==1 and bodies[0]['messages'][-1]['content']=='question'
        assert done(events)[-1]['status']=='completed'
        await s.close()


def test_public_websocket_receives_cancel_and_clear_while_stt_blocked(tmp_path,monkeypatch):
    monkeypatch.setenv('GATEWAY_DB',str(tmp_path/'db.sqlite3'))
    monkeypatch.setenv('ADMIN_COOKIE_SECURE','false')
    from gateway import create_app
    app=create_app(); release=threading.Event(); timed_out=threading.Event(); bodies=[]
    async def upstream(req):
        if req.url.path.endswith('/audio/transcriptions'):
            async def wait():
                while not release.is_set():await asyncio.sleep(.005)
            try:await asyncio.wait_for(wait(),3)
            except asyncio.TimeoutError:timed_out.set()
            return httpx.Response(200,json={'text':'spoken'})
        bodies.append(json.loads(req.content)); return stream({'content':'answer'})
    with TestClient(app) as c:
        app.state.client=httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        assert c.post('/admin/api/setup',json={'password':'test-long-password'}).status_code==200
        csrf=c.post('/admin/api/login',json={'password':'test-long-password'}).json()['csrf']; adm={'x-csrf-token':csrf}
        for bid,ep in [('stt','audio_transcriptions'),('llm','chat'),('tts','audio_speech')]:
            assert c.post('/admin/api/backends',headers=adm,json={'id':bid,'url':'http://'+bid+'.local/v1','discover':False}).status_code==200
            assert c.post('/admin/api/models',headers=adm,json={'backend_id':bid,'upstream_id':'real-'+bid,'public_id':bid,'published':True,'endpoints':[ep]}).status_code==200
        assert c.post('/admin/api/audio-profiles/voice',headers=adm,json={'id':'v','tts':'tts','upstream_voice':'voice'}).status_code==200
        assert c.post('/admin/api/audio-profiles/realtime',headers=adm,json={'id':'rt','stt':'stt','llm':'llm','tts':'tts','voice':'v'}).status_code==200
        token=c.post('/admin/api/keys',headers=adm,json={'name':'test','capabilities':['WS /v1/realtime'],'models':['rt']}).json()['key']
        with c.websocket_connect('/v1/realtime?model=rt',headers={'Authorization':'Bearer '+token}) as ws:
            assert ws.receive_json()['type']=='session.created'
            ws.send_json({'type':'session.update','session':{'output_modalities':['text'],'audio':{'input':{'turn_detection':None}}}})
            assert ws.receive_json()['type']=='session.updated'
            ws.send_json({'type':'input_audio_buffer.append','audio':base64.b64encode(PCM).decode()})
            ws.send_json({'type':'input_audio_buffer.commit'})
            assert ws.receive_json()['type']=='input_audio_buffer.committed'
            assert ws.receive_json()['type']=='conversation.item.added'
            ws.send_json({'type':'response.create'})
            response=ws.receive_json(); assert response['type']=='response.created' and not timed_out.is_set()
            ws.send_json({'type':'input_audio_buffer.clear'})
            assert ws.receive_json()['type']=='input_audio_buffer.cleared' and not timed_out.is_set()
            ws.send_json({'type':'response.cancel','response_id':response['response']['id']})
            cancelled=ws.receive_json(); assert cancelled['type']=='response.done' and cancelled['response']['status']=='cancelled'
            assert not timed_out.is_set() and not bodies
            release.set()
            assert ws.receive_json()['type']=='conversation.item.done'
            assert ws.receive_json()['type']==PREFIX+'completed'
            ws.send_json({'type':'response.create'})
            for _ in range(20):
                e=ws.receive_json()
                if e['type']=='response.done':break
                assert e['type']!='error',e
            assert e['response']['status']=='completed' and bodies[0]['messages'][-1]['content']=='spoken'
