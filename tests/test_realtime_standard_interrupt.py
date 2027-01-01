"""GA VAD onset semantics and explicit legacy migration path."""
import asyncio
import pytest
from test_realtime_vision import session, P
VOICE=b'\1\0'*768
QUIET=b'\0\0'*768
class Vad:
    def probability(self,frame): return .9 if frame[0] else .1

@pytest.mark.asyncio
@pytest.mark.parametrize('interrupt,legacy',[(True,False),(False,False),(True,True)])
async def test_onset_policy(interrupt,legacy,monkeypatch):
    events=[]; s=session(events,profile={**P,'speech_start_ms':64});s.vad_factory=Vad
    await s.begin()
    assert 'speech_start_ms' not in events[-1]['session']['audio']['input']['turn_detection']
    td={'type':'server_vad','interrupt_response':interrupt,'create_response':False}
    if legacy:td['speech_start_ms']=64
    monkeypatch.setattr('realtime.voice_body',lambda *a: {})
    await s.handle({'type':'session.update','session':{'audio':{'input':{'turn_detection':td}}}})
    assert events[-1]['type']=='session.updated'
    assert ('speech_start_ms' in events[-1]['session']['audio']['input']['turn_detection'])==legacy
    async def respond(cfg):
        try: await asyncio.Event().wait()
        except asyncio.CancelledError:
            await s.event('response.done',response={'id':cfg['_response_id'],'status':'cancelled'})
            raise
    s.respond=respond
    async def recognize(raw,transcription=None):return ''
    s.recognize=recognize
    await s.start_response();original=s.task
    await s.audio(VOICE)
    assert not s.active and not original.done()
    await s.audio(VOICE)
    assert s.active
    cancelled=interrupt and not legacy
    assert original.done()==cancelled
    assert [e['type'] for e in events[2:]]==['input_audio_buffer.speech_started']+(['response.done'] if cancelled else [])
    await s.audio(QUIET*13);await s.asr_task
    assert original.done()==cancelled
    assert s.task is (None if cancelled else original)
    assert any(e['type'].endswith('transcription.completed') and e['transcript']=='' for e in events)
    await s.close()

@pytest.mark.asyncio
async def test_new_onset_supersedes_queued_auto_generation():
    events=[];s=session(events,profile={**P,'speech_start_ms':64});s.vad_factory=Vad
    started=asyncio.Event();release=asyncio.Event();calls=[];responses=[]
    async def recognize(raw,transcription=None):
        calls.append(raw)
        if len(calls)==1:started.set();await release.wait()
        return 'first' if len(calls)==1 else 'second'
    async def respond(cfg):responses.append(cfg)
    s.recognize=recognize;s.respond=respond
    await s.audio(VOICE*2+QUIET*13);await started.wait()
    await s.audio(VOICE*2);release.set();await s.asr_task
    assert not responses
    await s.audio(QUIET*13);await s.asr_task;await s.task
    assert len(responses)==1
    assert [x['content'] for x in s.history]==['first','second']
    await s.close()

@pytest.mark.asyncio
async def test_onset_does_not_cancel_independent_response():
    events=[];s=session(events,profile={**P,'speech_start_ms':64});s.vad_factory=Vad
    async def respond(cfg):await asyncio.Event().wait()
    s.respond=respond
    await s.start_response();default=s.task
    await s.start_independent(dict(s.config));independent=next(iter(s.independent.values())).task
    await s.audio(VOICE*2)
    assert default.done() and not independent.done()
    await s.close()

@pytest.mark.asyncio
async def test_standard_onset_cancels_real_stream_before_asr_and_recovers():
    import httpx
    import json
    from test_mcp import stream
    events=[]; requests=[]; first_delta=asyncio.Event(); asr_started=asyncio.Event(); release=asyncio.Event()
    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
            await asyncio.Event().wait()
    def upstream(req):
        requests.append(json.loads(req.content))
        return httpx.Response(200,stream=SlowStream()) if len(requests)==1 else stream({'content':'second'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client,profile={**P,'speech_start_ms':64});s.vad_factory=Vad
        send=s.send
        async def capture(e):
            await send(e)
            if e['type']=='response.output_text.delta':first_delta.set()
        s.send=capture
        async def recognize(raw,transcription=None):
            asr_started.set();await release.wait();return 'next question'
        s.recognize=recognize
        await s.start_response();old=s.task
        await asyncio.wait_for(first_delta.wait(),1)
        await asyncio.wait_for(s.audio(VOICE*2),1)
        assert old.done() and not asr_started.is_set()
        done=[e for e in events if e['type']=='response.done']
        assert len(done)==1 and done[0]['response']['status']=='cancelled'
        assert events.index(done[0])>next(i for i,e in enumerate(events) if e['type']=='input_audio_buffer.speech_started')
        await s.audio(QUIET*13);await asyncio.wait_for(asr_started.wait(),1)
        assert len(requests)==1
        release.set();await asyncio.wait_for(s.asr_task,1);await asyncio.wait_for(s.task,1)
        assert len(requests)==2 and requests[-1]['messages'][-1]['content']=='next question'
        assert [e['response']['status'] for e in events if e['type']=='response.done']==['cancelled','completed']
        await s.close()
