"""Integration/passthrough contract, including new paths and legacy key IDs."""
import httpx
import pytest
from gateway import create_app, validate_proxy_path
from fastapi import HTTPException


@pytest.mark.asyncio
async def test_passthrough_any_backend_any_v1_path_and_integration_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv('GATEWAY_DB', str(tmp_path / 'gateway.sqlite3'))
    monkeypatch.setenv('ADMIN_COOKIE_SECURE', 'false')
    seen = []

    def upstream(req):
        seen.append(req)
        if req.url.path.endswith('/models'):
            return httpx.Response(200, json={'data': [{'id': 'native-model'}]})
        return httpx.Response(202, content=req.content, headers={'content-type':'application/octet-stream'})

    app = create_app()
    async with app.router.lifespan_context(app):
        await app.state.client.aclose()
        app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as c:
            assert (await c.post('/admin/api/setup',json={'password':'strong-password-123'})).status_code == 200
            csrf = (await c.post('/admin/api/login',json={'password':'strong-password-123'})).json()['csrf']
            admin = {'x-csrf-token':csrf}
            for name,kind in [('openai-01','openai'),('irodori-01','irodori'),('kokoro-01','kokoro')]:
                r = await c.post('/admin/api/backends',headers=admin,json={
                    'id':name,'kind':kind,'url':'http://'+name+'.example/v1','enabled':True,'discover':True,
                })
                assert r.status_code == 200, r.text
            keys = {}
            for backend in ('openai-01','irodori-01','kokoro-01'):
                r = await c.post('/admin/api/keys',headers=admin,json={'name':'passthrough-'+backend,'backend_id':backend})
                assert r.status_code == 200, r.text
                keys[backend] = r.json()['key']
            for backend,token in keys.items():
                auth = {'authorization':'Bearer '+token}
                for method in ('GET','POST','PUT','PATCH','DELETE'):
                    payload = b'{"model":"do-not-rewrite","unknown":true}'
                    r = await c.request(method, '/v1/new-service/renamed-operation?x=1', headers=auth,
                                        content=payload if method != 'GET' else None)
                    assert r.status_code == 202, (method, r.text)
                    assert seen[-1].url.host == backend+'.example'
                    assert seen[-1].url.path == '/v1/new-service/renamed-operation'
                    assert seen[-1].url.query == b'x=1'
                    if method != 'GET': assert seen[-1].content == payload
            # Integration keys must still reject unlisted custom endpoints.
            r = await c.patch('/admin/api/models',headers=admin,json={
                'backend_id':'openai-01','upstream_id':'native-model',
                'public_id':'public-model','published':True,
                'endpoints':['POST /v1/audio/speech']})
            assert r.status_code == 200
            r = await c.post('/admin/api/keys',headers=admin,json={
                'name':'integration','capabilities':['audio_speech'],'models':['public-model']})
            assert r.status_code == 200
            auth = {'authorization':'Bearer '+r.json()['key']}
            assert (await c.get('/v1/new-service/renamed-operation',headers=auth)).status_code == 404
            r = await c.post('/v1/audio/speech',headers=auth,json={'model':'public-model','input':'hello'})
            assert r.status_code == 202
            assert b'native-model' in seen[-1].content
            # Backend type changes do not affect an issued passthrough key.
            assert (await c.post('/admin/api/backends',headers=admin,json={
                'id':'irodori-01','kind':'openai','url':'http://irodori-01.example/v1'})).status_code == 200
            auth = {'authorization':'Bearer '+keys['irodori-01']}
            assert (await c.get('/v1/custom/new',headers=auth)).status_code == 202
            # Disabling the key still revokes passthrough independently.
            state = (await c.get('/admin/api/state')).json()
            key_id = next(k['id'] for k in state['keys'] if k['backend_id']=='irodori-01')
            assert (await c.patch(f'/admin/api/keys/{key_id}',headers=admin,json={'enabled':False})).status_code == 200
            assert (await c.get('/v1/custom/new',headers=auth)).status_code == 401


@pytest.mark.asyncio
async def test_passthrough_path_boundary(tmp_path, monkeypatch):
    monkeypatch.setenv('GATEWAY_DB',str(tmp_path/'boundary.sqlite3'))
    monkeypatch.setenv('ADMIN_COOKIE_SECURE','false')
    app = create_app()
    async with app.router.lifespan_context(app):
        await app.state.client.aclose()
        app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
            await c.post('/admin/api/setup',json={'password':'strong-password-123'})
            csrf=(await c.post('/admin/api/login',json={'password':'strong-password-123'})).json()['csrf']
            admin={'x-csrf-token':csrf}
            await c.post('/admin/api/backends',headers=admin,json={'id':'one','url':'http://one.example/v1'})
            token=(await c.post('/admin/api/keys',headers=admin,json={'name':'one-key','backend_id':'one'})).json()['key']
            auth={'Authorization':'Bearer '+token}
            for raw in (b'/v1/../admin/api/state',b'/v1/%2e%2e/admin/api/state',b'/v1/a%2fb'):
                with pytest.raises(HTTPException):
                    validate_proxy_path(raw)
            assert (await c.get('/v1/a%2fb',headers=auth)).status_code == 400
            c.cookies.clear()
            assert (await c.get('/admin/api/state',headers=auth)).status_code in (401,403)
