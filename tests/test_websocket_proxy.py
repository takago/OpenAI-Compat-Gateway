import asyncio
import json
import socket
from contextlib import asynccontextmanager

import pytest
import uvicorn
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.http11 import Response
from websockets.datastructures import Headers

from gateway import create_app
from websocket_proxy import target_url


@asynccontextmanager
async def gateway_server(tmp_path, monkeypatch, upstream):
    monkeypatch.setenv('GATEWAY_DB', str(tmp_path/'db.sqlite3'))
    app = create_app()
    store = app.state.store
    with store.db() as db:
        db.execute('INSERT INTO backends(id,url,capabilities,enabled,discover,api_key) VALUES(?,?,?,?,?,?)',
                   ('custom', f'http://127.0.0.1:{upstream}/v1', '[]', 1, 0, 'backend-secret'))
    token = store.add_key('custom-key', [], [], backend_id='custom')
    standard = store.add_key('standard', ['*'], ['*'])
    sock = socket.socket(); sock.bind(('127.0.0.1', 0)); sock.listen()
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level='warning', lifespan='on', ws='websockets'))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(200):
            if server.started: break
            await asyncio.sleep(.01)
        assert server.started
        yield f'ws://127.0.0.1:{port}', token, standard, store
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 6)

@pytest.mark.asyncio
async def test_generic_passthrough(tmp_path, monkeypatch):
    seen=[]
    async def echo(ws):
        seen.append((ws.request.path, ws.request.headers.get('Authorization'), ws.subprotocol))
        async for message in ws:
            await ws.send(message)
    async with serve(echo,'127.0.0.1',0,subprotocols=['echo'],select_subprotocol=lambda conn, offered: 'echo' if 'echo' in offered else None) as upstream:
        async with gateway_server(tmp_path,monkeypatch,upstream.sockets[0].getsockname()[1]) as (base,key,standard,store):
            headers={'Authorization':'Bearer '+key}
            for path in ['/v1/custom/ws?x=1&x=2', '/v1/new-service/abc/stream', '/v1/realtime?model=anything']:
                async with connect(base+path,additional_headers=headers,subprotocols=['echo']) as ws:
                    assert ws.subprotocol=='echo'
                    # Payloads, even authentication-looking JSON, are never interpreted.
                    payloads=['こんにちは', json.dumps({'api_key':'opaque','nested':{'n':1}}), b'\x00\xff']
                    for payload in payloads:
                        await ws.send(payload); assert await ws.recv()==payload
                assert seen[-1]==(path,'Bearer backend-secret','echo')
            count=len(seen)
            for hdr in ({},{'Authorization':'Bearer '+standard},{'Authorization':'Bearer invalid'}):
                for path in ['/v1/custom/ws','/v1/new-service/abc/stream']:
                    with pytest.raises(InvalidStatus) as exc:
                        async with connect(base+path,additional_headers=hdr): pass
                    assert exc.value.response.status_code==403
            with pytest.raises(InvalidStatus):
                async with connect(base+'/v1/%2e%2e/admin/ws',additional_headers=headers): pass
            assert len(seen)==count
            async with connect(base+'/v1/custom/ws',additional_headers=headers,subprotocols=['echo']) as ws:
                with store.db() as db: db.execute('UPDATE api_keys SET enabled=0 WHERE backend_id=?',('custom',))
                with pytest.raises(ConnectionClosed) as e: await asyncio.wait_for(ws.recv(),4)
                assert e.value.rcvd.code==1008


@pytest.mark.asyncio
async def test_no_redirect(tmp_path,monkeypatch):
    leaked=[]
    async def sink(ws): leaked.append(ws.request.headers.get('Authorization'))
    async with serve(sink,'127.0.0.1',0) as other:
        location=f'ws://127.0.0.1:{other.sockets[0].getsockname()[1]}/v1/other'
        async def redirect(conn,request):
            return Response(302,'Found',Headers({'Location':location,'Content-Length':'0'}),b'')
        async with serve(sink,'127.0.0.1',0,process_request=redirect) as upstream:
            async with gateway_server(tmp_path,monkeypatch,upstream.sockets[0].getsockname()[1]) as (base,key,_,store):
                with pytest.raises(InvalidStatus):
                    async with connect(base+'/v1/custom',additional_headers={'Authorization':'Bearer '+key}): pass
        assert leaked==[]


def test_target_url():
    assert target_url('https://example.org/prefix/v1',b'/v1/a%20b',b'q=1&q=2')=='wss://example.org/prefix/v1/a%20b?q=1&q=2'
