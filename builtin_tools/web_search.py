import asyncio
import json
import ssl
import httpx

async def search(args, settings):
    url=settings['url']
    if not url: raise ValueError('Configure SearXNG URL first')
    params={'q':args['query'],'format':'json','language':args.get('language',settings['language'])}
    for key in ('categories','time_range'):
        if args.get(key): params[key]=args[key]
    count=args.get('max_results',settings['max_results'])
    async with asyncio.timeout(settings['timeout']):
        async with httpx.AsyncClient(timeout=settings['timeout'],follow_redirects=False,trust_env=False,verify=ssl.create_default_context()) as client:
            async with client.stream('GET',url+'/search',params=params,headers={'Accept-Encoding':'identity'}) as response:
                response.raise_for_status()
                if response.headers.get('content-encoding','identity').lower()!='identity': raise ValueError('Unexpected compressed response')
                raw=bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw)>5*1024*1024: raise ValueError('Search response too large')
    data=json.loads(raw)
    if not isinstance(data.get('results'),list): raise ValueError('Invalid SearXNG JSON response')
    results=[]
    for item in data['results'][:count]:
        if not isinstance(item,dict): continue
        r={k:str(item[k])[:limit] for k,limit in [('title',300),('url',2048),('content',800),('publishedDate',100)] if item.get(k) is not None}
        if len(json.dumps(results+[r],ensure_ascii=False).encode())>58000: break
        results.append(r)
    return {'query':args['query'],'results':results,'source':'SearXNG','untrusted_external_content':True}
