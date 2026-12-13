"""Keyless HTML search. Never follow links while parsing results."""
import asyncio
import ssl
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

from .web_search import clean, select

ENDPOINT = 'https://html.duckduckgo.com/html/'


def parse(raw):
    from lxml import html
    if not raw.strip() or b'anomaly.js' in raw or b'anomaly-modal' in raw:
        raise ValueError('DuckDuckGo challenge or empty response')
    root = html.fromstring(raw, parser=html.HTMLParser(encoding='utf-8', no_network=True))
    items = []
    for block in root.xpath('//div[contains(concat(" ",normalize-space(@class)," ")," result ")]')[:100]:
        if 'result--ad' in block.get('class','').split():
            continue
        anchors = block.xpath('.//a[contains(concat(" ",normalize-space(@class)," ")," result__a ")]')
        if not anchors:
            continue
        link = anchors[0]
        try:
            url = urljoin(ENDPOINT, link.get('href',''))
            target = urlsplit(url)
            if target.hostname in ('duckduckgo.com','www.duckduckgo.com','html.duckduckgo.com'):
                if target.path.rstrip('/') != '/l':
                    continue
                url = parse_qs(target.query).get('uddg',[''])[0]
        except ValueError:
            continue
        snippets = block.xpath('.//*[contains(concat(" ",normalize-space(@class)," ")," result__snippet ")]')
        items.append(dict(title=clean(link.text_content(),300),url=url,engine='duckduckgo',
                          content=clean(snippets[0].text_content(),800) if snippets else ''))
    if not items and not root.xpath('//*[contains(@class,"no-results")]') and b'No results found' not in raw:
        raise ValueError('DuckDuckGo unexpected HTML')
    return items


async def search(args, settings, page=1):
    params = {'q':args['query']}
    trace = settings.get('_trace')
    count = min(5, settings['max_results'])
    if trace is not None:
        trace.update(params=params, max_results=count)
    headers = {'User-Agent':'Mozilla/5.0 (compatible; OpenAI-Compat-Gateway/1.0)',
               'Accept-Encoding':'identity'}
    async with asyncio.timeout(min(10,settings['timeout'])):
        async with httpx.AsyncClient(trust_env=False,verify=ssl.create_default_context(),
                                     timeout=10,follow_redirects=False) as client:
            async with client.stream('GET',ENDPOINT,params=params,headers=headers) as response:
                response.raise_for_status()
                if response.status_code == 202:
                    raise ValueError('DuckDuckGo challenge or empty response')
                if response.headers.get('content-encoding','identity').lower()!='identity':
                    raise ValueError('Unexpected compressed response')
                raw = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw)>2*1024*1024:
                        raise ValueError('Search response too large')
    items = await asyncio.to_thread(parse,bytes(raw))
    rows = select(items,count)
    if trace is not None:
        trace.update(received=len(items),returned=len(rows),
                     results=[{**r,'content':r.get('content','')[:160]} for r in rows])
    return dict(results=rows,received=len(items))
