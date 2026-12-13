import json
from types import SimpleNamespace

import httpx
import pytest

import builtin_tools as bt
from builtin_tools import research
from builtin_tools.duckduckgo import parse
from test_search_quality import Model, config, mock, run


HTML = """<div class="result results_links">
<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2F%3Fa%3D1%26b%3D2&amp;rut=test"><b>DGX</b> Spark</a>
<a class="result__snippet">日本語の<b>説明</b></a></div>
<div class="result result--ad"><a class="result__a" href="https://ad.example.com">Ad</a></div>"""


def test_parse():
    assert parse(HTML.encode())==[dict(title='DGX Spark',content='日本語の説明',
                                      url='https://example.org/?a=1&b=2',engine='duckduckgo')]
    assert not parse(b'<div class="no-results"></div>')
    for body in (b'<form action="/anomaly.js"></form>',b'<p>unexpected</p>'):
        with pytest.raises(ValueError):
            parse(body)


def test_settings():
    for provider in ('auto','duckduckgo'):
        assert bt.validate_settings('web_search',dict(enabled=True,provider=provider))['url']==''
    with pytest.raises(ValueError):
        bt.validate_settings('web_search',dict(enabled=True,provider='searxng'))
    old=SimpleNamespace(setting=lambda _:json.dumps({'enabled':True,'url':'https://search.local'}))
    assert bt.settings(old,'web_search')['provider']=='searxng'


@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['duckduckgo','auto','challenge','no_match','empty','http429'])
async def test_search_and_fallback(mode,monkeypatch):
    requests=[]
    def reply(req):
        requests.append(req.url.host)
        if req.url.host=='search.local':
            return httpx.Response(200,json={'results':[dict(title='Second',url='https://other.org',content='ok')]})
        assert req.url.path=='/html/' and dict(req.url.params)=={'q':'DGX Spark'}
        if mode=='challenge':
            return httpx.Response(202)
        if mode=='http429':
            return httpx.Response(429)
        if mode=='empty':
            return httpx.Response(200,text='<div class="no-results"></div>')
        return httpx.Response(200,text=HTML)
    async def fetch(args,settings):
        return dict(content='private page',truncated=False)
    mock(monkeypatch,reply)
    monkeypatch.setattr(research,'fetch',fetch)
    store=SimpleNamespace()
    outputs=['{"query":"DGX Spark","language":"en"}']
    if mode=='no_match':
        outputs.append('{"ids":[]}')
    outputs+=['{"ids":[1]}','{"summary":"調査結果です．","sources":[1]}']
    cfg=config(provider='duckduckgo' if mode=='duckduckgo' else 'auto',pages=1,debug=True)
    out,failed=await run(Model(*outputs),cfg,store=store)
    assert not failed,out
    fallback=mode not in ('duckduckgo','auto')
    assert requests==['html.duckduckgo.com']+(['search.local'] if fallback else [])
    assert ('fallback' in store.search_history[0])==fallback
    assert ('other.org' in out)==fallback and 'private page' not in out


@pytest.mark.asyncio
async def test_direct_never_switches(monkeypatch):
    seen=[]
    def reply(req):
        seen.append(req.url.host)
        return httpx.Response(429)
    mock(monkeypatch,reply)
    out,failed=await run(Model('{"query":"test"}'),config(provider='duckduckgo'))
    assert failed and '429' in out and seen==['html.duckduckgo.com']
