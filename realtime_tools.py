"""Map registered MCP tools to upstream Chat Completions functions."""
import copy
import time
import hashlib
import json
import re
import uuid
import mcp_client
import builtin_tools


def configured_servers(store, profile, cfg):
    permitted = set(profile.get('mcp_servers', []))
    current = {s['id']:s for s in mcp_client.servers(store) if s['id'] in permitted and s['enabled']}
    requested = [t for t in cfg.get('tools',[]) if isinstance(t,dict) and t.get('type')=='mcp']
    if not requested: return [(s,None) for s in current.values()]
    selected=[]; seen=set()
    for t in requested:
        label=t.get('server_label')
        if not isinstance(label,str) or label not in current or label in seen:
            raise ValueError('MCP server not enabled for this profile')
        seen.add(label); s=current[label]
        if t.get('server_url',s['url'])!=s['url'] or 'authorization' in t or 'headers' in t or 'connector_id' in t:
            raise ValueError('MCP connection settings are administrator-managed')
        if t.get('require_approval','never')!='never': raise ValueError('Interactive MCP approval not supported; use administrator-approved tools')
        allowed=t.get('allowed_tools')
        if allowed is not None and (not isinstance(allowed,list) or any(not isinstance(x,str) for x in allowed)):
            raise ValueError('allowed_tools must be a list of names')
        selected.append((s,allowed))
    return selected


# Short-lived, session-local schema cache. Never cache permissions or results.
DISCOVERY_TTL = 30.0


async def cached_tools(session, server):
    cache = getattr(session, '_mcp_discovery_cache', None)
    if cache is None:
        cache = session._mcp_discovery_cache = {}
    now = time.monotonic()
    for key, entry in list(cache.items()):
        if entry[0] <= now:
            del cache[key]
    fingerprint = hashlib.sha256(json.dumps(server, sort_keys=True).encode()).digest()
    key = server['id']
    entry = cache.get(key)
    if entry and entry[1] == fingerprint:
        return copy.deepcopy(entry[2])
    cache.pop(key, None)
    tools = await mcp_client.list_tools(server)
    if len(cache) >= 32:
        cache.pop(next(iter(cache)))
    cache[key] = (time.monotonic() + DISCOVERY_TTL, fingerprint, copy.deepcopy(tools))
    return tools


async def discover(session,cfg,functions):
    mapping={}; names={t['function']['name'] for t in functions}
    from realtime import get_profile
    if not session.mcp_authorize(): raise ValueError('Realtime authorization expired')
    live=get_profile(session.store,'realtime',session.p['id'])
    if not live: raise ValueError('Realtime profile removed')
    profile={**session.p,'mcp_servers':[x for x in session.p.get('mcp_servers',[]) if x in live.get('mcp_servers',[])]}
    # Built-ins are profile-bound, not configurable through session.update.
    permitted=set(session.p.get('builtin_tools',[])) & set(live.get('builtin_tools',[]))
    visible=[]
    for name,t in builtin_tools.TOOLS.items():
        if name not in permitted: continue
        config=builtin_tools.settings(session.store,name)
        if not config['enabled'] or not builtin_tools.available(name): continue
        alias='builtin__'+name
        if alias in names:
            alias=alias[:45]+'_'+hashlib.sha256(('builtin\0'+name).encode()).hexdigest()[:18]
        if alias in names: raise ValueError('Duplicate tool alias')
        names.add(alias)
        schema=t['input_schema']
        description=t['description']
        if name=='web_search':
            language=builtin_tools.ANSWER_LANGUAGES[config['answer_language']][0]
            description+=f' Present the research findings to the user in {language}.'
        mapping[alias]=({'id':'builtin','provider':'builtin','settings':config},name,schema)
        visible.append({'description':description,'input_schema':schema,'name':name})
        functions.append({'type':'function','function':{'name':alias,'description':description,'parameters':schema}})
    if visible:
        iid='item_'+uuid.uuid4().hex
        item={'id':iid,'type':'mcp_list_tools','server_label':'builtin','tools':visible}
        await session.event('mcp_list_tools.in_progress',item_id=iid)
        await session.event('conversation.item.added',item=item)
        await session.event('conversation.item.done',item=item)
        await session.event('mcp_list_tools.completed',item_id=iid)
    for server,allowed in configured_servers(session.store,profile,cfg):
        sid=server['id']; iid='item_'+uuid.uuid4().hex
        if not session.mcp_authorize(): raise ValueError('Realtime authorization expired')
        await session.event('mcp_list_tools.in_progress',item_id=iid)
        try:
            tools=await cached_tools(session,server)
            visible=[]
            for t in tools:
                name=t['name']
                if not mcp_client.permits(server,name) or (allowed is not None and name not in allowed): continue
                alias=re.sub(r'[^A-Za-z0-9_-]','_',sid+'__'+name)
                if len(alias)>64 or alias in names:
                    alias=alias[:45]+'_'+hashlib.sha256((sid+'\0'+name).encode()).hexdigest()[:18]
                if alias in names: raise ValueError('Duplicate tool alias')
                if len(mapping)>=128: raise ValueError('Too many MCP tools across servers')
                names.add(alias); mapping[alias]=(server,name,t['input_schema'])
                visible.append(t)
                functions.append({'type':'function','function':{'name':alias,'description':t['description'],'parameters':t['input_schema']}})
            item={'id':iid,'type':'mcp_list_tools','server_label':sid,'tools':visible}
            await session.event('conversation.item.added',item=item)
            await session.event('conversation.item.done',item=item)
            await session.event('mcp_list_tools.completed',item_id=iid)
        except Exception:
            # Fail closed rather than silently answering without expected tools.
            await session.event('mcp_list_tools.failed',item_id=iid)
            raise
    return mapping


async def execute(session, target, arguments):
    server,name,schema=target
    try:
        if not session.mcp_authorize(): raise ValueError('Realtime authorization expired')
        if server.get('provider')=='builtin':
            from realtime import get_profile
            profile=get_profile(session.store,'realtime',session.p['id'])
            config=builtin_tools.settings(session.store,name)
            if not profile or name not in profile.get('builtin_tools',[]) or name not in session.p.get('builtin_tools',[]) or not config['enabled'] or config!=server['settings']:
                raise ValueError('Builtin permission changed')
            if len(arguments.encode())>65536: raise ValueError('Arguments too large')
            return await builtin_tools.run(session.store,name,json.loads(arguments),config,'Realtime',
                client=session.app.state.client,resolve=session.upstream,default_model=session.p.get('llm'))
        # Re-check current administrator policy and prevent execution after URL/credential change.
        current=next((s for s in mcp_client.servers(session.store) if s['id']==server['id']),None)
        from realtime import get_profile
        profile=get_profile(session.store,'realtime',session.p['id'])
        if not profile or server['id'] not in profile.get('mcp_servers',[]) or current!=server or not mcp_client.permits(current,name):
            raise ValueError('MCP permission changed')
        if len(arguments.encode())>65536: raise ValueError('Arguments too large')
        args=json.loads(arguments)
        if not isinstance(args,dict): raise ValueError('Arguments must be an object')
        import jsonschema
        # Do not resolve remote $ref URLs from tool schemas.
        from referencing import Registry
        validator=jsonschema.validators.validator_for(schema)
        validator.check_schema(schema)
        validator(schema,registry=Registry()).validate(args)
        return await mcp_client.call_tool(current,name,args)
    except Exception:
        return json.dumps({'isError':True,'error':('Built-in tool failed or not permitted' if server.get('provider')=='builtin' else 'MCP call failed or not permitted; execution may have occurred')+'; do not retry automatically'}),True
