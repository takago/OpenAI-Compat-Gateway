"""Regression tests for server-owned tools; external MCP calls are mocked."""
import asyncio
import copy
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import mcp_client
from management import Store
from realtime import Session

SCHEMA={'type':'object','properties':{'value':{'type':'string'}},'required':['value'],'additionalProperties':False}
TOOL={'name':'echo','description':'Echo a value','input_schema':SCHEMA}


def registry(tmp_path, allowed=('echo',)):
    store=Store(str(tmp_path/'mcp.sqlite3'))
    server=mcp_client.validate_server({'id':'demo','url':'http://mcp.local/mcp','enabled':True,'allowed_tools':list(allowed)})
    profile=dict(id='rt',llm='llm',tts='tts',stt='stt',voice='v',threshold=.5,silence_ms=400,prefix_ms=300,tts_rate=24000,mcp_servers=['demo'])
    with store.db() as db:
        db.execute('INSERT INTO mcp_servers VALUES (?,?)',(server['id'],json.dumps(server)))
        db.execute('INSERT INTO audio_profiles VALUES (?,?,?)',('realtime',profile['id'],json.dumps(profile)))
    return store,profile,server


def stream(*deltas):
    return httpx.Response(200,text=''.join('data: '+json.dumps({'choices':[{'delta':d}]},ensure_ascii=False)+'\n\n' for d in deltas)+'data: [DONE]\n\n')


def call(name='demo__echo',value='hello',idx=0,cid='call_1'):
    return {'tool_calls':[{'index':idx,'id':cid,'function':{'name':name,'arguments':json.dumps({'value':value})}}]}


def make_session(client,store,profile,events):
    async def send(e): events.append(copy.deepcopy(e))
    s=Session(SimpleNamespace(state=SimpleNamespace(client=client)),store,None,profile,send)
    s.upstream=lambda *args:('http://llm/v1','llm',{})
    s.config['output_modalities']=['text']
    s.history.append({'id':'user_1','role':'user','content':'hello'})
    return s


def install_mocks(monkeypatch, executed):
    async def list_tools(server): return [TOOL,{'name':'denied','description':'not allowed','input_schema':SCHEMA}]
    async def call_tool(server,name,args):
        executed.append((server['id'],name,args)); return json.dumps({'content':[{'type':'text','text':args['value']}],'isError':False}),False
    monkeypatch.setattr(mcp_client,'list_tools',list_tools)
    monkeypatch.setattr(mcp_client,'call_tool',call_tool)


@pytest.mark.asyncio
async def test_mcp_multi_round_audio(tmp_path,monkeypatch):
    store,profile,_=registry(tmp_path); events=[]; executed=[]; requests=[]; spoken=[]
    install_mocks(monkeypatch,executed)
    def upstream(req):
        body=json.loads(req.content)
        if req.url.path.endswith('/audio/speech'):
            spoken.append(body['input']);return httpx.Response(200,content=b'\0\0'*240)
        requests.append(body)
        assert [t['function']['name'] for t in body['tools']]==['demo__echo']
        if len(requests)==1:
            return stream({'content':'調べます．'}, {'tool_calls':[{'index':0,'id':'call_1','function':{'name':'demo__','arguments':''}}]}, {'tool_calls':[{'index':0,'function':{'name':'echo','arguments':'{"value":"one"}'}}]})
        assert body['messages'][-1]['role']=='tool'
        if len(requests)==2:
            assert 'one' in body['messages'][-1]['content'];return stream(call(value='two',cid='call_2'))
        assert 'two' in body['messages'][-1]['content'];return stream({'content':'完了しました．'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events);s.config['output_modalities']=['audio']
        await s.respond()
    assert len(requests)==3 and executed==[('demo','echo',{'value':'one'}),('demo','echo',{'value':'two'})]
    assert spoken==['調べます．','完了しました．']
    assert len([e for e in events if e['type']=='response.created'])==1
    assert len([e for e in events if e['type']=='response.done'])==1
    result=events[-1]['response'];assert result['status']=='completed'
    assert [item['type'] for item in result['output']]==['message','mcp_call','mcp_call','message']
    assert all('call_id' not in item for item in result['output'] if item['type']=='mcp_call')
    assert len([e for e in events if e['type']=='response.mcp_call.completed'])==2
    assert not any(e['type'].startswith('response.function_call_arguments') for e in events)
    assert len({e['response']['id'] for e in events if e['type'] in ('response.created','response.done')})==1


@pytest.mark.asyncio
async def test_mixed_client_and_mcp(tmp_path,monkeypatch):
    store,profile,_=registry(tmp_path);events=[];executed=[];requests=[];install_mocks(monkeypatch,executed)
    def upstream(req):
        body=json.loads(req.content);requests.append(body)
        if len(requests)==1:return stream(call(cid='server_call'),call(name='lookup',idx=1,cid='client_call'))
        assert [m['role'] for m in body['messages'][-3:]]==['assistant','tool','tool']
        assert {m['tool_call_id'] for m in body['messages'][-2:]}=={'server_call','client_call'}
        return stream({'content':'done'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events)
        s.config['tools']=[{'type':'function','name':'lookup','parameters':SCHEMA}]
        await s.handle({'type':'response.create'});await s.task
        assert len(requests)==1 and len(executed)==1
        assert s.pending_client_calls=={'client_call'}
        assert [i['type'] for i in events[-1]['response']['output']]==['mcp_call','function_call']
        await s.handle({'type':'response.create'});assert events[-1]['type']=='error'
        await s.handle({'type':'conversation.item.create','item':{'type':'function_call_output','call_id':'server_call','output':'fake'}})
        assert events[-1]['type']=='error'
        await s.handle({'type':'conversation.item.create','item':{'type':'function_call_output','call_id':'client_call','output':'client result'}})
        await s.handle({'type':'response.create'});await s.task
        assert events[-1]['response']['status']=='completed'
        assert len(requests)==2


@pytest.mark.asyncio
@pytest.mark.parametrize('reason',['invalid_args','revoked','incomplete','denied','disabled_key'])
async def test_mcp_invalid_or_revoked_calls(tmp_path,monkeypatch,reason):
    store,profile,_=registry(tmp_path);events=[];executed=[];requests=[];install_mocks(monkeypatch,executed)
    def upstream(req):
        body=json.loads(req.content);requests.append(body)
        if len(requests)>1:
            assert 'isError' in body['messages'][-1]['content'];return stream({'content':'failed'})
        if reason=='revoked':
            with store.db() as db:db.execute('DELETE FROM mcp_servers')
        if reason=='disabled_key': s.mcp_authorize=lambda:False
        if reason=='invalid_args':return stream({'tool_calls':[{'index':0,'id':'c','function':{'name':'demo__echo','arguments':'{"wrong":true}'}}]})
        if reason=='denied':return stream(call(name='demo__denied'))
        if reason=='incomplete':return httpx.Response(200,text='data: '+json.dumps({'choices':[{'delta':call()}]})+'\n\n')
        return stream(call())
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events);await s.respond()
    assert not executed
    if reason in ('incomplete','denied'):
        assert events[-1]['response']['status']=='failed' and len(requests)==1
    else:
        assert any(e['type']=='response.mcp_call.failed' for e in events)
        assert events[-1]['response']['status']=='completed' and len(requests)==2


@pytest.mark.asyncio
async def test_mcp_cancel(tmp_path,monkeypatch):
    store,profile,_=registry(tmp_path);events=[];entered=asyncio.Event();stopped=asyncio.Event();requests=[]
    async def discover(server):return [TOOL]
    async def execute(server,name,args):
        entered.set()
        try:await asyncio.sleep(60)
        finally:stopped.set()
    monkeypatch.setattr(mcp_client,'list_tools',discover);monkeypatch.setattr(mcp_client,'call_tool',execute)
    def upstream(req):requests.append(req);return stream(call())
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events);await s.start_response();await asyncio.wait_for(entered.wait(),3);await asyncio.wait_for(s.cancel(),3)
        assert stopped.is_set() and len(requests)==1
        assert events[-1]['response']['status']=='cancelled'
        assert events[-1]['response']['output'][0]['type']=='mcp_call'
        assert events[-1]['response']['output'][0]['status']=='incomplete'
        assert 'Cancelled' in s.history[-1]['content']


@pytest.mark.asyncio
async def test_mcp_explicit_selector_and_none(tmp_path,monkeypatch):
    store,profile,_=registry(tmp_path);events=[];executed=[];install_mocks(monkeypatch,executed)
    def upstream(req):
        assert 'tools' not in json.loads(req.content);return stream({'content':'hello'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events)
        for override in [dict(server_label='other'),dict(server_label='demo',server_url='http://not-registered/mcp'),dict(server_label='demo',authorization='secret'),dict(server_label='demo',require_approval='always')]:
            await s.handle({'type':'session.update','session':{'tools':[{'type':'mcp',**override}]}})
            assert events[-1]['type']=='error'
        await s.handle({'type':'session.update','session':{'tools':[{'type':'mcp','server_label':'demo','server_url':'http://mcp.local/mcp','allowed_tools':[]}]}})
        assert events[-1]['type']=='session.updated'
        await s.handle({'type':'response.create','response':{'tool_choice':'none'}});await s.task
        assert not any(e['type'].startswith('mcp_list_tools.') for e in events)
        assert events[-1]['response']['status']=='completed'


@pytest.mark.asyncio
async def test_mcp_round_limit(tmp_path,monkeypatch):
    store,profile,_=registry(tmp_path);events=[];executed=[];requests=[];install_mocks(monkeypatch,executed)
    def upstream(req):requests.append(req);return stream(call(cid='same',value=str(len(requests))))
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events);await s.respond()
    assert len(executed)==8 and len(requests)==9
    assert events[-1]['response']['status']=='failed'


def test_mcp_admin_api(tmp_path,monkeypatch):
    monkeypatch.setenv('GATEWAY_DB',str(tmp_path/'gateway.sqlite3'));monkeypatch.setenv('ADMIN_COOKIE_SECURE','false')
    from gateway import create_app
    app=create_app();calls=[]
    async def discover(s): calls.append(s);return [TOOL]
    monkeypatch.setattr(mcp_client,'list_tools',discover)
    with TestClient(app) as c:
        server={'id':'demo','url':'http://local/mcp','enabled':True,'auth_type':'api_key','api_key':'secret-demo-token','allowed_tools':['echo']}
        assert c.post('/admin/api/mcp-servers',json=server).status_code==401
        assert c.post('/admin/api/setup',json={'password':'test-long-password'}).status_code==200
        csrf=c.post('/admin/api/login',json={'password':'test-long-password'}).json()['csrf'];adm={'x-csrf-token':csrf}
        assert c.post('/admin/api/mcp-servers',json=server).status_code==403
        assert c.post('/admin/api/mcp-servers',json={**server,'url':'http://user:secret@local/mcp'},headers=adm).status_code==400
        assert c.post('/admin/api/mcp-servers',json=server,headers=adm).status_code==200
        assert c.post('/admin/api/mcp-servers/demo/tools',headers=adm).json()=={'tools':[TOOL]}
        assert len(calls)==1
        state=c.get('/admin/api/state').json()['mcp_servers'][0]
        assert state['auth_type']=='api_key' and state['has_api_key']
        assert 'api_key' not in state and 'encrypted_key' not in state and 'secret-demo-token' not in json.dumps(state)
        assert mcp_client.auth_headers(calls[0])=={'Authorization':'Bearer secret-demo-token'}
        assert c.post('/admin/api/mcp-servers',json={**state,'allow_all':True},headers=adm).status_code==200
        assert c.post('/admin/api/mcp-servers/demo/tools',headers=adm).status_code==200
        assert mcp_client.auth_headers(calls[-1])=={'Authorization':'Bearer secret-demo-token'}
        for bid,ep in [('stt','audio_transcriptions'),('llm','chat'),('tts','audio_speech')]:
            assert c.post('/admin/api/backends',headers=adm,json={'id':bid,'url':'http://'+bid+'.local/v1','discover':False}).status_code==200
            assert c.post('/admin/api/models',headers=adm,json={'backend_id':bid,'upstream_id':bid,'public_id':bid,'published':True,'endpoints':[ep]}).status_code==200
        p={'id':'rt','stt':'stt','llm':'llm','tts':'tts','voice':'voice','mcp_servers':['bad']}
        assert c.post('/admin/api/audio-profiles/realtime',headers=adm,json=p).status_code==400
        p['mcp_servers']=['demo'];assert c.post('/admin/api/audio-profiles/realtime',headers=adm,json=p).status_code==200
        assert c.get('/admin/api/state').json()['realtime'][0]['mcp_servers']==['demo']
        assert c.delete('/admin/api/mcp-servers/demo',headers=adm).status_code==200
        state=c.get('/admin/api/state').json();assert state['mcp_servers']==[] and state['realtime'][0]['mcp_servers']==[]


@pytest.mark.asyncio
async def test_sdk_adapter_pagination_and_content(tmp_path,monkeypatch):
    _,_,server=registry(tmp_path); seen=[]
    class FakeSession:
        async def list_tools(self,cursor=None):
            seen.append(cursor)
            return SimpleNamespace(tools=[SimpleNamespace(name='echo' if cursor is None else 'other',description='tool',inputSchema=SCHEMA)],nextCursor='page2' if cursor is None else None)
        async def call_tool(self,name,arguments):
            return SimpleNamespace(model_dump=lambda **kw:{'content':[{'type':'text','text':'hi'},{'type':'image','data':'binary'}],'_meta':{'secret':'hidden'},'structuredContent':{'ok':True},'isError':False})
    @asynccontextmanager
    async def connect(s):yield FakeSession()
    monkeypatch.setattr(mcp_client,'connect',connect)
    assert [t['name'] for t in await mcp_client.list_tools(server)]==['echo','other'];assert seen==[None,'page2']
    result,failed=await mcp_client.call_tool(server,'echo',{'value':'x'});assert not failed
    assert json.loads(result)=={'content':[{'type':'text','text':'hi'},{'type':'image','omitted':True}],'isError':False,'structuredContent':{'ok':True}}
    with pytest.raises(ValueError):await mcp_client.call_tool(server,'other',{})


@pytest.mark.asyncio
async def test_tool_runs_while_tts_pending(tmp_path,monkeypatch):
    store,profile,_=registry(tmp_path); events=[]; tts_started=asyncio.Event(); tool_started=asyncio.Event(); requests=[]
    async def discover(server): return [TOOL]
    async def execute(server,name,args):
        await asyncio.wait_for(tts_started.wait(),2)
        tool_started.set()
        return '{"ok":true}',False
    monkeypatch.setattr(mcp_client,'list_tools',discover)
    monkeypatch.setattr(mcp_client,'call_tool',execute)
    async def upstream(req):
        if req.url.path.endswith('/audio/speech'):
            tts_started.set()
            await asyncio.wait_for(tool_started.wait(),2)
            return httpx.Response(200,content=b'\0\0'*240)
        requests.append(req)
        return stream({'content':'調べます．'},call()) if len(requests)==1 else stream({'content':'完了．'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events);s.config['output_modalities']=['audio']
        await asyncio.wait_for(s.respond(),5)
    assert tool_started.is_set() and len(requests)==2
    assert events[-1]['response']['status']=='completed'


@pytest.mark.asyncio
async def test_discovery_cache_policy_and_expiration(tmp_path,monkeypatch):
    import realtime_tools
    store,profile,server=registry(tmp_path); calls=[]
    async def discover(s): calls.append(s); return [TOOL]
    monkeypatch.setattr(mcp_client,'list_tools',discover)
    session=SimpleNamespace()
    first=await realtime_tools.cached_tools(session,server)
    first[0]={'name':'modified'}
    assert await realtime_tools.cached_tools(session,server)==[TOOL]
    assert len(calls)==1
    changed={**server,'allowed_tools':[]}
    await realtime_tools.cached_tools(session,changed)
    assert len(calls)==2
    entry=session._mcp_discovery_cache[server['id']]
    session._mcp_discovery_cache[server['id']]=(0,*entry[1:])
    await realtime_tools.cached_tools(session,changed)
    assert len(calls)==3


def test_bounded_mcp_cache_replacement_and_expiry(monkeypatch):
    import realtime_tools as rt
    monkeypatch.setattr(rt, 'MAX_CACHE_SERVERS', 2)
    monkeypatch.setattr(rt.time, 'monotonic', lambda: 10)
    entries = {}
    rt._put_bounded(entries, 'a', (9, b'a'))
    rt._put_bounded(entries, 'b', (20, b'b'))
    rt._put_bounded(entries, 'b', (30, b'updated'))
    assert list(entries) == ['a', 'b']
    rt._prune_expired(entries)
    assert entries == {'b': (30, b'updated')}
    rt._put_bounded(entries, 'c', (40, b'c'))
    rt._put_bounded(entries, 'd', (50, b'd'))
    assert list(entries) == ['c', 'd']


@pytest.mark.asyncio
@pytest.mark.parametrize('with_mcp',[False,True])
async def test_argument_events_live(tmp_path,monkeypatch,with_mcp):
    store,profile,_=registry(tmp_path); events=[]; executed=[]
    install_mocks(monkeypatch,executed)
    if not with_mcp: profile['mcp_servers']=[]
    def fragment(idx,name='',arg='',cid=None):
        tc={'index':idx,'function':{'name':name,'arguments':arg}}
        if cid:tc['id']=cid
        return tc
    def packet(*calls):return ('data: '+json.dumps({'choices':[{'delta':{'tool_calls':calls}}]},ensure_ascii=False)+'\n\n').encode()
    def deltas():return [e for e in events if e['type'].endswith('_arguments.delta')]
    class Live(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield packet(fragment(0,'look','{"value":','client'))
            assert not deltas()
            yield packet(fragment(0,'up','"日本'))
            assert [e['delta'] for e in deltas()]==['{"value":','"日本']
            if with_mcp:
                yield packet(fragment(1,'demo__','{"value":','server'))
                yield packet(fragment(1,'echo','"MCP'))
                assert [e['delta'] for e in deltas() if e['type'].startswith('response.mcp')]==['{"value":','"MCP']
            yield packet(fragment(0,arg='語"}'))
            if with_mcp:yield packet(fragment(1,arg='"}'))
            assert not executed
            assert not any(e['type'].endswith('_arguments.done') for e in events)
            yield b'data: [DONE]\n\n'
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(200,stream=Live()))) as client:
        s=make_session(client,store,profile,events);s.config['tools']=[{'type':'function','name':'lookup','parameters':SCHEMA}]
        await s.respond()
    assert events[-1]['response']['status']=='completed'
    for obj in events[-1]['response']['output']:
        iid=obj['id']; kind=obj['type']; oi=events[-1]['response']['output'].index(obj)
        added=[e for e in events if e['type']=='response.output_item.added' and e['item']['id']==iid]
        chunks=[e for e in deltas() if e['item_id']==iid]
        done=[e for e in events if e['type']==f'response.{kind}_arguments.done' and e['item_id']==iid]
        assert len(added)==len(done)==1 and added[0]['item']['arguments']==''
        assert ''.join(e['delta'] for e in chunks)==done[0]['arguments']==obj['arguments']
        assert all(e['output_index']==oi for e in chunks+done+added)
        assert events.index(added[0])<events.index(chunks[0])<events.index(done[0])
        if kind=='function_call':assert all(e['call_id']=='client' for e in chunks+done)
    assert len(executed)==int(with_mcp)


@pytest.mark.asyncio
async def test_argument_cancel_before_stream_end(tmp_path,monkeypatch):
    store,profile,_=registry(tmp_path);events=[];executed=[];waiting=asyncio.Event();install_mocks(monkeypatch,executed)
    class Live(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield ('data: '+json.dumps({'choices':[{'delta':{'tool_calls':[{'index':0,'id':'c','function':{'name':'demo__echo','arguments':'{"value":'}}]}}]})+'\n\n').encode()
            waiting.set();await asyncio.sleep(60)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(200,stream=Live()))) as client:
        s=make_session(client,store,profile,events);await s.start_response();await asyncio.wait_for(waiting.wait(),3);await s.cancel()
    assert not executed
    assert events[-1]['response']['status']=='cancelled'
    obj=events[-1]['response']['output'][0];assert obj['status']=='incomplete'
    types=[e['type'] for e in events]
    assert types.index('response.mcp_call_arguments.delta')<types.index('response.mcp_call_arguments.done')<types.index('response.output_item.done')<types.index('response.done')


@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['text','audio'])
async def test_offline_mcp_does_not_stop_conversation(tmp_path,monkeypatch,mode,caplog):
    store,profile,_=registry(tmp_path); events=[]; requests=[]; attempts=[]
    async def offline(server):
        attempts.append(server['id']); raise httpx.ConnectError('private-token-not-for-logs')
    monkeypatch.setattr(mcp_client,'list_tools',offline)
    def upstream(req):
        if req.url.path.endswith('/audio/speech'):
            return httpx.Response(200,content=b'\0\0'*240)
        body=json.loads(req.content); requests.append(body)
        assert 'tools' not in body and 'tool_choice' not in body
        assert any('demo' in m['content'] and 'temporarily unavailable' in m['content'] for m in body['messages'] if m['role']=='system')
        return stream({'content':'こんにちは．'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events); s.config['output_modalities']=[mode]
        await s.respond(); await s.respond()
    assert len(requests)==2 and attempts==['demo']
    assert [e['response']['status'] for e in events if e['type']=='response.done']==['completed','completed']
    assert len([e for e in events if e['type']=='mcp_list_tools.failed' and e['server_label']=='demo'])==2
    assert any(e['type']==('response.output_audio.delta' if mode=='audio' else 'response.output_text.delta') for e in events)
    assert 'private-token-not-for-logs' not in caplog.text+json.dumps(events)
    assert 'stage=discovery' in caplog.text


@pytest.mark.asyncio
async def test_parallel_discovery_keeps_healthy_and_client_tools(tmp_path,monkeypatch):
    import realtime_tools
    store,profile,server=registry(tmp_path); events=[]; requests=[]; entered=set(); cancelled=set()
    with store.db() as db:
        for sid in ('offline','slow'):
            db.execute('INSERT INTO mcp_servers VALUES (?,?)',(sid,json.dumps({**server,'id':sid})))
        profile['mcp_servers']=['demo','offline','slow']
        db.execute('UPDATE audio_profiles SET data=? WHERE id=?',(json.dumps(profile),profile['id']))
    monkeypatch.setattr(realtime_tools,'DISCOVERY_TIMEOUT',.05)
    ready=asyncio.Event()
    async def list_tools(s):
        sid=s['id']; entered.add(sid)
        if len(entered)==3: ready.set()
        # Healthy discovery can finish only if all three probes start together.
        await ready.wait()
        if sid=='demo': return [TOOL]
        try: await asyncio.sleep(60)
        finally: cancelled.add(sid)
    monkeypatch.setattr(mcp_client,'list_tools',list_tools)
    async def call_tool(s,name,args): return '{"isError":false}',False
    monkeypatch.setattr(mcp_client,'call_tool',call_tool)
    def upstream(req):
        body=json.loads(req.content); requests.append(body)
        assert {t['function']['name'] for t in body['tools']}=={'lookup','demo__echo'}
        if len(requests)==1: return stream(call(cid='server_call'),call(name='lookup',idx=1,cid='client_call'))
        return stream({'content':'done'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events)
        s.config['tools']=[{'type':'function','name':'lookup','parameters':SCHEMA}]
        await s.handle({'type':'response.create'}); await s.task
        assert s.pending_client_calls=={'client_call'}
        await s.handle({'type':'conversation.item.create','item':{'type':'function_call_output','call_id':'client_call','output':'client result'}})
        await s.handle({'type':'response.create'}); await s.task
    assert entered=={'demo','offline','slow'} and cancelled=={'offline','slow'}
    assert {e['server_label'] for e in events if e['type']=='mcp_list_tools.failed'}=={'offline','slow'}
    assert len(requests)==2 and events[-1]['response']['status']=='completed'


@pytest.mark.asyncio
async def test_mcp_recovers_after_cooldown_and_setting_change(tmp_path,monkeypatch):
    import realtime_tools
    store,profile,server=registry(tmp_path); session=SimpleNamespace(); attempts=[]; offline=True
    async def discover(s):
        attempts.append(s)
        if offline: raise httpx.ConnectError('offline')
        return [TOOL]
    monkeypatch.setattr(mcp_client,'list_tools',discover)
    with pytest.raises(realtime_tools.MCPUnavailable): await realtime_tools.cached_tools(session,server)
    with pytest.raises(realtime_tools.MCPUnavailable): await realtime_tools.cached_tools(session,server)
    assert len(attempts)==1
    offline=False
    changed={**server,'timeout':5}
    assert await realtime_tools.cached_tools(session,changed)==[TOOL]
    # The original fingerprint stays in cooldown until its expiry.
    entry=session._mcp_failures[server['id']]
    session._mcp_failures[server['id']]=(0,*entry[1:])
    assert await realtime_tools.cached_tools(session,server)==[TOOL]
    assert len(attempts)==3


@pytest.mark.asyncio
async def test_execution_connection_failure_invalidates_cache(tmp_path,monkeypatch):
    store,profile,_=registry(tmp_path); events=[]; requests=[]; attempts=[]
    async def discover(s): return [TOOL]
    async def failed(s,name,args):
        attempts.append(args); raise httpx.ConnectError('offline')
    monkeypatch.setattr(mcp_client,'list_tools',discover)
    monkeypatch.setattr(mcp_client,'call_tool',failed)
    def upstream(req):
        body=json.loads(req.content); requests.append(body)
        if len(requests)==1: return stream(call())
        if len(requests)==2:
            assert 'execution may have occurred' in body['messages'][-1]['content']
            return stream(call(value='different',cid='second'))
        if len(requests)==3:
            assert 'temporarily unavailable' in body['messages'][-1]['content']
        else:
            assert 'tools' not in body
        return stream({'content':'unavailable'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events)
        await s.respond(); await s.respond()
    assert len(attempts)==1 and len(requests)==4
    assert [e['response']['status'] for e in events if e['type']=='response.done']==['completed','completed']
    assert 'demo' not in s._mcp_discovery_cache


@pytest.mark.asyncio
async def test_explicit_unavailable_tool_choice_reports_failure(tmp_path,monkeypatch):
    store,profile,_=registry(tmp_path); events=[]
    async def discover(s): raise httpx.ConnectError('offline')
    monkeypatch.setattr(mcp_client,'list_tools',discover)
    def upstream(req): pytest.fail('Explicit tool choice must not silently fall back')
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events)
        s.config['tool_choice']={'type':'mcp','server_label':'demo','name':'echo'}
        await s.respond()
    assert events[-1]['response']['status']=='failed'
    assert 'Selected MCP tool is unavailable' in events[-1]['response']['status_details']['error']['message']


@pytest.mark.asyncio
async def test_cancel_discovery_does_not_mark_server_failed(tmp_path,monkeypatch):
    store,profile,_=registry(tmp_path); events=[]; entered=asyncio.Event(); stopped=asyncio.Event()
    async def discover(s):
        entered.set()
        try: await asyncio.sleep(60)
        finally: stopped.set()
    monkeypatch.setattr(mcp_client,'list_tools',discover)
    def upstream(req): pytest.fail('Cancelled discovery must not start LLM')
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events)
        await s.start_response(); await asyncio.wait_for(entered.wait(),1); await s.cancel()
    assert stopped.is_set() and not s._mcp_failures
    assert events[-1]['response']['status']=='cancelled'


@pytest.mark.asyncio
async def test_recovered_mcp_is_available_in_same_conversation(tmp_path,monkeypatch):
    store,profile,_=registry(tmp_path); events=[]; requests=[]; offline=True; executed=[]
    async def discover(s):
        if offline: raise httpx.ConnectError('offline')
        return [TOOL]
    async def execute(s,name,args):
        executed.append(name); return '{"isError":false}',False
    monkeypatch.setattr(mcp_client,'list_tools',discover)
    monkeypatch.setattr(mcp_client,'call_tool',execute)
    def upstream(req):
        body=json.loads(req.content); requests.append(body)
        if len(requests)==1:
            assert 'tools' not in body; return stream({'content':'hello'})
        assert [t['function']['name'] for t in body['tools']]==['demo__echo']
        assert not any('temporarily unavailable' in (m['content'] or '') for m in body['messages'] if m['role']=='system')
        return stream(call()) if len(requests)==2 else stream({'content':'recovered'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events)
        await s.respond()
        offline=False
        s._mcp_failures['demo']=(0,*s._mcp_failures['demo'][1:])
        await s.respond()
    assert executed==['echo'] and len(requests)==3
    assert [e['response']['status'] for e in events if e['type']=='response.done']==['completed','completed']


@pytest.mark.asyncio
async def test_discovery_does_not_bypass_revoked_authorization(tmp_path,monkeypatch):
    store,profile,_=registry(tmp_path); events=[]
    async def discover(server):
        s.mcp_authorize=lambda:False
        raise httpx.ConnectError('offline')
    monkeypatch.setattr(mcp_client,'list_tools',discover)
    def upstream(req): pytest.fail('Revoked authorization must not start LLM')
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events); await s.respond()
    assert events[-1]['response']['status']=='failed'
