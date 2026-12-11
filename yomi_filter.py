"""Opt-in, bounded Japanese speech preprocessing; never modify conversation history."""
import asyncio
import json
import logging
import re
import time
import regex
from collections import Counter

LOG = logging.getLogger(__name__)
PROMPT = '音声合成用の読みを補正してください．意味・内容・語順を変えず，誤読しそうな部分だけ仮名にしてください．曜日の略記も展開してください．変換後の文章だけを出力し，説明や引用符は付けないでください．'


IRODORI_EMOJI = '👂 囁き，耳元の音\n😮\u200d💨 吐息，溜息，寝息\n⏸️ 間，沈黙\n🤭 笑い，くすくす笑い\n🥵 喘ぎ，うめき声，唸り声\n📢 エコー，リバーブ\n😏 からかうように，甘えるように\n🥺 声を震わせながら，自信のなさげに\n🌬️ 息切れ，荒い息遣い，呼吸音\n😮 息をのむ\n👅 舐める音，咀嚼音，水音\n💋 リップノイズ\n🫶 優しく\n😭 嗚咽，泣き声，悲しみ\n😱 悲鳴，叫び，絶叫\n😪 眠そうに，気だるげに\n⏩ 早口，急いで\n📞 電話越し，スピーカー越し\n🐢 ゆっくりと\n🥤 唾を飲み込む音\n🤧 咳，鼻をすする，くしゃみ，咳払い\n😒 舌打ち\n😰 慌てて，動揺，緊張，どもり\n😆 喜びながら\n😠 怒り，不満げに，拗ねながら\n😲 驚き，感嘆\n🥱 あくび\n😖 苦しげに\n😟 心配そうに\n🫣 恥ずかしそうに，照れながら\n🙄 呆れたように\n😊 楽しげに，嬉しそうに\n👌 相槌，頷く音\n🙏 懇願するように\n🥴 酔っ払って\n🎵 鼻歌\n🤐 口を塞がれて\n😌 安堵，満足げに\n🤔 疑問の声'
_GRAPHEMES = regex.compile(r'\X')
_EMOJI = regex.compile(r'\p{Emoji_Presentation}|\p{Extended_Pictographic}|\p{Regional_Indicator}|\u20e3|\ufe0f|\p{Emoji_Modifier}')


def emoji_key(cluster):
    return cluster.replace('\ufe0f', '')


def emoji_definitions(value):
    result = {}
    for line in value.splitlines():
        parts = line.strip().split(maxsplit=1)
        if not parts: continue
        token = parts[0]
        if not _GRAPHEMES.fullmatch(token) or not _EMOJI.search(token):
            raise ValueError('Each emoji definition must begin with one emoji')
        key = emoji_key(token)
        if key in result: raise ValueError('Duplicate emoji definition')
        result[key] = (token, parts[1] if len(parts)>1 else '')
    return result


SCOPED_TAGS = frozenset(('soft','whisper','slow','fast','forceful','emphasis','stress'))
TAG_TOKEN = re.compile(r'\[[^\[\]\r\n]*\]|</?[a-zA-Z][^<>\r\n]*>')
FREE_TAG = re.compile(r'[a-z][a-z ,\-]{0,119}')


def expression_auto(cfg):
    return cfg.get('emoji_auto', False) and cfg.get('expression_format','emoji') != 'none'


def tag_text(text):
    """Validate scoped tag balance and free-form syntax, return spoken text."""
    stack=[]
    def strip(m):
        token=m.group()
        if token.startswith('['):
            if not FREE_TAG.fullmatch(token[1:-1]): return token
        else:
            name=token.strip('<>/')
            if name not in SCOPED_TAGS: raise ValueError('Unknown scoped tag')
            if token.startswith('</'):
                if not stack or stack.pop()!=name: raise ValueError('Unbalanced scoped tag')
            else: stack.append(name)
        return ''
    spoken=TAG_TOKEN.sub(strip,text)
    if stack: raise ValueError('Unclosed scoped tag')
    return spoken


def clean_emoji(text, cfg):
    if not cfg.get('emoji_remove') and not cfg.get('emoji_auto'): return text
    allowed = emoji_definitions(cfg['emoji_definitions']) if cfg.get('expression_format','emoji') == 'emoji' else {}
    return ''.join(allowed[emoji_key(c)][0] if emoji_key(c) in allowed else c if not _EMOJI.search(c) or not cfg.get('emoji_remove') else '' for c in _GRAPHEMES.findall(text))


def needs_llm(cfg):
    return (cfg.get('reading_enabled',True) and cfg['mode'] != 'rule') or expression_auto(cfg)


def conversion_prompt(cfg):
    if cfg['reading_enabled'] and cfg['mode'] != 'rule': prompt = cfg['prompt']
    else: prompt = '原文の文字，意味，語順，句読点を維持し，読み方は変更しないでください．'
    fmt=cfg.get('expression_format','emoji')
    if fmt=='emoji' and cfg['emoji_remove'] and not expression_auto(cfg):
        prompt += '\n原文に含まれる許可済みの音声表現用絵文字はそのまま維持し，新しい絵文字は付与しないでください．'
    if expression_auto(cfg):
        intensity = {'low':'控えめに，明確な感情がある場合のみ','normal':'自然に，必要な場合のみ','high':'豊かに，ただし過剰にならないように'}[cfg['emoji_intensity']]
        if fmt=='tags':
            return prompt + ('\nIrodori-TTS v5用の音声表現タグを'+intensity+'付与してください．'
                '短い小文字の英語を角括弧で囲み，話し方のタグは発話の先頭や変化点，音のタグは必要な位置に置いてください．'
                '例：[cheerful, conversational]，[gentle, reassuring]，[calm, measured narration]，[brief pause]，[soft breathy chuckle]．'
                '範囲タグは soft, whisper, slow, fast, forceful, emphasis, stress の7種類だけを使用し，必ず閉じてください．'
                '例：<whisper>ここだけの話です．</whisper>．タグは短く自然にし，普通の説明には落ち着いた話し方を選んでください．'
                '原文の意味・語順を維持し，原文にない咳や悲鳴などをむやみに追加せず，新しい絵文字を生成しないでください．'
                '変換後のテキストのみを出力してください．')
        prompt += ('\n音声表現用の絵文字を'+intensity+'，表現する箇所の直前など適切な位置に追加してください．'
                   '既存の適切な許可絵文字は維持し，許可リスト外の絵文字を新たに生成しないでください．'
                   '説明文には無理に付与せず，原文にない咳，悲鳴，喘ぎ，あくびなどの音を勝手に追加しないでください．'
                   '以下は絵文字と意味の定義です．意味の説明は出力せず，変換後の文章のみを出力してください．\n'+cfg['emoji_definitions'])
    return prompt


def validate(data):
    if not isinstance(data, dict):
        raise ValueError('Invalid yomi settings')
    mode = data.get('mode', 'hybrid')
    effort = data.get('reasoning_effort', 'none')
    timeout = float(data.get('timeout', 2))
    if mode not in ('rule','llm','hybrid') or effort not in ('auto','none','low','medium','high') or not 0.1 <= timeout <= 120:
        raise ValueError('Invalid yomi mode, effort or timeout')
    result = dict(enabled=bool(data.get('enabled',False)), speech=bool(data.get('speech',True)), realtime=bool(data.get('realtime',True)), mode=mode, reasoning_effort=effort, timeout=timeout)
    for name, default, limit in [('model','',256),('path','/v1/audio/speech',512),('field','input',128),('prompt',PROMPT,8000),('dictionary','',8000)]:
        value = data.get(name, default)
        if not isinstance(value,str) or len(value)>limit: raise ValueError('Invalid yomi '+name)
        result[name]=value
    if not result['path'].startswith('/v1/') or '?' in result['path'] or '#' in result['path'] or not result['field']:
        raise ValueError('Invalid yomi endpoint or field')
    for flag, default in [('reading_enabled',True),('emoji_remove',False),('emoji_auto',False)]:
        value=data.get(flag,default)
        if not isinstance(value,bool): raise ValueError('Invalid yomi '+flag)
        result[flag]=value
    fmt=data.get('expression_format','emoji')
    if fmt not in ('none','emoji','tags'): raise ValueError('Invalid expression format')
    result['expression_format']=fmt
    # Legacy custom definitions are ignored; use the built-in Irodori set.
    definitions=IRODORI_EMOJI
    allowed=emoji_definitions(definitions)
    result['emoji_source']='irodori'
    result['emoji_definitions']=definitions
    intensity=data.get('emoji_intensity','normal')
    if intensity not in ('low','normal','high'): raise ValueError('Invalid emoji intensity')
    result['emoji_intensity']=intensity
    if expression_auto(result) and fmt=='emoji' and not allowed: raise ValueError('Select at least one allowed emoji')
    if result['enabled'] and needs_llm(result) and not result['model']: raise ValueError('Select a yomi LLM')
    return result


def profile_config(cfg):
    return {k:cfg[k] for k in ("mode","model","reasoning_effort","timeout","prompt","dictionary","reading_enabled","emoji_remove","emoji_auto","emoji_definitions","emoji_intensity","expression_format","emoji_source")}

def binding_config(cfg):
    return {k:cfg[k] for k in ("speech","realtime","path","field")}

def settings(key):
    try: return validate(json.loads((key or {}).get('yomi','{}')))
    except (ValueError,TypeError): return validate({})


def rules(text, cfg):
    days=dict(zip('月火水木金土日',['げつようび','かようび','すいようび','もくようび','きんようび','どようび','にちようび']))
    text=re.sub(r'(\d{1,2}日\s*)[（(]([月火水木金土日])[）)]',lambda m:m[1]+'（'+days[m[2]]+'）',text)
    pairs={}
    for line in cfg['dictionary'].splitlines():
        if '=' in line:
            a,b=line.split('=',1)
            if a.strip() and b.strip(): pairs[a.strip()]=b.strip()
    if pairs: text=re.sub('|'.join(re.escape(k) for k in sorted(pairs,key=len,reverse=True)),lambda m:pairs[m[0]],text)
    return text


async def convert(text,cfg,client,resolve):
    return (await convert_report(text,cfg,client,resolve))['output']


async def convert_report(text,cfg,client,resolve):
    started=time.monotonic()
    metrics=dict(first_reasoning_ms=None,first_content_ms=None,reasoning_chars=0,content_chars=0)
    def report(output,status,error=None):
        return dict(output=output,status=status,error=error,elapsed_ms=round((time.monotonic()-started)*1000,3),changed=output!=text,**metrics)
    if not cfg.get('enabled') or not text.strip(): return report(text,'skipped')
    fallback=clean_emoji(text,cfg)
    try:
        async with asyncio.timeout(cfg['timeout']):
            source=rules(text,cfg) if cfg.get('reading_enabled',True) and cfg['mode']!='llm' else text
            source=clean_emoji(source,cfg)
            if not source.strip(): return report(source,'success')
            if not needs_llm(cfg): return report(source,'success')
            url,model,headers=resolve(cfg['model'])
            body={'model':model,'stream':True,'messages':[{'role':'system','content':conversion_prompt(cfg)},{'role':'user','content':source}]}
            if cfg['reasoning_effort']!='auto': body['reasoning_effort']=cfg['reasoning_effort']
            chunks=[]; count=0; finished=False
            async with client.stream('POST',url+'/chat/completions',headers=headers,json=body) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith('data:'): continue
                    payload=line[5:].strip()
                    if payload=='[DONE]': break
                    for choice in json.loads(payload).get('choices',[]):
                        if choice.get('index',0)!=0: continue
                        delta=choice.get('delta',{})
                        if delta.get('tool_calls'): raise ValueError('Unexpected tool call')
                        reason=delta.get('reasoning_content') or delta.get('reasoning') or ''
                        if isinstance(reason,str) and reason:
                            if metrics['first_reasoning_ms'] is None: metrics['first_reasoning_ms']=round((time.monotonic()-started)*1000,3)
                            metrics['reasoning_chars']+=len(reason)
                        fragment=delta.get('content') or ''
                        if not isinstance(fragment,str): raise ValueError('Invalid content')
                        if fragment and metrics['first_content_ms'] is None: metrics['first_content_ms']=round((time.monotonic()-started)*1000,3)
                        metrics['content_chars']+=len(fragment)
                        count+=len(fragment)
                        if count>max(256,len(text)*8): raise ValueError('Output too long')
                        chunks.append(fragment)
                        if choice.get('finish_reason')=='stop': finished=True
                        elif choice.get('finish_reason') is not None: raise ValueError('Incomplete conversion')
            result=''.join(chunks).strip()
            if not finished or not result: raise ValueError('Incomplete conversion')
            tag_mode=expression_auto(cfg) and cfg.get('expression_format')=='tags'
            if tag_mode:
                spoken=tag_text(result)
                if not spoken.strip(): raise ValueError('Empty tagged speech')
                original_markup=Counter(TAG_TOKEN.findall(source))
                result_markup=Counter(TAG_TOKEN.findall(result))
                if original_markup-result_markup: raise ValueError('Original bracket or tag removed')
                if any(spoken.count(c)>tag_text(source).count(c) for c in '[]<>'):
                    raise ValueError('Unexpected bracket markup')
                # Reject newly generated malformed bracket markup, while preserving literal source notation.
                for token in TAG_TOKEN.findall(result):
                    if token.startswith('[') and not FREE_TAG.fullmatch(token[1:-1]) and token not in source:
                        raise ValueError('Invalid free-form tag')
            # In expression-only mode, reject changes to the non-emoji text.
            if not cfg['reading_enabled'] or cfg['mode']=='rule':
                def words(value): return ''.join(c for c in _GRAPHEMES.findall(value) if not _EMOJI.search(c))
                if words(tag_text(result) if tag_mode else result)!=words(tag_text(source) if tag_mode else source).strip(): raise ValueError('Unexpected text modification')
            if expression_auto(cfg) and not cfg['emoji_remove']:
                allowed=emoji_definitions(cfg['emoji_definitions']) if cfg.get('expression_format','emoji')=='emoji' else {}
                original=Counter(c for c in _GRAPHEMES.findall(source) if _EMOJI.search(c) and emoji_key(c) not in allowed)
                kept=[]
                for c in _GRAPHEMES.findall(result):
                    if _EMOJI.search(c) and emoji_key(c) not in allowed:
                        if not original[c]: continue
                        original[c]-=1
                    kept.append(c)
                result=''.join(kept)
            LOG.info('Yomi success %.3fs',time.monotonic()-started)
            return report(clean_emoji(result,cfg),'success')
    except asyncio.CancelledError: raise
    except Exception as exc:
        LOG.info('Yomi fallback %s %.3fs',type(exc).__name__,time.monotonic()-started)
        return report(fallback,'timeout' if isinstance(exc,TimeoutError) else 'fallback',type(exc).__name__)
