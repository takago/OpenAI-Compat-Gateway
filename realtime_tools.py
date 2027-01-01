"""Map registered MCP tools to upstream Chat Completions functions."""
import asyncio
import copy
import logging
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
DISCOVERY_TIMEOUT = 3.0
FAILURE_COOLDOWN = 30.0
MAX_CACHE_SERVERS = 32
LOG = logging.getLogger('compat_gateway.realtime.mcp')


class MCPUnavailable(Exception):
    """A temporarily unavailable external server (not an authorization error)."""


def _state(session, attr):
    owner = getattr(session, 'parent', None) or session
    state = getattr(owner, attr, None)
    if state is None:
        state = {}
        setattr(owner, attr, state)
    return state


def _fingerprint(server):
    return hashlib.sha256(json.dumps(server, sort_keys=True).encode()).digest()


def _prune_expired(entries):
    now = time.monotonic()
    for key, entry in list(entries.items()):
        if entry[0] <= now:
            del entries[key]


def _put_bounded(entries, key, value):
    if len(entries) >= MAX_CACHE_SERVERS and key not in entries:
        entries.pop(next(iter(entries)))
    entries[key] = value


def _cooling_down(session, server):
    failures = _state(session, '_mcp_failures')
    _prune_expired(failures)
    entry = failures.get(server['id'])
    return bool(entry and entry[1] == _fingerprint(server))


def _mark_failure(session, server, stage, exc):
    sid = server['id']
    fingerprint = _fingerprint(server)
    cache = _state(session, '_mcp_discovery_cache')
    if sid in cache and cache[sid][1] == fingerprint:
        cache.pop(sid, None)
    failures = _state(session, '_mcp_failures')
    _put_bounded(failures, sid, (time.monotonic() + FAILURE_COOLDOWN, fingerprint))
    # Exception strings/tracebacks can contain endpoint credentials or tool data.
    LOG.warning('MCP server=%s stage=%s failure=%s cooldown=%ss',
                sid, stage, type(exc).__name__, FAILURE_COOLDOWN)



async def cached_tools(session, server):
    if _cooling_down(session, server):
        raise MCPUnavailable('MCP server is temporarily unavailable')
    cache = _state(session, '_mcp_discovery_cache')
    _prune_expired(cache)
    fingerprint = _fingerprint(server)
    key = server['id']
    entry = cache.get(key)
    if entry and entry[1] == fingerprint:
        return copy.deepcopy(entry[2])
    cache.pop(key, None)
    try:
        # Bound the entire discovery, including the SDK initialization/cleanup.
        async with asyncio.timeout(min(server['timeout'], DISCOVERY_TIMEOUT)):
            tools = await mcp_client.list_tools(server)
    except Exception as exc:
        _mark_failure(session, server, 'discovery', exc)
        raise MCPUnavailable('MCP tool discovery failed') from None
    _put_bounded(cache, key, (time.monotonic() + DISCOVERY_TTL, fingerprint, copy.deepcopy(tools)))
    return tools


async def discover(session,cfg,functions,unavailable=None):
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
    # Validate selections before network I/O. Configuration and authorization
    # errors are not treated as connectivity failures.
    selected = configured_servers(session.store,profile,cfg)
    requests = [(server, allowed, 'item_'+uuid.uuid4().hex) for server,allowed in selected]
    for server,allowed,iid in requests:
        await session.event('mcp_list_tools.in_progress',item_id=iid)

    async def fetch(server):
        try:
            return await cached_tools(session,server)
        except MCPUnavailable:
            return None

    # All selected servers are probed concurrently. A stopped server cannot
    # multiply the response delay by the number of registered servers.
    results = await asyncio.gather(*(fetch(server) for server,_,_ in requests))
    if not session.mcp_authorize(): raise ValueError('Realtime authorization expired')
    for (server,allowed,iid),tools in zip(requests,results):
        sid=server['id']
        try:
            if tools is None: raise MCPUnavailable('MCP tool discovery failed')
            # Stage the entire server's tools before adding any of them. A
            # malformed schema/alias or capacity failure cannot leak a partial list.
            visible=[]; staged={}; staged_functions=[]
            for t in tools:
                name=t['name']
                if not mcp_client.permits(server,name) or (allowed is not None and name not in allowed): continue
                alias=re.sub(r'[^A-Za-z0-9_-]','_',sid+'__'+name)
                if len(alias)>64 or alias in names or alias in staged:
                    alias=alias[:45]+'_'+hashlib.sha256((sid+'\0'+name).encode()).hexdigest()[:18]
                if alias in names or alias in staged: raise ValueError('Duplicate tool alias')
                if len(mapping)+len(staged)>=128: raise ValueError('Too many MCP tools across servers')
                staged[alias]=(server,name,t['input_schema'])
                visible.append(t)
                staged_functions.append({'type':'function','function':{'name':alias,'description':t['description'],'parameters':t['input_schema']}})
        except Exception as exc:
            if not isinstance(exc, MCPUnavailable):
                # Mapping depends on this response's tool set and capacity;
                # do not mark a reachable server offline for such a failure.
                LOG.warning('MCP server=%s stage=tool_mapping failure=%s',sid,type(exc).__name__)
            if unavailable is not None: unavailable.append(sid)
            # server_label is a Gateway diagnostic extension to the GA event.
            await session.event('mcp_list_tools.failed',item_id=iid,server_label=sid)
            continue
        names.update(staged); mapping.update(staged); functions.extend(staged_functions)
        item={'id':iid,'type':'mcp_list_tools','server_label':sid,'tools':visible}
        await session.event('conversation.item.added',item=item)
        await session.event('conversation.item.done',item=item)
        await session.event('mcp_list_tools.completed',item_id=iid)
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
        if _cooling_down(session,current):
            return json.dumps({'isError':True,'error':'MCP server temporarily unavailable; do not retry automatically'}),True
        try:
            return await mcp_client.call_tool(current,name,args)
        except Exception as exc:
            _mark_failure(session,current,'execution',exc)
            raise
    except Exception:
        return json.dumps({'isError':True,'error':('Built-in tool failed or not permitted' if server.get('provider')=='builtin' else 'MCP call failed or not permitted; execution may have occurred')+'; do not retry automatically'}),True
