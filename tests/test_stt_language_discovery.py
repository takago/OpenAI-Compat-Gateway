import httpx
import pytest
from test_gateway import app
from test_realtime_vision import session, P

@pytest.mark.asyncio
async def test_language_profile_session_override_and_auto():
    events=[]; requests=[]
    def upstream(req):
        requests.append(req.content)
        return httpx.Response(200,json={'text':'ok'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client,profile={**P,'stt_language':'ja','llm':'','tts':''})
        assert s.config['audio']['input']['transcription']['language']=='ja'
        await s.recognize(b'\0'*4800)
        assert b'name="language"\r\n\r\nja\r\n' in requests[-1]
        for lang in ['en','',None]:
            await s.handle({'type':'session.update','session':{'audio':{'input':{'transcription':{'language':lang}}}}})
            assert events[-1]['type']=='session.updated'
            await s.recognize(b'\0'*4800)
            if lang: assert b'name="language"\r\n\r\nen\r\n' in requests[-1]
            else: assert b'name="language"' not in requests[-1]
        await s.handle({'type':'session.update','session':{'audio':{'input':{'transcription':{'language':'Japanese'}}}}})
        assert events[-1]['type']=='error'
        assert 'language' not in s.config['audio']['input']['transcription']
        await s.close()

@pytest.mark.asyncio
async def test_discovery_failure_isolation_and_recovery(app):
    counts={'bad.local':0,'good.local':0}; mode='ok'
    async def upstream(req):
        if not req.url.path.endswith('/models'):
            return httpx.Response(200,json={'choices':[]})
        host=req.url.host; counts[host]+=1
        if host=='bad.local' and mode=='error': return httpx.Response(503)
        if host=='bad.local' and mode=='malformed': return httpx.Response(200,json={'data':[{'wrong':'id'}]})
        return httpx.Response(200,json={'data':[{'id':host.split('.')[0]}]})
    async with app.router.lifespan_context(app):
        await app.state.client.aclose(); app.state.client=httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://gateway') as c:
            await c.post('/admin/api/setup',json={'password':'long-test-password'})
            h={'x-csrf-token':(await c.post('/admin/api/login',json={'password':'long-test-password'})).json()['csrf']}
            for bid in ('bad','good'):
                assert (await c.post('/admin/api/backends',headers=h,json={'id':bid,'url':'http://'+bid+'.local/v1'})).status_code==200
                assert (await c.patch('/admin/api/models',headers=h,json={'backend_id':bid,'upstream_id':bid,'public_id':bid,'published':True,'endpoints':['POST /v1/chat/completions']})).status_code==200
            auth={'authorization':'Bearer '+(await c.post('/admin/api/keys',headers=h,json={'name':'test','capabilities':['chat'],'models':['*']})).json()['key']}
            for failure in ('error','malformed'):
                mode=failure
                results=(await c.post('/admin/api/discover',headers=h)).json()['results']
                assert {r['backend']:r['status'] for r in results}=={'bad':'error','good':'ok'}
                before=counts.copy()
                for _ in range(3):
                    assert (await c.post('/v1/chat/completions',headers=auth,json={'model':'good','messages':[]})).status_code==200
                    assert {m['id'] for m in (await c.get('/v1/models',headers=auth)).json()['data']}=={'good','bad'}
                assert counts==before
            mode='ok'
            assert all(r['status']=='ok' for r in (await c.post('/admin/api/discover',headers=h)).json()['results'])

@pytest.mark.asyncio
async def test_profile_language_persistence(app):
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://gateway') as c:
            await c.post('/admin/api/setup',json={'password':'long-test-password'})
            h={'x-csrf-token':(await c.post('/admin/api/login',json={'password':'long-test-password'})).json()['csrf']}
            assert (await c.post('/admin/api/backends',headers=h,json={'id':'stt','url':'http://stt.local/v1','discover':False})).status_code==200
            assert (await c.post('/admin/api/models',headers=h,json={'backend_id':'stt','upstream_id':'asr','public_id':'stt','published':True,'endpoints':['audio_transcriptions']})).status_code==200
            profile={'id':'rt','stt':'stt'}
            for fields,expected in [({},''),({'stt_language':'ja'},'ja'),({'stt_language':''},'')]:
                assert (await c.post('/admin/api/audio-profiles/realtime',headers=h,json={**profile,**fields})).status_code==200
                assert (await c.get('/admin/api/state')).json()['realtime'][0]['stt_language']==expected
            assert (await c.post('/admin/api/audio-profiles/realtime',headers=h,json={**profile,'stt_language':'ja-JP'})).status_code==400
