"""Public-only HTTP fetch: pin the validated IP, preserve TLS hostname, recheck redirects."""
import asyncio
import ipaddress
import json
import socket
import ssl
import httpx

MAX_BYTES=5*1024*1024

def public_ip(value):
    ip=ipaddress.ip_address(value)
    if isinstance(ip,ipaddress.IPv6Address) and (ip.ipv4_mapped or ip.sixtofour or ip.teredo): return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_private)

async def pin(url):
    u=httpx.URL(url)
    if u.scheme not in ('http','https') or not u.host or u.userinfo or u.port not in (None,80,443) or len(str(u))>2048:
        raise ValueError('Only public HTTP(S) on standard ports is allowed')
    host=u.raw_host.decode('ascii')
    if '%' in host: raise ValueError('Invalid host')
    addresses=await asyncio.get_running_loop().getaddrinfo(host,u.port or (443 if u.scheme=='https' else 80),type=socket.SOCK_STREAM)
    ips=list(dict.fromkeys(a[4][0] for a in addresses))
    if not ips or not all(public_ip(ip) for ip in ips): raise ValueError('Non-public address blocked')
    return u,u.copy_with(host=ips[0]),host

async def fetch(args, settings):
    url=args['url']
    async with asyncio.timeout(settings['timeout']):
        for hop in range(6):
            original,pinned,host=await pin(url)
            # New client per hop prevents connection reuse across different TLS hostnames.
            async with httpx.AsyncClient(timeout=settings['timeout'],trust_env=False,verify=ssl.create_default_context(),follow_redirects=False) as client:
                async with client.stream('GET',pinned,headers={'Host':original.netloc.decode('ascii'),'User-Agent':'OpenAI-Compat-Gateway/1.0','Accept-Encoding':'identity'},extensions={'sni_hostname':host}) as response:
                    if response.status_code in (301,302,303,307,308):
                        url=str(original.join(response.headers['location'])); continue
                    response.raise_for_status()
                    mime=response.headers.get('content-type','').split(';')[0].strip().lower()
                    if mime not in ('text/html','application/xhtml+xml','text/plain'): raise ValueError('Unsupported content type')
                    if response.headers.get('content-encoding','identity').lower()!='identity': raise ValueError('Unexpected compressed response')
                    raw=bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        raw.extend(chunk)
                        if len(raw)>MAX_BYTES: raise ValueError('Page too large')
                    encoding=response.encoding or 'utf-8'
            if mime=='text/plain': text=raw.decode(encoding,errors='replace')
            else:
                import trafilatura
                text=await asyncio.to_thread(trafilatura.extract,bytes(raw),url=str(original),output_format='markdown',include_links=True,include_tables=True,include_comments=False,with_metadata=True)
            if not text or not text.strip(): raise ValueError('No extractable page content')
            limit=settings['max_chars']
            return {'url':str(original),'content':text[:limit],'truncated':len(text)>limit,'untrusted_external_content':True}
        raise ValueError('Too many redirects')


def web_error(exc):
    """Expose stable causes only, never HTTP bodies or exception reprs."""
    import jsonschema
    from .brave import BraveError
    if isinstance(exc,BraveError): return str(exc)
    if isinstance(exc, json.JSONDecodeError):
        return 'Invalid JSON response'
    if isinstance(exc, jsonschema.ValidationError):
        return 'Invalid tool arguments'
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return 'Timeout'
    if isinstance(exc, httpx.HTTPStatusError):
        return f'HTTP {exc.response.status_code}'
    if isinstance(exc, (httpx.RequestError, OSError)):
        return 'Connection failed'
    if isinstance(exc, ValueError) and str(exc) in {
        'DuckDuckGo challenge or empty response', 'DuckDuckGo unexpected HTML',
        'Search incomplete: engine or page failures', 'Empty query', 'Select an available search model', 'Invalid search model output', 'No valid source IDs', 'Configure SearXNG URL first', 'Search response too large',
        'Invalid SearXNG JSON response', 'Unsupported content type',
        'Unexpected compressed response', 'No extractable page content',
        'Page too large', 'Too many redirects', 'Tool output too large'
    }:
        return str(exc)
    return 'Invalid response or unavailable resource'
