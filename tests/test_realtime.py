import base64
import json
import time
import httpx
from fastapi.testclient import TestClient
from realtime import Session, voice_body


def test_voice_and_realtime(tmp_path, monkeypatch):
    monkeypatch.setenv('GATEWAY_DB', str(tmp_path/'db.sqlite3'))
    monkeypatch.setenv('ADMIN_COOKIE_SECURE','false')
    from gateway import create_app
    app=create_app()
    calls=[]
    spoken=[]
    transcripts=iter(['', 'こんにちは'])
    long_sentence='長い文章'*30+'，途中で改行しても\n続きます．'
    chunks=['いらっしゃい','ませ．今日は','いかがですか？次の文です！',long_sentence[:-1],long_sentence[-1:]+'最後の文']
    expected=['いらっしゃいませ．','今日はいかがですか？','次の文です！',long_sentence,'最後の文']
    def upstream(req):
        calls.append(req)
        if req.url.path.endswith('/audio/transcriptions'):
            assert b'RIFF' in req.content
            return httpx.Response(200,json={'text':next(transcripts)})
        if req.url.path.endswith('/chat/completions'):
            body=json.loads(req.content); assert body['reasoning_effort']=='none'; assert body['model']=='real-llm'; assert body['messages'][-1]['content']=='こんにちは'
            return httpx.Response(200,text=''.join('data: '+json.dumps({'choices':[{'delta':{'content':chunk}}]},ensure_ascii=False)+'\n\n' for chunk in chunks)+'data: [DONE]\n\n')
        if req.url.path.endswith('/audio/speech'):
            body=json.loads(req.content); assert body['voice']=='original'; assert body['irodori']['caption']=='穏やか'; assert body['model']=='real-tts'
            spoken.append(body['input'])
            return httpx.Response(200,content=b'\x00\x00'*2400,headers={'content-type':'application/octet-stream'})
        raise AssertionError(req.url)
    with TestClient(app) as c:
        # TestClient runs a persistent event loop; the HTTPX mock is not loop-bound.
        app.state.client=httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        assert c.post('/admin/api/setup',json={'password':'test-long-password'}).status_code==200
        csrf=c.post('/admin/api/login',json={'password':'test-long-password'}).json()['csrf']; adm={'x-csrf-token':csrf}
        for bid,ep in [('stt','audio_transcriptions'),('llm','chat'),('tts','audio_speech')]:
            assert c.post('/admin/api/backends',headers=adm,json={'id':bid,'url':'http://'+bid+'.local/v1','discover':False}).status_code==200
            assert c.post('/admin/api/models',headers=adm,json={'backend_id':bid,'upstream_id':'real-'+bid,'public_id':bid,'published':True,'endpoints':[ep]}).status_code==200
        voice={'id':'calm','tts':'tts','upstream_voice':'original','extra':{'irodori':{'caption':'穏やか'}}}
        assert c.post('/admin/api/audio-profiles/voice',headers=adm,json=voice).status_code==200
        assert c.post('/admin/api/audio-profiles/realtime',headers=adm,json={'id':'local-realtime','stt':'stt','llm':'llm','tts':'tts','voice':'calm','reasoning_effort':'none'}).status_code==200
        profiles=c.get('/admin/api/state').json()['realtime']
        profile=next(p for p in profiles if p['id']=='local-realtime')
        assert profile['audio_enabled'] is False
        assert c.post('/admin/api/audio-profiles/realtime',headers=adm,json={**profile,'audio_enabled':True}).status_code==200
        assert next(p for p in c.get('/admin/api/state').json()['realtime'] if p['id']=='local-realtime')['audio_enabled'] is True
        assert c.post('/admin/api/audio-profiles/realtime',headers=adm,json={**profile,'audio_enabled':'true'}).status_code==400
        token=c.post('/admin/api/keys',headers=adm,json={'name':'test','capabilities':['WS /v1/realtime','audio_speech'],'models':['local-realtime','tts']}).json()['key']; auth={'Authorization':'Bearer '+token}
        assert {m['id'] for m in c.get('/v1/models',headers=auth).json()['data']}=={'tts','local-realtime'}
        assert c.post('/v1/audio/speech',headers=auth,json={'model':'tts','input':'test','voice':'calm'}).status_code==200
        with c.websocket_connect('/v1/realtime?model=local-realtime',headers=auth) as ws:
            assert ws.receive_json()['type']=='session.created'
            ws.send_json({'type':'session.update','session':{'type':'realtime','audio':{'input':{'turn_detection':None}}}})
            assert ws.receive_json()['type']=='session.updated'
            ws.send_json({'type':'input_audio_buffer.append','audio':base64.b64encode(b'\x00\x00'*4800).decode()})
            ws.send_json({'type':'input_audio_buffer.commit'})
            empty_events=[ws.receive_json() for _ in range(5)]
            assert [e['type'] for e in empty_events]==['input_audio_buffer.committed','conversation.item.added','conversation.item.done','conversation.item.input_audio_transcription.completed','conversation.item.deleted']
            empty_id=empty_events[0]['item_id']
            assert empty_events[1]['item']['id']==empty_events[2]['item']['id']==empty_events[3]['item_id']==empty_events[4]['item_id']==empty_id
            assert empty_events[3]['transcript']==''
            assert not any(r.url.path.endswith('/chat/completions') for r in calls)
            # The same public WebSocket accepts a subsequent normal utterance.
            ws.send_json({'type':'input_audio_buffer.append','audio':base64.b64encode(b'\x00\x00'*4800).decode()})
            ws.send_json({'type':'input_audio_buffer.commit'})
            while True:
                event=ws.receive_json()
                if event['type']=='conversation.item.input_audio_transcription.completed':break
                assert event['type'] not in ('error','conversation.item.input_audio_transcription.failed'),event
            ws.send_json({'type':'response.create'})
            types=[]
            while True:
                event=ws.receive_json(); types.append(event['type'])
                if event['type']=='response.done':
                    assert event['response']['status']=='completed',event; break
                assert event['type']!='error',event
            assert 'response.output_audio.delta' in types
            assert spoken == ['test'] + expected
            assert event['response']['output'][0]['content'][0]['transcript'] == ''.join(chunks)
        restricted=c.post('/admin/api/keys',headers=adm,json={'name':'denied','capabilities':['audio_speech'],'models':['*']}).json()['key']
        from starlette.websockets import WebSocketDisconnect
        import pytest
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect('/v1/realtime?model=local-realtime',headers={'Authorization':'Bearer '+restricted}):pass

        # Browser test uses admin session + CSRF + the same scoped API key.
        assert c.get('/admin/realtime-test').status_code==200
        with c.websocket_connect('/admin/realtime-test/ws') as ws:
            ws.send_json({'type':'test.authenticate','csrf':csrf,'api_key':token,'model':'local-realtime'})
            assert ws.receive_json()['type']=='session.created'
            ws.send_json({'type':'session.update','session':{'type':'realtime','audio':{'input':{'turn_detection':None}}}})
            assert ws.receive_json()['type']=='session.updated'
        with c.websocket_connect('/admin/realtime-test/ws') as ws:
            ws.send_json({'type':'test.authenticate','csrf':csrf,'model':'local-realtime'})
            assert ws.receive_json()['type']=='session.created'
        for bad in ({'csrf':None,'api_key':token},{'csrf':'wrong','api_key':token},{'csrf':csrf,'api_key':restricted}):
            with pytest.raises(WebSocketDisconnect):
                with c.websocket_connect('/admin/realtime-test/ws') as ws:
                    ws.send_json({'type':'test.authenticate','model':'local-realtime',**bad})
                    ws.receive_json()
        c.post('/admin/api/logout',headers=adm)
        assert c.get('/admin/realtime-test').status_code==401
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect('/admin/realtime-test/ws'):pass


def test_reasoning_effort_body():
    from realtime import llm_body, REASONING_EFFORTS
    assert 'reasoning_effort' not in llm_body({}, 'm', [])
    assert 'reasoning_effort' not in llm_body({'reasoning_effort':''}, 'm', [])
    assert REASONING_EFFORTS == ('auto', 'none', 'low', 'medium', 'high')
    for effort in ('auto', 'minimal', 'xhigh', 'max'):
        assert 'reasoning_effort' not in llm_body({'reasoning_effort':effort}, 'm', [])
    for effort in REASONING_EFFORTS[1:]:
        assert llm_body({'reasoning_effort':effort}, 'm', [])['reasoning_effort']==effort


def test_function_roundtrip():
    import asyncio
    from types import SimpleNamespace
    events=[]; requests=[]
    def upstream(req):
        body=json.loads(req.content); requests.append(body)
        assert body['tools'][0]['function']['name']=='lookup'
        assert body['messages'][0]=={'role':'system','content':'session instructions\n\nlate instructions'}
        assert sum(m['role']=='system' for m in body['messages'])==1
        if len(requests)==1:
            chunks=[{'tool_calls':[{'index':0,'id':'call_test','function':{'name':'lookup','arguments':'{"q":'}}]}, {'tool_calls':[{'index':0,'function':{'arguments':'"hello"}'}}]}]
        else:
            assert body['messages'][-2]['tool_calls'][0]['id']=='call_test'
            assert body['messages'][-1]=={'role':'tool','tool_call_id':'call_test','content':'result'}
            chunks=[{'content':'結果です．'}]
        return httpx.Response(200,text=''.join('data: '+json.dumps({'choices':[{'delta':d}]})+'\n\n' for d in chunks)+'data: [DONE]\n\n')
    async def run():
        async def send(e):events.append(e)
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            s=Session(SimpleNamespace(state=SimpleNamespace(client=client)),None,None,dict(id='rt',llm='llm',tts='tts',stt='stt',voice='v',threshold=.5,silence_ms=400,prefix_ms=300),send)
            s.upstream=lambda *args:('http://llm/v1','llm',{})
            # Avoid voice lookup against a real database in this unit test.
            s.config['output_modalities']=['text']
            s.config['instructions']='session instructions'
            await s.handle({'type':'conversation.item.create','item':{'type':'message','role':'user','content':[{'type':'input_text','text':'hello'}]}})
            await s.handle({'type':'conversation.item.create','item':{'type':'message','role':'system','content':[{'type':'input_text','text':'late instructions'}]}})
            await s.handle({'type':'response.create','response':{'tools':[{'type':'function','name':'lookup','parameters':{'type':'object'}}],'tool_choice':'auto'}})
            await s.task
            done=events[-1]['response']; assert done['status']=='completed'; assert done['output'][0]['type']=='function_call'; assert done['output'][0]['arguments']=='{"q":"hello"}'
            assert any(e['type']=='response.function_call_arguments.done' for e in events)
            await s.handle({'type':'conversation.item.create','item':{'type':'function_call_output','call_id':'call_test','output':'result'}})
            await s.handle({'type':'response.create','response':{'tools':[{'type':'function','name':'lookup','parameters':{'type':'object'}}]}})
            await s.task
            assert events[-1]['response']['output'][0]['content'][0]['text']=='結果です．'
    asyncio.run(run())


def test_normalize_system_messages():
    from realtime import normalize_system_messages
    import copy
    messages=[{'role':'system','content':'first'}, {'role':'user','content':'hello'},
              {'role':'assistant','content':None,'tool_calls':[{'id':'c'}]},
              {'role':'system','content':'second'}, {'role':'tool','tool_call_id':'c','content':'result'},
              {'role':'system','content':'third'}]
    original=copy.deepcopy(messages)
    assert normalize_system_messages(messages)==[{'role':'system','content':'first\n\nsecond\n\nthird'},messages[1],messages[2],messages[4]]
    assert messages==original
    assert normalize_system_messages([messages[1]])==[messages[1]]
    assert normalize_system_messages([])==[]


def test_upstream_error_logging(monkeypatch, caplog):
    import asyncio
    import pytest
    from realtime import check_upstream
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(400,json={'error':{'message':'System message must be at the beginning.'}}))) as client:
            for enabled in ('0','1'):
                monkeypatch.setenv('REALTIME_LOG_UPSTREAM_ERRORS',enabled)
                caplog.clear()
                async with client.stream('POST','http://llm/v1/chat/completions') as response:
                    with pytest.raises(httpx.HTTPStatusError):
                        await check_upstream(response,'LLM')
                assert 'LLM HTTP 400' in caplog.text
                assert ('System message must be at the beginning.' in caplog.text)==(enabled=='1')
    asyncio.run(run())


def test_split_speech_sentences():
    from realtime import split_speech_sentences
    assert split_speech_sentences('一文目。二文目．三文目！？残り') == (['一文目。','二文目．','三文目！？'],'残り')
    assert split_speech_sentences('改行\n読点，と長文' * 30) == ([], '改行\n読点，と長文' * 30)
    assert split_speech_sentences('Yes! OK? 続き') == (['Yes!', ' OK?'], ' 続き')
    assert split_speech_sentences('') == ([], '')


def test_concurrent_cancellation_and_new_response():
    import asyncio
    from types import SimpleNamespace
    async def run():
        events=[]; entered=asyncio.Event(); release=asyncio.Event()
        async def send(e):
            events.append(e)
            if e['type']=='response.output_item.done' and not entered.is_set():
                entered.set(); await release.wait()
        class SlowStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
                await asyncio.sleep(60)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,stream=SlowStream()))) as client:
            s=Session(SimpleNamespace(state=SimpleNamespace(client=client)),None,None,dict(id='rt',llm='llm',tts='tts',stt='stt',voice='v',threshold=.5,silence_ms=400,prefix_ms=300),send)
            s.upstream=lambda *args:('http://llm/v1','llm',{})
            s.config['output_modalities']=['text']
            await s.start_response()
            while not any(e['type']=='response.output_text.delta' for e in events): await asyncio.sleep(0)
            old=s.task
            c=asyncio.create_task(s.cancel()); await entered.wait()
            s.turn=2
            n=asyncio.create_task(s.start_response(turn=2)); c2=asyncio.create_task(s.cancel())
            await asyncio.sleep(0); assert not n.done(); release.set()
            await asyncio.gather(c,n,c2)
            assert old.done()
            done=[e for e in events if e['type']=='response.done']
            assert done[0]['response']['status']=='cancelled'
            assert sum(e['type']=='response.done' and e['response']['id']==done[0]['response']['id'] for e in events)==1
            assert any(e['type']=='response.output_text.done' for e in events)
            await s.close()
    asyncio.run(asyncio.wait_for(run(),5))


def test_stale_turn_does_not_start_response():
    import asyncio
    async def run():
        async def send(e): pass
        s=Session(None,None,None,dict(id='rt',llm='llm',tts='tts',stt='stt',voice='v',threshold=.5,silence_ms=400,prefix_ms=300),send)
        s.turn=2
        await s.start_response(turn=1)
        assert s.task is None
        s.active=True  # Unconfirmed VAD must not invalidate a recognized turn.
        await s.start_response(turn=2)
        assert s.task is not None
        await s.cancel()
    asyncio.run(run())


def test_empty_transcription_preserves_response():
    import asyncio
    from types import SimpleNamespace
    async def run():
        events=[]
        async def send(e): events.append(e)
        results=iter(['', ' \n\t　', None, ' リボンかわいいね。 ', ''])
        async def post(*args, **kwargs):
            return httpx.Response(200,json={'text':next(results)},request=httpx.Request('POST','http://stt/v1/audio/transcriptions'))
        app=SimpleNamespace(state=SimpleNamespace(client=SimpleNamespace(post=post)))
        s=Session(app,None,None,dict(id='rt',llm='llm',tts='tts',stt='stt',voice='v',threshold=.5,silence_ms=400,prefix_ms=300),send)
        s.upstream=lambda *args: ('http://stt/v1','stt',{})
        s.config['audio']['input']['turn_detection']['speech_start_ms']=160
        async def respond(cfg=None): await asyncio.Event().wait()
        s.respond=respond
        await s.start_response()
        original=s.task
        for i in range(3): await s.transcribe(b'\x00'*4800,str(i),True)
        assert s.history==[] and s.turn==0 and s.task is original and not original.done()
        assert [e['type'] for e in events]==['conversation.item.added','conversation.item.done','conversation.item.input_audio_transcription.completed','conversation.item.deleted']*3
        assert all(e['transcript']=='' for e in events if e['type'].endswith('transcription.completed'))
        s.active=True
        await s.transcribe(b'\x00'*4800,'valid',True)
        assert s.history==[{'id':'valid','role':'user','content':'リボンかわいいね。'}]
        assert s.task is not original and original.done()
        current=s.task
        await s.transcribe(b'\x00'*4800,'empty',True)
        assert s.task is current and not current.done() and s.turn==1
        await s.close()
    asyncio.run(run())


def test_vad_requires_consecutive_frames_and_preserves_prefix():
    import asyncio
    async def run():
        events=[]; captured=[]
        async def send(e): events.append(e)
        class FakeVad:
            def probability(self, frame): return .9 if frame[0]==1 else .1
        s=Session(None,None,None,dict(id='rt',llm='',tts='',stt='stt',voice='',threshold=.5,silence_ms=400,prefix_ms=300),send,vad_factory=FakeVad)
        async def transcribe(raw,item,auto): captured.append(raw)
        s.transcribe=transcribe
        noise=b'\x01\x00'*768; quiet=b'\x00\x00'*768
        await s.audio((quiet*10+noise*4+quiet)*2)
        assert not s.active and not events
        await s.audio(quiet*10)
        await s.audio(noise*4)
        assert not s.active
        await s.audio(noise)
        assert s.active and events[0]['type']=='input_audio_buffer.speech_started'
        assert bytes(s.buffer)==(quiet*10+noise*5)[-460*48:]
        await s.audio(quiet*13)
        await s.asr_task
        assert captured[0]==(quiet*10+noise*5)[-460*48:]+quiet*13
        assert not s.active and s.voiced==0
        await s.close()
    asyncio.run(run())


def test_noninterrupting_response_waits_without_cancelling():
    import asyncio
    async def run():
        async def send(e): pass
        s=Session(None,None,None,dict(id='rt',llm='llm',tts='tts',stt='stt',voice='v',threshold=.5,silence_ms=400,prefix_ms=300),send)
        release=asyncio.Event(); calls=[]
        async def respond(cfg=None):
            calls.append(1); await release.wait()
        s.respond=respond
        await s.start_response(); original=s.task
        s.turn=1
        queued=asyncio.create_task(s.start_response(turn=1,interrupt=False))
        await asyncio.sleep(0)
        assert s.task is original and not original.done() and not queued.done()
        release.set(); await queued; await s.task
        assert not original.cancelled() and len(calls)==2
        await s.close()
    asyncio.run(run())
