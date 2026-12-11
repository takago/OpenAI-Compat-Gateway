import asyncio
import json
import httpx
import pytest
import yomi_filter as y
from test_yomi_emoji import cfg, resolve, sse


def test_format_defaults_and_roundtrip():
    assert cfg()['expression_format']=='emoji'
    c=cfg(expression_format='tags',emoji_auto=True,model='m')
    assert y.validate({'enabled':True,**y.profile_config(c)})==c
    assert not y.needs_llm(cfg(expression_format='none',emoji_auto=True))
    with pytest.raises(ValueError): cfg(expression_format='bad')
    assert y.clean_emoji('😊😮‍💨🎉1️⃣原文',cfg(expression_format='tags',emoji_remove=True))=='原文'
    assert y.clean_emoji('😊原文',cfg(expression_format='none',emoji_remove=True))=='原文'

@pytest.mark.asyncio
async def test_tags_and_reading_one_request():
    calls=[]
    def handler(req):
        body=json.loads(req.content);calls.append(body)
        assert body['messages'][1]['content']=='8日（かようび）です！'
        assert 'Irodori-TTS v5' in body['messages'][0]['content']
        return sse('[cheerful, conversational]<soft>8日（かようび）です！</soft>😊')
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result=await y.convert_report('8日（火）です！🎉',cfg(expression_format='tags',emoji_auto=True,emoji_remove=True,model='m',mode='hybrid'),client,resolve)
    assert result['output']=='[cheerful, conversational]<soft>8日（かようび）です！</soft>'
    assert result['status']=='success' and len(calls)==1

@pytest.mark.asyncio
@pytest.mark.parametrize('output,status',[('[gentle, reassuring]<soft><slow>原文</slow></soft>','success'),('<whisper>原文','fallback'),('<foo>原文</foo>','fallback'),('<soft><slow>原文</soft></slow>','fallback'),('[日本語]原文','fallback'),('[calm]改変','fallback'),('[calm]','fallback'),('[calm原文','fallback')])
async def test_expression_only(output,status):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:sse(output))) as client:
        r=await y.convert_report('原文',cfg(expression_format='tags',reading_enabled=False,emoji_auto=True,model='m'),client,resolve)
    assert r['status']==status
    assert r['output']==(output if status=='success' else '原文')

@pytest.mark.asyncio
async def test_timeout_and_removal():
    async def handler(req): await asyncio.sleep(1);return sse('[calm]原文')
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r=await y.convert_report('原文😊🎉',cfg(expression_format='tags',emoji_auto=True,emoji_remove=True,model='m',timeout=.1),client,resolve)
    assert (r['status'],r['output'])==('timeout','原文')

@pytest.mark.asyncio
async def test_none_and_removal_only():
    for fmt in ('none','tags'):
        assert await y.convert('原文😊',cfg(expression_format=fmt,emoji_remove=True),None,None)=='原文'

@pytest.mark.asyncio
async def test_no_new_emoji_when_removal_off():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:sse('[cheerful]原文😊🎉'))) as client:
        r=await y.convert_report('原文😊',cfg(expression_format='tags',emoji_auto=True,reading_enabled=False,model='m'),client,resolve)
    assert r['output']=='[cheerful]原文😊'

@pytest.mark.asyncio
@pytest.mark.parametrize('tools',[False,True])
async def test_realtime_tags_only_in_synthesis(monkeypatch,tools,tmp_path):
    from test_realtime_vision import session
    from test_mcp import stream, registry, install_mocks
    monkeypatch.setattr('realtime.voice_body',lambda store,body,model:body)
    events=[]; speech=[]
    original='こんにちは！🎉'
    def upstream(req):
        body=json.loads(req.content)
        if req.url.path.endswith('/audio/speech'):
            speech.append(body['input']);return httpx.Response(200,content=b'\x00\x00'*2400)
        if 'Irodori-TTS v5' in body['messages'][0]['content']:
            return sse('[cheerful]こんにちは！')
        return stream({'content':original})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as c:
        if tools:
            store,profile,_=registry(tmp_path);install_mocks(monkeypatch,[]);s=session(events,c,profile,store)
        else: s=session(events,c)
        s.p['tts_rate']=24000
        s.yomi_config=cfg(expression_format='tags',emoji_auto=True,emoji_remove=True,reading_enabled=False,model='m')
        overrides={'output_modalities':['audio'],'instructions':'speak'}
        if tools: overrides.update(tools=[{'type':'function','name':'lookup','parameters':{'type':'object'}}],tool_choice='auto')
        await s.handle({'type':'response.create','response':overrides});await s.task
        assert events[-1]['response']['status']=='completed',events[-1]
        assert speech==['[cheerful]こんにちは！']
        assert events[-1]['response']['output'][0]['content'][0]['transcript']==original
