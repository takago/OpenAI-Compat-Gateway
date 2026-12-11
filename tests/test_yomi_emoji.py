import asyncio
import json
import httpx
import pytest
import yomi_filter as y


def cfg(**kw):
    return y.validate({'enabled': True, 'mode': 'rule', **kw})


def resolve(name): return 'http://test/v1',name,{}


def sse(value):
    return httpx.Response(200,text='data: '+json.dumps({'choices':[{'delta':{'content':value},'finish_reason':'stop'}]})+'\n\ndata: [DONE]\n\n')


def test_preset_and_graphemes():
    assert len(y.emoji_definitions(y.IRODORI_EMOJI)) == 39
    text='😮‍💨⏸🌬😮😊🇯🇵👩🏽‍💻👌🏽1️⃣🎉✨ 123 # * ×'
    assert y.clean_emoji(text,cfg(emoji_remove=True))=='😮‍💨⏸️🌬️😮😊 123 # * ×'
    assert y.clean_emoji(text,cfg())==text
    assert y.clean_emoji(text,cfg(emoji_remove=True,emoji_definitions='😮 驚き'))=='😮‍💨⏸️🌬️😮😊 123 # * ×'


@pytest.mark.asyncio
async def test_rule_only_and_disabled_reading():
    async def check(**kw): return await y.convert('8日（火）🎉',cfg(emoji_remove=True,**kw),None,None)
    assert await check()=='8日（かようび）'
    assert await check(reading_enabled=False)=='8日（火）'
    assert await y.convert('🎉',cfg(emoji_remove=True),None,None)==''
    assert await y.convert('🎉',y.validate({}),None,None)=='🎉'


@pytest.mark.asyncio
async def test_combined_single_llm_call():
    calls=[]
    def handler(r):
        body=json.loads(r.content);calls.append(body)
        assert body['messages'][1]['content']=='8日（かようび）です！'
        assert '😮‍💨' in body['messages'][0]['content'] and '控えめ' in body['messages'][0]['content']
        return sse('😊8日（かようび）です！🎉')
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await y.convert('8日（火）です！✨',cfg(mode='hybrid',model='m',emoji_auto=True,emoji_remove=True,emoji_intensity='low'),c,resolve)=='😊8日（かようび）です！'
    assert len(calls)==1


@pytest.mark.asyncio
@pytest.mark.parametrize('output,expected,status',[('😊原文🎉✨','😊原文🎉','success'),('😊改変🎉','原文🎉','fallback')])
async def test_auto_only(output,expected,status):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:sse(output))) as c:
        r=await y.convert_report('原文🎉',cfg(reading_enabled=False,emoji_auto=True,model='m'),c,resolve)
        assert (r['output'],r['status'])==(expected,status)


@pytest.mark.asyncio
@pytest.mark.parametrize('timeout',[True,False])
async def test_filtered_fallback(timeout):
    async def handler(r):
        if timeout: await asyncio.sleep(1)
        return httpx.Response(500)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        r=await y.convert_report('8日（火）🎉😊',cfg(mode='hybrid',model='m',emoji_auto=True,emoji_remove=True,timeout=.1),c,resolve)
        assert r['output']=='8日（火）😊' and r['status']==('timeout' if timeout else 'fallback')


def test_profile_validation():
    for kw in [{'emoji_auto':True},{'emoji_remove':'false'}]:
        with pytest.raises(ValueError): cfg(**kw)
    c=cfg(reading_enabled=False,mode='llm',emoji_remove=True,emoji_definitions='😊 喜び')
    assert not y.needs_llm(c)
    assert y.validate({'enabled':True,**y.profile_config(c)})==c

@pytest.mark.asyncio
@pytest.mark.parametrize('tools',[False,True])
async def test_realtime_only_tts_is_filtered(monkeypatch,tools,tmp_path):
    from test_realtime_vision import session
    from test_mcp import stream, registry, install_mocks
    monkeypatch.setattr('realtime.voice_body',lambda store,body,model:body)
    events=[]; speech=[]
    original='こんにちは！🎉'
    def upstream(req):
        if req.url.path.endswith('/audio/speech'):
            speech.append(json.loads(req.content)['input'])
            return httpx.Response(200,content=b'\x00\x00'*2400)
        return stream({'content':original})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as c:
        if tools:
            store,profile,_=registry(tmp_path); install_mocks(monkeypatch,[])
            s=session(events,c,profile,store)
        else: s=session(events,c)
        s.p['tts_rate']=24000
        s.yomi_config=cfg(emoji_remove=True)
        overrides={'output_modalities':['audio'],'instructions':'speak'}
        if tools: overrides.update(tools=[{'type':'function','name':'lookup','parameters':{'type':'object'}}],tool_choice='auto')
        await s.handle({'type':'response.create','response':overrides});await s.task
        assert events[-1]['response']['status']=='completed',events[-1]
        assert speech==['こんにちは！']
        assert events[-1]['response']['output'][0]['content'][0]['transcript']==original
        assert s.history[-1]['content']==original
        await s.close()


def test_automatic_preset_source():
    c=cfg(emoji_auto=True,emoji_remove=True,model='m',emoji_source='irodori',emoji_definitions='')
    assert c['emoji_definitions']==y.IRODORI_EMOJI
    assert len(y.emoji_definitions(c['emoji_definitions']))==39
    assert '😮‍💨' in y.conversion_prompt(c)
    assert y.clean_emoji('😊🎉',c)=='😊'
    assert y.validate({'enabled':True,**y.profile_config(c)})==c
    assert cfg()['emoji_source']=='irodori'


def test_legacy_custom_source_uses_builtin():
    c=cfg(emoji_definitions='😊 喜び',emoji_remove=True)
    assert c['emoji_source']=='irodori'
    assert y.clean_emoji('😊😲',c)=='😊😲'
    assert y.validate({'enabled':True,**y.profile_config(c)})==c
    assert cfg(emoji_source='irodori',emoji_definitions='😊 喜び')['emoji_definitions']==y.IRODORI_EMOJI
    assert cfg(emoji_source='custom',emoji_definitions='')==cfg()
