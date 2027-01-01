import base64
import httpx
from fastapi.testclient import TestClient


def test_stt_model_selection_and_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv('GATEWAY_DB',str(tmp_path/'db.sqlite3'))
    monkeypatch.setenv('ADMIN_COOKIE_SECURE','false')
    from gateway import create_app
    app=create_app()
    requests=[]
    def upstream(req):
        requests.append(req)
        return httpx.Response(200,json={'text':'ok'})
    with TestClient(app) as c:
        app.state.client=httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        assert c.post('/admin/api/setup',json={'password':'test-long-password'}).status_code==200
        adm={'x-csrf-token':c.post('/admin/api/login',json={'password':'test-long-password'}).json()['csrf']}
        for bid,ep,published in [('stt','audio_transcriptions',True),('alt','audio_transcriptions',True),('hidden','audio_transcriptions',False),('llm','chat',True)]:
            assert c.post('/admin/api/backends',headers=adm,json={'id':bid,'url':'http://'+bid+'.local/v1','discover':False}).status_code==200
            assert c.post('/admin/api/models',headers=adm,json={'backend_id':bid,'upstream_id':'real-'+bid,'public_id':bid,'published':published,'endpoints':[ep]}).status_code==200
        assert c.post('/admin/api/audio-profiles/realtime',headers=adm,json={'id':'rt','stt':'stt','stt_language':'ja'}).status_code==200
        def key(models):
            return {'Authorization':'Bearer '+c.post('/admin/api/keys',headers=adm,json={'name':'test-'+models[0],'capabilities':['WS /v1/realtime'],'models':models}).json()['key']}
        def update(ws, tr):
            ws.send_json({'type':'session.update','session':{'audio':{'input':{'turn_detection':None,'transcription':tr}}}})
            return ws.receive_json()
        def commit(ws,host,lang):
            ws.send_json({'type':'input_audio_buffer.append','audio':base64.b64encode(b'\0'*4800).decode()})
            ws.send_json({'type':'input_audio_buffer.commit'})
            for _ in range(5):
                e=ws.receive_json()
                assert e['type'] not in ('error','conversation.item.input_audio_transcription.failed'),e
                if e['type']=='conversation.item.input_audio_transcription.completed':break
            else: raise AssertionError('missing transcription')
            req=requests[-1]
            assert req.url.host==host+'.local'
            assert ('name="model"\r\n\r\nreal-'+host+'\r\n').encode() in req.content
            assert ('name="language"\r\n\r\n'+lang+'\r\n').encode() in req.content
        with c.websocket_connect('/v1/realtime?model=rt',headers=key(['rt'])) as ws:
            assert ws.receive_json()['session']['audio']['input']['transcription']['model']=='stt'
            assert update(ws,{'model':'alt'})['type']=='error'
            assert update(ws,{'language':'ja'})['type']=='session.updated'
            commit(ws,'stt','ja')
        with c.websocket_connect('/v1/realtime?model=rt',headers=key(['*'])) as ws:
            assert ws.receive_json()['type']=='session.created'
            assert update(ws,{'model':'alt','language':'en'})['session']['audio']['input']['transcription']['model']=='alt'
            commit(ws,'alt','en')
            for bad in ('hidden','llm','missing','',None,42):
                assert update(ws,{'model':bad})['type']=='error'
            assert update(ws,{'language':'ja'})['session']['audio']['input']['transcription']['model']=='alt'
            commit(ws,'alt','ja')
            assert update(ws,{'model':'stt'})['type']=='session.updated'
            commit(ws,'stt','ja')


async def _queued_settings_snapshot(monkeypatch):
    import asyncio
    from test_realtime_vision import session, P
    from test_realtime_transcription_lifecycle import commit
    import realtime
    events=[]
    s=session(events,profile={**P,'llm':'','tts':''})
    s.config['audio']['input']['turn_detection']=None
    s.stt_authorize=lambda model: model=='alt'
    monkeypatch.setattr(realtime,'model_for',lambda *args: {})
    started=asyncio.Event(); release=asyncio.Event(); calls=[]
    async def recognize(raw,transcription=None):
        calls.append(dict(transcription))
        if len(calls)==1:
            started.set(); await release.wait()
        return 'ok'
    s.recognize=recognize
    await commit(s); await started.wait()
    await commit(s)
    await s.handle({'type':'session.update','session':{'audio':{'input':{'transcription':{'model':'alt','language':'en'}}}}})
    assert events[-1]['type']=='session.updated'
    await commit(s); release.set(); await s.asr_task
    assert [tr['model'] for tr in calls]==[P['stt'],P['stt'],'alt']
    assert calls[-1]['language']=='en'
    await s.close()


def test_queued_audio_keeps_commit_time_transcription_settings(monkeypatch):
    import asyncio
    asyncio.run(_queued_settings_snapshot(monkeypatch))
