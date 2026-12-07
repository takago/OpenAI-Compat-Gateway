import asyncio
import json
import socket
import ssl
from types import SimpleNamespace
import httpx
import pytest
import builtin_tools as bt
from builtin_tools.calculator import evaluate
from builtin_tools.web_fetch import pin,public_ip
from management import Store
from test_mcp import registry,make_session,stream,call,install_mocks

@pytest.mark.parametrize('expr',['__import__("os")','(1).__class__','2**100000','[1]*100','1/0','1e999'])
def test_calculator_rejects(expr):
    with pytest.raises((ValueError,ArithmeticError,TypeError)): evaluate(expr)

def test_calculator():
    assert evaluate('sqrt(9)+2**3')==11
    assert evaluate('sin(pi/2)')==1

@pytest.mark.asyncio
async def test_local_tools():
    result,_=await bt.execute('get_current_time',{},bt.validate_settings('get_current_time',{}))
    assert json.loads(result)['structuredContent']['datetime'].endswith('+09:00')
    result,_=await bt.execute('get_calendar',{'year':2026,'month':12},{})
    assert json.loads(result)['structuredContent']['weeks'][0]==[0,1,2,3,4,5,6]

@pytest.mark.parametrize('ip',['127.0.0.1','10.1.2.3','169.254.169.254','100.64.0.1','::1','::ffff:8.8.8.8','224.0.0.1','192.168.1.1'])
def test_public_ip(ip): assert not public_ip(ip)

@pytest.mark.asyncio
async def test_dns_pinning(monkeypatch):
    async def dns(*a,**kw): return [(socket.AF_INET,socket.SOCK_STREAM,6,'',('8.8.8.8',443))]
    monkeypatch.setattr(asyncio.get_running_loop(),'getaddrinfo',dns)
    original,pinned,host=await pin('https://example.com/path?q=a')
    assert host=='example.com' and pinned.host=='8.8.8.8' and pinned.path=='/path'
    async def mixed(*a,**kw): return [(socket.AF_INET,socket.SOCK_STREAM,6,'',('8.8.8.8',443)),(socket.AF_INET,socket.SOCK_STREAM,6,'',('127.0.0.1',443))]
    monkeypatch.setattr(asyncio.get_running_loop(),'getaddrinfo',mixed)
    with pytest.raises(ValueError): await pin('https://example.com/')

@pytest.mark.asyncio
async def test_search(monkeypatch):
    real=httpx.AsyncClient
    def upstream(req):
        assert req.url.path=='/search' and req.url.params['format']=='json' and req.url.params['q']=='AI'
        return httpx.Response(200,json={'results':[{'title':'AI','url':'https://example.com','content':'test'}]})
    def client_factory(**kw):
        assert kw['trust_env'] is False
        assert isinstance(kw['verify'], ssl.SSLContext)
        assert kw['verify'].verify_mode == ssl.CERT_REQUIRED
        assert kw['verify'].check_hostname
        return real(transport=httpx.MockTransport(upstream),**kw)
    monkeypatch.setattr(httpx,'AsyncClient',client_factory)
    result,_=await bt.execute('web_search',{'query':'AI'},bt.validate_settings('web_search',{'url':'http://searx.local','enabled':True}))
    assert json.loads(result)['structuredContent']['results'][0]['title']=='AI'

@pytest.mark.asyncio
async def test_builtin_and_external(tmp_path,monkeypatch):
    store,profile,_=registry(tmp_path);profile['builtin_tools']=['calculate']; events=[]; requests=[]; executed=[]
    install_mocks(monkeypatch,executed)
    with store.db() as db:
        db.execute('UPDATE audio_profiles SET data=?',(json.dumps(profile),))
        db.execute('INSERT INTO settings VALUES (?,?)',('builtin_tool:calculate',json.dumps({'enabled':True})))
    def upstream(req):
        body=json.loads(req.content);requests.append(body)
        assert {t['function']['name'] for t in body['tools']}=={'builtin__calculate','demo__echo'}
        if len(requests)==1: return stream({'tool_calls':[{'index':0,'id':'calc','function':{'name':'builtin__calculate','arguments':'{"expression":"2+3"}'}}]})
        if len(requests)==2:
            assert json.loads(body['messages'][-1]['content'])['structuredContent']['result']==5
            return stream(call(cid='external'))
        return stream({'content':'done'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=make_session(client,store,profile,events);await s.respond()
    assert len(requests)==3 and len(executed)==1
    assert events[-1]['response']['status']=='completed'
    assert [i['server_label'] for i in events[-1]['response']['output'] if i['type']=='mcp_call']==['builtin','demo']

@pytest.mark.asyncio
async def test_revoked_builtin(tmp_path):
    import realtime_tools
    store,profile,_=registry(tmp_path);profile['builtin_tools']=['calculate'];profile['mcp_servers']=[]
    with store.db() as db:
        db.execute('UPDATE audio_profiles SET data=?',(json.dumps(profile),))
        db.execute('INSERT INTO settings VALUES (?,?)',('builtin_tool:calculate',json.dumps({'enabled':True})))
    s=make_session(None,store,profile,[])
    mapping=await realtime_tools.discover(s,s.config,[])
    with store.db() as db: db.execute("DELETE FROM settings WHERE name='builtin_tool:calculate'")
    _,failed=await realtime_tools.execute(s,mapping['builtin__calculate'],'{"expression":"2+2"}')
    assert failed

@pytest.mark.asyncio
async def test_fetch_pinned_and_redirect(monkeypatch):
    real=httpx.AsyncClient
    async def dns(host,*a,**kw):
        return [(socket.AF_INET,socket.SOCK_STREAM,6,'',('127.0.0.1' if host=='private.local' else '8.8.8.8',443))]
    monkeypatch.setattr(asyncio.get_running_loop(),'getaddrinfo',dns)
    def upstream(req):
        assert req.url.host=='8.8.8.8' and req.headers['host']=='example.com'
        assert req.extensions['sni_hostname']=='example.com'
        if req.url.path=='/redirect': return httpx.Response(302,headers={'location':'https://private.local/'})
        return httpx.Response(200,headers={'content-type':'text/plain; charset=utf-8'},text='hello world')
    def client_factory(**kw):
        assert kw['trust_env'] is False
        assert isinstance(kw['verify'], ssl.SSLContext)
        assert kw['verify'].verify_mode == ssl.CERT_REQUIRED
        assert kw['verify'].check_hostname
        return real(transport=httpx.MockTransport(upstream),**kw)
    monkeypatch.setattr(httpx,'AsyncClient',client_factory)
    settings=bt.validate_settings('web_fetch',{})
    result,_=await bt.execute('web_fetch',{'url':'https://example.com/'},settings)
    assert json.loads(result)['structuredContent']['content']=='hello world'
    with pytest.raises(ValueError): await bt.execute('web_fetch',{'url':'https://example.com/redirect'},settings)

@pytest.mark.asyncio
async def test_html_extraction_adapter(monkeypatch):
    import sys
    real=httpx.AsyncClient
    async def dns(*a,**kw): return [(socket.AF_INET,socket.SOCK_STREAM,6,'',('8.8.8.8',443))]
    monkeypatch.setattr(asyncio.get_running_loop(),'getaddrinfo',dns)
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kw:real(transport=httpx.MockTransport(lambda r:httpx.Response(200,headers={'content-type':'text/html'},text='<article>hello</article>')),**kw))
    def extract(raw,**kw):
        assert b'<article>' in raw and kw['output_format']=='markdown' and kw['include_comments'] is False
        return '# Hello'
    monkeypatch.setitem(sys.modules,'trafilatura',SimpleNamespace(extract=extract))
    result,_=await bt.execute('web_fetch',{'url':'https://example.com/'},bt.validate_settings('web_fetch',{}))
    assert json.loads(result)['structuredContent']['content']=='# Hello'
