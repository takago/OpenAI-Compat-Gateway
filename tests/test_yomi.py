import asyncio
import json
import httpx
import pytest
import yomi_filter as y
from gateway import _multipart_model


def config(**kw):
    return y.validate(dict(enabled=True,model='test',**kw))


def resolve(name): return 'http://test/v1',name,{}

@pytest.mark.asyncio
async def test_stream():
    def handler(request):
        body=json.loads(request.content)
        assert body['stream'] and body['reasoning_effort']=='none'
        assert 'かようび' in body['messages'][1]['content']
        return httpx.Response(200,text='data: '+json.dumps({'choices':[{'delta':{'content':'かようびです'}}]})+'\n\ndata: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await y.convert('8日（火）です',config(),c,resolve)=='かようびです'

@pytest.mark.asyncio
async def test_timeout_original():
    async def handler(request):
        await asyncio.sleep(1)
        return httpx.Response(200)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await y.convert('8日（火）',config(timeout=.1),c,resolve)=='8日（火）'

@pytest.mark.asyncio
async def test_incomplete():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,text='data: {"choices":[{"delta":{"content":"partial"}}]}\n'))) as c:
        assert await y.convert('原文',config(),c,resolve)=='原文'

@pytest.mark.asyncio
async def test_cancel():
    async def handler(request): await asyncio.sleep(10)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        task=asyncio.create_task(y.convert('原文',config(),c,resolve)); await asyncio.sleep(.01); task.cancel()
        with pytest.raises(asyncio.CancelledError): await task

def test_multipart_preserves_bytes():
    raw=b'--abc\r\nContent-Disposition: form-data; name="text"\r\n\r\nhello\r\n--abc\r\nContent-Disposition: form-data; name="reference_audio"; filename="a.wav"\r\n\r\n\x00\xff\r\n--abc--\r\n'
    part=_multipart_model('multipart/form-data; boundary=abc',raw,'text')
    assert part[0]=='hello'
    assert raw[:part[1]]+b'world'+raw[part[2]:]==raw.replace(b'hello',b'world')

def test_rules():
    assert y.rules('12月8日（火）',config())=='12月8日（かようび）'
    assert y.rules('火を消す',config())=='火を消す'

@pytest.mark.asyncio
async def test_gateway_keys(tmp_path, monkeypatch):
    from gateway import create_app
    monkeypatch.setenv('GATEWAY_DB',str(tmp_path/'db'))
    monkeypatch.setenv('ADMIN_COOKIE_SECURE','false')
    app=create_app(); received=[]
    def upstream(req):
        received.append(req)
        return httpx.Response(200,content=b'audio')
    async with app.router.lifespan_context(app):
        await app.state.client.aclose()
        app.state.client=httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
            assert (await c.post('/admin/api/setup',json={'password':'test-long-password'})).status_code==200
            adm={'x-csrf-token':(await c.post('/admin/api/login',json={'password':'test-long-password'})).json()['csrf']}
            assert (await c.post('/admin/api/backends',headers=adm,json={'id':'tts','url':'http://tts.local/v1','discover':False})).status_code==200
            assert (await c.post('/admin/api/models',headers=adm,json={'backend_id':'tts','upstream_id':'tts','public_id':'tts','published':True,'endpoints':['audio_speech']})).status_code==200
            for name,extra in [('standard',{'capabilities':['audio_speech'],'models':['tts']}),('dedicated',{'backend_id':'tts'})]:
                token=(await c.post('/admin/api/keys',headers=adm,json={'name':name,**extra})).json()['key']; auth={'Authorization':'Bearer '+token}
                kid=next(k['id'] for k in (await c.get('/admin/api/state')).json()['keys'] if k['name']==name)
                assert (await c.patch(f'/admin/api/keys/{kid}',headers=adm,json={'yomi':{'enabled':True,'mode':'rule','path':'/v1/tts' if name=='dedicated' else '/v1/audio/speech','field':'text' if name=='dedicated' else 'input'}})).status_code==200
                if name=='standard':
                    assert (await c.post('/v1/audio/speech',headers=auth,json={'model':'tts','input':'8日（火）'})).status_code==200
                    assert json.loads(received[-1].content)['input']=='8日（かようび）'
                else:
                    assert (await c.post('/v1/tts',headers=auth,data={'text':'8日（火）'},files={'reference_audio':('a.wav',b'\x00\xff')})).status_code==200
                    assert '8日（かようび）'.encode() in received[-1].content and b'\x00\xff' in received[-1].content
                    assert (await c.post('/v1/other',headers=auth,json={'text':'8日（火）'})).status_code==200
                    assert json.loads(received[-1].content)['text']=='8日（火）'

@pytest.mark.asyncio
async def test_admin_preview(tmp_path, monkeypatch):
    from gateway import create_app
    monkeypatch.setenv('GATEWAY_DB',str(tmp_path/'db'))
    monkeypatch.setenv('ADMIN_COOKIE_SECURE','false')
    app=create_app()
    calls=[]
    async def upstream(req):
        body=json.loads(req.content); calls.append(body)
        assert body['stream'] and body['reasoning_effort']=='low'
        if body['messages'][1]['content']=='timeout': await asyncio.sleep(1)
        if body['messages'][1]['content']=='error': return httpx.Response(502)
        return httpx.Response(200,text='data: {"choices":[{"delta":{"content":"変換済み"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
    async with app.router.lifespan_context(app):
        await app.state.client.aclose()
        app.state.client=httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
            path='/admin/api/yomi/test'; payload={'text':'8日（火）','yomi':{'enabled':True,'mode':'rule'}}
            assert (await c.post(path,json=payload)).status_code==401
            await c.post('/admin/api/setup',json={'password':'test-long-password'})
            adm={'x-csrf-token':(await c.post('/admin/api/login',json={'password':'test-long-password'})).json()['csrf']}
            assert (await c.post(path,json=payload)).status_code==403
            before=(await c.get('/admin/api/state')).json()['keys']
            r=(await c.post(path,headers=adm,json=payload)).json()
            assert r['output']=='8日（かようび）' and r['status']=='success' and r['changed'] and r['elapsed_ms']>=0
            assert not calls
            assert (await c.post(path,headers=adm,json={'text':'','yomi':payload['yomi']})).status_code==400
            assert (await c.post('/admin/api/backends',headers=adm,json={'id':'llm','url':'http://llm.local/v1','discover':False})).status_code==200
            assert (await c.post('/admin/api/models',headers=adm,json={'backend_id':'llm','upstream_id':'test','public_id':'test','published':True,'endpoints':['chat']})).status_code==200
            cfg={'enabled':True,'mode':'llm','model':'test','reasoning_effort':'low','timeout':.1,'prompt':'test prompt'}
            for text,status,output in [('原文','success','変換済み'),('timeout','timeout','timeout'),('error','fallback','error')]:
                response=await c.post(path,headers=adm,json={'text':text,'yomi':cfg})
                assert response.status_code==200,response.text
                r=response.json(); assert r['status']==status and r['output']==output
            assert calls[0]['messages'][0]['content']=='test prompt'
            assert (await c.get('/admin/api/state')).json()['keys']==before


def test_profile_migration(tmp_path):
    from management import Store
    path=str(tmp_path/'legacy.sqlite3'); store=Store(path)
    token=store.add_key('legacy',['*'],['*'])
    cfg=config(timeout=3,reasoning_effort='low',dictionary='a=b',path='/v1/tts',field='text',speech=False)
    with store.db() as db:
        db.execute('ALTER TABLE api_keys DROP COLUMN yomi_profile_id')
        db.execute('DROP TABLE yomi_profiles')
        db.execute('UPDATE api_keys SET yomi=?',(json.dumps(cfg),))
    store=Store(path)
    key=store.key_for(token)
    assert y.settings(key)==cfg
    assert len(store.yomi_profiles())==1
    assert len(Store(path).yomi_profiles())==1
    assert json.loads(store.keys()[0]['yomi'])==y.binding_config(cfg)


@pytest.mark.asyncio
async def test_shared_profiles(tmp_path,monkeypatch):
    from gateway import create_app
    monkeypatch.setenv('GATEWAY_DB',str(tmp_path/'db'))
    monkeypatch.setenv('ADMIN_COOKIE_SECURE','false')
    app=create_app();received=[]
    def upstream(req):
        received.append(json.loads(req.content))
        return httpx.Response(200,content=b'audio')
    async with app.router.lifespan_context(app):
        await app.state.client.aclose()
        app.state.client=httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
            root='/admin/api/yomi/profiles'
            profile={'name':'shared','mode':'rule','dictionary':'ABC=エービーシー'}
            assert (await c.post(root,json=profile)).status_code==401
            await c.post('/admin/api/setup',json={'password':'test-long-password'})
            adm={'x-csrf-token':(await c.post('/admin/api/login',json={'password':'test-long-password'})).json()['csrf']}
            assert (await c.post(root,json=profile)).status_code==403
            ident=(await c.post(root,headers=adm,json=profile)).json()['id']
            assert (await c.post('/admin/api/backends',headers=adm,json={'id':'tts','url':'http://tts.local/v1','discover':False})).status_code==200
            assert (await c.post('/admin/api/models',headers=adm,json={'backend_id':'tts','upstream_id':'tts','public_id':'tts','published':True,'endpoints':['audio_speech']})).status_code==200
            keys=[]
            for name in ['one','two']:
                token=(await c.post('/admin/api/keys',headers=adm,json={'name':name,'capabilities':['audio_speech'],'models':['tts']})).json()['key']
                kid=next(k['id'] for k in (await c.get('/admin/api/state')).json()['keys'] if k['name']==name)
                keys.append((kid,{'Authorization':'Bearer '+token}))
                assert (await c.patch(f'/admin/api/keys/{kid}',headers=adm,json={'yomi_profile_id':ident})).status_code==200
            assert (await c.delete(root+'/'+ident,headers=adm)).status_code==409
            for expected in ['エービーシー','ABC読み']:
                for _,auth in keys:
                    assert (await c.post('/v1/audio/speech',headers=auth,json={'model':'tts','input':'ABC'})).status_code==200
                    assert received[-1]['input']==expected
                r=await c.post('/admin/api/yomi/test',headers=adm,json={'text':'ABC','profile_id':ident})
                assert r.status_code==200 and r.json()['output']==expected
                assert (await c.put(root+'/'+ident,headers=adm,json={**profile,'dictionary':'ABC=ABC読み'})).status_code==200
            for kid,_ in keys:
                assert (await c.patch(f'/admin/api/keys/{kid}',headers=adm,json={'yomi_profile_id':None})).status_code==200
            assert (await c.delete(root+'/'+ident,headers=adm)).status_code==200
            assert (await c.post('/admin/api/yomi/test',headers=adm,json={'text':'ABC','profile_id':ident})).status_code==404


@pytest.mark.asyncio
async def test_reasoning_metrics():
    body='data: {"choices":[{"delta":{"reasoning_content":"abc"}}]}\n\ndata: {"choices":[{"delta":{"content":"変換"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,text=body))) as c:
        r=await y.convert_report('原文',config(),c,resolve)
        assert r['reasoning_chars']==3 and r['content_chars']==2
        assert 0<=r['first_reasoning_ms']<=r['first_content_ms']<=r['elapsed_ms']
