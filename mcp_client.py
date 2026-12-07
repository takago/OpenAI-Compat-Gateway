"""Administrator-registered Streamable HTTP MCP servers (SDK v1)."""
import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
import httpx

ID = re.compile(r'[A-Za-z0-9_-]{1,48}\Z')
MAX_TOOLS = 128
MAX_OUTPUT = 65536


def servers(store):
    if store is None:
        return []
    with store.db() as db:
        return [json.loads(r[0]) for r in db.execute('SELECT data FROM mcp_servers ORDER BY id')]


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
    env = p.get('key_env', '')
    if not isinstance(env, str) or (env and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', env)):
        raise ValueError('Invalid credential environment variable')
    allowed = p.get('allowed_tools', [])
    if not isinstance(allowed, list) or len(allowed)>MAX_TOOLS or any(not isinstance(x,str) or not x or len(x)>256 for x in allowed):
        raise ValueError('Invalid allowed_tools')
    timeout = int(p.get('timeout', 30))
    if not 1 <= timeout <= 300:
        raise ValueError('Timeout must be 1–300 seconds')
    for field in ('enabled','allow_all'):
        if field in p and not isinstance(p[field],bool):
            raise ValueError('Invalid '+field)
    return dict(id=p['id'], url=url, key_env=env, timeout=timeout, enabled=p.get('enabled',False), allow_all=p.get('allow_all',False), allowed_tools=list(dict.fromkeys(allowed)))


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
    headers = {}
    if server['key_env']:
        secret = os.getenv(server['key_env'])
        if not secret:
            raise ValueError('MCP credential is not configured')
        headers['Authorization'] = 'Bearer '+secret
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
