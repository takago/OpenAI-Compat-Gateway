"""Brave Web Search with a shared, persistent local request budget."""
import asyncio
import json
import re
import ssl
from datetime import datetime, timezone
from html import unescape

import httpx

from .web_search import select

ENDPOINT = 'https://api.search.brave.com/res/v1/web/search'
KEY = 'web_search:brave_key'


class BraveError(ValueError):
    pass


def month():
    return datetime.now(timezone.utc).strftime('%Y-%m')


def status(store):
    current = month()
    return dict(configured=bool(store and store.setting(KEY)), month=current,
                used=int(store.setting('brave_usage:'+current) or 0) if store else 0)


def reserve(store, limit):
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        name = 'brave_usage:'+month()
        row = db.execute('SELECT value FROM settings WHERE name=?',(KEY,)).fetchone()
        if not row or not row[0]:
            raise BraveError('Brave API key not configured')
        count = db.execute('SELECT value FROM settings WHERE name=?',(name,)).fetchone()
        used = int(count[0]) if count else 0
        if used >= limit:
            raise BraveError('Brave monthly request limit reached')
        db.execute('INSERT OR REPLACE INTO settings(name,value) VALUES(?,?)',(name,str(used+1)))
        return row[0]


def parameters(query, settings):
    code = settings['language'].strip().lower().replace('_','-')
    base = code.split('-')[0]
    lang = {'ja':'jp','zh':'zh-hant' if code in ('zh-tw','zh-hk','zh-hant') else 'zh-hans',
            'pt':'pt-pt' if code=='pt-pt' else 'pt-br','no':'nb'}.get(base,base)
    params = dict(q=' '.join(query.split()[:75]),count=min(20,settings['max_results']),
                  country='JP' if lang=='jp' else 'ALL',text_decorations='false')
    if lang in 'ar eu bn bg ca zh-hans zh-hant hr cs da nl en et fi fr gl de el gu he hi hu is it jp kn ko lv lt ms ml mr nb pl pt-br pt-pt pa ro ru sr sk sl es sv ta te th tr uk vi'.split():
        params['search_lang'] = lang
    if settings['safesearch']:
        params['safesearch'] = {'0':'off','1':'moderate','2':'strict'}[settings['safesearch']]
    return params


def plain(value):
    return unescape(re.sub(r'</?(?:strong|b|em)>','',value,flags=re.I)) if isinstance(value,str) else ''


async def search(args,settings,page=1):
    params = parameters(args['query'],settings)
    trace = settings.get('_trace')
    if trace is not None:
        trace.update(params=params)
    async with asyncio.timeout(min(12,settings['timeout'])):
        async with httpx.AsyncClient(timeout=12,trust_env=False,follow_redirects=False,
                                     verify=ssl.create_default_context()) as client:
            key = await asyncio.to_thread(reserve,settings['_store'],settings['brave_limit'])
            headers = {'Accept':'application/json','X-Subscription-Token':key}
            async with client.stream('GET',ENDPOINT,params=params,headers=headers) as response:
                if response.status_code in (401,403):
                    raise BraveError('Brave API key rejected or subscription unavailable')
                if response.status_code==429:
                    raise BraveError('Brave rate or plan limit reached')
                response.raise_for_status()
                raw=bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw)>5*1024*1024:
                        raise ValueError('Search response too large')
    data=json.loads(raw)
    if not isinstance(data,dict) or data.get('error') or not ('web' in data or 'query' in data):
        raise BraveError('Invalid Brave response')
    web=data.get('web') or {}
    items=web.get('results',[]) if isinstance(web,dict) else None
    if not isinstance(items,list):
        raise BraveError('Invalid Brave response')
    rows=select([dict(url=r.get('url'),title=plain(r.get('title')),content=plain(r.get('description')),
                      publishedDate=r.get('page_age'),engine='brave') for r in items[:20] if isinstance(r,dict)],
                params['count'])
    if trace is not None:
        trace.update(received=len(items),returned=len(rows),
                     results=[{**r,'content':r.get('content','')[:160]} for r in rows])
    return dict(results=rows,received=len(items))
