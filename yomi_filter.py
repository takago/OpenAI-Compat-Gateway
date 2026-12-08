"""Opt-in, bounded Japanese speech preprocessing; never modify conversation history."""
import asyncio
import json
import logging
import re
import time

LOG = logging.getLogger(__name__)
PROMPT = '音声合成用の読みを補正してください．意味・内容・語順を変えず，誤読しそうな部分だけ仮名にしてください．曜日の略記も展開してください．変換後の文章だけを出力し，説明や引用符は付けないでください．'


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
    if result['enabled'] and mode!='rule' and not result['model']: raise ValueError('Select a yomi LLM')
    return result


def profile_config(cfg):
    return {k:cfg[k] for k in ("mode","model","reasoning_effort","timeout","prompt","dictionary")}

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
    try:
        async with asyncio.timeout(cfg['timeout']):
            source=rules(text,cfg) if cfg['mode']!='llm' else text
            if cfg['mode']=='rule': return report(source,'success')
            url,model,headers=resolve(cfg['model'])
            body={'model':model,'stream':True,'messages':[{'role':'system','content':cfg['prompt']},{'role':'user','content':source}]}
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
            LOG.info('Yomi success %.3fs',time.monotonic()-started)
            return report(result,'success')
    except asyncio.CancelledError: raise
    except Exception as exc:
        LOG.info('Yomi fallback %s %.3fs',type(exc).__name__,time.monotonic()-started)
        return report(text,'timeout' if isinstance(exc,TimeoutError) else 'fallback',type(exc).__name__)
