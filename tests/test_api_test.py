import json
import httpx
from fastapi.testclient import TestClient


def test_admin_test_routes(tmp_path, monkeypatch):
    monkeypatch.setenv('GATEWAY_DB',str(tmp_path/'test.sqlite3'))
    monkeypatch.setenv('ADMIN_COOKIE_SECURE','false')
    from gateway import create_app
    app=create_app(); calls=[]
    def upstream(req):
        calls.append(req)
        assert 'cookie' not in req.headers and 'x-csrf-token' not in req.headers
        assert req.headers.get('authorization')=='Bearer backend-secret'
        if req.url.path.endswith('/videos'):
            assert b'actual' in req.content
            return httpx.Response(200,json={'id':'upstream-job','status':'queued'})
        if req.url.path.endswith('/content'):
            return httpx.Response(200,content=b'video',headers={'content-type':'video/mp4'})
        if req.url.path.endswith('/upstream-job'):
            return httpx.Response(200,json={'id':'upstream-job','status':'completed'})
        if req.url.path.endswith('/audio/transcriptions'):
            assert b'actual' in req.content and b'wave' in req.content
            return httpx.Response(200,json={'text':'hello'})
        if req.url.path.endswith('/images/edits'):
            assert b'actual' in req.content and b'pixels' in req.content
            return httpx.Response(200,json={'data':[]})
        body=json.loads(req.content);assert body['model']=='actual'
        if req.url.path.endswith('/audio/speech'):
            assert body['voice']=='original' and body['irodori']['caption']=='style'
            return httpx.Response(200,content=b'RIFF',headers={'content-type':'audio/wav'})
        return httpx.Response(200,text='data: {"choices":[]}\n\ndata: [DONE]\n\n',headers={'content-type':'text/event-stream'})
    root='/admin/api/test/'
    with TestClient(app) as c:
        app.state.client=httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        assert c.get('/admin/api-test').status_code==401
        assert c.post(root+'chat/completions',json={}).status_code==401
        c.post('/admin/api/setup',json={'password':'long-test-password'})
        csrf=c.post('/admin/api/login',json={'password':'long-test-password'}).json()['csrf']; adm={'x-csrf-token':csrf}
        assert c.get('/admin/api-test').status_code==200
        assert c.post(root+'chat/completions',json={}).status_code==403
        assert c.post('/v1/chat/completions',json={}).status_code==401
        assert c.post(root+'arbitrary',headers=adm,json={}).status_code==404
        assert c.post('/admin/api/backends',headers=adm,json={'id':'b','url':'http://backend.local/v1','discover':False,'api_key':'backend-secret'}).status_code==200
        assert c.post('/admin/api/models',headers=adm,json={'backend_id':'b','upstream_id':'actual','public_id':'public','published':True,'endpoints':['chat','audio_speech','audio_transcriptions','images_edits','videos']}).status_code==200
        assert c.post('/admin/api/audio-profiles/voice',headers=adm,json={'id':'voice','tts':'public','upstream_voice':'original','extra':{'irodori':{'caption':'style'}}}).status_code==200
        r=c.post(root+'chat/completions',headers=adm,json={'model':'public','messages':[{'role':'user','content':'hi'}],'stream':True});assert r.status_code==200,r.text
        assert '[DONE]' in r.text and r.headers['content-disposition']=='attachment'
        assert c.post(root+'audio/speech',headers=adm,json={'model':'public','voice':'voice','input':'hi'}).content==b'RIFF'
        assert c.post(root+'audio/transcriptions',headers=adm,data={'model':'public'},files={'file':('a.wav',b'wave','audio/wav')}).json()['text']=='hello'
        assert c.post(root+'images/edits',headers=adm,data={'model':'public'},files={'image':('a.png',b'pixels','image/png')}).status_code==200
        r=c.post(root+'videos',headers=adm,data={'model':'public','prompt':'hi'},files={'input_reference':('a.png',b'pixels','image/png')});assert r.status_code==200,r.text
        job=r.json()['id'];assert job.startswith('gw.')
        assert c.get(root+'videos/'+job).status_code==403
        assert c.get(root+'videos/'+job,headers=adm).json()['status']=='completed'
        assert c.get(root+'videos/'+job+'/content',headers=adm).content==b'video'
        key=c.post('/admin/api/keys',headers=adm,json={'name':'user','capabilities':['*'],'models':['*']}).json()['key']
        assert c.get('/v1/videos/'+job,headers={'authorization':'Bearer '+key}).status_code==403
        assert any(x['key_id']==0 for x in c.get('/admin/api/state').json()['metrics'])
        c.post('/admin/api/logout',headers=adm)
        assert c.post(root+'chat/completions',headers=adm,json={'model':'public'}).status_code==401
