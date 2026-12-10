import json
from pathlib import Path
from types import SimpleNamespace
import pytest
import mcp_client
import realtime_tools
from management import Store


def config(**kw):
    return {'id':'test','url':'https://example.test/mcp','enabled':True,'allow_all':True,**kw}


def test_plaintext_storage_and_rotation(tmp_path):
    store=Store(str(tmp_path/'gateway.sqlite3'))
    mcp_client.save_server(store,config(auth_type='api_key',api_key='first-secret'))
    with store.db() as db:
        raw=db.execute('SELECT data FROM mcp_servers').fetchone()[0]
    assert json.loads(raw)['api_key'] == 'first-secret'
    path=Path(store.path+'.mcp.key')
    assert not path.exists()
    assert Path(store.path).stat().st_mode & 0o777 == 0o600
    reopened=Store(store.path)
    assert mcp_client.auth_headers(mcp_client.servers(reopened)[0])=={'Authorization':'Bearer first-secret'}
    public=mcp_client.public_servers(store)[0]
    assert public['has_api_key'] and 'api_key' not in public and 'encrypted_key' not in public
    mcp_client.save_server(store,{**public,'timeout':60})
    assert mcp_client.auth_headers(mcp_client.servers(store)[0])=={'Authorization':'Bearer first-secret'}
    with pytest.raises(ValueError): mcp_client.save_server(store,{**public,'url':'https://other.test/mcp'})
    mcp_client.save_server(store,{**public,'api_key':'second-secret','auth_header':'X-API-Key','auth_prefix':''})
    assert mcp_client.auth_headers(mcp_client.servers(store)[0])=={'X-API-Key':'second-secret'}
    mcp_client.save_server(store,config(auth_type='none'))
    assert mcp_client.auth_headers(mcp_client.servers(store)[0])=={}
    with store.db() as db: assert 'api_key' not in json.loads(db.execute('SELECT data FROM mcp_servers').fetchone()[0])


def test_legacy_no_auth_and_missing_key(tmp_path):
    store=Store(str(tmp_path/'gateway.sqlite3'))
    old=config(timeout=30,allowed_tools=[],key_env='')
    with store.db() as db: db.execute('INSERT INTO mcp_servers VALUES (?,?)',('test',json.dumps(old)))
    assert mcp_client.auth_headers(mcp_client.servers(store)[0])=={}
    assert 'key_env' not in mcp_client.public_servers(store)[0]
    mcp_client.save_server(store,config(auth_type='api_key',api_key='secret'))
    with store.db() as db:
        row=json.loads(db.execute('SELECT data FROM mcp_servers').fetchone()[0])
        row.pop('api_key')
        db.execute('UPDATE mcp_servers SET data=?',(json.dumps(row),))
    with pytest.raises(ValueError): mcp_client.auth_headers(mcp_client.servers(store)[0])
    mcp_client.save_server(store,config(auth_type='api_key',api_key='new-secret'))
    assert mcp_client.auth_headers(mcp_client.servers(store)[0])=={'Authorization':'Bearer new-secret'}


@pytest.mark.parametrize('extra',[{'api_key':'x\r\nX-Evil: yes'},{'auth_header':'Host'},{'auth_prefix':'bad\n'},{'key_env':'OLD'},{'api_key':''}])
def test_invalid_credentials(tmp_path,extra):
    store=Store(str(tmp_path/'gateway.sqlite3'))
    with pytest.raises(ValueError): mcp_client.save_server(store,config(**({'auth_type':'api_key','api_key':'secret'}|extra)))


@pytest.mark.asyncio
async def test_rotation_invalidates_discovery_cache(tmp_path,monkeypatch):
    store=Store(str(tmp_path/'gateway.sqlite3')); session=SimpleNamespace(); calls=[]
    async def discover(server):
        calls.append(mcp_client.auth_headers(server)); return [{'name':'echo'}]
    monkeypatch.setattr(mcp_client,'list_tools',discover)
    for key in ('first','second'):
        mcp_client.save_server(store,config(auth_type='api_key',api_key=key))
        server=mcp_client.servers(store)[0]
        await realtime_tools.cached_tools(session,server)
        await realtime_tools.cached_tools(session,server)
    assert calls==[{'Authorization':'Bearer first'},{'Authorization':'Bearer second'}]
