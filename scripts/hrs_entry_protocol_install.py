#!/usr/bin/env python3
"""Privileged prospective HRS profile initializer; signed GETs only, no trades.

The baseline is a private installation observation, never historical fill proof.
Unknown entry-capable orders block installation; they are never cleared or adopted.
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import stat
import sys
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scripts.hrs_entry_protocol_host import DockerHost, PsqlSession, host_epoch, quote, json_literal, _run, configured_account_mode as _host_account_mode, never_started_retirement
from strategies.hrs.entry_protocol_contract import GUARD_FILES, VERSION, RUNTIME_AUDIT_SQL, digest, profile_digest, profile_fingerprint


class InstallError(RuntimeError):
    """Only sanitized fixed messages may leave the initializer."""


def _need(value, reason):
    if not value:
        raise InstallError(reason)


def _boolean(value):
    if value is True or value == 'true':
        return True
    if value is False or value == 'false':
        return False
    return None


def check_orders(rows):
    _need(isinstance(rows, list), 'complete unpaginated order list required')
    identities = set()
    for row in rows:
        _need(isinstance(row, dict), 'malformed baseline order')
        identity = row.get('orderId', row.get('algoId'))
        _need(type(identity) is int and identity > 0
              and isinstance(row.get('symbol'), str) and re.fullmatch('[A-Z0-9]{3,30}', row['symbol'])
              and row.get('side') in ('BUY','SELL') and row.get('positionSide') == 'BOTH', 'malformed baseline order')
        key = (row['symbol'], identity)
        _need(key not in identities, 'duplicate baseline order')
        identities.add(key)
        kind = row.get('type', row.get('orderType'))
        reduce, close = _boolean(row.get('reduceOnly')), _boolean(row.get('closePosition', False))
        reducing = reduce is True and close is False and kind in (
            'LIMIT','MARKET','STOP','TAKE_PROFIT','STOP_MARKET','TAKE_PROFIT_MARKET','TRAILING_STOP_MARKET')
        closing = (close is True and reduce is False and kind in ('STOP_MARKET','TAKE_PROFIT_MARKET')
                   and row.get('quantity', row.get('origQty')) in (None, '0', 0))
        _need(reducing or closing, 'unproven entry-capable baseline order')


def _http_json(url, headers):
    try:
        with urlopen(Request(url, headers=headers, method='GET'), timeout=10) as response:
            _need(response.status == 200, 'signed baseline read failed')
            return json.loads(response.read())
    except Exception:
        raise InstallError('signed baseline read failed') from None


class SignedBaselineClient:
    """Explicit mode only: authenticated reads independently establish the mode.

    Current algo endpoint matches shared.binance_api.get_open_algo_orders and the
    Binance UM algo migration; no conditional legacy fallback hides a failed read.
    """
    def __init__(self, key, secret, *, account_mode='portfolio_margin', request=_http_json, monotonic=time.monotonic):
        _need(isinstance(key, str) and key.strip() and isinstance(secret, str) and secret.strip(), 'credentials missing')
        _need(account_mode in ('portfolio_margin','classic_um'),'explicit supported account mode required')
        self.account_mode=account_mode
        self._key, self._secret = key.strip(), secret.strip()
        self._request, self._monotonic = request, monotonic

    def capture(self):
        try:
            started = self._monotonic()
            before = self._request('https://fapi.binance.com/fapi/v1/time', {})
            _need(type(before.get('serverTime')) is int and before['serverTime'] > 0, 'exchange clock missing')
            def signed(path, params=None):
                fields = dict(params or {}, recvWindow=5000,
                              timestamp=before['serverTime'] + int((self._monotonic()-started)*1000))
                query = urlencode(fields)
                signature = hmac.new(self._secret.encode(), query.encode(), hashlib.sha256).hexdigest()
                return self._request(('https://papi.binance.com' if self.account_mode=='portfolio_margin' else 'https://fapi.binance.com')+path+'?'+query+'&signature='+signature,
                                     {'X-MBX-APIKEY':self._key})
            if self.account_mode=='portfolio_margin':
                account = signed('/papi/v1/account')
                _need(isinstance(account,dict) and Decimal(str(account['accountEquity'])).is_finite(), 'PM account mode unverified')
                endpoints=['/papi/v1/um/openOrders','/papi/v1/um/algo/openAlgoOrders']
            else:
                account=signed('/fapi/v1/accountConfig')
                _need(isinstance(account,dict) and account.get('canTrade') is True
                      and account.get('dualSidePosition') is False and account.get('multiAssetsMargin') is False,
                      'classic account mode unverified')
                endpoints=['/fapi/v1/openOrders','/fapi/v1/openAlgoOrders']
            ordinary=signed(endpoints[0])
            algo=signed(endpoints[1],{'algoType':'CONDITIONAL'})
            check_orders(ordinary)
            check_orders(algo)
            after = self._request('https://fapi.binance.com/fapi/v1/time', {})
            _need(type(after.get('serverTime')) is int
                  and 0 <= after['serverTime']-before['serverTime'] <= 10000
                  and 0 <= self._monotonic()-started <= 10, 'baseline capture interval unverified')
            return dict(version='hrs_entry_installation_baseline_v2', mode=self.account_mode, complete=True,
                        credential_fingerprint=hashlib.sha256(self._key.encode()).hexdigest(),
                        start_ms=before['serverTime'], end_ms=after['serverTime'], ordinary=ordinary, algo=algo,
                        endpoints=endpoints)
        except Exception:
            raise InstallError('signed baseline incomplete or entry-capable orders unproven') from None


def _ms(value):
    stamp=datetime.fromisoformat(value.replace('Z','+00:00'))
    _need(stamp.tzinfo is not None, 'aware installation timestamp required')
    return int(stamp.timestamp()*1000)


def configured_account_mode(environ):
    """Share the host's stdlib configured_pm contract and sanitize failures."""
    try:
        return _host_account_mode(environ)
    except Exception:
        raise InstallError('configured account mode invalid or conflicting') from None


class DockerInstallation:
    def __init__(self, *, container='trading_system-hrs', runner=subprocess.run, read_text=None):
        self.container,self.runner,self.read_text=container,runner,read_text
        self._runtime_id=None

    def prepare(self, *, account_id, release_sha, guard_files, installed_at, retired_ids=()):
        try:
            rows=json.loads(_run(self.runner,['docker','inspect',self.container]))
            _need(isinstance(rows,list) and len(rows)==1,'target runtime missing')
            raw=rows[0]
            env={}
            for item in raw['Config']['Env']:
                key,sep,value=item.partition('=')
                _need(sep and key not in env,'malformed runtime environment')
                env[key]=value
            _need(env.get('PYTHONPATH','') in ('','/app'),'unreviewed Python import path')
            key,secret=env['BINANCE_API_KEY'].strip(),env['BINANCE_API_SECRET'].strip()
            _need(key and secret and env.get('TRADE_ACCOUNT_ID','default')==account_id,'runtime account binding missing')
            profile=dict(account_id=account_id,account_mode=configured_account_mode(env),guard_files=guard_files,pythonpath=env.get('PYTHONPATH',''),
                         command=raw['Config']['Cmd'],entrypoint=raw['Config'].get('Entrypoint'),
                         working_dir=raw['Config'].get('WorkingDir'),credential_fingerprint=hashlib.sha256(key.encode()).hexdigest(),
                         installed_at=installed_at,retired_predecessors=[],release_sha=release_sha,
                         **host_epoch(runner=self.runner,read_text=self.read_text))
            _need(len(set(retired_ids))==len(retired_ids),'duplicate retired container')
            for identity in retired_ids:
                _need(re.fullmatch('[a-f0-9]{64}',identity),'invalid retired identity')
                old,=json.loads(_run(self.runner,['docker','inspect',identity]))
                _need(old['Id']==identity and old['Id']!=raw['Id'],'retired predecessor identity unverified')
                if old['State'].get('Status') == 'created' or re.fullmatch(r'0001-01-01T00:00:00(?:\.0{1,9})?Z',old['State']['FinishedAt']):
                    profile['retired_predecessors'].append(never_started_retirement(old,installed_at=installed_at))
                    continue
                _need(old['Id']==identity and old['Id']!=raw['Id'] and old['State']['Running'] is False
                      and old['HostConfig']['RestartPolicy']['Name'] in ('','no')
                      and old['Config']['Cmd'] in (['python','-m','strategies.hrs.main'],['python3','-m','strategies.hrs.main'])
                      and old['Config'].get('Entrypoint') is None and old['Config'].get('WorkingDir')=='/app'
                      and _ms(old['State']['FinishedAt'])<=_ms(installed_at),'retired predecessor unverified')
                profile['retired_predecessors'].append(dict(container_id=identity,finished_at=old['State']['FinishedAt']))
            profile['retired_predecessors'].sort(key=lambda r:r['container_id'])
            # Full inventory validates command, source hashes, mounts and env before reading VERSION.
            descriptors=DockerHost(runner=self.runner,read_text=self.read_text).inspect_runtimes(profile,observed_at=installed_at)
            live=[r for r in descriptors if r['running']]
            _need(len(live)==1 and live[0]['container_id']==raw['Id'] and live[0]['healthy']
                  and live[0]['restart_count']==0,'current HRS runtime unverified')
            self._runtime_id=raw['Id']
            program='from pathlib import Path; print(Path("/app/VERSION").read_text())'
            version=_run(self.runner,['docker','exec',raw['Id'],raw['Config']['Cmd'][0],'-I','-S','-B','-c',program])
            versions={}
            for line in version.splitlines():
                if '=' not in line:continue
                k,v=line.split('=',1)
                _need(k not in versions,'duplicate VERSION identity')
                versions[k]=v
            _need(versions.get('GIT_SHA')==release_sha,'deployed release identity mismatch')
            self._initial_runtime=live[0]
            profile['runtime_identity']=live[0]
            return profile,SignedBaselineClient(key,secret,account_mode=profile['account_mode'])
        except Exception:
            raise InstallError('deployed source, runtime, environment or release unverified') from None

    def verify(self, profile):
        try:
            descriptors=DockerHost(runner=self.runner,read_text=self.read_text).inspect_runtimes(profile,observed_at=profile['installed_at'])
            live=[r for r in descriptors if r['running']]
            _need(len(live)==1 and live[0]['container_id']==self._runtime_id,'runtime changed during installation')
            fields=('container_id','started_at','restart_count','guard_files','credential_fingerprint','host_boot_id','daemon_epoch','healthy','account_mode')
            _need(all(live[0][k]==self._initial_runtime[k] for k in fields),'runtime changed during installation')
        except Exception:
            raise InstallError('runtime changed during installation') from None


def _save_baseline(directory, baseline):
    directory=Path(directory)
    _need(not directory.is_symlink(),'private baseline directory required')
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    _need(directory.is_dir() and directory.stat().st_mode & 0o077==0,'private baseline directory required')
    content=json.dumps(baseline,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
    target=directory/('baseline-'+uuid4().hex+'.json')
    fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'wb') as output:
        output.write(content);output.flush();os.fsync(output.fileno())
    return hashlib.sha256(content).hexdigest()


def _reviewed_guards(value):
    _need(isinstance(value,dict) and set(value)==set(GUARD_FILES)
          and all(isinstance(v,str) and re.fullmatch('[a-f0-9]{64}',v) for v in value.values()),
          'reviewed guard manifest invalid')
    return dict(value)


def load_guard_manifest(path):
    # Host deployment stores the reviewed CI artifact as root; CI may run as its
    # own user. Neither case permits another user to mutate the expected hashes.
    path=Path(path)
    info=path.lstat()
    _need(stat.S_ISREG(info.st_mode) and info.st_uid in (0,os.geteuid())
          and info.st_mode & 0o022==0,'reviewed guard manifest must be privately controlled')
    def unique(pairs):
        result={}
        for key,value in pairs:
            _need(key not in result,'duplicate reviewed guard manifest identity')
            result[key]=value
        return result
    return _reviewed_guards(json.loads(path.read_text(),object_pairs_hook=unique))


def install(session, host, *, root, release_sha, baseline_dir, account_id='default',
            reviewed_by='host-entry-protocol-installer-v2', retired_ids=(), guard_files=None):
    """Install one prospective privileged anchor under the actual account writer fence."""
    begun=False
    try:
        _need(isinstance(account_id,str) and account_id and re.fullmatch('[a-f0-9]{40}',release_sha)
              and isinstance(reviewed_by,str) and reviewed_by.strip(),'installation identity missing')
        session.execute('BEGIN ISOLATION LEVEL READ COMMITTED');begun=True
        session.execute("SET LOCAL lock_timeout='5s'")
        session.execute('SELECT pg_advisory_xact_lock(hashtextextended('+quote(account_id)+',7183))')
        # This SELECT establishes a new READ COMMITTED snapshot AFTER the lock.
        identity=session.query_json("/* install:identity */ SELECT jsonb_build_object('current_user',current_user,'observed_at',clock_timestamp())")
        _need(identity.get('current_user') in ('postgres','trading_migration_admin'),'privileged initializer identity required')
        installed_at=identity['observed_at'];_ms(installed_at)
        existing=session.query_json("/* install:existing */ SELECT COALESCE(jsonb_agg(to_jsonb(f)),'[]'::jsonb) FROM trading.entry_activity_source_fact f WHERE account_id="+quote(account_id)+" AND kind='capture_boundary' AND payload->>'source_version'="+quote(VERSION))
        _need(existing==[],'initial profile already installed')
        # Importing the host publisher is stdlib-only and reuses its exact capture catalog gate.
        from scripts.hrs_entry_protocol_publish import CAPTURE_AUDIT_SQL
        for sql in (RUNTIME_AUDIT_SQL,CAPTURE_AUDIT_SQL):
            audit=session.query_json('/* install:audit */ SELECT row_to_json(a) FROM ('+sql+') a')
            _need(audit.get('healthy') is True,'catalog capture audit failed')
        hashes=profile_fingerprint(root) if guard_files is None else _reviewed_guards(guard_files)
        metadata,client=host.prepare(account_id=account_id,release_sha=release_sha,guard_files=hashes,
                                     installed_at=installed_at,retired_ids=retired_ids)
        baseline=client.capture()
        _need(baseline.get('complete') is True and baseline.get('mode')==metadata.get('account_mode')
              and metadata.get('account_mode') in ('portfolio_margin','classic_um')
              and baseline.get('credential_fingerprint')==metadata['credential_fingerprint']
              and baseline.get('endpoints')==(['/papi/v1/um/openOrders','/papi/v1/um/algo/openAlgoOrders']
                  if metadata['account_mode']=='portfolio_margin' else ['/fapi/v1/openOrders','/fapi/v1/openAlgoOrders'])
              and type(baseline.get('start_ms')) is int and type(baseline.get('end_ms')) is int
              and _ms(installed_at)-5000<=baseline['start_ms']<=baseline['end_ms']<=baseline['start_ms']+10000,
              'complete current account baseline required')
        check_orders(baseline['ordinary']);check_orders(baseline['algo'])
        baseline.update(account_id=account_id,installed_at=installed_at,release_sha=release_sha,
                        guard_files=hashes,runtime_identity=metadata.get('runtime_identity'))
        baseline_hash=_save_baseline(baseline_dir,baseline)
        profile=dict(metadata,source_version=VERSION,account_id=account_id,guard_files=hashes,
                     release_sha=release_sha,installation_baseline_digest=baseline_hash,reviewed_by=reviewed_by)
        profile['profile_hash']=profile_digest(profile)
        host.verify(profile)
        row=session.query_json('/* install:insert */ INSERT INTO trading.entry_activity_source_fact(account_id,kind,payload) VALUES ('+
                               quote(account_id)+",'capture_boundary',"+json_literal(profile)+") RETURNING jsonb_build_object('id',id,'observed_at',observed_at)")
        _need(type(row.get('id')) is int and _ms(row['observed_at'])>=baseline['end_ms']-5000,'prospective anchor unverified')
        session.execute('COMMIT');begun=False
        return dict(status='INSTALLED',capture_boundary_id=row['id'],observed_at=row['observed_at'],profile_hash=profile['profile_hash'],baseline_digest=baseline_hash)
    except Exception:
        if begun:
            try:session.execute('ROLLBACK')
            except Exception:pass
        return dict(status='BLOCKED_DATA',reason='installation_inputs_or_storage_unproven')


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=ROOT)
    parser.add_argument('--release-sha',required=True)
    parser.add_argument('--baseline-dir',type=Path,required=True)
    parser.add_argument('--guard-manifest',type=Path,help='reviewed CI artifact: exact guard path-to-SHA256 JSON map')
    parser.add_argument('--account',default='default')
    parser.add_argument('--container',default='trading_system-hrs')
    parser.add_argument('--admin',default='trading_migration_admin')
    parser.add_argument('--database',default='trading_platform')
    parser.add_argument('--retired-container',action='append',default=[])
    args=parser.parse_args(argv)
    try:
        guards=load_guard_manifest(args.guard_manifest) if args.guard_manifest else None
        with PsqlSession(admin=args.admin,database=args.database) as session:
            result=install(session,DockerInstallation(container=args.container),root=args.root,release_sha=args.release_sha,
                           baseline_dir=args.baseline_dir,account_id=args.account,retired_ids=args.retired_container,guard_files=guards)
    except Exception:result=dict(status='BLOCKED_DATA',reason='initializer_session_unavailable')
    print(json.dumps(result,sort_keys=True))
    return 0 if result['status']=='INSTALLED' else 2


if __name__=='__main__':
    raise SystemExit(main())
