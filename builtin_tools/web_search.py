"""One SearXNG request. Preserve upstream ranking within each snippet group."""
import asyncio
import json
import ssl
from urllib.parse import urlsplit
import httpx


def clean(value, limit):
    return ' '.join(value.split())[:limit] if isinstance(value, str) else ''


def candidate(item):
    if not isinstance(item, dict):
        return None
    url = item.get('url')
    if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() for c in url):
        return None
    try:
        u = urlsplit(url)
        if u.scheme not in ('http', 'https') or not u.hostname or u.username is not None:
            return None
        _ = u.port
    except ValueError:
        return None
    row = {'url': url}
    for field, limit in [('title', 300), ('content', 800), ('publishedDate', 100)]:
        value = clean(item.get(field), limit)
        if value:
            row[field] = value
    if not (row.get('title') or row.get('content')):
        return None
    engines = item.get('engines') or [item.get('engine')]
    if isinstance(engines, list):
        names = [clean(e, 48) for e in engines[:5] if isinstance(e, str) and e.strip()]
        if names:
            row['engines'] = names
    score = item.get('score')
    if type(score) in (int, float) and -1e9 < score < 1e9:
        row['score'] = round(score, 4)
    return (u.scheme, u.netloc.lower(), u.path or '/', u.query), row


def select(items, count):
    unique = {}
    for item in items:
        pair = candidate(item)
        if pair:
            key, row = pair
            if key not in unique or (row.get('content') and not unique[key].get('content')):
                unique[key] = row
    results = []
    for row in sorted(unique.values(), key=lambda r: not r.get('content')):
        results.append(row)
        if len(results) == count:
            break
    return results


async def search(args, settings, page=1):
    url = settings['url']
    if not url:
        raise ValueError('Configure SearXNG URL first')
    query = args['query'].strip()
    if not query:
        raise ValueError('Empty query')
    params = {'q': query, 'format': 'json'}
    if page > 1:
        params['pageno'] = page
    if settings['language']:
        params['language'] = settings['language']
    for key in ('engines', 'categories', 'safesearch'):
        if settings.get(key):
            params[key] = settings[key]
    count = settings['max_results']
    trace = settings.get('_trace')
    if trace is not None:
        trace.update(params=params, max_results=count)
    async with asyncio.timeout(min(10, settings['timeout'])):
        async with httpx.AsyncClient(timeout=settings['timeout'], follow_redirects=False,
                                     trust_env=False, verify=ssl.create_default_context()) as client:
            async with client.stream('GET', url+'/search', params=params,
                                     headers={'Accept-Encoding': 'identity'}) as response:
                response.raise_for_status()
                if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                    raise ValueError('Unexpected compressed response')
                raw = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw) > 5*1024*1024:
                        raise ValueError('Search response too large')
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get('results'), list):
        raise ValueError('Invalid SearXNG JSON response')
    items = data['results'][:250]
    results = select(items, count)
    output = dict(query=query, results=results, source='SearXNG',
                  untrusted_external_content=True, received=len(items))
    failures = data.get('unresponsive_engines')
    if isinstance(failures, list) and failures:
        output['unresponsive_engines'] = [[clean(e[0], 48), clean(e[1], 80)]
                                          for e in failures[:10] if isinstance(e, list) and len(e) >= 2]
    if trace is not None:
        trace.update(received=len(items), returned=len(results),
                     unresponsive_engines=output.get('unresponsive_engines', []),
                     results=[{**r, 'content': r.get('content', '')[:160]} for r in results])
    return output
