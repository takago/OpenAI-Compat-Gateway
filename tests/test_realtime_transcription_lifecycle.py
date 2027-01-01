import asyncio
import base64
import json

import httpx
import pytest

from realtime import chat_messages
from test_realtime_vision import session, text
from test_mcp import stream

PREFIX = 'conversation.item.input_audio_transcription.'
PCM = b'\0' * 4800

async def commit(s):
    await s.handle({'type':'input_audio_buffer.append','audio':base64.b64encode(PCM).decode()})
    await s.handle({'type':'input_audio_buffer.commit'})
    return next(reversed(s.asr_items))

def events_for(events,iid):
    return [e for e in events if e.get('item_id')==iid or e.get('item',{}).get('id')==iid]

def assert_lifecycle(events,iid,terminal,discard):
    es=events_for(events,iid)
    assert [e['type'] for e in es]==['input_audio_buffer.committed','conversation.item.added','conversation.item.done',PREFIX+terminal]+(['conversation.item.deleted'] if discard else [])
    assert es[3]['content_index']==0
    return es[3]

@pytest.mark.asyncio
@pytest.mark.parametrize('result', ['hello', '', ' \n\t　', None, 123, 'HTTP_ERROR'])
async def test_manual_commit_terminal_paths_and_recovery(result):
    events=[]; requests=[]
    def upstream(req):
        if req.url.path.endswith('/audio/transcriptions'):
            if result=='HTTP_ERROR': return httpx.Response(500,json={'error':'test'})
            return httpx.Response(200,json={'text':result})
        requests.append(json.loads(req.content)); return stream({'content':'answer'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client); s.config['audio']['input']['turn_detection']=None
        iid=await commit(s); await s.asr_task
        success=result=='hello'; failed=result in (123,'HTTP_ERROR')
        terminal=assert_lifecycle(events,iid,'failed' if failed else 'completed',not success)
        if not failed: assert terminal['transcript']==('hello' if success else '')
        assert not requests and s.task is None and not s.asr_items
        assert bool(s.history)==success
        if not success: await s.handle(text())
        await s.handle({'type':'response.create'}); await s.task
        assert requests[0]['messages'][-1]['content']==('hello' if success else 'question')
        assert events[-1]['response']['status']=='completed'
        await s.close()

@pytest.mark.asyncio
async def test_delete_running_and_queued_asr_does_not_poison_queue():
    events=[]; s=session(events); s.config['audio']['input']['turn_detection']=None
    started=asyncio.Event(); calls=[]
    async def recognize(raw,transcription=None):
        calls.append(raw)
        if len(calls)==1:
            started.set(); await asyncio.Event().wait()
        return 'next'
    s.recognize=recognize
    first=await commit(s); await started.wait()
    second=await commit(s)
    await s.handle({'type':'conversation.item.delete','item_id':second})
    await s.handle({'type':'conversation.item.delete','item_id':first})
    third=await commit(s); await asyncio.wait_for(s.asr_task,1)
    for iid in (first,second):
        terminal=assert_lifecycle(events,iid,'failed',True)
        assert terminal['error']['code']=='transcription_cancelled'
    assert_lifecycle(events,third,'completed',False)
    assert len(calls)==2 and chat_messages(s.history)==[{'role':'user','content':'next'}]
    await s.close()

@pytest.mark.asyncio
async def test_clear_only_uncommitted_and_preserve_commit_order():
    events=[]; s=session(events); s.config['audio']['input']['turn_detection']=None
    gate=asyncio.Event()
    async def recognize(raw,transcription=None): await gate.wait(); return 'spoken'
    s.recognize=recognize
    iid=await commit(s)
    await s.handle(text())
    await s.audio(PCM)
    await s.handle({'type':'input_audio_buffer.clear'})
    assert events[-1]['type']=='input_audio_buffer.cleared' and not s.buffer
    assert iid in s.asr_items and chat_messages(s.history)==[{'role':'user','content':'question'}]
    gate.set(); await s.asr_task
    assert_lifecycle(events,iid,'completed',False)
    assert [h['content'] for h in s.history]==['spoken','question']
    await s.close()

@pytest.mark.asyncio
@pytest.mark.parametrize('auto',[False,True])
async def test_vad_response_control(auto):
    events=[]; requests=[]
    def upstream(req):
        if req.url.path.endswith('/audio/transcriptions'): return httpx.Response(200,json={'text':'spoken'})
        requests.append(json.loads(req.content)); return stream({'content':'answer'})
    class Vad:
        def probability(self,frame): return .9 if frame[0] else .1
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client); s.vad_factory=Vad
        s.config['audio']['input']['turn_detection']['create_response']=auto
        await s.audio(b'\1\0'*768*5+b'\0\0'*768*13)
        await s.asr_task
        assert bool(s.task)==auto
        if not auto:
            assert not requests
            await s.handle({'type':'response.create'})
        await s.task
        assert len(requests)==1 and requests[0]['messages'][-1]['content']=='spoken'
        started=next(e for e in events if e['type']=='input_audio_buffer.speech_started')
        stopped=next(e for e in events if e['type']=='input_audio_buffer.speech_stopped')
        assert started['item_id']==stopped['item_id']
        es=events_for(events,started['item_id'])
        assert es[2]['type']=='input_audio_buffer.committed' and es[-1]['type']==PREFIX+'completed'
        await s.close()

@pytest.mark.asyncio
async def test_disconnect_cancels_running_and_queued_asr():
    events=[]; s=session(events); s.config['audio']['input']['turn_detection']=None
    started=asyncio.Event(); stopped=asyncio.Event()
    async def recognize(raw,transcription=None):
        started.set()
        try: await asyncio.Event().wait()
        finally: stopped.set()
    s.recognize=recognize
    await commit(s); await started.wait(); await commit(s)
    await asyncio.wait_for(s.close(),1)
    assert stopped.is_set() and not s.asr_jobs and not s.asr_items and not s.history
    assert not any(e['type'].startswith(PREFIX) for e in events)

@pytest.mark.asyncio
async def test_response_scheduling_failure_not_asr_failure():
    events=[]; s=session(events)
    async def recognize(raw,transcription=None): return 'spoken'
    async def fail(*a,**kw): raise RuntimeError('simulated')
    s.recognize=recognize; s.start_response=fail
    s.buffer.extend(PCM); await s.commit(True); iid=next(reversed(s.asr_items)); await s.asr_task
    assert_lifecycle(events,iid,'completed',False)
    assert events[-1]['type']=='error'
    await s.close()

@pytest.mark.asyncio
async def test_legacy_vad_empty_never_starts_response_or_interrupts():
    events=[]; s=session(events)
    s.config['audio']['input']['turn_detection']['speech_start_ms']=160
    class Vad:
        def probability(self,frame): return .9 if frame[0] else .1
    s.vad_factory=Vad
    async def recognize(raw,transcription=None): return ''
    s.recognize=recognize
    async def respond(cfg): await asyncio.Event().wait()
    s.respond=respond
    await s.start_response(); original=s.task
    await s.audio(b'\1\0'*768*5+b'\0\0'*768*13); await s.asr_task
    assert s.task is original and not original.done() and s.turn==0 and not s.history
    terminal=next(e for e in events if e['type']==PREFIX+'completed')
    assert terminal['transcript']=='' and events[-1]['type']=='conversation.item.deleted'
    await s.close()

@pytest.mark.asyncio
async def test_explicit_response_waits_for_manual_asr():
    events=[]; requests=[]; gate=asyncio.Event()
    def upstream(req):
        requests.append(json.loads(req.content)); return stream({'content':'answer'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        s=session(events,client); s.config['audio']['input']['turn_detection']=None
        async def recognize(raw,transcription=None): await gate.wait(); return 'spoken'
        s.recognize=recognize
        await commit(s)
        await asyncio.wait_for(s.handle({'type':'response.create'}),1)
        assert not requests and not s.task.done()
        assert events[-1]['type']=='response.created'
        gate.set(); await asyncio.wait_for(s.task,1)
        assert requests[0]['messages'][-1]['content']=='spoken'
        await s.close()

@pytest.mark.asyncio
async def test_invalid_commit_and_clear_have_no_fake_transcription():
    events=[]; s=session(events); s.config['audio']['input']['turn_detection']=None
    await s.handle({'type':'input_audio_buffer.commit','event_id':'bad'})
    assert events[-1]['type']=='error' and events[-1]['error']['event_id']=='bad'
    await s.audio(PCM[:100]); await s.handle({'type':'input_audio_buffer.clear'})
    assert [e['type'] for e in events]==['error','input_audio_buffer.cleared']
    assert not s.asr_items and not s.history and s.asr_task is None
    await s.close()
