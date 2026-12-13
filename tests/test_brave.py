import asyncio
import json
import httpx
import pytest
from management import Store
from builtin_tools import brave, research
from test_search_quality import Model, config, mock, run

@pytest.fixture
def store(tmp_path):
    store=Store(str(tmp_path/'usage.db'))
    with store.db() as db:
        db.execute('INSERT INTO settings VALUES(?,?)',(brave.KEY,'secret-brave'))
    return store


@pytest.mark.asyncio
async def test_budget(store,monkeypatch):
    calls=await asyncio.gather(*(asyncio.to_thread(brave.reserve,store,3) for _ in range(12)),return_exceptions=True)
    assert calls.count('secret-brave')==3
    assert sum(isinstance(c,brave.BraveError) for c in calls)==9
    assert brave.status(Store(store.path))['used']==3
    monkeypatch.setattr(brave,'month',lambda:'2099-01')
    assert brave.status(store)['used']==0


@pytest.mark.asyncio
async def test_brave_search(store,monkeypatch):
    seen=[]
    def reply(req):
        seen.append(req)
        return httpx.Response(200,json={'web':{'results':[{'title':'<strong>DGX</strong> Spark','description':'GB10','url':'https://example.org'}]}})
    mock(monkeypatch,reply)
    async def fetch(args,settings):
        return dict(content='Example',truncated=False)
    monkeypatch.setattr(research,'fetch',fetch)
    model=Model('{"query":"DGX Spark","language":"ja-JP","alternative":"GB10","alternative_language":"en"}',
                '{"ids":[1]}','{"summary":"調査しました．","sources":[1]}')
    out,failed=await run(model,config(provider='brave',debug=True,safesearch='1'),store=store)
    assert not failed and len(seen)==1
    assert 'secret-brave' not in str((out,store.search_history,model.requests))
    req=seen[0]
    assert req.headers['X-Subscription-Token']=='secret-brave' and str(req.url).startswith(brave.ENDPOINT+'?')
    assert req.url.params['count']=='20' and req.url.params['search_lang']=='jp'
    assert req.url.params['country']=='JP' and req.url.params['safesearch']=='moderate'
    assert json.loads(out)['structuredContent']['sources'][0]['title']=='DGX Spark'


@pytest.mark.asyncio
@pytest.mark.parametrize('limit',[0,1])
async def test_fallback(store,monkeypatch,limit):
    hosts=[]
    def reply(req):
        hosts.append(req.url.host)
        if req.url.host=='search.local':
            assert 'X-Subscription-Token' not in req.headers
            return httpx.Response(200,json={'results':[{'title':'x','url':'https://example.org'}]})
        return httpx.Response(429,text='secret-brave')
    mock(monkeypatch,reply)
    model=Model('{"query":"test"}','{"ids":[]}')
    out,failed=await run(model,config(provider='brave',brave_limit=limit,brave_fallback=True,pages=1,debug=True),store=store)
    assert not failed and hosts==['api.search.brave.com']*limit+['search.local']
    assert 'secret-brave' not in str((out,store.search_history))
    assert brave.status(store)['used']==limit and store.search_history[0]['fallback']


@pytest.mark.asyncio
async def test_admin_key(tmp_path,monkeypatch):
    monkeypatch.setenv('GATEWAY_DB',str(tmp_path/'app.db'))
    monkeypatch.setenv('ADMIN_COOKIE_SECURE','false')
    from gateway import create_app
    app=create_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://gateway') as c:
            password={'password':'A long random passphrase'}
            await c.post('/admin/api/setup',json=password)
            login=await c.post('/admin/api/login',json=password)
            headers={'x-csrf-token':login.json()['csrf']}
            async def save(**kw):
                return await c.post('/admin/api/builtin-tools/web_search',headers=headers,
                                    json={'provider':'brave','enabled':True,**kw})
            assert (await save()).status_code==400
            assert (await save(brave_key='secret-brave')).is_success
            assert (await save(brave_key='')).is_success
            state=await c.get('/admin/api/state')
            assert 'secret-brave' not in state.text and brave.status(app.state.store)['configured']
            assert (await save(clear_brave_key=True,enabled=False)).is_success
            assert not brave.status(app.state.store)['configured']


@pytest.mark.asyncio
async def test_second_query_only_when_needed(store,monkeypatch):
    seen=[]
    def reply(req):
        seen.append(req.url.params['search_lang'])
        return httpx.Response(200,json={'web':{'results':[]}})
    mock(monkeypatch,reply)
    model=Model('{"query":"DGX Spark","language":"en","alternative":"DGX Spark 仕様","alternative_language":"ja-JP"}')
    out,failed=await run(model,config(provider='brave'),store=store)
    assert not failed and seen==['en','jp'] and brave.status(store)['used']==2
    assert not json.loads(out)['structuredContent']['sources']
