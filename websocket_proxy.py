"""Authenticated, protocol-agnostic WebSocket forwarding for passthrough keys."""
from __future__ import annotations

import asyncio
import logging
import time
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, WebSocketException

LOG = logging.getLogger('compat_gateway')
MAX_MESSAGE = 16 * 1024 * 1024


class NoRedirectConnect(connect):
    """Never send backend credentials to a redirect destination."""
    def process_redirect(self, exc):
        return exc


def target_url(base, raw_path, query):
    p = urlsplit(base)
    path = raw_path.decode('ascii')
    if '?' in path or '#' in path:
        raise ValueError('Invalid path')
    q = query.decode('ascii')
    if '#' in q or any(ord(c) < 32 or ord(c) == 127 for c in q):
        raise ValueError('Invalid query')
    return urlunsplit(('wss' if p.scheme == 'https' else 'ws', p.netloc,
                       p.path.rstrip('/') + path[3:], q, ''))


async def safe_close(ws, code, reason=''):
    try:
        await ws.close(code=code, reason=reason)
    except (RuntimeError, WebSocketDisconnect, OSError):
        pass


def close_code(code):
    return code if code in (1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011, 1012, 1013, 1014) or 3000 <= code <= 4999 else 1011


async def relay(ws, remote, authorized):
    async def upload():
        while True:
            msg = await ws.receive()
            if msg['type'] == 'websocket.disconnect':
                await remote.close(code=close_code(msg.get('code', 1000)))
                return
            if not authorized():
                await safe_close(ws, 1008, 'Authorization expired')
                return
            data = msg.get('bytes')
            if data is None:
                data = msg.get('text')
            if data is not None:
                if len(data if isinstance(data, bytes) else data.encode()) > MAX_MESSAGE:
                    await safe_close(ws, 1009, 'Message too large')
                    return
                await remote.send(data)

    async def download():
        try:
            async for data in remote:
                if not authorized():
                    await safe_close(ws, 1008, 'Authorization expired')
                    return
                if isinstance(data, bytes):
                    await ws.send_bytes(data)
                else:
                    await ws.send_text(data)
        except ConnectionClosed as exc:
            await safe_close(ws, close_code(exc.rcvd.code if exc.rcvd else 1011))
            return
        await safe_close(ws, close_code(remote.close_code or 1000))

    async def monitor():
        while True:
            await asyncio.sleep(2)
            if not authorized():
                await safe_close(ws, 1008, 'Authorization expired')
                return

    tasks = [asyncio.create_task(fn()) for fn in (upload, download, monitor)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def create_proxy_ws(store, upstream_key, validate_path):
    async def proxy_socket(ws: WebSocket, path: str):
        raw = ws.scope.get('raw_path', ws.url.path.encode())
        try:
            validate_path(raw)
        except HTTPException:
            await safe_close(ws, 1008)
            return
        auth = ws.headers.get('authorization', '')
        secret = auth[7:].strip() if auth.lower().startswith('bearer ') else ''
        backend = store.dedicated_backend_for(secret) if secret and len(secret) <= 512 else None
        if not backend:
            await safe_close(ws, 1008, 'Passthrough key required')
            return
        start = time.monotonic()
        status = 502
        try:
            key = upstream_key(backend)
            url = target_url(backend['url'], raw, ws.scope.get('query_string', b''))
            headers = {'Authorization': 'Bearer ' + key} if key else {}
            offered = ws.scope.get('subprotocols', [])

            def authorized():
                current = store.dedicated_backend_for(secret)
                return bool(current and current['id'] == backend['id'] and current['url'] == backend['url']
                            and current['dedicated_key_id'] == backend['dedicated_key_id'])

            async with NoRedirectConnect(url, additional_headers=headers, proxy=None,
                    origin=ws.headers.get('origin'), subprotocols=offered or None,
                    open_timeout=8, close_timeout=2, max_size=MAX_MESSAGE,
                    max_queue=4, compression=None) as remote:
                if not authorized():
                    await safe_close(ws, 1008, 'Authorization expired')
                    return
                await ws.accept(subprotocol=remote.subprotocol)
                status = 101
                await relay(ws, remote, authorized)
        except WebSocketDisconnect:
            pass
        except (ValueError, TypeError, KeyError, TimeoutError, HTTPException, OSError, WebSocketException, RuntimeError) as exc:
            # Do not log URLs, auth headers, or arbitrary peer payloads.
            LOG.warning('WebSocket proxy failed (%s)', type(exc).__name__)
            await safe_close(ws, 1011, 'WebSocket connection failed')
        finally:
            store.log(backend['dedicated_key_id'], 'WS /v1/' + path, None, status,
                      int((time.monotonic() - start) * 1000))
    return proxy_socket
