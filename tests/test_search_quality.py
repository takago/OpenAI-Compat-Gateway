import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest

import builtin_tools as bt
import builtin_tools.research as agent
import realtime_tools
from realtime import get_profile
from test_mcp import registry, make_session, call, stream


def config(**kwargs):
    return bt.validate_settings('web_search',dict(url='http://search.local',enabled=True,**kwargs))


def mock(monkeypatch, handler):
    real=httpx.AsyncClient
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kw: real(transport=httpx.MockTransport(handler),**kw))


class Model:
    def __init__(self,*outputs):
        self.outputs=iter(outputs)
        self.requests=[]

    async def post(self,url,headers,json,timeout):
        self.requests.append(json)
        return httpx.Response(200,request=httpx.Request('POST',url),
                              json={'choices':[{'message':{'content':next(self.outputs)}}]})


async def run(model,settings,query='question',store=None):
    return await bt.run(store or SimpleNamespace(),'web_search',{'query':query},settings,'Realtime',
                        client=model,resolve=lambda name,ep:('http://llm','model',{}),default_model='chat')


@pytest.mark.asyncio
async def test_realtime_isolation(tmp_path,monkeypatch):
    store,p,_=registry(tmp_path)
    p.update(builtin_tools=['web_search','web_fetch'],mcp_servers=[])
    with store.db() as db:
        db.execute('UPDATE audio_profiles SET data=?',(json.dumps(p),))
        db.execute('INSERT INTO settings VALUES (?,?)',('builtin_tool:web_search',json.dumps(
            config(model='research-llm',engines='google, bing',debug=True,safesearch='0'))))
    assert get_profile(store,'realtime',p['id'])['builtin_tools']==['web_search']
    events=[]
    chat=[]
    def backend(req):
        body=json.loads(req.content)
        chat.append(body)
        if len(chat)==1:
            c=call('builtin__web_search')
            c['tool_calls'][0]['function']['arguments']=json.dumps({'query':'question'})
            return stream(c)
        return stream({'content':'done'})
    client=httpx.AsyncClient(transport=httpx.MockTransport(backend))
    model=Model('{"query":"検索","language":"ja-JP"}','{"ids":[1,2,77]}','{"summary":"要約です","sources":[1,2,88]}')
    client.post=model.post
    session=make_session(client,store,p,events)
    session.history[0]['content']='secret-conversation'
    session.upstream=lambda name,ep:('http://llm',name,{})
    requests=[]
    def reply(req):
        requests.append(dict(req.url.params))
        if req.url.params.get('pageno')=='3':
            return httpx.Response(503)
        return httpx.Response(200,json={'unresponsive_engines':[['bing','timeout']],'results':[
            {'url':'https://e.org/0','title':'No snippet'},
            {'url':'javascript:void(0)','title':'invalid'},
            {'url':'https://e.org/1#abc','title':'short'},
            {'url':'https://e.org/1','content':'raw-result','engines':['google'],'score':3},
            {'url':'https://e.org/2','content':'second-result'}]})
    mock(monkeypatch,reply)
    ready=asyncio.Event()
    async def fetch(args,settings):
        if args['url'].endswith('2'):
            ready.set()
            raise ValueError('No extractable page content')
        await asyncio.wait_for(ready.wait(),1)
        return dict(content='private-page-body',truncated=False)
    monkeypatch.setattr(agent,'fetch',fetch)
    async with client:
        await session.respond()
    assert len(chat)==2
    assert [t['function']['name'] for t in chat[0]['tools']]==['builtin__web_search']
    assert list(chat[0]['tools'][0]['function']['parameters']['properties'])==['query']
    assert len(model.requests)==3 and all(r['model']=='research-llm' for r in model.requests)
    assert 'secret-conversation' not in str(model.requests) and 'private-page-body' in str(model.requests)
    assert 'raw-result' not in str(chat) and 'private-page-body' not in str(chat)
    data=json.loads(chat[1]['messages'][-1]['content'])['structuredContent']
    assert data['summary']=='要約です' and [s['kind'] for s in data['sources']]==['page','snippet']
    assert [s['url'] for s in data['sources']]==['https://e.org/1','https://e.org/2']
    assert len(requests)==3 and requests[0]==dict(q='検索',format='json',language='ja-JP',engines='google,bing',safesearch='0')
    entry=store.search_history[0]
    assert entry['received']==10 and entry['candidates']==3 and entry['returned']==2
    assert entry['searches'][2]['error']=='HTTP 503' and entry['unresponsive_engines']
    assert 'private-page-body' not in str(entry)


@pytest.mark.asyncio
async def test_retry_and_log_privacy(monkeypatch,caplog):
    caplog.set_level(logging.INFO,logger='httpx')
    seen=[]
    def reply(req):
        seen.append(dict(req.url.params))
        return httpx.Response(200,json={'results':[]})
    mock(monkeypatch,reply)
    store=SimpleNamespace()
    model=Model('{"query":"private-search-text","alternative":"second"}')
    out,failed=await run(model,config(language='',pages=1,reasoning_effort='auto'),store=store)
    assert not failed and not json.loads(out)['structuredContent']['sources']
    assert seen==[dict(q=q,format='json') for q in ('private-search-text','second')]
    assert 'reasoning_effort' not in model.requests[0] and not hasattr(store,'search_history')
    logging.getLogger('httpx').info('normal request')
    assert 'private-search-text' not in caplog.text and 'normal request' in caplog.text


@pytest.mark.asyncio
async def test_safe_errors(monkeypatch):
    mock(monkeypatch,lambda req:httpx.Response(429,text='sensitive body'))
    store=SimpleNamespace()
    for _ in range(21):
        out,failed=await run(Model('{"query":"q"}'),config(debug=True,pages=1),store=store)
        assert failed and 'HTTP 429' in out and 'sensitive' not in out and 'search.local' not in out
    assert len(store.search_history)==20 and store.search_history[0]['error']=='search: HTTP 429'


@pytest.mark.asyncio
async def test_direct_and_invalid_sources(monkeypatch):
    async def fetch(args,settings):
        return dict(content='body',truncated=False)
    monkeypatch.setattr(agent,'fetch',fetch)
    out,failed=await run(Model('{"summary":"テスト","sources":[99]}'),config(),'https://example.com')
    assert failed and 'No valid source IDs' in out
    out,failed=await run(Model('malformed'),config())
    assert failed and 'Invalid search model output' in out


def test_migration():
    store=SimpleNamespace(setting=lambda name:json.dumps(dict(enabled=True,url='http://s',language='en',
                                                             max_results=8,timeout=15,lock_settings=True)))
    cfg=bt.settings(store,'web_search')
    assert cfg['max_results']==50 and cfg['timeout']==60 and cfg['language']=='en'
    assert 'web_fetch' not in bt.TOOLS
    for bad in [dict(max_fetch=6),dict(pages=4),dict(model=1),dict(summary_chars=5000)]:
        with pytest.raises(ValueError):
            config(**bad)


@pytest.mark.asyncio
async def test_admin_history(tmp_path,monkeypatch):
    monkeypatch.setenv('GATEWAY_DB',str(tmp_path/'db'))
    monkeypatch.setenv('ADMIN_COOKIE_SECURE','false')
    from gateway import create_app
    app=create_app()
    path='/admin/api/search-history'
    tool='/admin/api/builtin-tools/web_search'
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://gateway') as c:
            assert (await c.get(path)).status_code in (401,403)
            password={'password':'A long random passphrase'}
            await c.post('/admin/api/setup',json=password)
            login=await c.post('/admin/api/login',json=password)
            headers={'x-csrf-token':login.json()['csrf']}
            mock(monkeypatch,lambda req:httpx.Response(200,json={'results':[]}))
            assert (await c.post(tool,headers=headers,json=config(debug=True))).is_success
            async def trial(suffix=''):
                return await c.post(tool+'/test'+suffix,headers=headers,json={'query':'test'})
            assert (await trial()).status_code==400
            def add_profile(key):
                with app.state.store.db() as db:
                    db.execute("INSERT OR IGNORE INTO backends(id,url,capabilities,discover) VALUES('b','http://llm','[]',0)")
                    db.execute("INSERT INTO models(backend_id,upstream_id,public_id,published,endpoints) VALUES('b',?,?,1,?)",
                               ('up-'+key,key,json.dumps(['POST /v1/chat/completions'])))
                    db.execute("INSERT INTO audio_profiles VALUES ('realtime',?,?)",(key,json.dumps(dict(id=key,llm=key))))
            add_profile('a')
            model=Model(*['{"query":"q"}']*4)
            monkeypatch.setattr(app.state.client,'post',model.post)
            assert (await trial()).json()['isError'] is False
            assert model.requests[-1]['model']=='up-a'
            add_profile('b')
            assert (await trial()).status_code==400
            assert (await trial('?realtime_profile=missing')).status_code==400
            assert (await trial('?realtime_profile=b')).json()['isError'] is False
            assert model.requests[-1]['model']=='up-b'
            assert (await c.post(tool,headers=headers,json=config(debug=True,model='a'))).is_success
            assert (await trial('?realtime_profile=b')).json()['isError'] is False
            assert model.requests[-1]['model']=='up-a'
            history=await c.get(path)
            assert history.headers['cache-control']=='no-store'
            assert history.json()['entries'][0]['origin']=='Admin'
            assert not (await c.post(path+'/clear')).is_success
            assert (await c.post(path+'/clear',headers=headers)).is_success
            assert not (await c.get(path)).json()['entries']
            await c.post(tool+'/test',headers=headers,json={'query':'again'})
            await c.post(tool,headers=headers,json=config(debug=False))
            assert (await c.get(path)).json()==dict(enabled=False,entries=[])


@pytest.mark.asyncio
async def test_timeout_cancel_and_absent_model():
    store=SimpleNamespace()
    class Stalled:
        async def post(self,*args,**kwargs):
            await asyncio.sleep(10)
    out,failed=await run(Stalled(),config(timeout=1,debug=True),store=store)
    assert failed and 'query: Timeout' in out
    job=asyncio.create_task(run(Stalled(),config(debug=True),store=store))
    await asyncio.sleep(0.02)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert store.search_history[0]['error']=='Cancelled'
    out,failed=await bt.run(store,'web_search',{'query':'question'},config(),'Admin')
    assert failed and 'Select an available search model' in out


@pytest.mark.asyncio
async def test_multilingual_shared_budget_and_japanese(monkeypatch):
    seen=[]
    ready=asyncio.Event()
    async def reply(req):
        lang=req.url.params['language']
        seen.append(lang)
        if len(seen)==2:
            ready.set()
        await asyncio.wait_for(ready.wait(),1)
        return httpx.Response(200,json={'results':[
            {'url':f'https://example.org/{lang}/{i}','content':'some evidence'} for i in range(3)]})
    async def fetch(args,settings):
        return dict(content='English page',truncated=False)
    mock(monkeypatch,reply)
    monkeypatch.setattr(agent,'fetch',fetch)
    model=Model('{"query":"example","language":"en","alternative":"例","alternative_language":"ja"}',
                '{"ids":[1,2]}','{"summary":"An English response.","sources":[1,2]}',
                '{"summary":"日本語で、回答します。"}')
    out,failed=await run(model,config(pages=1,max_results=2),query='What is an example?')
    assert not failed and sorted(seen)==['en','ja-JP']
    result=json.loads(out)['structuredContent']
    assert result['summary']=='日本語で，回答します．'
    assert [r['url'] for r in result['sources']]==['https://example.org/en/0','https://example.org/ja-JP/0']
    assert 'Always answer in Japanese' in model.requests[2]['messages'][0]['content']


def test_language_overrides():
    plan=dict(query='one',language='en',alternative='two',alternative_language='ja')
    for fixed in ('','en','ja-JP'):
        assert agent.search_batches(plan,fixed)==[[('one',fixed)],[('two',fixed)]]
    plan['alternative_language']='en-US'
    assert len(agent.search_batches(plan,'auto'))==2
    plan['language']='invalid!'
    assert agent.search_batches(plan,'auto')[0]==[('one','')]


@pytest.mark.asyncio
@pytest.mark.parametrize('code',list(agent.ANSWER_LANGUAGES))
async def test_answer_language(monkeypatch,code):
    async def fetch(args,settings):
        return dict(content='source',truncated=False)
    monkeypatch.setattr(agent,'fetch',fetch)
    language,example=agent.ANSWER_LANGUAGES[code]
    model=Model(json.dumps(dict(summary=example,sources=[1])))
    out,failed=await run(model,config(answer_language=code),query='https://example.org')
    assert not failed and json.loads(out)['structuredContent']['summary']==example
    assert len(model.requests)==1 and 'Always answer in '+language in model.requests[0]['messages'][0]['content']


def test_invalid_answer_language():
    with pytest.raises(ValueError):
        config(answer_language='invalid')
    assert config()['answer_language']=='ja'
