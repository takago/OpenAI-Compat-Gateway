"""Local cascade Realtime engine. PCM16 mono 24 kHz; GA event subset."""
import yomi_filter
import asyncio, base64, binascii, copy, io, json, logging, os, re, time, uuid, wave
from fastapi import HTTPException, WebSocket, WebSocketDisconnect
import mcp_client
import realtime_tools
import builtin_tools

LOG = logging.getLogger('compat_gateway.realtime')

CAP = 'WS /v1/realtime'
REASONING_EFFORTS = ('auto', 'none', 'low', 'medium', 'high')

def split_speech_sentences(buffer):
    """Return complete sentences and keep the unfinished suffix verbatim."""
    sentences = []
    start = 0
    for match in re.finditer(r'[。．！？!?]+', buffer):
        end = match.end()
        sentences.append(buffer[start:end])
        start = end
    return sentences, buffer[start:]


def stored_effort(value):
    return value if value in REASONING_EFFORTS else 'auto'

def normalize_system_messages(messages):
    """Keep a single leading system message for strict chat templates."""
    instructions = [m['content'] for m in messages if m['role'] == 'system' and m.get('content')]
    remaining = [m for m in messages if m['role'] != 'system']
    if instructions:
        remaining.insert(0, {'role': 'system', 'content': '\n\n'.join(instructions)})
    return remaining


def llm_body(profile, model, messages):
    body = {'model': model, 'messages': ensure_user_message(normalize_system_messages(messages)), 'stream': True}
    effort = stored_effort(profile.get('reasoning_effort'))
    if effort != 'auto':
        body['reasoning_effort'] = effort
    return body

def ensure_user_message(messages):
    """Backend-only trigger for Realtime responses without a user turn."""
    if any(m.get('role') == 'user' for m in messages):
        return messages
    result = list(messages)
    # Preserve the leading system instructions and any assistant/tool pairs.
    index = 1 if result and result[0].get('role') == 'system' else 0
    trigger = {'role': 'user', 'content': 'Generate the requested response now, following the instructions. Do not imply that the user spoke or asked a question.'}
    result.insert(index, trigger)
    if len(result) > index + 1 and result[-1].get('role') == 'assistant' and not result[-1].get('tool_calls'):
        result.append(dict(trigger))
    return result


def message_structure(body):
    """Diagnostic metadata only: never log prompts or media payloads."""
    result = []
    for m in body.get('messages', []):
        c = m.get('content')
        item = {'role': m.get('role')}
        if isinstance(c, str): item['text_chars'] = len(c)
        elif isinstance(c, list): item['parts'] = [p.get('type') for p in c if isinstance(p, dict)]
        if m.get('tool_calls'): item['tool_calls'] = len(m['tool_calls'])
        result.append(item)
    return {'messages': result, 'tools': len(body.get('tools', [])), 'tool_choice': body.get('tool_choice'), 'stream': body.get('stream')}


def redact_upstream_detail(text):
    # Bound and redact common credential/media representations. Provider errors
    # may still contain excerpts of conversation text; operators can opt out.
    text = re.sub(r'(?i)data:[^\s,]+;base64,[A-Za-z0-9+/=_-]+', '[media redacted]', text)
    text = re.sub(r'(?i)bearer\s+[A-Za-z0-9._~+/=-]+', 'Bearer [redacted]', text)
    text = re.sub(r'(?i)sk-[A-Za-z0-9_-]{8,}', '[redacted]', text)
    text = re.sub(r'[A-Za-z0-9+/=_-]{100,}', '[long value redacted]', text)
    return text[:2000]


async def check_upstream(response, stage, body=None, response_id=None):
    if body is not None and LOG.isEnabledFor(logging.DEBUG):
        LOG.debug('Realtime upstream request structure response_id=%s %s', response_id, message_structure(body))
    if not response.is_error:
        response.raise_for_status()
        return
    detail = ''
    # Existing explicit opt-out is preserved. LLM error diagnostics are on by
    # default; STT/TTS error bodies remain opt-in.
    enabled = os.getenv('REALTIME_LOG_UPSTREAM_ERRORS', '1' if stage == 'LLM' else '0').lower() in ('1', 'true', 'yes')
    if enabled or stage == 'LLM':
        try:
            raw = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=1024):
                raw.extend(chunk[:4096-len(raw)])
                if len(raw) >= 4096: break
            detail = redact_upstream_detail(bytes(raw).decode('utf-8', errors='replace'))
        except Exception:
            detail = '[error body unavailable]'
    LOG.warning('Realtime upstream %s HTTP %s response_id=%s%s', stage, response.status_code, response_id,
                ' detail='+repr(detail) if enabled and detail else '')
    if body is not None:
        LOG.warning('Realtime upstream request structure response_id=%s %s', response_id, message_structure(body))
    try:
        response.raise_for_status()
    except Exception as exc:
        if stage == 'LLM':
            exc.realtime_upstream_error = f'Upstream LLM HTTP {response.status_code}' + (': '+detail if detail else '')
        raise


def response_failure(exc, fallback):
    # asyncio.TaskGroup wraps worker exceptions in ExceptionGroup.
    if isinstance(exc, realtime_tools.MCPUnavailable): return str(exc)
    detail = getattr(exc, 'realtime_upstream_error', None)
    if detail: return detail
    for child in getattr(exc, 'exceptions', ()):
        result = response_failure(child, None)
        if result: return result
    return fallback


def uid(prefix): return prefix+'_'+uuid.uuid4().hex

def profiles(store, kind):
    with store.db() as db:
        rows = [json.loads(r[0]) for r in db.execute('SELECT data FROM audio_profiles WHERE kind=? ORDER BY id',(kind,))]
    if kind == 'realtime':
        for row in rows:
            if 'web_fetch' in row.get('builtin_tools',[]):
                row['builtin_tools']=[n for n in row['builtin_tools'] if n!='web_fetch']
            row['reasoning_effort'] = stored_effort(row.get('reasoning_effort'))
    return rows

def get_profile(store, kind, name):
    return next((p for p in profiles(store,kind) if p['id']==name),None)

def model_for(store, name, endpoint):
    m=next((m for m in store.models() if m['public_id']==name and m['published'] and m['seen'] and m['backend_enabled'] and endpoint in json.loads(m['endpoints'])),None)
    if not m: raise HTTPException(400,'Unavailable model: '+str(name))
    return m

def voice_body(store, body, model):
    p=get_profile(store,'voice',body.get('voice'))
    if not p: return body
    if p['tts']!=model: raise HTTPException(400,'Voice is not available for this TTS model')
    return {**p['extra'],**body,'voice':p['upstream_voice']}

def validate_profile(store, kind, p):
    if not isinstance(p,dict): raise HTTPException(400,'Expected object')
    import re
    if not isinstance(p.get('id'),str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}',p['id']): raise HTTPException(400,'Invalid profile ID')
    if kind=='voice':
        model_for(store,p.get('tts'),'POST /v1/audio/speech')
        if not isinstance(p.get('upstream_voice'),str) or not p['upstream_voice']: raise HTTPException(400,'Specify backend voice')
        extra=p.get('extra',{})
        if not isinstance(extra,dict) or set(extra)&{'model','voice','input','response_format','stream','stream_format'}: raise HTTPException(400,'Invalid extra parameters')
        return dict(id=p['id'],tts=p['tts'],upstream_voice=p['upstream_voice'],extra=extra)
    if kind!='realtime': raise HTTPException(404,'Unknown profile type')
    if any(m['public_id']==p['id'] for m in store.models()): raise HTTPException(409,'Model ID already exists')
    model_for(store,p.get('stt'),'POST /v1/audio/transcriptions')
    for name,ep in [('llm','POST /v1/chat/completions'),('tts','POST /v1/audio/speech')]:
        if p.get(name): model_for(store,p[name],ep)
    if bool(p.get('llm'))!=bool(p.get('tts')): raise HTTPException(400,'Specify both LLM and TTS, or neither for transcription')
    voice=p.get('voice','')
    if p.get('tts') and not voice: raise HTTPException(400,'Default voice required')
    vp=get_profile(store,'voice',voice)
    if vp and vp['tts']!=p.get('tts'): raise HTTPException(400,'Voice/TTS mismatch')
    try:
        threshold=float(p.get('threshold',.5)); silence=int(p.get('silence_ms',400)); prefix=int(p.get('prefix_ms',300)); speech_start=int(p.get('speech_start_ms',160)); rate=int(p.get('tts_rate',24000))
        if not 0<threshold<1 or not 100<=silence<=3000 or not 0<=prefix<=1000 or not 32<=speech_start<=1000 or not 8000<=rate<=48000: raise ValueError()
    except (ValueError,TypeError): raise HTTPException(400,'Invalid audio settings')
    effort=p.get('reasoning_effort','auto')
    if effort == '': effort = 'auto'
    if effort not in REASONING_EFFORTS: raise HTTPException(400,'Invalid reasoning effort')
    mcp_servers=p.get('mcp_servers',[])
    if not isinstance(mcp_servers,list) or any(not isinstance(x,str) for x in mcp_servers) or len(mcp_servers)>16 or len(set(mcp_servers))!=len(mcp_servers): raise HTTPException(400,'Invalid MCP server list')
    if mcp_servers and not p.get('llm'): raise HTTPException(400,'MCP requires an LLM')
    if set(mcp_servers)-{s['id'] for s in mcp_client.public_servers(store)}: raise HTTPException(400,'Unknown MCP server')
    selected=p.get('builtin_tools',[])
    if not isinstance(selected,list) or any(not isinstance(x,str) or x not in builtin_tools.TOOLS for x in selected) or len(set(selected))!=len(selected): raise HTTPException(400,'Invalid built-in tool list')
    if selected and not p.get('llm'): raise HTTPException(400,'Tools require an LLM')
    vision_enabled=p.get('vision_enabled',False)
    if not isinstance(vision_enabled,bool) or (vision_enabled and not p.get('llm')): raise HTTPException(400,'Invalid vision setting; vision requires an LLM')
    audio_enabled=p.get('audio_enabled',False)
    if not isinstance(audio_enabled,bool) or (audio_enabled and not p.get('llm')): raise HTTPException(400,'Invalid audio input setting; direct audio requires an LLM')
    limits={}
    for name,default,maximum in [('vision_image_mib',5,10),('vision_max_images',32,64),('vision_total_mib',32,64)]:
        value=p.get(name,default)
        if isinstance(value,bool) or not isinstance(value,int) or not 1<=value<=maximum: raise HTTPException(400,'Invalid vision limit: '+name)
        limits[name]=value
    language=p.get('stt_language','')
    if not isinstance(language,str) or (language and not re.fullmatch(r'[a-z]{2}',language)): raise HTTPException(400,'Invalid STT language (use ISO 639-1 or empty)')
    return dict(stt_language=language,audio_enabled=audio_enabled,vision_enabled=vision_enabled,**limits,builtin_tools=selected,mcp_servers=mcp_servers,reasoning_effort=effort,id=p['id'],stt=p['stt'],llm=p.get('llm',''),tts=p.get('tts',''),voice=voice,threshold=threshold,silence_ms=silence,prefix_ms=prefix,speech_start_ms=speech_start,tts_rate=rate)

class Silero:
    """Per-session recurrent state; shared ONNX runtime session, CPU only."""
    _runtime=None
    def __init__(self):
        import numpy as np
        import onnxruntime as ort
        if Silero._runtime is None:
            path=os.environ.get('GATEWAY_VAD_MODEL','/opt/openai-compat-gateway/silero_vad.onnx')
            opts=ort.SessionOptions(); opts.intra_op_num_threads=1; opts.inter_op_num_threads=1
            Silero._runtime=ort.InferenceSession(path,sess_options=opts,providers=['CPUExecutionProvider'])
        self.np=np; self.state=np.zeros((2,1,128),np.float32); self.context=np.zeros((1,64),np.float32)
    def probability(self, pcm):
        np=self.np
        # 768 samples at 24 kHz -> 512 samples at 16 kHz, linear interpolation.
        x=np.frombuffer(pcm,dtype='<i2').astype(np.float32)/32768
        x=np.interp(np.arange(512)*1.5,np.arange(768),x).astype(np.float32)[None,:]
        x=np.concatenate((self.context,x),axis=1)
        out,self.state=self._runtime.run(None,{'input':x,'state':self.state,'sr':np.array(16000,dtype=np.int64)})
        self.context=x[:,-64:]; return float(out.item())

def wav_bytes(pcm):
    f=io.BytesIO()
    with wave.open(f,'wb') as w: w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(pcm)
    return f.getvalue()

def pcm24(raw, rate):
    if len(raw)%2: raise ValueError('Odd-length PCM')
    if rate==24000:return raw
    import numpy as np
    x=np.frombuffer(raw,dtype='<i2'); n=round(len(x)*24000/rate)
    if not len(x):return b''
    return np.interp(np.arange(n)*rate/24000,np.arange(len(x)),x).astype('<i2').tobytes()

def merge(a,b):
    for k,v in b.items():
        if isinstance(v,dict) and isinstance(a.get(k),dict): merge(a[k],v)
        else: a[k]=v

def tool_settings(config):
    tools=config.get('tools',[])
    if not isinstance(tools,list): raise ValueError('tools must be an array')
    names=set(); converted=[]
    for tool in tools:
        if isinstance(tool,dict) and tool.get('type')=='mcp': continue
        if not isinstance(tool,dict) or tool.get('type')!='function': raise ValueError('Only function and MCP tools are supported')
        name=tool.get('name')
        if not isinstance(name,str) or not name or name in names: raise ValueError('Invalid or duplicate function name')
        names.add(name)
        converted.append({'type':'function','function':{k:tool[k] for k in ('name','description','parameters','strict') if k in tool}})
    choice=config.get('tool_choice','auto')
    if isinstance(choice,dict):
        if choice.get('type')=='mcp':
            if not isinstance(choice.get('server_label'),str) or not choice['server_label'] or (choice.get('name') is not None and not isinstance(choice['name'],str)): raise ValueError('Invalid MCP tool choice')
            if not config.get('_profile_mcp'): raise ValueError('No MCP tools registered')
        else:
            if choice.get('type')!='function' or choice.get('name') not in names: raise ValueError('Unknown selected function')
            choice={'type':'function','function':{'name':choice['name']}}
    elif choice not in ('auto','none','required'): raise ValueError('Invalid tool_choice')
    if not tools and choice not in ('auto','none') and not config.get('_profile_mcp'): raise ValueError('No tools registered')
    return converted,choice


def image_part(part, profile):
    if not profile.get('vision_enabled',False) or not profile.get('llm'):
        raise ValueError('Image input is disabled for this Realtime profile')
    url=part.get('image_url'); detail=part.get('detail')
    if detail not in (None,'auto','low','high'): raise ValueError('Invalid input_image detail')
    if not isinstance(url,str): raise ValueError('input_image requires a JPEG or PNG base64 data URL')
    prefix,sep,encoded=url.partition(',')
    if not sep or prefix not in ('data:image/jpeg;base64','data:image/png;base64'):
        raise ValueError('input_image requires a JPEG or PNG base64 data URL')
    limit=profile.get('vision_image_mib',5)*1024*1024
    if len(encoded)>4*((limit+2)//3): raise ValueError('Image exceeds per-image size limit')
    try: raw=base64.b64decode(encoded,validate=True)
    except (ValueError,binascii.Error): raise ValueError('Invalid input_image base64') from None
    if len(raw)>limit: raise ValueError('Image exceeds per-image size limit')
    if not (raw.startswith(b'\x89PNG\r\n\x1a\n') if prefix.startswith('data:image/png') else raw.startswith(b'\xff\xd8\xff')):
        raise ValueError('Image data does not match JPEG/PNG MIME type')
    image={'url':url}
    if detail is not None: image['detail']=detail
    return {'type':'image_url','image_url':image},len(raw)


MAX_ITEM_AUDIO_BYTES = 48000 * 120

MAX_SESSION_AUDIO_BYTES = 32 * 1024 * 1024

def uploaded_audio_parts(item):
    """Validate raw PCM without invoking STT."""
    result=[]; total=0
    for index, part in enumerate(item.get('content') or []):
        if not isinstance(part,dict) or part.get('type')!='input_audio': continue
        if item.get('role')!='user': raise ValueError('input_audio is only supported for user messages')
        encoded=part.get('audio')
        if not isinstance(encoded,str) or len(encoded)>4*((MAX_ITEM_AUDIO_BYTES+2)//3):
            raise ValueError('Invalid input_audio or audio duration exceeds 120 seconds')
        try: raw=base64.b64decode(encoded,validate=True)
        except (ValueError,binascii.Error): raise ValueError('Invalid input_audio base64') from None
        total+=len(raw)
        if len(raw)<4800 or len(raw)%2 or total>MAX_ITEM_AUDIO_BYTES:
            raise ValueError('Invalid input_audio PCM (100 ms minimum, 120 seconds per item maximum)')
        result.append((index,raw))
    return result


def message_entry(item, profile, history):
    role=item.get('role'); content=item.get('content')
    if role not in ('user','assistant','system'): raise ValueError('Unsupported message role')
    if not isinstance(content,list) or not content: raise ValueError('Invalid conversation item: empty or invalid content')
    parts=[]; sizes=[]; audio_sizes=[]
    uploads=dict(uploaded_audio_parts(item))
    if uploads and (not profile.get('audio_enabled',False) or not profile.get('llm')): raise ValueError('Direct audio input is disabled for this Realtime profile')
    if sum(h.get('_audio_bytes',0) for h in history)+sum(map(len,uploads.values()))>MAX_SESSION_AUDIO_BYTES: raise ValueError('Session audio capacity exceeded; delete an audio item first')
    for index,part in enumerate(content):
        if not isinstance(part,dict): raise ValueError('Invalid conversation content part')
        kind=part.get('type')
        if kind in ('input_text','output_text','text') or (kind is None and 'text' in part):
            text=part.get('text')
            if not isinstance(text,str): raise ValueError('Invalid text content')
            parts.append({'type':'text','text':text})
        elif kind=='input_image':
            if role!='user': raise ValueError('input_image is only supported for user messages')
            image,size=image_part(part,profile); parts.append(image); sizes.append(size)
            if len(sizes)>profile.get('vision_max_images',32) or sum(sizes)>profile.get('vision_total_mib',32)*1024*1024:
                raise ValueError('Session image capacity exceeded')
        elif kind=='input_audio':
            raw=uploads[index]; audio_sizes.append(len(raw))
            parts.append({'type':'input_audio','input_audio':{'data':base64.b64encode(wav_bytes(raw)).decode('ascii'),'format':'wav'}})
        else:
            raise ValueError('Unsupported conversation content type: '+(kind if isinstance(kind,str) and re.fullmatch(r'[a-z_]{1,64}',kind) else 'unknown'))
    if sizes:
        old=[n for h in history for n in h.get('_image_sizes',[])]
        if len(old)+len(sizes)>profile.get('vision_max_images',32) or sum(old)+sum(sizes)>profile.get('vision_total_mib',32)*1024*1024:
            raise ValueError('Session image capacity exceeded; delete an image item first')
    if sizes or audio_sizes:
        return {'id':item['id'],'role':role,'content':parts,'_image_sizes':sizes,'_audio_bytes':sum(audio_sizes),'_uploaded_audio':bool(audio_sizes)}
    text=''.join(p['text'] for p in parts)
    if not text: raise ValueError('Invalid conversation item: empty text')
    return {'id':item['id'],'role':role,'content':text}


def merge_vision_users(messages):
    # Preserve text-only requests and tool boundaries. Merge only adjacent user
    # messages in a run containing multimodal content, without mutating session history.
    result=[]; i=0
    while i<len(messages):
        j=i+1
        if messages[i]['role']=='user':
            while j<len(messages) and messages[j]['role']=='user': j+=1
        run=messages[i:j]
        if len(run)>1 and any(isinstance(m.get('content'),list) for m in run):
            parts=[]
            for m in run:
                c=m['content']; parts.extend(c if isinstance(c,list) else [{'type':'text','text':c}])
            result.append({'role':'user','content':parts})
        else: result.extend(run)
        i=j
    return result


def chat_messages(history):
    results={item.get('tool_call_id') for item in history if item['role']=='tool'}
    valid=set(); messages=[]
    for item in history:
        if item.get('_pending_asr'): continue
        msg={k:v for k,v in item.items() if k in ('role','content','tool_calls','tool_call_id')}
        if 'tool_calls' in msg:
            msg['tool_calls']=[c for c in msg['tool_calls'] if c['id'] in results]
            valid.update(c['id'] for c in msg['tool_calls'])
            if not msg['tool_calls']:
                del msg['tool_calls']
                if not msg.get('content'):continue
        if msg['role']=='tool' and msg.get('tool_call_id') not in valid:continue
        if item.get('_truncated_audio') and not msg.get('tool_calls'):continue
        messages.append(msg)
    return merge_vision_users(messages)


def response_input(items, profile, history):
    """Build a private request context without adding items to the conversation."""
    if not isinstance(items,list) or len(items)>100: raise ValueError('Invalid response.input array')
    result=[]
    for obj in items:
        if not isinstance(obj,dict): raise ValueError('Invalid response input item')
        item=copy.deepcopy(obj); kind=item.get('type')
        if kind=='item_reference':
            entry=next((h for h in history if h['id']==item.get('id') and not h.get('_pending_asr')),None)
            if entry is None: raise ValueError('Unknown response input item reference')
            entry=copy.deepcopy(entry)
        elif kind=='message':
            item['id']=item.get('id') or uid('item')
            if item.get('role')=='developer': item['role']='system'
            entry=message_entry(item,profile,result)
        elif kind=='function_call':
            if not all(isinstance(item.get(k),str) and item[k] for k in ('call_id','name')) or not isinstance(item.get('arguments'),str): raise ValueError('Invalid function call input')
            entry={'id':item.get('id') or uid('item'),'role':'assistant','content':None,'tool_calls':[{'id':item['call_id'],'type':'function','function':{'name':item['name'],'arguments':item['arguments']}}]}
        elif kind=='function_call_output':
            if not isinstance(item.get('call_id'),str) or not isinstance(item.get('output'),str): raise ValueError('Invalid function output input')
            entry={'id':item.get('id') or uid('item'),'role':'tool','tool_call_id':item['call_id'],'content':item['output']}
        else: raise ValueError('Unsupported response input item type')
        if any(h['id']==entry['id'] for h in result): raise ValueError('Duplicate response input item ID')
        result.append(entry)
        sizes=[n for h in result for n in h.get('_image_sizes',[])]
        if len(sizes)>profile.get('vision_max_images',32) or sum(sizes)>profile.get('vision_total_mib',32)*1024*1024 or sum(h.get('_audio_bytes',0) for h in result)>MAX_SESSION_AUDIO_BYTES: raise ValueError('Response input capacity exceeded')
    return result


class ToolCallStream:
    """Translate upstream argument fragments to stable Realtime output items."""
    def __init__(self, session, rid, output, tools, mapping=None):
        self.session=session; self.rid=rid; self.output=output
        self.names={t['function']['name'] for t in tools}; self.mapping=mapping or {}
        self.calls={}; self.ids={c['id'] for h in session.history for c in h.get('tool_calls',[])}

    async def feed(self, tc):
        idx=tc.get('index',0); fn=tc.get('function') or {}
        if idx not in self.calls:
            if self.mapping and len(self.calls)>=16: raise ValueError('Too many tool calls')
            cid=tc.get('id') or uid('call')
            if cid in self.ids or self.session.parent is not None: cid=uid('call')
            self.ids.add(cid)
            self.calls[idx]={'alias':'','cid':cid,'fragments':[], 'arguments':'', 'item':None,'oi':None,'done':False,'running':False}
        c=self.calls[idx]
        name=fn.get('name') or ''; arg=fn.get('arguments') or ''
        if name:
            if c['item'] is not None: raise ValueError('Tool name changed after announcement')
            c['alias']+=name
        if arg:
            c['arguments']+=arg; c['fragments'].append(arg)
            if self.mapping and len(c['arguments'].encode())>65536: raise ValueError('Tool arguments too large')
        # A registered exact match is safe only if it cannot be a prefix of another name.
        alias=c['alias']
        if c['item'] is None and alias in self.names and not any(n!=alias and n.startswith(alias) for n in self.names):
            await self.announce(c)
        if c['item'] is not None: await self.flush(c)

    def fields(self,c):
        return {'response_id':self.rid,'item_id':c['item']['id'],'output_index':c['oi']}

    async def announce(self,c):
        alias=c['alias']
        if alias not in self.names: raise ValueError('Unregistered or incomplete tool name')
        obj={'id':uid('item'),'type':'function_call','status':'in_progress','call_id':c['cid'],'name':alias,'arguments':''}
        if alias in self.mapping:
            server,name,_=self.mapping[alias]
            obj.update(type='mcp_call',server_label=server['id'],name=name); obj.pop('call_id')
        oi=len(self.output)
        await self.session.event('response.output_item.added',response_id=self.rid,output_index=oi,item=copy.deepcopy(obj))
        c.update(item=obj,oi=oi); self.output.append(obj)

    async def flush(self,c):
        obj=c['item']; fields=self.fields(c); kind=obj['type']
        if kind=='function_call': fields['call_id']=c['cid']
        while c['fragments']:
            fragment=c['fragments'][0]
            await self.session.event('response.'+kind+'_arguments.delta',**fields,delta=fragment)
            obj['arguments']+=fragment; c['fragments'].pop(0)

    async def finish(self,c):
        if c['done']: return
        if c['item'] is None: await self.announce(c)
        await self.flush(c)
        obj=c['item']; fields=self.fields(c); kind=obj['type']
        if kind=='function_call': fields.update(call_id=c['cid'],name=c['alias'])
        await self.session.event('response.'+kind+'_arguments.done',**fields,arguments=obj['arguments'])
        c['done']=True

    async def seal(self):
        for c in self.calls.values():
            if c['item'] is None: await self.announce(c)
            await self.flush(c)

    async def finish_all(self):
        for c in self.calls.values():
            await self.finish(c)

    async def abort(self):
        # Unknown/ambiguous names never become public function items on interruption.
        for c in self.calls.values():
            if c['item'] is None: continue
            await self.finish(c)
            if c['running']:
                await self.session.event('response.mcp_call.failed',response_id=self.rid,item_id=c['item']['id'],output_index=c['oi'])
                c['running']=False


class Session:
    def __init__(self, app, store, upstream_key, p, send, vad_factory=Silero):
        self.app=app; self.store=store; self.upstream_key=upstream_key; self.p=p; self.send=send; self.vad_factory=vad_factory
        self.vad=None; self.pending=bytearray(); self.buffer=bytearray(); self.active=False; self.voiced=0; self.quiet=0; self.clock=0; self.start=0; self.item=None
        self.mcp_call_ids=set(); self.pending_client_calls=set(); self.mcp_authorize=lambda: True; self.stt_authorize=lambda model: False; self.task=None; self.asr_task=None; self.history=[]; self.voice_locked=False; self.response=None; self.lock=asyncio.Lock(); self.transition=asyncio.Lock(); self.closed=False; self.turn=0; self.finishing=False; self.debug=os.getenv("REALTIME_DEBUG", "").lower() in ("1","true","yes")
        self.asr_items={}; self.asr_jobs=set(); self.asr_lock=asyncio.Lock(); self.speech_epoch=0; self.response_asr_wait=None
        self.independent={}; self.cancel_reason='client_cancelled'; self.active_response_id=None; self.audio_items={}; self.parent=None; self.conversation_id=uid('conv')
        self.config={'id':uid('sess'),'object':'realtime.session','type':'realtime' if p['llm'] else 'transcription','model':p['id'],'instructions':'','output_modalities':['audio'],'audio':{'input':{'format':{'type':'audio/pcm','rate':24000},'transcription':{'model':p['stt'],**({'language':p['stt_language']} if p.get('stt_language') else {})},'turn_detection':{'type':'server_vad','threshold':p['threshold'],'silence_duration_ms':p['silence_ms'],'prefix_padding_ms':p['prefix_ms'],'create_response':bool(p['llm']),'interrupt_response':True}},'output':{'format':{'type':'audio/pcm','rate':24000},'voice':p['voice']}}}
        if not p['llm']: self.config.pop('output_modalities'); self.config.pop('instructions'); self.config['audio'].pop('output')
    def trace(self, direction, kind, data=None):
        if not self.debug or kind in ('input_audio_buffer.append','response.output_audio.delta','response.output_audio_transcript.delta','response.output_text.delta','response.function_call_arguments.delta','response.mcp_call_arguments.delta'): return
        data=data or {}; ids={k:data[k] for k in ('response_id','item_id','output_index','content_index','previous_item_id','duration_ms','probability','transcript_chars','interrupt') if k in data and isinstance(data[k],(str,int,float,type(None)))}
        for k in ('response','item'):
            obj=data.get(k)
            if isinstance(obj,dict): ids[k]={f:obj[f] for f in ('id','type','status') if f in obj and isinstance(obj[f],str)}
        LOG.info('Realtime %s %s %s %s',self.config['id'],direction,kind,ids)
    async def event(self,kind,**data):
        if self.parent is not None and kind in ('conversation.item.added','conversation.item.done'): return
        async with self.lock:
            await self.send({'type':kind,'event_id':uid('event'),**data})
            self.trace('TX',kind,data)
    async def error(self,message,event_id=None): await self.event('error',error={'type':'invalid_request_error','code':'invalid_request','message':str(message)[:300],'event_id':event_id})
    async def response_error(self,message,event_id=None):
        await self.event('error',error={'type':'server_error','code':'server_error','message':str(message)[:2200],'event_id':event_id})
    def validate_tools(self,cfg):
        tools,choice=tool_settings({**cfg,'_profile_mcp':bool(self.p.get('mcp_servers') or self.p.get('builtin_tools')) and not cfg.get('_disable_server_tools')})
        if self.p.get('mcp_servers') or any(isinstance(t,dict) and t.get('type')=='mcp' for t in cfg.get('tools',[])):
            realtime_tools.configured_servers(self.store,self.p,cfg)
        return tools,choice
    def speech_start_ms(self, turn_detection):
        """Resolve the internal onset duration or the temporary legacy override."""
        return int(turn_detection.get('speech_start_ms', self.p.get('speech_start_ms', 160)))

    @staticmethod
    def legacy_interruption(turn_detection):
        """Only explicitly legacy clients defer interruption until STT completes."""
        return (turn_detection is not None
                and 'speech_start_ms' in turn_detection
                and turn_detection.get('interrupt_response', True))

    def reserve_asr_barrier(self, response_id):
        """Claim pending automatic turns and snapshot their completion events."""
        pending = list(self.asr_items.values())
        for item in pending:
            item['explicit_response'] = True
        self.turn += 1  # invalidate older automatic response scheduling
        self.response_asr_wait = (response_id, tuple(item['finished'] for item in pending)) if pending else None

    async def begin(self): await self.event('session.created',session=self.config)
    async def _cancel_locked(self,reason='client_cancelled'):
        task=self.task
        if task and not task.done():
            self.trace('STATE','cancel')
            if not self.finishing:
                self.cancel_reason=reason; task.cancel()
            await asyncio.shield(asyncio.gather(task,return_exceptions=True))
        self.task=None; self.response_asr_wait=None
    async def cancel(self,reason='client_cancelled'):
        async with self.transition: await self._cancel_locked(reason)
    async def start_response(self,cfg=None,turn=None,interrupt=True,wait_for_asr=False):
        while True:
            async with self.transition:
                if self.closed or (turn is not None and turn!=self.turn): return
                if turn is None and self.task and not self.task.done():
                    raise ValueError('A response is already active in the default conversation')
                if not interrupt and self.task and not self.task.done():
                    previous=self.task
                    self.trace('STATE','waiting_for_previous_response')
                else:
                    await self._cancel_locked('turn_detected' if turn is not None else 'client_cancelled')
                    if self.closed or (turn is not None and turn!=self.turn): return
                    cfg=copy.deepcopy(cfg or self.config); self.cancel_reason='client_cancelled'; self.active_response_id=uid('resp'); cfg['_response_id']=self.active_response_id
                    if wait_for_asr:
                        # Reserve the response before returning to the socket receive loop.
                        # Only wait for audio committed before this request; later audio
                        # remains a separate turn. An explicit request owns these items'
                        # auto-response scheduling, even if the request is cancelled.
                        self.reserve_asr_barrier(self.active_response_id)
                    self.task=asyncio.create_task(self.respond(cfg))
                    await asyncio.sleep(0)
                    return
            await asyncio.shield(asyncio.gather(previous,return_exceptions=True))
    async def wait_response_asr(self,rid):
        # Wait inside the response lifecycle, after response.created, never in
        # handle(). Cancelling the response must not cancel transcription.
        waiting=self.response_asr_wait
        if self.parent is not None or waiting is None or waiting[0]!=rid: return
        try:
            for finished in waiting[1]: await finished.wait()
            if self.closed: raise asyncio.CancelledError
        finally:
            if self.response_asr_wait is waiting: self.response_asr_wait=None
    async def start_independent(self,cfg):
        # Separate mutable state; only transport, backend clients and authorization are shared.
        if len(self.independent)>=4: raise ValueError('Too many independent responses')
        child=copy.copy(self); child.parent=self; child.history=copy.deepcopy(cfg.pop('_input_history',self.history))
        child.pending_client_calls=set(); child.mcp_call_ids=set(); child.audio_items={}; child.independent={}; child.finishing=False; child.task=None; child.response_asr_wait=None; child.cancel_reason='client_cancelled'
        child.active_response_id=rid=cfg.get('_response_id') or uid('resp'); cfg['_response_id']=rid
        async def run():
            try: await child.respond(cfg)
            finally: self.independent.pop(rid,None)
        task=asyncio.create_task(run()); child.task=task; self.independent[rid]=child
        task.add_done_callback(lambda _: self.independent.pop(rid,None))
        await asyncio.sleep(0)
    async def cancel_response(self,rid=None):
        if rid is not None and rid in self.independent:
            child=self.independent[rid]
            if not child.finishing: child.task.cancel()
            await asyncio.gather(child.task,return_exceptions=True); return
        async with self.transition:
            if rid is not None and rid!=self.active_response_id: raise ValueError('Unknown active response ID')
            if not self.task or self.task.done(): raise ValueError('No active response to cancel')
            await self._cancel_locked()
    def response_messages(self,cfg):
        if '_input_history' not in cfg: return chat_messages(self.history)
        # Custom input replaces context, not the actual conversation. Include new tool rounds.
        return chat_messages(cfg['_input_history']+[h for h in self.history if h['id'] not in cfg['_initial_ids'] and h['role'] in ('assistant','tool')])
    def record_audio(self,iid,rid):
        self.audio_items[iid]={'response_id':rid,'bytes':0,'truncated':False}
    def retain_audio(self,iid,spoken):
        if iid not in self.audio_items: return
        a=self.audio_items[iid]
        if not any(h['id']==iid for h in self.history):
            # A tool-bearing message stores its text on the tool-call history entry.
            linked=any(h.get('_audio_item_id')==iid for h in self.history)
            omit=a['truncated'] or linked or not a['bytes'] or not spoken
            self.history.append({'id':iid,'role':'assistant','content':None if omit else spoken,'_truncated_audio':omit})
    async def close(self):
        self.closed=True
        jobs=list(self.asr_jobs)
        for job in jobs: job.cancel()
        await asyncio.gather(*jobs,return_exceptions=True)
        self.asr_items.clear()
        self.history=[h for h in self.history if not h.get('_pending_asr')]
        await self.cancel()
        children=list(self.independent.values())
        for child in children:
            child.closed=True; child.task.cancel()
        await asyncio.gather(*(c.task for c in children),return_exceptions=True)
        self.trace('STATE','closed')
    async def handle(self,e):
        try:
            t=e['type']; self.trace('RX',t,e)
            if t=='session.update':
                update=e['session']
                if not isinstance(update,dict) or any(k.startswith('_') for k in update) or set(update)&{'conversation','input','metadata'}: raise ValueError('Invalid session parameters')
                new=copy.deepcopy(self.config); merge(new,update)
                if new['model']!=self.config['model'] or new['type']!=self.config['type']: raise ValueError('Model/session type cannot change')
                for side in new['audio'].values():
                    if side.get('format')!={'type':'audio/pcm','rate':24000}: raise ValueError('Only 24 kHz mono PCM is supported')
                if self.p['llm']:
                    voice=new['audio']['output']['voice']; old=self.config['audio']['output']['voice']
                    if self.voice_locked and voice!=old: raise ValueError('Voice cannot change after audio output')
                    voice_body(self.store,{'voice':voice},self.p['tts'])
                    if new['output_modalities'] not in (['audio'],['text']): raise ValueError('Unsupported output_modalities')
                tr=new['audio']['input'].get('transcription')
                if tr is not None and not isinstance(tr,dict): raise ValueError('Invalid transcription settings')
                if tr is None and not self.p['llm']: raise ValueError('Transcription cannot be disabled in a transcription-only session')
                if isinstance(tr,dict):
                    unsupported=set(tr)-{'model','language','prompt'}
                    if unsupported: raise ValueError('Unsupported transcription settings: '+', '.join(sorted(unsupported)))
                    if tr.get('prompt') is not None and not isinstance(tr['prompt'],str): raise ValueError('Invalid transcription prompt')
                    tr.setdefault('model',self.p['stt'])
                    self.validate_stt_model(tr['model'])
                if isinstance(tr,dict) and 'language' in tr:
                    lang=tr['language']
                    if lang is None or lang=='': tr.pop('language')
                    elif not isinstance(lang,str) or not re.fullmatch(r'[a-z]{2}',lang): raise ValueError('Invalid STT language (use ISO 639-1 or empty)')
                td=new['audio']['input'].get('turn_detection')
                if td is not None:
                    if not isinstance(td,dict) or td.get('type')!='server_vad': raise ValueError('Only server_vad or null is supported')
                    if any(type(td[k]) is not bool for k in ('create_response','interrupt_response') if k in td): raise ValueError('Invalid VAD boolean settings')
                    if not 0<float(td.get('threshold',.5))<1 or not 100<=int(td.get('silence_duration_ms',400))<=3000 or not 0<=int(td.get('prefix_padding_ms',300))<=1000 or not 32<=self.speech_start_ms(td)<=1000: raise ValueError('Invalid VAD settings')
                self.validate_tools(new)
                self.voiced=0; self.config=new; await self.event('session.updated',session=new)
            elif t=='input_audio_buffer.append': await self.audio(base64.b64decode(e['audio'],validate=True))
            elif t=='input_audio_buffer.clear': self.buffer.clear(); self.pending.clear(); self.active=False; self.voiced=0; self.item=None; self.quiet=0; self.vad=None; await self.event('input_audio_buffer.cleared')
            elif t=='input_audio_buffer.commit':
                if len(self.buffer)+len(self.pending)<4800: raise ValueError('Audio buffer must contain at least 100 ms')
                self.buffer.extend(self.pending); self.pending.clear()
                await self.commit(False)
            elif t=='response.cancel': await self.cancel_response(e.get('response_id'))
            elif t=='response.create':
                if not self.p['llm']: raise ValueError('Transcription-only session')
                overrides=e.get('response')
                if overrides is None: overrides={}
                if not isinstance(overrides,dict) or any(k.startswith('_') for k in overrides): raise ValueError('Invalid response parameters')
                cfg=copy.deepcopy(self.config); merge(cfg,overrides)
                if overrides.get('tools')==[]: cfg['_disable_server_tools']=True
                self.validate_tools(cfg)
                if cfg.get('output_modalities') not in (['audio'],['text']): raise ValueError('Unsupported output_modalities')
                if not isinstance(cfg.get('instructions',''),str): raise ValueError('Invalid instructions')
                if 'audio' in overrides:
                    out=cfg['audio']['output']
                    if out.get('format')!={'type':'audio/pcm','rate':24000}: raise ValueError('Only 24 kHz mono PCM is supported')
                    if self.voice_locked and out['voice']!=self.config['audio']['output']['voice']: raise ValueError('Voice cannot change after audio output')
                    voice_body(self.store,{'voice':out['voice']},self.p['tts'])
                conversation=overrides.get('conversation','auto'); cfg['conversation']=conversation; cfg['_request_event_id']=e.get('event_id')
                if conversation not in ('auto','none'): raise ValueError('Invalid response conversation')
                metadata=overrides.get('metadata')
                if metadata is not None and (not isinstance(metadata,dict) or len(metadata)>16 or any(not isinstance(k,str) or len(k)>64 or not isinstance(v,str) or len(v)>512 for k,v in metadata.items())): raise ValueError('Invalid response metadata')
                if 'input' in overrides:
                    cfg['_input_history']=response_input(overrides['input'],self.p,self.history)
                    cfg['_initial_ids']={h['id'] for h in self.history}
                if conversation=='none':
                    await self.start_independent(cfg)
                else:
                    if self.pending_client_calls: raise ValueError('Submit all pending function_call_output items before response.create')
                    if self.task and not self.task.done(): raise ValueError('A response is already active in the default conversation')
                    await self.start_response(cfg,wait_for_asr=True)
            elif t=='conversation.item.create':
                item=copy.deepcopy(e['item']); item['id']=item.get('id') or uid('item'); item['status']='completed'
                if item['id'] in self.asr_items or any(h['id']==item['id'] for h in self.history): raise ValueError('Duplicate item ID')
                previous=self.history[-1]['id'] if self.history else None
                anchor=e.get('previous_item_id'); insertion=len(self.history)
                if anchor is not None:
                    if anchor=='root': insertion=0; previous=None
                    else:
                        index=next((i for i,h in enumerate(self.history) if h['id']==anchor),None)
                        if index is None: raise ValueError('Unknown previous_item_id')
                        insertion=index+1; previous=anchor
                if item.get('type')=='function_call_output':
                    if anchor is not None: raise ValueError('Explicit insertion of function outputs is not supported')
                    call_id=item['call_id']; output=item['output']
                    if call_id in self.mcp_call_ids: raise ValueError('MCP outputs are server-managed')
                    if not isinstance(output,str): raise ValueError('Function output must be a string')
                    if not any(c['id']==call_id for h in self.history for c in h.get('tool_calls',[])): raise ValueError('Unknown call_id')
                    if any(h.get('tool_call_id')==call_id for h in self.history): raise ValueError('Function output already submitted')
                    entry={'id':item['id'],'role':'tool','tool_call_id':call_id,'content':output}
                    self.pending_client_calls.discard(call_id)
                else:
                    if item.get('type')!='message': raise ValueError('Unsupported conversation item type: '+(item['type'] if isinstance(item.get('type'),str) and re.fullmatch(r'[a-z_]{1,64}',item['type']) else 'unknown'))
                    entry=message_entry(item,self.p,self.history)
                if entry['role']=='tool' and (self.p.get('mcp_servers') or self.p.get('builtin_tools')): self.append_tool_result(entry)
                else: self.history.insert(insertion,entry)
                await self.event('conversation.item.added',item=item,previous_item_id=previous); await self.event('conversation.item.done',item=item)
            elif t=='conversation.item.truncate':
                iid=e['item_id']; end=e['audio_end_ms']; index=e['content_index']; info=self.audio_items.get(iid)
                if not info or type(index) is not int or index!=0 or type(end) is not int or end<0 or end*48>info['bytes']: raise ValueError('Invalid assistant audio truncation')
                if self.task and not self.task.done() and info['response_id']==self.active_response_id: await self.cancel()
                info['bytes']=end*48; info['truncated']=True
                # No word timestamps: remove transcript rather than invent a played text prefix.
                for h in self.history:
                    if h['id']==iid or h.get('_audio_item_id')==iid: h['content']=None; h['_truncated_audio']=True
                await self.event('conversation.item.truncated',item_id=iid,content_index=index,audio_end_ms=end)
            elif t=='conversation.item.delete':
                async with self.asr_lock:
                    pending=self.asr_items.get(e['item_id'])
                    if pending is not None:
                        if pending.get('recognition'): pending['recognition'].cancel()
                        await self.finish_transcription(e['item_id'], error={'type':'transcription_error','code':'transcription_cancelled','message':'Audio item deleted by client'}, discard=True)
                        return
                if not any(h['id']==e['item_id'] for h in self.history) and e['item_id'] not in self.audio_items: raise ValueError('Unknown conversation item ID')
                info=self.audio_items.get(e['item_id'])
                if info and self.task and not self.task.done() and info['response_id']==self.active_response_id: await self.cancel()
                self.audio_items.pop(e['item_id'],None)
                self.pending_client_calls.difference_update(c['id'] for h in self.history if h['id']==e['item_id'] for c in h.get('tool_calls',[]))
                self.history=[h for h in self.history if h['id']!=e['item_id']]; await self.event('conversation.item.deleted',item_id=e['item_id'])
            else: raise ValueError('Unsupported event: '+str(t))
        except (ValueError,KeyError,TypeError,HTTPException,binascii.Error) as ex: await self.error(getattr(ex,'detail',str(ex)),e.get('event_id'))
        except Exception:
            await self.error('Audio processing failed; check VAD model and dependencies',e.get('event_id'))
    async def audio(self,raw):
        if len(raw)%2 or len(raw)>480000: raise ValueError('Invalid PCM chunk (max 10 seconds)')
        td=self.config['audio']['input'].get('turn_detection')
        if td is None:
            if len(self.buffer)+len(raw)>48000*120: raise ValueError('Audio buffer limit (120 seconds)')
            self.buffer.extend(raw); return
        if self.vad is None:self.vad=self.vad_factory()
        self.pending.extend(raw)
        while len(self.pending)>=1536:
            frame=bytes(self.pending[:1536]); del self.pending[:1536]; self.clock+=32
            prob=await asyncio.to_thread(self.vad.probability,frame); self.buffer.extend(frame)
            if not self.active:
                required=((self.speech_start_ms(td)+31)//32)*32
                limit=(int(td.get('prefix_padding_ms',300))+required)*48
                if len(self.buffer)>limit: del self.buffer[:-limit]
                self.voiced=self.voiced+32 if prob>=float(td.get('threshold',.5)) else 0
                if self.voiced>=required:
                    self.trace('STATE','vad_start_confirmed',{'duration_ms':self.voiced,'probability':round(float(prob),3)})
                    self.active=True; self.quiet=0; self.item=uid('item'); self.start=max(0,self.clock-len(self.buffer)//48)
                    await self.event('input_audio_buffer.speech_started',audio_start_ms=self.start,item_id=self.item)
                    # Standard GA semantics: confirmed VAD onset cancels the default response.
                    # Explicit legacy speech_start_ms retains ASR-confirmed interruption.
                    if self.p['llm'] and td.get('interrupt_response',True) and not self.legacy_interruption(td):
                        self.speech_epoch+=1; self.turn+=1
                        await self.cancel('turn_detected')
                        self.pending_client_calls.clear()
            else:
                self.quiet=self.quiet+32 if prob<float(td.get('threshold',.5))-.1 else 0
                if self.quiet>=int(td.get('silence_duration_ms',400)) or len(self.buffer)>=48000*120:
                    await self.event('input_audio_buffer.speech_stopped',audio_end_ms=self.clock,item_id=self.item); await self.commit(td.get('create_response',True))
    async def commit(self,auto):
        if len(self.buffer)<4800: raise ValueError('Audio buffer must contain at least 100 ms')
        raw=bytes(self.buffer); self.buffer.clear(); self.active=False; self.voiced=0; self.quiet=0; item=self.item or uid('item'); self.item=None
        async with self.asr_lock:
            previous_id=self.history[-1]['id'] if self.history else None
            await self.event('input_audio_buffer.committed',item_id=item,previous_item_id=previous_id)
            await self.add_transcription(item,previous_id)
        previous=self.asr_task
        async def ordered():
            if previous:
                try: await asyncio.shield(previous)
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling(): raise
            if item in self.asr_items: await self.transcribe(raw,item,auto)
        self.asr_task=asyncio.create_task(ordered())
        self.asr_jobs.add(self.asr_task)
        self.asr_task.add_done_callback(self.asr_jobs.discard)
    async def add_transcription(self,item,previous):
        obj={'id':item,'type':'message','role':'user','status':'completed','content':[{'type':'input_audio','transcript':None}]}
        td=self.config['audio']['input'].get('turn_detection')
        self.asr_items[item]={'item':obj,'recognition':None,'transcription':copy.deepcopy(self.config['audio']['input'].get('transcription')) or {},
                              'speech_epoch':self.speech_epoch, 'finished':asyncio.Event(), 'explicit_response':False,
                              'notify_transcription':self.config['audio']['input'].get('transcription') is not None,
                              'legacy_interrupt':self.legacy_interruption(td)}
        self.history.append({'id':item,'role':'user','content':None,'_pending_asr':True})
        await self.event('conversation.item.added',item=copy.deepcopy(obj),previous_item_id=previous)
    async def finish_transcription(self,item,text=None,error=None,discard=False):
        # Caller holds asr_lock. Claim the terminal state exactly once.
        pending=self.asr_items.get(item)
        if pending is None: return False
        # Keep the item visible to a concurrent response.create until its terminal
        # notifications have been sent. All terminal writers hold asr_lock.
        try:
            obj=pending['item']; obj['content'][0]['transcript']=text if pending['notify_transcription'] else None
            if text:
                for entry in self.history:
                    if entry['id']==item:
                        entry['content']=text; entry.pop('_pending_asr',None); break
            else:
                self.history=[h for h in self.history if h['id']!=item]
            await self.event('conversation.item.done',item=obj)
            if pending['notify_transcription']:
                if error is None:
                    await self.event('conversation.item.input_audio_transcription.completed',item_id=item,content_index=0,transcript=text)
                else:
                    await self.event('conversation.item.input_audio_transcription.failed',item_id=item,content_index=0,error=error)
            elif error is not None and error.get('code')!='transcription_cancelled':
                await self.response_error('Internal audio recognition failed')
            if discard or not text: await self.event('conversation.item.deleted',item_id=item)
        finally:
            self.asr_items.pop(item,None)
            pending['finished'].set()
        return True
    def upstream(self,model,ep):
        m=model_for(self.store,model,ep); b=next(b for b in self.store.backends() if b['id']==m['backend_id']); key=self.upstream_key(b)
        return b['url'],m['upstream_id'],{'Authorization':'Bearer '+key} if key else {}
    def validate_stt_model(self,model):
        if not isinstance(model,str) or not model or len(model)>256 or any(ord(c)<32 or ord(c)==127 for c in model):
            raise ValueError('Invalid transcription model')
        if model!=self.p['stt']:
            if not self.stt_authorize(model): raise ValueError('Transcription model is not authorized')
            model_for(self.store,model,'POST /v1/audio/transcriptions')
        return model
    async def recognize(self,raw,transcription=None):
        tr=(self.config['audio']['input'].get('transcription') or {}) if transcription is None else transcription
        model=self.validate_stt_model(tr.get('model',self.p['stt']))
        url,mid,h=self.upstream(model,'POST /v1/audio/transcriptions'); data={'model':mid,'response_format':'json'}
        for k in ('language','prompt'):
            if tr.get(k):data[k]=tr[k]
        r=await self.app.state.client.post(url+'/audio/transcriptions',headers=h,data=data,files={'file':('speech.wav',wav_bytes(raw),'audio/wav')},timeout=120); await check_upstream(r, 'STT'); text=r.json()['text']
        if text is not None and not isinstance(text,str): raise ValueError('Invalid STT text')
        text=(text or '').strip()
        return text
    async def transcribe(self,raw,item,auto,turn=None):
        async with self.asr_lock:
            if self.closed: return
            # Direct callers also get the same item lifecycle as committed input.
            if item not in self.asr_items:
                if asyncio.current_task() in self.asr_jobs: return
                await self.add_transcription(item,self.history[-1]['id'] if self.history else None)
            pending=self.asr_items[item]
            epoch=pending['speech_epoch']; legacy_interrupt=pending['legacy_interrupt']
            recognition=asyncio.create_task(self.recognize(raw,pending['transcription']))
            self.asr_items[item]['recognition']=recognition
        try:
            text=await recognition
        except asyncio.CancelledError:
            async with self.asr_lock:
                if not self.closed:
                    await self.finish_transcription(item,error={'type':'transcription_error','code':'transcription_cancelled','message':'Audio transcription cancelled'},discard=True)
            # Item deletion cancels only recognition, not the ordered ASR queue.
            if self.closed or asyncio.current_task().cancelling(): raise
            return
        except Exception:
            async with self.asr_lock:
                await self.finish_transcription(item,error={'type':'server_error','code':'transcription_failed','message':'STT request failed'},discard=True)
            return
        async with self.asr_lock:
            if not await self.finish_transcription(item,text=text): return
            if not text:
                self.trace('STATE','empty_transcription_discarded',{'item_id':item})
                return
            # Newer confirmed onset supersedes older auto-generation, not transcription.
            if pending['explicit_response'] or epoch!=self.speech_epoch: return
            self.turn+=1; turn=self.turn
        interrupt=legacy_interrupt
        self.trace('STATE','transcription_accepted',{'item_id':item,'transcript_chars':len(text),'interrupt':interrupt})
        try:
            if self.p['llm'] and interrupt:
                async with self.transition:
                    if self.closed or turn!=self.turn: return
                    await self._cancel_locked('turn_detected')
                    self.pending_client_calls.clear()
            if auto and self.p['llm'] and not self.pending_client_calls and any(h['id']==item for h in self.history):
                await self.start_response(turn=turn,interrupt=interrupt)
        except asyncio.CancelledError: raise
        except Exception:
            # ASR already completed: never emit a second terminal ASR event.
            await self.response_error('Response scheduling failed after transcription')
    def append_tool_result(self,entry):
        # Keep tool results adjacent to their assistant call even if a new user turn arrived.
        for index,h in enumerate(self.history):
            if any(c['id']==entry['tool_call_id'] for c in h.get('tool_calls',[])):
                index+=1
                while index<len(self.history) and self.history[index]['role']=='tool': index+=1
                self.history.insert(index,entry); return
        self.history.append(entry)
    async def respond(self,cfg=None):
        # Legacy path is intentionally unchanged for profiles without MCP.
        cfg=cfg or self.config
        if cfg.get('_disable_server_tools') or not (self.p.get('mcp_servers') or self.p.get('builtin_tools')) or cfg.get('tool_choice')=='none':
            return await self._respond_legacy(cfg)
        return await self._respond_tools(cfg)

    async def _respond_legacy(self,cfg=None):
        cfg=copy.deepcopy(cfg or self.config)
        rid=cfg.get('_response_id') or uid('resp'); iid=uid('item'); mode=cfg['output_modalities'][0]; kind='output_audio' if mode=='audio' else 'output_text'; text=''; status='completed'; incomplete_reason=None; failure_message='Response generation failed'
        part={'type':kind,**({'transcript':''} if mode=='audio' else {'text':''})}; item={'id':iid,'type':'message','role':'assistant','status':'in_progress','content':[part]}
        resp={'id':rid,'object':'realtime.response','status':'in_progress','status_details':None,'output':[],'output_modalities':[mode],'conversation_id':None if cfg.get('conversation')=='none' else self.conversation_id,'metadata':cfg.get('metadata'),'max_output_tokens':cfg.get('max_output_tokens','inf'),'audio':{'output':copy.deepcopy(cfg['audio']['output'])} if mode=='audio' else None,'usage':None}
        output=[]; call_stream=None; message_started=False; common={}; spoken=''; audio_done=False; transcript_done=False; text_done=False
        async def start_message():
            nonlocal message_started,common
            if message_started:return
            message_started=True
            if mode=='audio': self.record_audio(iid,rid)
            common={'response_id':rid,'item_id':iid,'output_index':len(output),'content_index':0}; output.append(item)
            await self.event('response.output_item.added',response_id=rid,output_index=common['output_index'],item={**item,'content':[]})
            await self.event('response.content_part.added',**common,part=copy.deepcopy(part))
        try:
            await self.event('response.created',response=copy.deepcopy(resp))
            await self.wait_response_asr(rid)
            url,mid,h=self.upstream(self.p['llm'],'POST /v1/chat/completions'); messages=self.response_messages(cfg)
            if cfg.get('instructions'):messages.insert(0,{'role':'system','content':cfg['instructions']})
            body=llm_body(self.p,mid,messages); tools,choice=tool_settings(cfg)
            if choice=='none': tools=[]
            if tools:body.update(tools=tools,tool_choice=choice)
            call_stream=ToolCallStream(self,rid,output,tools)
            if isinstance(cfg.get('max_output_tokens'),int): body['max_tokens']=cfg['max_output_tokens']
            queue=asyncio.Queue(maxsize=8)
            async def generate():
                nonlocal text,status,incomplete_reason
                buf=''; stream_complete=False
                async with self.app.state.client.stream('POST',url+'/chat/completions',headers=h,json=body,timeout=120) as r:
                    await check_upstream(r, 'LLM', body, rid)
                    async for line in r.aiter_lines():
                        if not line.startswith('data:'):continue
                        value=line[5:].strip()
                        if value=='[DONE]':
                            stream_complete=True; break
                        choices=json.loads(value).get('choices',[])
                        if not choices:continue
                        if choices[0].get('finish_reason') is not None:
                            stream_complete=True
                            if choices[0]['finish_reason'] in ('length','content_filter'):
                                status='incomplete'; incomplete_reason='max_output_tokens' if choices[0]['finish_reason']=='length' else 'content_filter'
                        d=choices[0].get('delta',{}); delta=d.get('content') or ''
                        if delta:
                            await start_message(); text+=delta
                            if mode=='text': await self.event('response.output_text.delta',**common,delta=delta)
                            else:
                                buf+=delta
                                sentences, buf = split_speech_sentences(buf)
                                for sentence in sentences:
                                    await queue.put(sentence)
                        for tc in d.get('tool_calls') or []: await call_stream.feed(tc)
                if not stream_complete: raise ValueError('Incomplete LLM stream')
                if status=='incomplete' and call_stream.calls: raise ValueError('Incomplete tool call stream')
                await call_stream.seal()
                if buf:await queue.put(buf)
                await queue.put(None)
            converted_queue=asyncio.Queue(maxsize=2)
            async def preprocess():
                cfg_y=getattr(self,'yomi_config',{})
                while True:
                    original=await queue.get()
                    if original is None:
                        await converted_queue.put(None); return
                    converted=await yomi_filter.convert(original,cfg_y,self.app.state.client,lambda name:self.upstream(name,'POST /v1/chat/completions')) if cfg_y.get('realtime') else original
                    await converted_queue.put((original,converted))
            async def synth():
                nonlocal spoken
                while True:
                    pair=await converted_queue.get()
                    sentence,converted=pair if pair is not None else (None,None)
                    if sentence is None:return
                    if not sentence.strip():continue
                    if not converted.strip():
                        await self.event('response.output_audio_transcript.delta',**common,delta=sentence); spoken+=sentence
                        continue
                    u,m,k=self.upstream(self.p['tts'],'POST /v1/audio/speech'); body=voice_body(self.store,{'model':m,'input':converted,'voice':cfg['audio']['output']['voice'],'response_format':'pcm'},self.p['tts'])
                    r=await self.app.state.client.post(u+'/audio/speech',headers=k,json=body,timeout=120); await check_upstream(r, 'TTS'); raw=pcm24(r.content,self.p['tts_rate']); self.voice_locked=True
                    if self.parent: self.parent.voice_locked=True
                    await self.event('response.output_audio_transcript.delta',**common,delta=sentence); spoken+=sentence
                    for i in range(0,len(raw),4800):
                        chunk=raw[i:i+4800]; await self.event('response.output_audio.delta',**common,delta=base64.b64encode(chunk).decode()); self.audio_items[iid]['bytes']+=len(chunk)
            async with asyncio.TaskGroup() as group:
                group.create_task(generate()); group.create_task(preprocess()); group.create_task(synth())
            self.finishing=True
            if message_started:
                if mode=='audio': await self.event('response.output_audio.done',**common); audio_done=True; await self.event('response.output_audio_transcript.done',**common,transcript=spoken); transcript_done=True; part['transcript']=spoken
                else: await self.event('response.output_text.done',**common,text=text); text_done=True; part['text']=text
            if call_stream.calls:
                records=list(call_stream.calls.values())
                self.history.append({'id':records[0]['item']['id'],'role':'assistant','content':text or None,'_audio_item_id':iid if mode=='audio' and message_started else None,'tool_calls':[{'id':c['cid'],'type':'function','function':{'name':c['alias'],'arguments':c['item']['arguments']}} for c in records]})
                self.pending_client_calls.update(c['cid'] for c in records)
                await call_stream.finish_all()
            elif message_started:self.history.append({'id':iid,'role':'assistant','content':text})
        except asyncio.CancelledError: status='cancelled'; self.finishing=True; self.pending_client_calls.clear()
        except Exception as exc:
            status='failed'; self.finishing=True; self.pending_client_calls.clear(); self.trace('STATE','response_failed',{'item':{'type':type(exc).__name__}}); failure_message=response_failure(exc,'Response generation failed (LLM or TTS)'); await self.response_error(failure_message,cfg.get('_request_event_id'))
        finally:
            self.finishing=True
            if not self.closed:
                if mode=='audio' and message_started and (status!='completed' or call_stream and call_stream.calls): self.retain_audio(iid,spoken if status=='completed' else '')
                if message_started:
                    if mode=='audio':
                        part['transcript']=spoken
                        if not audio_done: await self.event('response.output_audio.done',**common)
                        if not transcript_done: await self.event('response.output_audio_transcript.done',**common,transcript=spoken)
                    else:
                        part['text']=text
                        if not text_done: await self.event('response.output_text.done',**common,text=text)
                if call_stream is not None: await call_stream.abort()
                for oi,obj in enumerate(output):
                    obj['status']='completed' if status=='completed' else 'incomplete'
                    if obj is item:await self.event('response.content_part.done',**common,part=part)
                    await self.event('response.output_item.done',response_id=rid,output_index=oi,item=obj)
                resp.update(status=status,output=output,status_details=None if status=='completed' else ({'type':'cancelled','reason':self.cancel_reason} if status=='cancelled' else {'type':'incomplete','reason':incomplete_reason} if status=='incomplete' else {'type':'failed','error':{'type':'server_error','code':'server_error','message':failure_message}}))
                await self.event('response.done',response=resp)
            self.finishing=False

    async def _respond_tools(self,cfg=None):
        cfg=copy.deepcopy(cfg or self.config)
        rid=cfg.get('_response_id') or uid('resp'); mode=cfg['output_modalities'][0]; kind='output_audio' if mode=='audio' else 'output_text'; status='completed'; incomplete_reason=None; failure_message='Response generation failed'
        resp={'id':rid,'object':'realtime.response','status':'in_progress','status_details':None,'output':[],'output_modalities':[mode],'conversation_id':None if cfg.get('conversation')=='none' else self.conversation_id,'metadata':cfg.get('metadata'),'max_output_tokens':cfg.get('max_output_tokens','inf'),'audio':{'output':copy.deepcopy(cfg['audio']['output'])} if mode=='audio' else None,'usage':None}
        output=[]; finished=set(); mapping={}; total_calls=0; failed_calls=set(); tool_seconds=0.0
        call_stream=None; message_started=False; common={}; spoken=''; text=''; part={}; item=None; audio_done=False; transcript_done=False; text_done=False
        async def start_message():
            nonlocal message_started,common
            if message_started:return
            message_started=True
            if mode=='audio': self.record_audio(iid,rid)
            common={'response_id':rid,'item_id':iid,'output_index':len(output),'content_index':0}; output.append(item)
            await self.event('response.output_item.added',response_id=rid,output_index=common['output_index'],item={**item,'content':[]})
            await self.event('response.content_part.added',**common,part=copy.deepcopy(part))
        async def finish_message(final_status):
            nonlocal audio_done,transcript_done,text_done
            if not message_started or iid in finished:return
            if mode=='audio':
                part['transcript']=spoken
                if not audio_done: await self.event('response.output_audio.done',**common); audio_done=True
                if not transcript_done: await self.event('response.output_audio_transcript.done',**common,transcript=spoken); transcript_done=True
            else:
                part['text']=text
                if not text_done: await self.event('response.output_text.done',**common,text=text); text_done=True
            item['status']=final_status
            await self.event('response.content_part.done',**common,part=part)
            await self.event('response.output_item.done',response_id=rid,output_index=common['output_index'],item=item)
            finished.add(iid)
        try:
            await self.event('response.created',response=copy.deepcopy(resp))
            await self.wait_response_asr(rid)
            url,mid,h=self.upstream(self.p['llm'],'POST /v1/chat/completions')
            tools,choice=self.validate_tools(cfg)
            unavailable=[]
            if choice!='none' and (self.p.get('mcp_servers') or self.p.get('builtin_tools')):
                mapping=await realtime_tools.discover(self,cfg,tools,unavailable)
            first_tools=tools
            if isinstance(choice,dict) and choice.get('type')=='mcp':
                selected={alias for alias,(server,name,_) in mapping.items() if server['id']==choice['server_label'] and (choice.get('name') is None or name==choice['name'])}
                if not selected: raise realtime_tools.MCPUnavailable('Selected MCP tool is unavailable or not permitted')
                if choice.get('name') is not None: choice={'type':'function','function':{'name':next(iter(selected))}}
                else:
                    first_tools=[t for t in tools if t['function']['name'] in selected]; choice='required'
            if not tools and choice not in ('auto','none'): raise realtime_tools.MCPUnavailable('Required tool is unavailable; no tools registered')
            for round_no in range(9):
                iid=uid('item'); text=''; spoken=''; call_stream=ToolCallStream(self,rid,output,first_tools if round_no==0 else tools,mapping); message_started=False; common={}; audio_done=False; transcript_done=False; text_done=False
                part={'type':kind,**({'transcript':''} if mode=='audio' else {'text':''})}; item={'id':iid,'type':'message','role':'assistant','status':'in_progress','content':[part]}
                messages=self.response_messages(cfg)
                instructions=cfg.get('instructions','')
                if unavailable:
                    instructions += ('\nGateway: These MCP servers are temporarily unavailable: '
                        + ', '.join(unavailable) + '. Continue normal conversation and use available tools. '
                        'If the user needs an unavailable tool, explain the limitation; do not claim it was used.')
                if instructions:messages.insert(0,{'role':'system','content':instructions})
                body=llm_body(self.p,mid,messages)
                if tools:body.update(tools=first_tools if round_no==0 else tools,tool_choice=choice if round_no==0 else 'auto')
                if isinstance(cfg.get('max_output_tokens'),int): body['max_tokens']=cfg['max_output_tokens']
                queue=asyncio.Queue(maxsize=8)
                async def generate():
                    nonlocal text,status,incomplete_reason
                    buf=''; stream_complete=False
                    async with self.app.state.client.stream('POST',url+'/chat/completions',headers=h,json=body,timeout=120) as r:
                        await check_upstream(r, 'LLM', body, rid)
                        async for line in r.aiter_lines():
                            if not line.startswith('data:'):continue
                            value=line[5:].strip()
                            if value=='[DONE]':
                                stream_complete=True; break
                            choices=json.loads(value).get('choices',[])
                            if not choices:continue
                            if choices[0].get('finish_reason') is not None:
                                stream_complete=True
                                if choices[0]['finish_reason'] in ('length','content_filter'):
                                    status='incomplete'; incomplete_reason='max_output_tokens' if choices[0]['finish_reason']=='length' else 'content_filter'
                            d=choices[0].get('delta',{}); delta=d.get('content') or ''
                            if delta:
                                await start_message(); text+=delta
                                if mode=='text': await self.event('response.output_text.delta',**common,delta=delta)
                                else:
                                    buf+=delta
                                    sentences, buf = split_speech_sentences(buf)
                                    for sentence in sentences:
                                        await queue.put(sentence)
                            for tc in d.get('tool_calls') or []: await call_stream.feed(tc)
                    if not stream_complete: raise ValueError('Incomplete LLM stream')
                    if status=='incomplete' and call_stream.calls: raise ValueError('Incomplete tool call stream')
                    await call_stream.seal()
                    if buf:await queue.put(buf)
                    await queue.put(None)
                converted_queue=asyncio.Queue(maxsize=2)
                async def preprocess():
                    cfg_y=getattr(self,'yomi_config',{})
                    while True:
                        original=await queue.get()
                        if original is None:
                            await converted_queue.put(None); return
                        converted=await yomi_filter.convert(original,cfg_y,self.app.state.client,lambda name:self.upstream(name,'POST /v1/chat/completions')) if cfg_y.get('realtime') else original
                        await converted_queue.put((original,converted))
                async def synth():
                    nonlocal spoken
                    while True:
                        pair=await converted_queue.get()
                        sentence,converted=pair if pair is not None else (None,None)
                        if sentence is None:return
                        if not sentence.strip():continue
                        if not converted.strip():
                            await self.event('response.output_audio_transcript.delta',**common,delta=sentence); spoken+=sentence
                            continue
                        u,m,k=self.upstream(self.p['tts'],'POST /v1/audio/speech'); body=voice_body(self.store,{'model':m,'input':converted,'voice':cfg['audio']['output']['voice'],'response_format':'pcm'},self.p['tts'])
                        r=await self.app.state.client.post(u+'/audio/speech',headers=k,json=body,timeout=120); await check_upstream(r, 'TTS'); raw=pcm24(r.content,self.p['tts_rate']); self.voice_locked=True
                        if self.parent: self.parent.voice_locked=True
                        await self.event('response.output_audio_transcript.delta',**common,delta=sentence); spoken+=sentence
                        for i in range(0,len(raw),4800):
                            chunk=raw[i:i+4800]; await self.event('response.output_audio.delta',**common,delta=base64.b64encode(chunk).decode()); self.audio_items[iid]['bytes']+=len(chunk)
                async with asyncio.TaskGroup() as group:
                    group.create_task(preprocess())
                    synthesis=group.create_task(synth())
                    await generate()
                    if not call_stream.calls:
                        await synthesis
                        if message_started:self.history.append({'id':iid,'role':'assistant','content':text})
                        break
                    # Store the upstream alias and call ID separately from the public MCP item.
                    records=[(c['oi'],c['item'],c,c['alias'],c['cid']) for c in call_stream.calls.values()]
                    has_mcp=any(alias in mapping for _,_,_,alias,_ in records)
                    if has_mcp:
                        total_calls+=len(records)
                        if round_no>=8 or total_calls>16:raise ValueError('MCP tool execution limit exceeded')
                    history_id=records[0][1]['id']
                    self.history.append({'id':history_id,'role':'assistant','content':text or None,'_audio_item_id':iid if mode=='audio' and message_started else None,'tool_calls':[{'id':call_id,'type':'function','function':{'name':alias,'arguments':obj['arguments']}} for _,obj,_,alias,call_id in records]})
                    self.mcp_call_ids.update(call_id for _,_,_,alias,call_id in records if alias in mapping)
                    self.pending_client_calls.update(call_id for _,_,_,alias,call_id in records if alias not in mapping)
                    await call_stream.finish_all()
                    # Audio synthesis continues while server-owned calls execute.
                    # Finish the audio item before starting the next LLM round.
                    for oi,obj,call,alias,call_id in records:
                        ev={'response_id':rid,'item_id':obj['id'],'output_index':oi}
                        if alias in mapping:
                            await self.event('response.mcp_call.in_progress',**ev)
                            call['running']=True
                            try:
                                try: signature=(alias,json.dumps(json.loads(obj['arguments']),sort_keys=True,ensure_ascii=False))
                                except ValueError: signature=(alias,obj['arguments'])
                                if signature in failed_calls:
                                    result,failed=json.dumps({'isError':True,'error':'Identical failed MCP call was not retried'}),True
                                else:
                                    started_at=time.monotonic()
                                    try:
                                        if self.p.get('builtin_tools'):
                                            async with asyncio.timeout(max(0,120-tool_seconds)):
                                                result,failed=await realtime_tools.execute(self,mapping[alias],obj['arguments'])
                                        else:
                                            result,failed=await realtime_tools.execute(self,mapping[alias],obj['arguments'])
                                    except TimeoutError:
                                        result,failed=json.dumps({'isError':True,'error':'Tool execution time budget exceeded; execution may have occurred'}),True
                                    finally: tool_seconds+=time.monotonic()-started_at
                                    if failed:failed_calls.add(signature)
                            except asyncio.CancelledError:
                                self.append_tool_result({'id':uid('item'),'role':'tool','tool_call_id':call_id,'content':json.dumps({'isError':True,'error':'Cancelled; execution may have occurred'})})
                                raise
                            self.append_tool_result({'id':uid('item'),'role':'tool','tool_call_id':call_id,'content':result})
                            obj['output']=result; obj['status']='completed'
                            if failed: obj['error']={'type':'mcp_protocol_error','message':'MCP tool failed'}
                            await self.event('response.mcp_call.failed' if failed else 'response.mcp_call.completed',**ev)
                            call['running']=False
                            await self.event('response.output_item.done',response_id=rid,output_index=oi,item=obj); finished.add(obj['id'])
                    await synthesis
                    if mode=='audio' and message_started: self.retain_audio(iid,spoken)
                    if has_mcp: await finish_message('completed')
                    # Client-side functions remain client-owned. Wait for a new response.create.
                    if not has_mcp or any(alias not in mapping for _,_,_,alias,_ in records):break
        except asyncio.CancelledError: status='cancelled'; self.finishing=True; self.pending_client_calls.clear()
        except Exception as exc:
            status='failed'; self.finishing=True; self.pending_client_calls.clear(); self.trace('STATE','response_failed',{'item':{'type':type(exc).__name__}}); failure_message=response_failure(exc,'Response generation failed (LLM, TTS or tools)'); await self.response_error(failure_message,cfg.get('_request_event_id'))
        finally:
            self.finishing=True
            if not self.closed:
                if mode=='audio' and message_started and (status!='completed' or call_stream and call_stream.calls): self.retain_audio(iid,spoken if status=='completed' else '')
                # Keep legacy output item ordering for the current round.
                if message_started and iid not in finished:
                    if mode=='audio':
                        part['transcript']=spoken
                        if not audio_done: await self.event('response.output_audio.done',**common)
                        if not transcript_done: await self.event('response.output_audio_transcript.done',**common,transcript=spoken)
                    else:
                        part['text']=text
                        if not text_done: await self.event('response.output_text.done',**common,text=text)
                if call_stream is not None: await call_stream.abort()
                for oi,obj in enumerate(output):
                    if obj['id'] in finished:continue
                    obj['status']='completed' if status=='completed' else 'incomplete'
                    if obj is item:await self.event('response.content_part.done',**common,part=part)
                    await self.event('response.output_item.done',response_id=rid,output_index=oi,item=obj)
                resp.update(status=status,output=output,status_details=None if status=='completed' else ({'type':'cancelled','reason':self.cancel_reason} if status=='cancelled' else {'type':'incomplete','reason':incomplete_reason} if status=='incomplete' else {'type':'failed','error':{'type':'server_error','code':'server_error','message':failure_message}}))
                await self.event('response.done',response=resp)
            self.finishing=False

def install_ws(app,store,upstream_key,admin_guard=None,*,passthrough_socket=None):
    async def run(ws,secret,name,already_accepted=False,admin_check=None):
        key={"id":0,"capabilities":'["*"]',"models":'["*"]'} if admin_check and secret is None else (store.key_for(secret) if secret else None)
        if key and ws.query_params.get('intent')=='transcription' and not name:
            candidates=[p for p in profiles(store,'realtime') if not p['llm'] and store.allowed(key,CAP,p['id'])]
            if len(candidates)==1: name=candidates[0]['id']
        p=get_profile(store,'realtime',name)
        if not key or not p or not store.allowed(key,CAP,name):
            await ws.close(code=1008); return
        if not already_accepted: await ws.accept()
        s=Session(app,store,upstream_key,p,ws.send_json); start=time.monotonic()
        s.yomi_config=yomi_filter.settings(key)
        def mcp_authorize():
            current=key if admin_check and secret is None else store.key_for(secret)
            return bool(current and store.allowed(current,CAP,name) and (not admin_check or admin_check()))
        s.mcp_authorize=mcp_authorize
        def stt_authorize(model):
            current=key if admin_check and secret is None else store.key_for(secret)
            return bool(current and store.allowed(current,CAP,name) and store.allowed(current,CAP,model) and (not admin_check or admin_check()))
        s.stt_authorize=stt_authorize
        try:
            await s.begin()
            while True:
                e=await ws.receive_json()
                current=key if admin_check and secret is None else store.key_for(secret)
                if not current or not store.allowed(current,CAP,name) or (admin_check and not admin_check()):
                    await ws.close(code=1008);break
                if not isinstance(e,dict):await s.error('Expected event object');continue
                await s.handle(e)
        except (WebSocketDisconnect,ValueError):pass
        finally: await s.close(); store.log(key['id'],CAP,name,200,int((time.monotonic()-start)*1000))

    @app.websocket('/v1/realtime')
    async def realtime_socket(ws:WebSocket):
        auth=ws.headers.get('authorization','')
        secret=auth[7:].strip() if auth.lower().startswith('bearer ') else ''
        # Dedicated keys select their backend even on a standard API path.
        if passthrough_socket and secret and len(secret)<=512 and store.dedicated_backend_for(secret):
            await passthrough_socket(ws, 'realtime')
            return
        await run(ws,secret,ws.query_params.get('model'))

    if admin_guard is not None:
        @app.websocket('/admin/realtime-test/ws')
        async def browser_test_socket(ws:WebSocket):
            # Browser WebSocket cannot set Authorization headers. Keep the private
            # test handshake separate from the standard public API.
            if not admin_guard(ws,None):
                await ws.close(code=1008);return
            await ws.accept()
            try:
                msg=await asyncio.wait_for(ws.receive_json(),timeout=10)
                if not isinstance(msg,dict) or msg.get('type')!='test.authenticate' or not isinstance(msg.get('csrf'),str) or not admin_guard(ws,msg['csrf']):
                    await ws.close(code=1008);return
                secret=msg.get('api_key');name=msg.get('model')
                if (secret is not None and (not isinstance(secret,str) or len(secret)>512)) or not isinstance(name,str) or len(name)>100:
                    await ws.close(code=1008);return
            except (WebSocketDisconnect,ValueError,asyncio.TimeoutError):
                try: await ws.close(code=1008)
                except RuntimeError: pass
                return
            await run(ws,secret,name,True,lambda:admin_guard(ws,msg.get('csrf','')))
