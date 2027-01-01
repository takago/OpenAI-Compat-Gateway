"""Regression coverage for the standard transcription contract."""
import asyncio
import pytest
from realtime import chat_messages
from test_realtime_vision import session, P
from test_realtime_transcription_lifecycle import commit

@pytest.mark.asyncio
async def test_null_transcription_keeps_internal_stt_but_hides_transcript(monkeypatch):
    events=[]; s=session(events)
    monkeypatch.setattr('realtime.voice_body',lambda *a: {})
    release=asyncio.Event(); started=asyncio.Event(); settings=[]
    async def recognize(raw, transcription=None):
        settings.append(dict(transcription)); started.set(); await release.wait(); return 'internal speech'
    s.recognize=recognize
    async def update(tr):
        await s.handle({'type':'session.update','session':{'audio':{'input':{'turn_detection':None,'transcription':tr}}}})
        assert events[-1]['type']=='session.updated'
    await update(None)
    hidden=await commit(s); await started.wait()
    await update({'model':P['stt'],'language':'en'})
    visible=await commit(s); release.set(); await s.asr_task
    assert settings==[{}, {'model':P['stt'],'language':'en'}]
    assert chat_messages(s.history)==[{'role':'user','content':'internal speech'}]*2
    assert not any(e['type'].startswith('conversation.item.input_audio_transcription.') and e.get('item_id')==hidden for e in events)
    assert next(e for e in events if e['type']=='conversation.item.done' and e['item']['id']==hidden)['item']['content'][0]['transcript'] is None
    assert any(e['type']=='conversation.item.input_audio_transcription.completed' and e.get('item_id')==visible for e in events)
    await s.close()

@pytest.mark.asyncio
@pytest.mark.parametrize('tr',[{'languages':['ja','en']},{'prompt':123},{'keywords':['example']}])
async def test_unsupported_transcription_options_are_not_silently_accepted(tr,monkeypatch):
    events=[]; s=session(events)
    monkeypatch.setattr('realtime.voice_body',lambda *a: {})
    original=s.config.copy()
    await s.handle({'type':'session.update','event_id':'bad-stt','session':{'audio':{'input':{'transcription':tr}}}})
    assert events[-1]['type']=='error' and events[-1]['error']['event_id']=='bad-stt'
    assert s.config==original
    await s.close()

@pytest.mark.asyncio
async def test_transcription_only_requires_transcription():
    events=[];s=session(events,profile={**P,'llm':'','tts':''})
    await s.handle({'type':'session.update','session':{'audio':{'input':{'transcription':None}}}})
    assert events[-1]['type']=='error'
    await s.close()
