"""Administrator-registered Streamable HTTP MCP servers (SDK v1)."""
import asyncio
import json
import re
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
import httpx

ID = re.compile(r'[A-Za-z0-9_-]{1,48}\Z')
MAX_TOOLS = 128
MAX_OUTPUT = 65536


def _stored_servers(store):
    if store is None:
        return []
    with store.db() as db:
        return [json.loads(r[0]) for r in db.execute('SELECT data FROM mcp_servers ORDER BY id')]


def _public(row):
    # Explicit allowlist: credentials never reach admin state.
    result = {k: row[k] for k in ('id','url','timeout','enabled','allow_all','allowed_tools')}
    result.update(auth_type=row.get('auth_type', 'none'), auth_header=row.get('auth_header','Authorization'),
                  auth_prefix=row.get('auth_prefix','Bearer'), has_api_key=bool(row.get('api_key')))
    # Legacy authenticated servers must not silently connect without authentication.
    if row.get('key_env'):
        result.update(auth_type='api_key', has_api_key=False)
    return result


def public_servers(store):
    return [_public(row) for row in _stored_servers(store)]


def servers(store):
    result = []
    for row in _stored_servers(store):
        server = _public(row)
        if server['auth_type'] == 'api_key':
            if row.get('api_key'):
                server['api_key'] = row['api_key']
            else:
                server['_credential_unavailable'] = True
        result.append(server)
    return result


def validate_server(p):
    if not isinstance(p, dict) or not isinstance(p.get('id'), str) or not ID.fullmatch(p['id']):
        raise ValueError('Invalid MCP server ID')
    url = p.get('url', '')
    if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() for c in url):
        raise ValueError('Invalid MCP URL')
    u = urlsplit(url)
    if u.scheme not in ('http', 'https') or not u.hostname or u.username or u.password or u.fragment or u.query:
        raise ValueError('MCP URL must be HTTP(S), without credentials, query or fragment')
    _ = u.port
    if p.get('key_env'):
        raise ValueError('Environment variable credentials are no longer supported')
    auth = p.get('auth_type', 'none')
    if auth not in ('none', 'api_key'):
        raise ValueError('Invalid authentication type')
    header = p.get('auth_header', 'Authorization') if auth == 'api_key' else 'Authorization'
    prefix = p.get('auth_prefix', 'Bearer') if auth == 'api_key' else 'Bearer'
    if not isinstance(header,str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}", header) or header.lower() in {'host','content-length','transfer-encoding','connection','accept','content-type','mcp-session-id','mcp-protocol-version','proxy-authorization','cookie'}:
        raise ValueError('Invalid credential header')
    if not isinstance(prefix,str) or len(prefix)>128 or any(not 32<=ord(c)<=126 for c in prefix):
        raise ValueError('Invalid credential prefix')
    key = p.get('api_key', '')
    if not isinstance(key,str) or len(key)>8192 or any(not 33<=ord(c)<=126 for c in key):
        raise ValueError('Invalid API key')
    if auth == 'none' and key:
        raise ValueError('API key requires API key authentication')
    allowed = p.get('allowed_tools', [])
    if not isinstance(allowed, list) or len(allowed)>MAX_TOOLS or any(not isinstance(x,str) or not x or len(x)>256 for x in allowed):
        raise ValueError('Invalid allowed_tools')
    timeout = int(p.get('timeout', 30))
    if not 1 <= timeout <= 300:
        raise ValueError('Timeout must be 1–300 seconds')
    for field in ('enabled','allow_all'):
        if field in p and not isinstance(p[field],bool):
            raise ValueError('Invalid '+field)
    return dict(id=p['id'], url=url, auth_type=auth, auth_header=header, auth_prefix=prefix.strip(), timeout=timeout, enabled=p.get('enabled',False), allow_all=p.get('allow_all',False), allowed_tools=list(dict.fromkeys(allowed)))


def save_server(store, payload):
    server = validate_server(payload)
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT data FROM mcp_servers WHERE id=?',(server['id'],)).fetchone()
        old = json.loads(row[0]) if row else {}
        if server['auth_type'] == 'api_key':
            key = payload.get('api_key','')
            if key:
                server['api_key'] = key
            elif old.get('api_key') and old.get('url') == server['url']:
                # Blank on edit retains the existing key, without returning it to the client.
                server['api_key'] = old['api_key']
            else:
                raise ValueError('API key required (also when changing the endpoint URL)')
        db.execute('INSERT INTO mcp_servers VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',(server['id'],json.dumps(server)))
    return _public(server)


def auth_headers(server):
    if server.get('key_env'):
        raise ValueError('Legacy MCP credentials must be reconfigured')
    if server.get('auth_type','none') == 'none':
        return {}
    secret = server.get('api_key')
    if not secret or server.get('_credential_unavailable'):
        raise ValueError('MCP credential is not configured')
    prefix = server.get('auth_prefix','Bearer')
    return {server.get('auth_header','Authorization'): (prefix+' ' if prefix else '')+secret}


def permits(server, name):
    return server['enabled'] and (server['allow_all'] or name in server['allowed_tools'])


def make_http_client(headers=None, timeout=None, auth=None):
    # No redirects: avoid silently switching to an unregistered endpoint.
    return httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth, follow_redirects=False)


@asynccontextmanager
async def connect(server):
    # Lazy import: ordinary Gateway use does not require MCP dependencies.
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from datetime import timedelta
    headers = auth_headers(server)
    timeout = timedelta(seconds=server['timeout'])
    async with streamablehttp_client(server['url'], headers=headers, timeout=timeout, sse_read_timeout=timeout, httpx_client_factory=make_http_client) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def list_tools(server):
    async with asyncio.timeout(server['timeout']):
        async with connect(server) as session:
            result = []; cursor = None; seen = set()
            while True:
                page = await session.list_tools(cursor=cursor)
                for t in page.tools:
                    tool=dict(name=t.name, description=t.description or '', input_schema=t.inputSchema)
                    if len(json.dumps(tool).encode())>65536 or not isinstance(t.inputSchema,dict): raise ValueError('Invalid or oversized MCP tool definition')
                    result.append(tool)
                    if len(result)>MAX_TOOLS:
                        raise ValueError('Too many MCP tools')
                cursor = page.nextCursor
                if not cursor: return result
                if cursor in seen: raise ValueError('Repeated MCP cursor')
                seen.add(cursor)


async def call_tool(server, name, arguments):
    if not permits(server,name): raise ValueError('MCP tool not permitted')
    async with asyncio.timeout(server['timeout']):
        async with connect(server) as session:
            result = await session.call_tool(name, arguments=arguments)
            data = result.model_dump(mode='json', exclude_none=True, by_alias=True)
            # Do not forward private metadata or binary media into text-only LLMs.
            content = []
            for item in data.get('content', []):
                if item.get('type') == 'text': content.append({'type':'text','text':item.get('text','')})
                else: content.append({'type':item.get('type','unknown'),'omitted':True})
            safe = {'content':content,'isError':bool(data.get('isError'))}
            if 'structuredContent' in data: safe['structuredContent']=data['structuredContent']
            output = json.dumps(safe,ensure_ascii=False)
            if len(output.encode()) > MAX_OUTPUT:
                return json.dumps({'isError':True,'error':'MCP output exceeds 64 KiB'}), True
            return output, safe['isError']
