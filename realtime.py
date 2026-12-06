"""Local cascade Realtime engine. PCM16 mono 24 kHz; GA event subset."""
import asyncio, base64, binascii, copy, io, json, logging, os, re, time, uuid, wave
from fastapi import HTTPException, WebSocket, WebSocketDisconnect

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
    body = {'model': model, 'messages': normalize_system_messages(messages), 'stream': True}
    effort = stored_effort(profile.get('reasoning_effort'))
    if effort != 'auto':
        body['reasoning_effort'] = effort
    return body

async def check_upstream(response, stage):
    if response.is_error:
        # Do not log request bodies, headers or audio. Provider error text may
        # echo user content, so only emit it on explicit diagnostic opt-in.
        detail = ''
        if os.getenv('REALTIME_LOG_UPSTREAM_ERRORS', '').lower() in ('1', 'true', 'yes'):
            try:
                raw = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=1024):
                    raw.extend(chunk[:4096-len(raw)])
                    if len(raw) >= 4096:
                        break
                detail = bytes(raw).decode('utf-8', errors='replace')[:1000]
            except Exception:
                detail = '[error body unavailable]'
        LOG.warning('Realtime upstream %s HTTP %s%s', stage, response.status_code,
                    ' detail='+repr(detail) if detail else '')
    response.raise_for_status()


def uid(prefix): return prefix+'_'+uuid.uuid4().hex

def profiles(store, kind):
    with store.db() as db:
        rows = [json.loads(r[0]) for r in db.execute('SELECT data FROM audio_profiles WHERE kind=? ORDER BY id',(kind,))]
    if kind == 'realtime':
        for row in rows:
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
    return dict(reasoning_effort=effort,id=p['id'],stt=p['stt'],llm=p.get('llm',''),tts=p.get('tts',''),voice=voice,threshold=threshold,silence_ms=silence,prefix_ms=prefix,speech_start_ms=speech_start,tts_rate=rate)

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
        if not isinstance(tool,dict) or tool.get('type')!='function': raise ValueError('Only function tools are supported')
        name=tool.get('name')
        if not isinstance(name,str) or not name or name in names: raise ValueError('Invalid or duplicate function name')
        names.add(name)
        converted.append({'type':'function','function':{k:tool[k] for k in ('name','description','parameters','strict') if k in tool}})
    choice=config.get('tool_choice','auto')
    if isinstance(choice,dict):
        if choice.get('type')!='function' or choice.get('name') not in names: raise ValueError('Unknown selected function')
        choice={'type':'function','function':{'name':choice['name']}}
    elif choice not in ('auto','none','required'): raise ValueError('Invalid tool_choice')
    if not tools and choice not in ('auto','none'): raise ValueError('No tools registered')
    return converted,choice


def chat_messages(history):
    results={item.get('tool_call_id') for item in history if item['role']=='tool'}
    valid=set(); messages=[]
    for item in history:
        msg={k:v for k,v in item.items() if k in ('role','content','tool_calls','tool_call_id')}
        if 'tool_calls' in msg:
            msg['tool_calls']=[c for c in msg['tool_calls'] if c['id'] in results]
            valid.update(c['id'] for c in msg['tool_calls'])
            if not msg['tool_calls']:
                del msg['tool_calls']
                if not msg.get('content'):continue
        if msg['role']=='tool' and msg.get('tool_call_id') not in valid:continue
        messages.append(msg)
    return messages


class Session:
    def __init__(self, app, store, upstream_key, p, send, vad_factory=Silero):
        self.app=app; self.store=store; self.upstream_key=upstream_key; self.p=p; self.send=send; self.vad_factory=vad_factory
        self.vad=None; self.pending=bytearray(); self.buffer=bytearray(); self.active=False; self.voiced=0; self.quiet=0; self.clock=0; self.start=0; self.item=None
        self.task=None; self.asr_task=None; self.history=[]; self.voice_locked=False; self.response=None; self.lock=asyncio.Lock(); self.transition=asyncio.Lock(); self.closed=False; self.turn=0; self.finishing=False; self.debug=os.getenv("REALTIME_DEBUG", "").lower() in ("1","true","yes")
        self.config={'id':uid('sess'),'object':'realtime.session','type':'realtime' if p['llm'] else 'transcription','model':p['id'],'instructions':'','output_modalities':['audio'],'audio':{'input':{'format':{'type':'audio/pcm','rate':24000},'transcription':{'model':p['stt']},'turn_detection':{'type':'server_vad','threshold':p['threshold'],'silence_duration_ms':p['silence_ms'],'prefix_padding_ms':p['prefix_ms'],'speech_start_ms':p.get('speech_start_ms',160),'create_response':bool(p['llm']),'interrupt_response':True}},'output':{'format':{'type':'audio/pcm','rate':24000},'voice':p['voice']}}}
        if not p['llm']: self.config.pop('output_modalities'); self.config.pop('instructions'); self.config['audio'].pop('output')
    def trace(self, direction, kind, data=None):
        if not self.debug or kind in ('input_audio_buffer.append','response.output_audio.delta','response.output_audio_transcript.delta','response.output_text.delta','response.function_call_arguments.delta'): return
        data=data or {}; ids={k:data[k] for k in ('response_id','item_id','output_index','content_index','previous_item_id','duration_ms','probability','transcript_chars','interrupt') if k in data and isinstance(data[k],(str,int,float,type(None)))}
        for k in ('response','item'):
            obj=data.get(k)
            if isinstance(obj,dict): ids[k]={f:obj[f] for f in ('id','type','status') if f in obj and isinstance(obj[f],str)}
        LOG.info('Realtime %s %s %s %s',self.config['id'],direction,kind,ids)
    async def event(self,kind,**data):
        async with self.lock:
            await self.send({'type':kind,'event_id':uid('event'),**data})
            self.trace('TX',kind,data)
    async def error(self,message,event_id=None): await self.event('error',error={'type':'invalid_request_error','code':'invalid_request','message':str(message)[:300],'event_id':event_id})
    async def begin(self): await self.event('session.created',session=self.config)
    async def _cancel_locked(self):
        task=self.task
        if task and not task.done():
            self.trace('STATE','cancel')
            if not self.finishing: task.cancel()
            await asyncio.shield(asyncio.gather(task,return_exceptions=True))
        self.task=None
    async def cancel(self):
        async with self.transition: await self._cancel_locked()
    async def start_response(self,cfg=None,turn=None,interrupt=True):
        while True:
            async with self.transition:
                if self.closed or (turn is not None and turn!=self.turn): return
                if turn is None and self.task and not self.task.done():
                    self.trace('STATE','duplicate_response_create'); return
                if not interrupt and self.task and not self.task.done():
                    previous=self.task
                    self.trace('STATE','waiting_for_previous_response')
                else:
                    await self._cancel_locked()
                    if self.closed or (turn is not None and turn!=self.turn): return
                    self.task=asyncio.create_task(self.respond(cfg))
                    return
            await asyncio.shield(asyncio.gather(previous,return_exceptions=True))
    async def close(self):
        self.closed=True
        if self.asr_task and not self.asr_task.done():
            self.asr_task.cancel(); await asyncio.gather(self.asr_task,return_exceptions=True)
        await self.cancel()
        self.trace('STATE','closed')
    async def handle(self,e):
        try:
            t=e['type']; self.trace('RX',t,e)
            if t=='session.update':
                update=e['session']; new=copy.deepcopy(self.config); merge(new,update)
                if new['model']!=self.config['model'] or new['type']!=self.config['type']: raise ValueError('Model/session type cannot change')
                for side in new['audio'].values():
                    if side.get('format')!={'type':'audio/pcm','rate':24000}: raise ValueError('Only 24 kHz mono PCM is supported')
                if self.p['llm']:
                    voice=new['audio']['output']['voice']; old=self.config['audio']['output']['voice']
                    if self.voice_locked and voice!=old: raise ValueError('Voice cannot change after audio output')
                    voice_body(self.store,{'voice':voice},self.p['tts'])
                    if new['output_modalities'] not in (['audio'],['text']): raise ValueError('Unsupported output_modalities')
                td=new['audio']['input'].get('turn_detection')
                if td is not None:
                    if td.get('type')!='server_vad': raise ValueError('Only server_vad or null is supported')
                    if not 0<float(td.get('threshold',.5))<1 or not 100<=int(td.get('silence_duration_ms',400))<=3000 or not 0<=int(td.get('prefix_padding_ms',300))<=1000 or not 32<=int(td.get('speech_start_ms',160))<=1000: raise ValueError('Invalid VAD settings')
                tool_settings(new)
                self.voiced=0; self.config=new; await self.event('session.updated',session=new)
            elif t=='input_audio_buffer.append': await self.audio(base64.b64decode(e['audio'],validate=True))
            elif t=='input_audio_buffer.clear': self.buffer.clear(); self.pending.clear(); self.active=False; self.voiced=0; self.item=None; self.quiet=0; self.vad=None; await self.event('input_audio_buffer.cleared')
            elif t=='input_audio_buffer.commit': await self.commit(False)
            elif t=='response.cancel': await self.cancel()
            elif t=='response.create':
                if not self.p['llm']: raise ValueError('Transcription-only session')
                overrides=e.get('response') or {}; cfg=copy.deepcopy(self.config); merge(cfg,overrides); tool_settings(cfg)
                if cfg.get('output_modalities') not in (['audio'],['text']): raise ValueError('Unsupported output_modalities')
                if overrides.get('conversation','auto')!='auto' or 'input' in overrides: raise ValueError('Custom response input/conversation not supported')
                if self.asr_task: await asyncio.shield(self.asr_task)
                await self.start_response(cfg)
            elif t=='conversation.item.create':
                item=copy.deepcopy(e['item']); item['id']=item.get('id') or uid('item'); item['status']='completed'
                if any(h['id']==item['id'] for h in self.history): raise ValueError('Duplicate item ID')
                previous=self.history[-1]['id'] if self.history else None
                if item.get('type')=='function_call_output':
                    call_id=item['call_id']; output=item['output']
                    if not isinstance(output,str): raise ValueError('Function output must be a string')
                    if not any(c['id']==call_id for h in self.history for c in h.get('tool_calls',[])): raise ValueError('Unknown call_id')
                    if any(h.get('tool_call_id')==call_id for h in self.history): raise ValueError('Function output already submitted')
                    entry={'id':item['id'],'role':'tool','tool_call_id':call_id,'content':output}
                else:
                    role=item.get('role'); text=''.join(c.get('text','') for c in item.get('content',[]))
                    if role not in ('user','assistant','system') or not text: raise ValueError('Unsupported conversation item')
                    entry={'id':item['id'],'role':role,'content':text}
                self.history.append(entry); await self.event('conversation.item.added',item=item,previous_item_id=previous); await self.event('conversation.item.done',item=item)
            elif t=='conversation.item.truncate':
                # Without word timing, discard the entire interrupted assistant turn rather than retain unplayed text.
                self.history=[h for h in self.history if h['id']!=e['item_id']]; await self.event('conversation.item.truncated',item_id=e['item_id'],content_index=e['content_index'],audio_end_ms=e['audio_end_ms'])
            elif t=='conversation.item.delete':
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
                required=((int(td.get('speech_start_ms',160))+31)//32)*32
                limit=(int(td.get('prefix_padding_ms',300))+required)*48
                if len(self.buffer)>limit: del self.buffer[:-limit]
                self.voiced=self.voiced+32 if prob>=float(td.get('threshold',.5)) else 0
                if self.voiced>=required:
                    self.trace('STATE','vad_start_confirmed',{'duration_ms':self.voiced,'probability':round(float(prob),3)})
                    self.active=True; self.quiet=0; self.item=uid('item'); self.start=max(0,self.clock-len(self.buffer)//48)
                    await self.event('input_audio_buffer.speech_started',audio_start_ms=self.start,item_id=self.item)
            else:
                self.quiet=self.quiet+32 if prob<float(td.get('threshold',.5))-.1 else 0
                if self.quiet>=int(td.get('silence_duration_ms',400)) or len(self.buffer)>=48000*120:
                    await self.event('input_audio_buffer.speech_stopped',audio_end_ms=self.clock,item_id=self.item); await self.commit(td.get('create_response',True))
    async def commit(self,auto):
        if len(self.buffer)<4800: raise ValueError('Audio buffer must contain at least 100 ms')
        raw=bytes(self.buffer); self.buffer.clear(); self.active=False; self.voiced=0; self.quiet=0; item=self.item or uid('item'); self.item=None
        await self.event('input_audio_buffer.committed',item_id=item,previous_item_id=self.history[-1]['id'] if self.history else None)
        previous=self.asr_task
        async def ordered():
            if previous: await previous
            await self.transcribe(raw,item,auto)
        self.asr_task=asyncio.create_task(ordered())
    def upstream(self,model,ep):
        m=model_for(self.store,model,ep); b=next(b for b in self.store.backends() if b['id']==m['backend_id']); key=self.upstream_key(b)
        return b['url'],m['upstream_id'],{'Authorization':'Bearer '+key} if key else {}
    async def transcribe(self,raw,item,auto,turn=None):
        obj={'id':item,'type':'message','role':'user','status':'completed','content':[{'type':'input_audio','transcript':None}]}
        try:
            url,mid,h=self.upstream(self.p['stt'],'POST /v1/audio/transcriptions'); data={'model':mid,'response_format':'json'}
            tr=self.config['audio']['input'].get('transcription') or {}
            for k in ('language','prompt'):
                if tr.get(k):data[k]=tr[k]
            r=await self.app.state.client.post(url+'/audio/transcriptions',headers=h,data=data,files={'file':('speech.wav',wav_bytes(raw),'audio/wav')},timeout=120); await check_upstream(r, 'STT'); text=r.json()['text']
            text=(text or '').strip()
            if not text:
                self.trace('STATE','empty_transcription_discarded',{'item_id':item})
                await self.event('conversation.item.deleted',item_id=item)
                return
            self.turn+=1; turn=self.turn
            td=self.config['audio']['input'].get('turn_detection')
            await self.event('conversation.item.added',item=obj,previous_item_id=self.history[-1]['id'] if self.history else None)
            obj['content'][0]['transcript']=text; self.history.append({'id':item,'role':'user','content':text}); await self.event('conversation.item.done',item=obj)
            await self.event('conversation.item.input_audio_transcription.completed',item_id=item,content_index=0,transcript=text)
            interrupt=td is not None and td.get('interrupt_response',True)
            self.trace('STATE','transcription_accepted',{'item_id':item,'transcript_chars':len(text),'interrupt':interrupt})
            if self.p['llm'] and interrupt: await self.cancel()
            if auto and self.p['llm']:
                await self.start_response(turn=turn,interrupt=interrupt)
        except asyncio.CancelledError: raise
        except Exception: await self.event('conversation.item.input_audio_transcription.failed',item_id=item,content_index=0,error={'type':'server_error','code':'transcription_failed','message':'STT request failed'})
    async def respond(self,cfg=None):
        cfg=copy.deepcopy(cfg or self.config)
        rid=uid('resp'); iid=uid('item'); mode=cfg['output_modalities'][0]; kind='output_audio' if mode=='audio' else 'output_text'; text=''; status='completed'
        part={'type':kind,**({'transcript':''} if mode=='audio' else {'text':''})}; item={'id':iid,'type':'message','role':'assistant','status':'in_progress','content':[part]}
        resp={'id':rid,'object':'realtime.response','status':'in_progress','status_details':None,'output':[],'output_modalities':[mode]}
        output=[]; calls={}; message_started=False; common={}; spoken=''; audio_done=False; transcript_done=False; text_done=False
        async def start_message():
            nonlocal message_started,common
            if message_started:return
            message_started=True; common={'response_id':rid,'item_id':iid,'output_index':len(output),'content_index':0}; output.append(item)
            await self.event('response.output_item.added',response_id=rid,output_index=common['output_index'],item={**item,'content':[]})
            await self.event('response.content_part.added',**common,part=copy.deepcopy(part))
        try:
            await self.event('response.created',response=copy.deepcopy(resp))
            url,mid,h=self.upstream(self.p['llm'],'POST /v1/chat/completions'); messages=chat_messages(self.history)
            if cfg.get('instructions'):messages.insert(0,{'role':'system','content':cfg['instructions']})
            body=llm_body(self.p,mid,messages); tools,choice=tool_settings(cfg)
            if tools:body.update(tools=tools,tool_choice=choice)
            if isinstance(cfg.get('max_output_tokens'),int): body['max_tokens']=cfg['max_output_tokens']
            queue=asyncio.Queue(maxsize=8)
            async def generate():
                nonlocal text
                buf=''
                async with self.app.state.client.stream('POST',url+'/chat/completions',headers=h,json=body,timeout=120) as r:
                    await check_upstream(r, 'LLM')
                    async for line in r.aiter_lines():
                        if not line.startswith('data:'):continue
                        value=line[5:].strip()
                        if value=='[DONE]':break
                        choices=json.loads(value).get('choices',[])
                        if not choices:continue
                        d=choices[0].get('delta',{}); delta=d.get('content') or ''
                        if delta:
                            await start_message(); text+=delta
                            if mode=='text': await self.event('response.output_text.delta',**common,delta=delta)
                            else:
                                buf+=delta
                                sentences, buf = split_speech_sentences(buf)
                                for sentence in sentences:
                                    await queue.put(sentence)
                        for tc in d.get('tool_calls') or []:
                            idx=tc.get('index',0); fn=tc.get('function') or {}
                            if idx not in calls:
                                obj={'id':uid('item'),'type':'function_call','status':'in_progress','call_id':tc.get('id') or uid('call'),'name':'','arguments':''}
                                calls[idx]=(len(output),obj,False); output.append(obj)
                            oi,obj,started=calls[idx]; obj['name']+=fn.get('name') or ''
                            arg=fn.get('arguments') or ''
                            if arg and not started:
                                await self.event('response.output_item.added',response_id=rid,output_index=oi,item=copy.deepcopy(obj)); calls[idx]=(oi,obj,True)
                            obj['arguments']+=arg
                            if arg:await self.event('response.function_call_arguments.delta',response_id=rid,item_id=obj['id'],output_index=oi,call_id=obj['call_id'],delta=arg)
                if buf:await queue.put(buf)
                await queue.put(None)
            async def synth():
                nonlocal spoken
                while True:
                    sentence=await queue.get()
                    if sentence is None:return
                    if not sentence.strip():continue
                    u,m,k=self.upstream(self.p['tts'],'POST /v1/audio/speech'); body=voice_body(self.store,{'model':m,'input':sentence,'voice':cfg['audio']['output']['voice'],'response_format':'pcm'},self.p['tts'])
                    r=await self.app.state.client.post(u+'/audio/speech',headers=k,json=body,timeout=120); await check_upstream(r, 'TTS'); raw=pcm24(r.content,self.p['tts_rate']); self.voice_locked=True
                    await self.event('response.output_audio_transcript.delta',**common,delta=sentence); spoken+=sentence
                    for i in range(0,len(raw),4800):await self.event('response.output_audio.delta',**common,delta=base64.b64encode(raw[i:i+4800]).decode())
            async with asyncio.TaskGroup() as group:
                group.create_task(generate()); group.create_task(synth())
            self.finishing=True
            if message_started:
                if mode=='audio': await self.event('response.output_audio.done',**common); audio_done=True; await self.event('response.output_audio_transcript.done',**common,transcript=spoken); transcript_done=True; part['transcript']=spoken
                else: await self.event('response.output_text.done',**common,text=text); text_done=True; part['text']=text
            if calls:
                for oi,obj,started in calls.values():
                    if not obj['name']:raise ValueError('Missing tool name')
                    if not started:
                        await self.event('response.output_item.added',response_id=rid,output_index=oi,item=copy.deepcopy(obj))
                        for idx,entry in calls.items():
                            if entry[1] is obj: calls[idx]=(oi,obj,True); break
                    await self.event('response.function_call_arguments.done',response_id=rid,item_id=obj['id'],output_index=oi,call_id=obj['call_id'],name=obj['name'],arguments=obj['arguments'])
                # One upstream assistant message may carry multiple tool calls.
                self.history.append({'id':next(iter(calls.values()))[1]['id'],'role':'assistant','content':text or None,'tool_calls':[{'id':obj['call_id'],'type':'function','function':{'name':obj['name'],'arguments':obj['arguments']}} for _,obj,_ in calls.values()]})
            elif message_started:self.history.append({'id':iid,'role':'assistant','content':text})
        except asyncio.CancelledError: status='cancelled'; self.finishing=True
        except Exception as exc:
            status='failed'; self.finishing=True; self.trace('STATE','response_failed',{'item':{'type':type(exc).__name__}}); await self.error('Response generation failed (LLM or TTS)')
        finally:
            self.finishing=True
            if not self.closed:
                if message_started:
                    if mode=='audio':
                        part['transcript']=spoken
                        if not audio_done: await self.event('response.output_audio.done',**common)
                        if not transcript_done: await self.event('response.output_audio_transcript.done',**common,transcript=spoken)
                    else:
                        part['text']=text
                        if not text_done: await self.event('response.output_text.done',**common,text=text)
                for oi,obj in enumerate(output):
                    if obj is not item and not any(o is obj and started for _,o,started in calls.values()):
                        await self.event('response.output_item.added',response_id=rid,output_index=oi,item=copy.deepcopy(obj))
                    obj['status']='completed' if status=='completed' else 'incomplete'
                    if obj is item:await self.event('response.content_part.done',**common,part=part)
                    await self.event('response.output_item.done',response_id=rid,output_index=oi,item=obj)
                resp.update(status=status,output=output,status_details=None if status=='completed' else ({'type':'cancelled','reason':'client_cancelled'} if status=='cancelled' else {'type':'failed','error':{'type':'server_error','code':'server_error','message':'Response generation failed'}}))
                await self.event('response.done',response=resp)
            self.finishing=False

def install_ws(app,store,upstream_key,admin_guard=None):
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
        await run(ws,auth[7:].strip() if auth.lower().startswith('bearer ') else '',ws.query_params.get('model'))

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
