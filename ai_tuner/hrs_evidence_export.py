"""Convert retained raw HRS evidence into the existing sealed replay format.

No exchange calls, credentials, production writes, chosen-action replay, or source
attestation. A seal proves local integrity only. Gaps produce a reviewable bundle
without a replay manifest. Source and decision availability are never backdated.
"""
from __future__ import annotations

import argparse
from shared.hrs_equity_storage import equity_payload_sql
import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import tempfile
from contextlib import ExitStack
import sqlite3
import shutil

from strategies.hrs.decision_capture import canonical_payload, restore_public_payload, restore_inventory_payload, public_storage, PUBLIC_REF
from strategies.hrs.equity_evidence import canonical as equity_canonical, order_key, order_owners, prove_positions, owned_fill_positions
from strategies.hrs.risk_ledger import LedgerNotReady
from strategies.hrs.equity_history_gap import GAP_RECEIPT_KINDS, EVENT_GAP_KIND, gap_receipt_active
from shared.config_loader import compute_config_hash
from .replay.data_portal import DataPortal, sha256_file
from .replay.funding_history import attested_funding_schedule
from .replay.models import DataBlocked, FutureDataAccess
from .replay.snapshot_sealer import seal_snapshot, _has_symlink_ancestor, _repo_destination_is_ignored

VERSION='hrs-raw-evidence-export-v1'
TABLES=('hrs_positions','hrs_blacklist','hrs_active_symbols')
HASHES=('base_config_hash','params_manifest_hash','overlay_hash')
MAX_ROWS=50_000
MAX_BYTES=64*1024*1024
MAX_EXECUTION_BARS=3_000_000
MAX_DERIVED_EVENTS=4_000_000


class _ArchiveFamily:
    """Restartable indexed stream; never a reconstructed whole-window list."""
    _hrs_verified_archive_family=True
    def __init__(self,sources,family):self.sources,self.family=sources,family
    def __len__(self):return self.sources.archive.counts.get(self.family,0)
    def __iter__(self):return self.select()
    def select(self,**filters):
        if filters.get('event_end') is not None:
            filters['event_end']=_time(filters['event_end'])+timedelta(microseconds=1)
        for row in self.sources.archive.iter_records(self.family,**filters):
            if self.family=='decision_evidence':
                row=dict(row);row['payload']=_decoded(row['payload'])
                _require(canonical_payload(row['payload'])[1]==row['payload_sha256'],'decision_payload_hash_mismatch')
                row['event_time']=_time(row['event_time']);row['available_at']=_time(row['available_at'])
                _require(row['event_time']<=row['available_at'],'decision_availability_before_event')
            yield row
    def runs(self):
        for run in self.sources.archive.iter_runs():
            if next(self.select(kind='scan_start',run_id=run),None) is not None:
                yield run,_RunRows(self,run)
    def for_symbol(self,symbol,*,available_before=None,order_by_available=False):
        return self.select(symbol=symbol,available_before=available_before,order_by_available=order_by_available)


class _RunRows:
    def __init__(self,records,run):self.records,self.run=records,run
    def __iter__(self):return self.select()
    def select(self,**filters):return self.records.select(run_id=self.run,**filters)


def _run_rows(rows,*,kind=None,symbol=None,available_before=None):
    if isinstance(rows,_RunRows):return rows.select(kind=kind,symbol=symbol,available_before=available_before)
    return (row for row in rows if (kind is None or row['kind']==kind) and
        (symbol is None or row['symbol']==symbol) and (available_before is None or row['available_at']<=available_before))


MERGED_FUNDING_FAMILY='funding_observations_inventory_merged'


class _FundingInventoryView:
    """Index only requested symbols once; original batch receipts stay immutable."""
    _hrs_verified_archive_family=True
    family='funding_observations'
    def __init__(self,observations,records,scope):
        self.temp=tempfile.TemporaryDirectory(prefix='hrs-funding-inventory-')
        self.db=sqlite3.connect(str(Path(self.temp.name)/'observations.sqlite'))
        self.db.execute('CREATE TABLE observations(symbol TEXT,source INTEGER,received INTEGER,body TEXT,PRIMARY KEY(symbol,source,received))')
        self.symbols=set(scope['symbols']);self.start=_time(scope['window_start']);self.end=_time(scope['as_of'])
        try:
            for row in observations:self._insert(row)
            from strategies.hrs.funding_inventory import KIND,inventory_observations
            for parent in _decision_rows(records,kind=KIND):
                rows=inventory_observations(parent,account_id=scope['account_id'])
                available=_time(parent['available_at'])
                # Never use a future publication as a historical boundary seed.
                if available>self.end:continue
                for row in rows:
                    if row['symbol'] not in self.symbols:continue
                    deadline=_time(row['next_funding_time'])
                    if available>=deadline:
                        # A timely transport receipt cannot stand in for its
                        # later original publication. Dropping an in-window
                        # deadline would silently omit a possible funding fee.
                        _require(not self.start<deadline<=self.end,
                            'funding_inventory_publication_not_before_settlement:'+row['symbol'])
                        continue
                    if _time(row['received_at'])<=self.start<available:continue
                    self._insert(row)
            self.db.commit()
        except BaseException:
            self.close();raise
    def _insert(self,row):
        if row['symbol'] not in self.symbols or _time(row['received_at'])>self.end:return
        fields=('symbol','source_time','received_at','next_funding_time','funding_interval_hours','payload_hash')
        body={key:row[key] for key in fields}
        for key in ('source_time','received_at','next_funding_time'):body[key]=_time(body[key]).isoformat()
        encoded=canonical_payload(body)[0]
        key=(body['symbol'],self._micros(body['source_time']),self._micros(body['received_at']))
        prior=self.db.execute('SELECT body FROM observations WHERE symbol=? AND source=? AND received=?',key).fetchone()
        _require(prior is None or prior[0]==encoded,'funding_inventory_observation_conflict:'+body['symbol'])
        if prior is None:self.db.execute('INSERT INTO observations VALUES(?,?,?,?)',(*key,encoded))
    @staticmethod
    def _micros(value):
        delta=_time(value)-datetime(1970,1,1,tzinfo=timezone.utc)
        return (delta.days*86400+delta.seconds)*1000000+delta.microseconds
    def __iter__(self):
        for row in self.db.execute('SELECT body FROM observations ORDER BY received,symbol,source'):yield json.loads(row[0])
    def __len__(self):return self.db.execute('SELECT count(*) FROM observations').fetchone()[0]
    def for_symbol(self,symbol,*,available_before=None,order_by_available=False):
        before=self._micros(available_before or self.end)
        for row in self.db.execute('SELECT body FROM observations WHERE symbol=? AND received<=? ORDER BY received,source',(symbol,before)):yield json.loads(row[0])
    def close(self):
        self.db.close();self.temp.cleanup()


class _ArchiveSources:
    def __init__(self,source):
        from .replay.hrs_evidence_archive import EvidenceArchive,ArchiveError
        _require(len(canonical_payload(source)[0].encode())<=MAX_BYTES,'archive_descriptor_byte_limit')
        _require(not any(name in source for name in ('decision_evidence','equity_evidence','equity_checkpoints','funding_observations','hrs_funding_observations','equity_reconciliations','market_bars','cash_flows')),
            'archive_uninventoried_source_family')
        self.metadata=dict(source);self.inventory_views={};descriptor=source['evidence_archive']
        try:
            self.archive=EvidenceArchive.open(descriptor['path'],expected_manifest_sha256=descriptor.get('manifest_sha256'))
            self.forecast_closure=verify_forecast_source_closure(self)
            if 'equity_reconciliations' in self.archive.counts:
                account=self.archive.source_metadata['equity_reconciliations']['account_id']
                equities=_EquityView(self)
                for row in self.archive.iter_records('equity_reconciliations'):
                    reference=_reconciliation_source_reference(row,account)
                    _verify_gap_receipt_source_parent(_gap_receipt_source_binding(_decoded(row['receipt'])),equities.get(reference))
        except ArchiveError as exc:
            if getattr(self,'archive',None) is not None:self.archive.close()
            raise DataBlocked(['evidence_archive_invalid:'+str(exc)]) from exc
        except Exception:
            if getattr(self,'archive',None) is not None:self.archive.close()
            raise
    def __enter__(self):return self
    def __exit__(self,*args):
        for view in self.inventory_views.values():view.close()
        self.inventory_views.clear();self.archive.close()
    def get(self,key,default=None):
        if key==MERGED_FUNDING_FAMILY:
            scope=self.metadata.get('funding_inventory_scope')
            _require(isinstance(scope,dict),'funding_inventory_scope_missing')
            identity=canonical_payload(scope)[1]
            if identity not in self.inventory_views:
                self.inventory_views[identity]=_FundingInventoryView(self.get('funding_observations',()),self.get('decision_evidence'),scope)
            return self.inventory_views[identity]
        if key in self.archive.counts:return _ArchiveFamily(self,key)
        return self.metadata.get(key,default)
    def items(self):return self.metadata.items()
    def copy_to(self,staging):
        target=staging/'hrs_evidence_archive';target.mkdir()
        for source in self.archive.files():
            relative=source.relative_to(self.archive.root)
            destination=target/relative;destination.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(source,destination)
        descriptor=dict(self.archive.descriptor())
        descriptor['path']=(target/self.archive.inventory_path.relative_to(self.archive.root)).relative_to(staging).as_posix()
        return dict(self.metadata,version='hrs-archive-sources-v2',evidence_archive=descriptor)


def _verify_funding_inventory_scope(portal,metadata):
    scope=metadata.get('funding_inventory_scope')
    if scope is None:return
    _require(isinstance(scope,dict) and scope.get('version')=='hrs_inventory_schedule_projection_v1',
        'funding_inventory_scope_version_mismatch')
    try:
        clocks=(_time(scope['window_start']),_time(scope['as_of']))
    except (KeyError,ValueError,TypeError,AttributeError,OverflowError) as exc:
        raise DataBlocked(['funding_inventory_scope_clocks_invalid']) from exc
    _require(clocks==(_time(portal.window_start),_time(portal.as_of)),'funding_inventory_scope_window_mismatch')
    symbols=scope.get('symbols')
    _require(isinstance(symbols,list) and all(isinstance(symbol,str) for symbol in symbols)
        and len(symbols)==len(set(symbols)) and set(symbols)==set(portal.universe().symbols),
        'funding_inventory_scope_symbols_mismatch')
    portal._require_dataset('hrs_replay_state.json')
    account=portal._read_json('hrs_replay_state.json').get('entry_policy',{}).get('account_id')
    _require(isinstance(account,str) and bool(account) and scope.get('account_id')==account
        and ('source_account_id' not in metadata or metadata['source_account_id']==account),
        'funding_inventory_scope_account_mismatch')


def snapshot_evidence_sources(portal):
    """Resolve only manifest-bound archive files; cache belongs to this portal."""
    existing=getattr(portal,'_hrs_archive_sources_cache',None)
    if existing is not None:
        _verify_funding_inventory_scope(portal,getattr(existing,'metadata',existing))
        return existing
    portal._require_dataset('raw_hrs_evidence.json')
    raw=portal._read_json('raw_hrs_evidence.json')
    _verify_funding_inventory_scope(portal,raw)
    if not raw.get('evidence_archive'):return raw
    descriptor=dict(raw['evidence_archive']);relative=Path(descriptor['path'])
    _require(not relative.is_absolute() and '..' not in relative.parts,'archive_descriptor_path_escape')
    portal._require_dataset(relative.as_posix())
    descriptor['path']=str(portal.snapshot_dir/relative)
    sources=_ArchiveSources(dict(raw,evidence_archive=descriptor))
    try:
        for path in sources.archive.files():
            portal._require_dataset(path.relative_to(portal.snapshot_dir).as_posix())
    except Exception:
        sources.__exit__(None,None,None);raise
    portal._hrs_archive_sources_cache=sources
    return sources


class _InputIndex:
    def __init__(self,path):
        self.temp=tempfile.TemporaryDirectory(prefix='hrs-input-index-')
        self.db=sqlite3.connect(Path(self.temp.name)/'inputs.sqlite')
        self.db.execute('CREATE TABLE inputs(symbol TEXT, decided TEXT, body TEXT, PRIMARY KEY(symbol,decided))')
        with path.open(encoding='utf-8') as handle:
            for line in handle:
                if not line.strip():continue
                row=json.loads(line)
                try:self.db.execute('INSERT INTO inputs VALUES(?,?,?)',(row['symbol'],_iso(row['decision_at']),line))
                except sqlite3.IntegrityError as exc:raise DataBlocked(['hrs_decision_inputs_duplicate']) from exc
        self.db.commit()
    def __iter__(self):
        for body, in self.db.execute('SELECT body FROM inputs ORDER BY decided,symbol'):yield json.loads(body)
    def get(self,symbol,at):
        result=self.db.execute('SELECT body FROM inputs WHERE symbol=? AND decided=?',(symbol,_iso(at))).fetchone()
        return json.loads(result[0]) if result else None
    def close(self):self.db.close();self.temp.cleanup()


def indexed_hrs_inputs(portal):
    index=getattr(portal,'_hrs_input_index',None)
    if index is None:
        portal._require_dataset('hrs_decision_inputs.jsonl')
        index=portal._hrs_input_index=_InputIndex(portal.snapshot_dir/'hrs_decision_inputs.jsonl')
    return index


def close_portal_indexes(portal):
    index=getattr(portal,'_hrs_input_index',None)
    if index is not None:index.close();portal._hrs_input_index=None
    source=getattr(portal,'_hrs_archive_sources_cache',None)
    if source is not None and not getattr(portal,'_hrs_archive_shared',False):
        source.__exit__(None,None,None);portal._hrs_archive_sources_cache=None
        portal._hrs_gap_equities=None


class _EquityView:
    def __init__(self,sources):
        self.sources=sources;self.embedded={}
        for row in _decision_rows(sources.get('decision_evidence',()),kind='scan_start'):
            for index,archive in enumerate(row['payload'].get('financial_context',{}).get('equity_source_archives',[])):
                payload=_decoded(archive['payload'])
                self.embedded.setdefault(archive['evidence_sha256'],(row['evidence_id'],index,_time(payload['as_of'])))
    def _checked(self,row):
        payload=_decoded(row['payload']);digest=row['evidence_sha256']
        _require(equity_canonical(payload)[1]==digest,'equity_payload_hash_mismatch')
        return dict(payload=payload,sha256=digest)
    def get(self,digest):
        row=self.sources.archive.get_record('equity_evidence',digest)
        if row is None and digest in self.embedded:
            identity,index,_at=self.embedded[digest]
            parent=self.sources.archive.get_record('decision_evidence',identity)
            row=_decoded(parent['payload'])['financial_context']['equity_source_archives'][index]
        return self._checked(row) if row is not None else None
    def select(self,after=None,before=None):
        seen=set()
        for row in self.sources.archive.iter_records('equity_evidence',event_start=after,event_end=before+timedelta(microseconds=1) if before is not None else None):
            seen.add(row['evidence_sha256']);yield self._checked(row)
        for digest,(_identity,_index,at) in self.embedded.items():
            if digest not in seen and (after is None or at>=after) and (before is None or at<=before):yield self.get(digest)
    def __iter__(self):return self.select()


def _decision_rows(records,**filters):
    if isinstance(records,_ArchiveFamily):return records.select(**filters)
    return (r for r in records if
        (filters.get('kind') is None or r['kind']==filters['kind']) and
        (filters.get('event_start') is None or r['event_time']>=filters['event_start']) and
        (filters.get('event_end') is None or r['event_time']<=filters['event_end']) and
        (filters.get('available_before') is None or r['available_at']<=filters['available_before']) and
        (filters.get('path') is None or r['payload'].get('path')==filters['path']))


def _equity_rows(equities,after=None,before=None):
    if isinstance(equities,_EquityView):return equities.select(after,before)
    return (e for e in equities if (after is None or _time(e['payload']['as_of'])>=after)
        and (before is None or _time(e['payload']['as_of'])<=before))


def verify_forecast_source_closure(sources,records=None):
    from .hrs_forecast_sources import FAMILY,verify_parent_closure
    def parents():
        yield from sources.get('equity_evidence',())
        decisions=records if records is not None else sources.get('decision_evidence',())
        for row in _decision_rows(decisions,kind='scan_start'):
            yield from row['payload'].get('financial_context',{}).get('equity_source_archives',())
    if isinstance(sources,_ArchiveSources):
        present=FAMILY in sources.archive.counts
        metadata=sources.archive.source_metadata.get(FAMILY,{})
        inventory=metadata.get('prefix_inventory')
        if inventory is not None:
            _require(inventory.get('account_id')==metadata.get('account_id'),'funding_forecasts_inventory_account_mismatch')
        def count(cutoff):
            if not present:return 0
            return sources.archive.count_records(FAMILY,available_before=cutoff)
        def rows(cutoff):
            return sources.archive.iter_records(FAMILY,available_before=cutoff,order_by_available=True) if present else iter(())
    else:
        supplied=sources.get(FAMILY)
        _require(supplied is None or isinstance(supplied,list),'funding_forecasts_source_shape_invalid')
        retained=supplied or []
        inventory=sources.get('hrs_funding_observations_inventory') if supplied is not None else None
        def count(cutoff):return sum(1 for row in retained if cutoff is None or _time(row['available_at'])<=cutoff)
        def rows(cutoff):return iter(sorted((row for row in retained if _time(row['available_at'])<=cutoff),key=lambda row:(_time(row['available_at']),row['evidence_sha256'])))
    return verify_parent_closure(parents(),source_rows=rows,source_count=count,inventory=inventory)


def _time(value):
    value=datetime.fromisoformat(value.replace('Z','+00:00')) if isinstance(value,str) else value
    if not isinstance(value,datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('aware_timestamp_required')
    return value.astimezone(timezone.utc)


def _iso(value):
    return _time(value).isoformat().replace('+00:00','Z')


def _decoded(value):
    return json.loads(value) if isinstance(value,str) else copy.deepcopy(value)


def _write(path,value,*,jsonl=False):
    path.parent.mkdir(parents=True,exist_ok=True)
    rows=value if jsonl else [value]
    with path.open('w',encoding='utf-8') as handle:
        for row in rows:handle.write(canonical_payload(row)[0]+'\n')


class _RowSpool:
    def __init__(self,path):self.path,self.count=path,0;self.handle=path.open('w',encoding='utf-8')
    def append(self,row):self.handle.write(canonical_payload(row)[0]+'\n');self.count+=1
    def __len__(self):return self.count
    def __iter__(self):
        self.handle.flush()
        with self.path.open(encoding='utf-8') as rows:
            for line in rows:yield json.loads(line)
    def close(self):self.handle.close()


class _BarSpool:
    def __init__(self,path):
        self.db=sqlite3.connect(path)
        self.db.execute('CREATE TABLE bars(symbol TEXT, interval TEXT, opened TEXT, body TEXT, PRIMARY KEY(symbol,interval,opened))')
    def put(self,row):
        key=(row['symbol'],row['interval'],row['open_time'])
        prior=self.db.execute('SELECT body FROM bars WHERE symbol=? AND interval=? AND opened=?',key).fetchone()
        if prior:
            old=json.loads(prior[0]);_require(all(Decimal(str(old[k]))==Decimal(str(row[k])) for k in ('open','high','low','close','volume')),'kline_source_conflict:'+row['symbol']+':'+row['interval'])
        else:self.db.execute('INSERT INTO bars VALUES(?,?,?,?)',(*key,canonical_payload(row)[0]))
    def __contains__(self,key):return self.db.execute('SELECT 1 FROM bars WHERE symbol=? AND interval=? LIMIT 1',key).fetchone() is not None
    def items(self):
        for symbol,interval in self.db.execute('SELECT DISTINCT symbol,interval FROM bars ORDER BY symbol,interval'):
            def rows(s=symbol,i=interval):
                for body, in self.db.execute('SELECT body FROM bars WHERE symbol=? AND interval=? ORDER BY opened',(s,i)):yield json.loads(body)
            yield (symbol,interval),rows()
    def count(self,interval=None,*,after=None,through=None):
        clauses=[];args=[]
        if interval is not None:clauses.append('interval=?');args.append(interval)
        if after is not None:clauses.append("json_extract(body,'$.close_time')>?");args.append(_time(after).isoformat())
        if through is not None:clauses.append("json_extract(body,'$.close_time')<=?");args.append(_time(through).isoformat())
        return self.db.execute('SELECT count(*) FROM bars'+(' WHERE '+' AND '.join(clauses) if clauses else ''),args).fetchone()[0]
    def close(self):self.db.close()


def _require(condition,gap):
    if not condition:
        raise DataBlocked([gap])


def _records(rows):
    if isinstance(rows,_ArchiveFamily):return rows
    _require(isinstance(rows,list) and bool(rows),'decision_evidence_missing')
    _require(len(rows)<=MAX_ROWS,'decision_evidence_row_limit')
    result=[];seen={}
    for source in rows:
        row=dict(source);row['payload']=_decoded(row['payload'])
        _require(canonical_payload(row['payload'])[1]==row['payload_sha256'],'decision_payload_hash_mismatch:'+str(row.get('evidence_id')))
        row['event_time']=_time(row['event_time']);row['available_at']=_time(row['available_at'])
        _require(row['event_time']<=row['available_at'],'decision_availability_before_event')
        identity=row['evidence_id']
        _require(identity not in seen or seen[identity]==row,'decision_evidence_identity_conflict')
        if identity not in seen:
            result.append(row);seen[identity]=row
    return sorted(result,key=lambda row:(row['available_at'],row['event_time'],row['evidence_id']))


def _equity(rows):
    _require(isinstance(rows,list) and bool(rows),'equity_source_evidence_missing')
    result=[]
    for row in rows:
        payload=_decoded(row['payload'])
        _require(equity_canonical(payload)[1]==row['evidence_sha256'],'equity_payload_hash_mismatch')
        result.append(dict(payload=payload,sha256=row['evidence_sha256']))
    return result


def _scan_delay(policy):
    _require(isinstance(policy,dict) and policy.get('version')=='first_scan_start_v1'
        and type(policy.get('max_delay_seconds')) is int and 0<policy['max_delay_seconds']<=3600,
        'scan_boundary_policy_invalid')
    return policy['max_delay_seconds']


def resolve_scan_start(records,registered_start,window_end,policy):
    """Select by time alone: an unusable first scan must never be skipped."""
    start,end=_time(registered_start),_time(window_end)
    delay=_scan_delay(policy)
    rows=_records(records)
    candidates=[r for r in _decision_rows(rows,kind='scan_start',event_start=start,event_end=start+timedelta(seconds=delay)) if
        start<=r['event_time']<=start+timedelta(seconds=delay) and r['event_time']<end]
    _require(candidates,'first_scan_boundary_missing')
    first=min(r['event_time'] for r in candidates)
    selected=[r for r in candidates if r['event_time']==first]
    _require(len(selected)==1,'first_scan_boundary_ambiguous')
    row=selected[0]
    endings=list(rows.select(kind='scan_end',run_id=row['run_id'])) if isinstance(rows,_ArchiveFamily) else [r for r in rows if r['run_id']==row['run_id'] and r['kind']=='scan_end']
    _require(len(endings)==1 and endings[0]['payload'].get('status')=='complete',
        'first_scan_boundary_incomplete')
    return dict(policy=dict(policy),registered_start=_iso(start),actual_start=_iso(first),end=_iso(end),
        delay_seconds=(first-start).total_seconds(),full_registered_span=first==start,
        selected_evidence_id=row['evidence_id'],selected_payload_sha256=row['payload_sha256'],
        candidate_inventory=[dict(evidence_id=r['evidence_id'],event_time=_iso(r['event_time']),
            payload_sha256=r['payload_sha256']) for r in sorted(candidates,key=lambda r:(r['event_time'],r['evidence_id']))])


def _config(snapshot):
    config=snapshot['config'];hashes=snapshot['config_hashes']
    _require(set(hashes)==set(HASHES) and all(re.fullmatch('[0-9a-f]{64}',str(hashes[k])) for k in HASHES),'config_identity_missing_or_invalid')
    metadata=snapshot.get('loaded_config_metadata')
    if metadata is not None:
        _require(metadata.get('config_hash')==compute_config_hash(config),'effective_config_metadata_mismatch')
    evidence=snapshot.get('configuration_evidence')
    if evidence is not None:
        _require(evidence['config_hashes']==hashes,'configuration_evidence_identity_mismatch')
    return config,hashes


def _closed_bars(source,records,as_of,*,spool=None):
    grouped={}
    def add(symbol,interval,row):
        _require(isinstance(symbol,str) and re.fullmatch('[A-Z0-9]{1,32}',symbol) and interval in ('1m','1h','4h'),'market_bar_identity_invalid')
        minutes={'1m':1,'1h':60,'4h':240}[interval]
        if isinstance(row,list):
            opened=datetime.fromtimestamp(int(row[0])/1000,timezone.utc)
            data=dict(open_time=opened,close_time=opened+timedelta(minutes=minutes),open=row[1],high=row[2],low=row[3],close=row[4],volume=row[5],quote_volume=row[7] if len(row)>7 else None,trades=row[8] if len(row)>8 else None)
        else:
            data=dict(row)
            opened=data['open_time']
            opened=datetime.fromtimestamp(opened/1000,timezone.utc) if isinstance(opened,(int,float)) else _time(opened)
            data['open_time']=opened;data['close_time']=opened+timedelta(minutes=minutes)
            for short,long in [('open','open_price'),('high','high_price'),('low','low_price'),('close','close_price')]:
                if short not in data:data[short]=data[long]
            data.setdefault('trades',data.get('trade_count'));data.setdefault('quote_volume',None)
        if data['close_time']>as_of:return
        values=[Decimal(str(data[k])) for k in ('open','high','low','close','volume')]
        _require(all(v.is_finite() for v in values) and min(values[:4])>0 and values[4]>=0
            and values[1]>=max(values[0],values[2],values[3]) and values[2]<=min(values[0],values[1],values[3]),'kline_ohlcv_invalid:'+symbol+':'+interval)
        normalized={k:data[k] for k in ('open_time','close_time','open','high','low','close','volume','quote_volume','trades')}
        normalized.update(symbol=symbol,interval=interval)
        normalized=json.loads(canonical_payload(normalized)[0])
        if spool is not None:
            spool.put(normalized);return
        key=(symbol,interval);instant=normalized['open_time']
        prior=grouped.setdefault(key,{}).setdefault(instant,normalized)
        # Numeric representation may differ across raw providers; actual OHLCV may not.
        _require(all(Decimal(str(prior[k]))==Decimal(str(normalized[k])) for k in ('open','high','low','close','volume')),'kline_source_conflict:'+symbol+':'+interval)
    for batch in source.get('market_bars',[]):
        _require(batch.get('source') in ('postgres_klines','public_klines'),'market_bar_source_unknown')
        _require(canonical_payload(batch['rows'])[1]==batch['payload_sha256'],'market_bar_payload_hash_mismatch')
        for row in batch['rows']:add(batch['symbol'],batch['interval'],row)
    relevant=(row for kind in ('analysis','lv_rm_analysis','standard_candidate_outcome','lv_rm_candidate_outcome','public_market_response')
        for row in _decision_rows(records,kind=kind)) if isinstance(records,_ArchiveFamily) else records
    for row in relevant:
        if row['kind'] in ('analysis','lv_rm_analysis','standard_candidate_outcome','lv_rm_candidate_outcome'):
            for interval in ('1h','4h'):
                for bar in row['payload'].get('klines_'+interval,[]):add(row['symbol'],interval,bar)
        if row['kind']=='public_market_response' and row['payload']['path']=='/fapi/v1/klines':
            params=row['payload']['params'];interval=params.get('interval')
            if interval in ('1m','1h','4h'):
                for bar in row['payload']['response']:add(params['symbol'],interval,bar)
    return spool if spool is not None else {key:[rows[k] for k in sorted(rows)] for key,rows in grouped.items()}


def _flat_unchanged_proof(equities,state_at,boundary,records):
    anchors=[e for e in _equity_rows(equities,state_at,state_at) if e['payload'].get('capture',{}).get('local')=={} and e['payload'].get('source_collection',{}).get('complete') is True]
    proofs=(e for e in _equity_rows(equities,boundary) if e['payload'].get('source_collection',{}).get('complete') is True and e['payload'].get('capture',{}).get('local')=={})
    proof=min(proofs,key=lambda e:_time(e['payload']['available_at']),default=None)
    _require(anchors and proof,'bootstrap_ledger_boundary_unproven')
    p=proof['payload']
    for source in (anchors[0]['payload'],p):
        capture=source['capture']
        _require(source['income_report'].get('id_match_and_coverage_complete') is True and not source['income_report'].get('coverage_gaps'),'bootstrap_bridge_income_incomplete')
        fills=[dict(f,trade_time_utc=_time(f['trade_time_utc'])) for f in source['fills']]
        try:
            prove_positions(source['account_id'],source['segment_id'],_time(source['as_of']),capture['inventory'],capture['independent'],{},fills,source['order_owners'],{},bootstrap=False)
        except LedgerNotReady as exc:
            raise DataBlocked(['bootstrap_bridge_owner_unproven:'+str(exc)]) from exc
    owners = order_owners(p['account_id'], p['order_owners'])
    _require(not any(state_at<_time(f['trade_time_utc'])<=boundary and 'hrs' in owners.get(order_key(p['account_id'],f),set()) for f in p['fills']),'bootstrap_bridge_hrs_fills')
    _require(not any(state_at<_time(e['event_time_utc'])<=boundary and e.get('strategy')=='hrs' for e in p['income_report']['events']),'bootstrap_bridge_hrs_income')
    _require(not any(state_at<r['event_time']<=boundary for kind in ('entry_budget_reserved','order_execution_result','order_execution_failure') for r in _decision_rows(records,kind=kind,event_start=state_at,event_end=boundary)),'bootstrap_bridge_risk_intent')
    _require(not any(state_at<_time(event['statement_at'])<=boundary for event in p.get('allocation_audit',{}).get('journal',[])),'bootstrap_bridge_allocation_changes_unsettled')
    return proof,anchors[0]


def _margin_inputs(financial, source, *, checked_at, observed_at, pending_context=None, pending_source_id=None, require_locked_pending=False):
    """Project actual captured cash and the original all-account retained inventory."""
    from strategies.hrs.margin_budget import (HRS_OWNED, policy_margin_scope,
        validate_cash_fields, validate_cash_observation, pending_margin)
    scope=policy_margin_scope(financial['entry_policy'])
    if scope!=HRS_OWNED:return {}
    _require(financial.get('hrs_margin_scope')==scope and source.get('hrs_margin_scope')==scope,
        'hrs_margin_scope_mismatch')
    validate_cash_fields(source)
    validate_cash_observation(source,checked_at=checked_at,observed_at=observed_at)
    _require(not require_locked_pending or pending_context is not None,'hrs_account_pending_locked_source_missing')
    rows=(pending_context if pending_context is not None else financial)['account_pending_reservations']
    _require(isinstance(rows,list) and all(row.get('state') in ('reserved','submitting','released') for row in rows),
        'hrs_account_pending_invalid')
    pending_margin([row for row in rows if row['state']!='released'],account=financial['entry_policy']['account_id'])
    return dict(hrs_margin_scope=scope,allocation=copy.deepcopy(financial['allocation']),
        entry_policy=copy.deepcopy(financial['entry_policy']),account_pending_reservations=copy.deepcopy(rows),
        account_pending_source_evidence_id=pending_source_id,
        **{key:copy.deepcopy(source[key]) for key in ('account_available_balance',
            'account_available_balance_source','account_status','account_cash_observed_at')})


def project_history_gap_bounds(financial,equities,checked_at,receipt_sources=()):
    """Project only complete original parents and immutable, causally known receipts."""
    component=financial.get('hrs_marked_equity_observation') or financial.get('equity_gate') or {}
    digest=component.get('evidence_sha256')
    def source(sha):
        if isinstance(equities,_EquityView):return equities.get(sha)
        return next((row for row in equities if row['sha256']==sha),None)
    parent=source(digest) if digest else None
    if parent is None:return None
    payload=parent['payload'];top=payload.get('history_gap_bounds')
    ledger=_decoded(financial['ledger_state']['ledger_state'])
    cutoff=max(_time(ledger['inception']),_time(ledger['as_of'])-timedelta(days=30))
    originals={}
    # Archive opening binds every receipt, including unavailable rows, to its
    # original parent. Keep the indexed causal window for repeated projections.
    rows=receipt_sources.select(available_before=_time(payload['available_at'])) if isinstance(receipt_sources,_ArchiveFamily) else receipt_sources
    for record in rows:
        reference=_reconciliation_source_reference(record,financial['entry_policy'].get('account_id'))
        _verify_gap_receipt_source_parent(_gap_receipt_source_binding(_decoded(record['receipt'])),source(reference))
        if (record.get('account_id')!=financial['entry_policy'].get('account_id') or record.get('segment_id')!=ledger['segment_id']
                or record['after_state_version']>financial['ledger_state']['version'] or _time(record['available_at'])>_time(payload['available_at'])):continue
        receipt=_decoded(record['receipt']);sha=record['receipt_sha256']
        _require(equity_canonical(receipt)[1]==sha,'history_gap_bounds_independent_receipt_hash')
        if receipt.get('kind') not in GAP_RECEIPT_KINDS:continue
        if gap_receipt_active(receipt,cutoff,_time(ledger['as_of'])):
            _require(sha not in originals,'history_gap_bounds_independent_receipt_duplicate');originals[sha]=receipt
    if top is None:
        _require(not originals,'history_gap_bounds_receipt_inventory_missing')
        return None
    _require(bool(originals),'history_gap_bounds_receipt_inventory_missing')
    from strategies.hrs.equity_history_gap import verify_mark_receipts,revalue_gap_bounds
    from strategies.hrs.loss_gate_repository import ledger_from_dict
    from strategies.hrs.risk_ledger import EquityCheckpoint
    try:
        ledger=_decoded(financial['ledger_state']['ledger_state'])
        account=financial['entry_policy']['account_id'];segment=ledger['segment_id']
        _require(isinstance(top,dict) and top.get('version')=='hrs_conservative_gap_bounds_v1' and top.get('account_id')==account==payload.get('account_id')
            and top.get('segment_id')==segment==payload.get('segment_id'),'history_gap_bounds_identity')
        _require(_time(top['available_at'])<=_time(payload['available_at'])<=_time(financial['available_at'])<=_time(checked_at)
            and _time(payload['as_of'])==_time(ledger['as_of'])
            and payload['result']['ledger_version']==financial['ledger_state']['version'], 'history_gap_bounds_parent_clock')
        valuation=top['valuation'];valuation_sha=equity_canonical(valuation)[1]
        _require(valuation_sha==top['valuation_sha256']
            and equity_canonical(valuation['ledger_state'])[1]==equity_canonical(ledger)[1]
            and _time(top['valuation_available_at'])<=_time(top['available_at']), 'history_gap_bounds_valuation_identity')
        current=ledger_from_dict(valuation['ledger_state'])
        points=[EquityCheckpoint(segment,_time(row['as_of']),*(Decimal(str(row[key])) for key in ('equity','units','nav')))
            for row in valuation['checkpoint_endpoints']]
        _require(all(point.equity>0 and point.units>0 and point.equity/point.units==point.nav and point.as_of<=current.as_of for point in points),
            'history_gap_bounds_valuation_endpoints')
        fills=[dict(row,trade_time_utc=_time(row['trade_time_utc'])) for row in payload['fills']]
        _require({ref['receipt_sha256'] for ref in top['receipts']}==set(originals),'history_gap_bounds_receipt_inventory_mismatch')
        receipts={};revalued={}
        for ref in top['receipts']:
            receipt=ref['receipt'];sha=ref['receipt_sha256']
            _require(sha not in receipts and equity_canonical(receipt)[1]==sha and equity_canonical(receipt)[1]==equity_canonical(originals[sha])[1] and receipt.get('kind') in GAP_RECEIPT_KINDS
                and receipt.get('account_id')==account and receipt.get('segment_id')==segment,'history_gap_bounds_receipt_hash')
            _require(_time(receipt['available_at'])==_time(ref['available_at'])<=_time(top['available_at'])
                and _time(receipt['as_of'])<=_time(payload['as_of']),'history_gap_bounds_receipt_clock')
            _verify_gap_receipt_source_parent(_gap_receipt_source_binding(receipt),source(receipt['source_evidence_sha256']))
            verify_mark_receipts(dict(profile=receipt.get('kind'),available_at=receipt['available_at'],gaps=receipt['mark_gaps'],http_receipts=receipt['http_receipts']),_time(checked_at))
            receipts[sha]=receipt
            methods={b.get('valuation_method') for b in top['bounds'] if b['receipt_sha256']==sha}
            _require(len(methods)<=1 and methods<={None,'matched_trade_cash_states_v2'},
                'history_gap_bounds_valuation_method')
            matched=methods=={'matched_trade_cash_states_v2'}
            _require(not matched or receipt.get('kind')=='accepted_live_mark_gap_v1',
                'history_gap_bounds_valuation_method')
            revalued[sha]=revalue_gap_bounds(receipt,current,points,fills,payload['order_owners'],
                valuation['opening_inventory'],match_trade_cash=matched)
        seen=set()
        for bound in top['bounds']:
            sha=bound['receipt_sha256'];receipt=receipts[sha]
            _require(_time(bound['source_available_at'])==_time(receipt['available_at'])
                and bound['valuation_sha256']==valuation_sha and _time(bound['valuation_available_at'])==_time(top['valuation_available_at'])
                and max(_time(ledger['inception']),_time(ledger['as_of'])-timedelta(days=30))<=_time(bound['as_of'])<=_time(receipt['as_of']),
                'history_gap_bounds_source_clock')
            core={key:bound[key] for key in ('as_of','low_nav','high_nav','source_units')}
            values=[Decimal(str(core[key])) for key in ('low_nav','high_nav','source_units')]
            _require(all(value.is_finite() and value>0 for value in values) and values[0]<=values[1]
                and any(_time(core['as_of'])==_time(row['as_of']) and all(Decimal(str(core[key]))==Decimal(str(row[key])) for key in ('low_nav','high_nav','source_units')) for row in revalued[sha]),
                'history_gap_bounds_value')
            identity=(sha,_time(bound['as_of']));_require(identity not in seen,'history_gap_bounds_duplicate');seen.add(identity)
        expected={(sha,_time(bound['as_of'])) for sha,values in revalued.items() for bound in values if cutoff<=_time(bound['as_of'])<=_time(ledger['as_of'])}
        _require(seen==expected,'history_gap_bounds_complete_set_mismatch')
        return dict(top,parent_evidence_sha256=digest,parent_as_of=payload['as_of'],parent_available_at=payload['available_at'])
    except (KeyError,TypeError,ValueError,ArithmeticError) as exc:
        raise DataBlocked(['history_gap_bounds_invalid:'+str(exc)]) from exc


def _portal_gap_projection(portal,financial,checked_at):
    component=financial.get('hrs_marked_equity_observation') or financial.get('equity_gate') or {}
    if not component.get('evidence_sha256'):return None
    return project_history_gap_bounds(financial,_portal_gap_equities(portal),checked_at,snapshot_evidence_sources(portal).get('equity_reconciliations',()))


def _portal_gap_equities(portal):
    cached=getattr(portal,'_hrs_gap_equities',None)
    if cached is not None:return cached
    sources=snapshot_evidence_sources(portal)
    if isinstance(sources,_ArchiveSources):cached=_EquityView(sources)
    else:
        embedded=[parent for row in _original_records(portal) if row['kind']=='scan_start'
            for parent in row['payload'].get('financial_context',{}).get('equity_source_archives',[])]
        cached=_equity(list(sources.get('equity_evidence') or [])+embedded)
    portal._hrs_gap_equities=cached
    return cached


def _bootstrap(snapshot,start,equities,checkpoints,records,execution_model,monitoring_model,allow_inception,receipt_sources=()):
    config,hashes=_config(snapshot)
    financial=snapshot['financial_context']
    _require(financial.get('database_snapshot_coherent') is True and financial.get('replay_bootstrap_ready') is True,'bootstrap_database_snapshot_unproven')
    available=max(_time(financial['available_at']),_time(snapshot['_available_at']))
    tables={name:dict(as_of=_iso(start),complete=True,rows=financial['state_tables'][name]['rows']) for name in TABLES}
    for name in TABLES:
        _require(financial['state_tables'][name].get('database_snapshot_coherent') is True,'bootstrap_state_table_incoherent:'+name)
    _require(not tables['hrs_positions']['rows'] and not snapshot.get('positions'),'nonflat_opening_cost_mae_funding_proof_missing')
    _require(_time(financial['entry_policy']['effective_at'])<_time(financial['entry_policy']['expires_at']),'entry_policy_timebounds_invalid')
    raw=financial['ledger_state'];ledger=_decoded(raw['ledger_state']);gate=_decoded(raw['gate_state'])
    state_at=_time(ledger['as_of']);bridge=None
    _require(state_at<=start,'bootstrap_ledger_from_future')
    if state_at<start:
        proof,anchor=_flat_unchanged_proof(equities,state_at,start,records)
        _require(isinstance(financial.get('reservations'),list) and not any(r.get('state')!='released' for r in financial['reservations']),'bootstrap_bridge_reservation_inventory_missing')
        available=max(available,_time(proof['payload']['available_at']),_time(anchor['payload']['available_at']))
        bridge=dict(version='proven_flat_unchanged_v1',from_as_of=_iso(state_at),economic_as_of=_iso(start),available_at=_iso(available),source_sha256=[anchor['sha256'],proof['sha256']])
    history=[dict(as_of=_iso(_time(cp['as_of'])),equity=str(cp['equity']),units=str(cp['units']),nav=str(cp['nav'])) for cp in checkpoints if _time(cp['as_of'])<=start and _time(cp.get('created_at',cp['as_of']))<=available]
    _require(history,'bootstrap_checkpoint_history_missing')
    history=[cp for cp in history if _time(cp['as_of'])!=start]+[dict(as_of=_iso(start),equity=ledger['equity'],units=ledger['units'],nav=ledger['nav'])]
    risk=snapshot['runtime']['risk_manager']
    runtime={key:risk[key] for key in ('pause_until','drawdown_pause_until','consecutive_losses','daily_open_count','stop_loss_monitor','circuit_breakers')}
    runtime.update(signal_timestamps=snapshot['runtime']['signal_timestamps'],daily_reset_date=snapshot['runtime']['daily_reset_date'],total_pnl=snapshot['runtime']['total_pnl'],pending_timeout_entries=financial['pending_timeout_entries'])
    cooldown=snapshot['market_circuit_breaker_state']
    offset=timedelta(seconds=cooldown['process_utc_offset_seconds'])
    runtime['market_cooldowns']={symbol:_iso(datetime.fromisoformat(at).replace(tzinfo=timezone(offset))) for symbol,at in cooldown['cooldown_until_local'].items()}
    result=dict(as_of=_iso(start),complete=True,margin_reservations=financial.get('reservations',[]),config=config,config_hashes=hashes,allocation=financial['allocation'],account_equity=financial['account_equity'],entry_policy=financial['entry_policy'],market_circuit_breaker_config=snapshot['market_circuit_breaker_config'],runtime=runtime,
        ledger=dict(segment_id=ledger['segment_id'],units=ledger['units'],history_complete_from=ledger['inception'],history=history,allow_inception_segment=allow_inception,gate_state=gate),bootstrap_available_at=_iso(available),bootstrap_bridge=bridge,execution_model=execution_model,monitoring_model=monitoring_model)
    if financial.get('runtime_slot_scope') is not None:
        from strategies.hrs.entry_occupancy import SLOT_SCOPE
        _require(financial['runtime_slot_scope']==SLOT_SCOPE,'hrs_slot_scope_unknown')
        result['runtime_slot_scope']=SLOT_SCOPE
    margin=_margin_inputs(financial,financial,checked_at=available,observed_at=_time(financial['hrs_slot_inputs']['observed_at']) if financial.get('hrs_slot_inputs') else available,
        pending_source_id=snapshot['_source_evidence_id'])
    result.update(margin)
    if margin:
        result['bootstrap_source_evidence_id']=snapshot['_source_evidence_id']
        result['bootstrap_account_occupancy']=_account_occupancy(financial['hrs_slot_inputs']['inventory'],snapshot,
            dict(financial,claims=financial['ownership_claims']),_time(financial['hrs_slot_inputs']['observed_at']),equities,
            slot_scope=financial.get('runtime_slot_scope'),slot_inputs=financial['hrs_slot_inputs'],checked_at=available,
            source_evidence_id=snapshot['_source_evidence_id'],claims_evidence_id=snapshot['_source_evidence_id'])
    bounds=project_history_gap_bounds(financial,equities,available,receipt_sources)
    if bounds is not None:result['history_gap_bounds']=bounds
    return result,tables,available


def _account_occupancy(inventory,snapshot,financial,observed,equities,*,slot_scope=None,
        slot_inputs=None,checked_at=None,source_evidence_id=None,claims_evidence_id=None,
        gate_context=None,gate_source_evidence_id=None,gate_source_kind='financial_equity_gate',captured_slot_proof=None):
    """Observed external holdings; HRS counterfactual holdings are modeled separately."""
    _require(isinstance(inventory,list),'account_occupancy_inventory_missing')
    if slot_scope is not None:
        from strategies.hrs.entry_occupancy import SLOT_SCOPE,prove_hrs_slot_ownership,validate_hrs_slot_proof,HrsOccupancyDenied
        _require(slot_scope==SLOT_SCOPE,'hrs_slot_scope_unknown')
        _require(isinstance(slot_inputs,dict) and slot_inputs.get('inventory')==inventory
            and _time(slot_inputs['observed_at'])==observed,'hrs_slot_inputs_missing_or_conflicting')
        _require(bool(source_evidence_id) and bool(claims_evidence_id),'hrs_slot_raw_source_missing')
        checked_at=checked_at or observed
        account=financial.get('entry_policy',{}).get('account_id')
        context=gate_context if gate_context is not None else financial.get('equity_gate')
        _require(isinstance(context,dict),'hrs_slot_current_gate_identity_missing')
        _require(context.get('account_id')==account and context.get('strategy_id')=='hrs'
            and context.get('policy_revision')==financial['entry_policy']['revision'],'hrs_slot_current_gate_identity_mismatch')
        digest=context.get('evidence_sha256')
        _require(isinstance(digest,str) and re.fullmatch('[0-9a-f]{64}',digest),'hrs_slot_current_gate_identity_missing')
        _require(context.get('checked_at') is not None and context.get('as_of') is not None,'hrs_slot_current_gate_clock_missing')
        gate_checked=_time(context['checked_at']);gate_as_of=_time(context['as_of'])
        _require(gate_as_of<=gate_checked<=checked_at,'hrs_slot_current_gate_unavailable')
        if isinstance(equities,_EquityView):source=equities.get(digest)
        else:source=next((e for e in equities if e['sha256']==digest),None)
        _require(source is not None,'hrs_slot_raw_parent_missing')
        _require(_time(source['payload']['as_of'])==gate_as_of,'hrs_slot_current_gate_asof_mismatch')
        _require(_time(source['payload']['available_at'])<=gate_checked,'hrs_slot_current_gate_parent_unavailable')
        _require(isinstance(account,str) and bool(account) and source['payload'].get('account_id')==account,
            'hrs_slot_account_mismatch')
        from strategies.hrs.margin_budget import policy_margin_scope
        try:
            proof=prove_hrs_slot_ownership(account,
                dict(evidence_sha256=source['sha256'],payload=source['payload']),slot_inputs,
                financial['claims'],checked_at=gate_checked,margin_scope=policy_margin_scope(financial['entry_policy']))
            validate_hrs_slot_proof(proof,inventory=inventory,account_id=account,observed_at=observed,
                margin_scope=policy_margin_scope(financial['entry_policy']))
        except HrsOccupancyDenied as exc:raise DataBlocked([exc.reason_code]) from exc
        if captured_slot_proof is not None:
            _require(equity_canonical(proof)[1]==equity_canonical(captured_slot_proof)[1],'hrs_slot_captured_proof_mismatch')
        others=[dict(row,strategy_id=proof['owners'][row['symbol']],
            ownership_evidence_sha256=source['sha256'],owner_source_as_of=source['payload']['as_of'])
            for row in inventory if Decimal(str(row['positionAmt']))!=0 and proof['owners'][row['symbol']]!='hrs']
        return dict(version='hrs_account_occupancy_v2',observed_at=_iso(observed),other_positions=others,inventory=copy.deepcopy(inventory),
            slot_scope=SLOT_SCOPE,slot_ownership_proof=proof,slot_source_evidence_id=source_evidence_id,
            claims_source_evidence_id=claims_evidence_id,gate_reference=dict(
                version='hrs-slot-gate-reference-v1',source_evidence_id=gate_source_evidence_id or source_evidence_id,
                source_kind=gate_source_kind,evidence_sha256=digest,checked_at=_iso(gate_checked),as_of=_iso(gate_as_of),
                account_id=account,strategy_id='hrs',policy_revision=context['policy_revision']))
    others=[p for p in inventory if Decimal(str(p['positionAmt']))!=0 and p['symbol'] not in snapshot.get('positions',{})]
    result=[]
    if others:
        sources=[e for e in _equity_rows(equities,observed-timedelta(seconds=120),observed) if e['payload'].get('source_collection',{}).get('complete') is True
            and e['payload'].get('income_report',{}).get('id_match_and_coverage_complete') is True
            and 'fills' in e['payload'] and 'order_owners' in e['payload']
            and timedelta(0)<=observed-_time(e['payload']['as_of'])<=timedelta(seconds=120)
            and _time(e['payload']['available_at'])<=observed]
        _require(sources,'hrs_exogenous_inventory_owner_unproven')
        source=max(sources,key=lambda e:_time(e['payload']['as_of']));p=source['payload']
        fills=[dict(row,trade_time_utc=_time(row['trade_time_utc'])) for row in p['fills']]
        owned=owned_fill_positions(p['account_id'],fills,p['order_owners'],through=_time(p['as_of']))
        for row in others:
            choices=[owner for (owner,symbol),(qty,basis) in owned.items() if symbol==row['symbol'] and qty==Decimal(str(row['positionAmt'])) and basis==Decimal(str(row['entryPrice']))]
            claims={c['strategy'] for c in financial['claims'] if c['symbol']==row['symbol'] and c.get('claim_state') in ('ACTIVE','PENDING') and (not c.get('expires_at') or _time(c['expires_at'])>observed)}
            _require(len(choices)==1 and choices[0]!='hrs' and claims=={choices[0]},'hrs_exogenous_inventory_owner_unproven:'+row['symbol'])
            result.append(dict(row,strategy_id=choices[0],ownership_evidence_sha256=source['sha256'],owner_source_as_of=p['as_of']))
    return dict(version='hrs_account_occupancy_v1',observed_at=_iso(observed),other_positions=result)


def _slot_gate_context(financial,stages,scan_start):
    attempts=[row for row in stages if row['payload'].get('stage') in ('reservation_success','reservation_denial')]
    _require(len(attempts)<=1,'hrs_slot_multiple_reservation_attempts_unsupported')
    if not attempts:return financial.get('equity_gate'),scan_start['evidence_id'],'financial_equity_gate',None
    row=attempts[0];payload=row['payload'];kind=payload['stage']
    if kind=='reservation_denial':
        _require(isinstance(payload.get('risk_context'),dict),'hrs_slot_current_gate_identity_missing')
        return payload['risk_context'],row['evidence_id'],kind,None
    proof=payload.get('slot_occupancy_proof');context=payload.get('slot_context')
    _require(isinstance(proof,dict) and isinstance(context,dict)
        and proof.get('equity_evidence_sha256')==context.get('evidence_sha256'),'hrs_slot_success_gate_identity_missing')
    from strategies.hrs.margin_budget import HRS_OWNED,policy_margin_scope
    if policy_margin_scope(financial['entry_policy'])==HRS_OWNED:
        budget=payload.get('budget_context')
        _require(isinstance(budget,dict) and isinstance(context.get('account_pending_reservations'),list)
            and context['account_pending_reservations']==budget.get('account_pending_reservations'),
            'hrs_account_pending_locked_context_mismatch')
    return context,row['evidence_id'],kind,proof


def _slot_ownership_claims(financial,context,kind):
    claims=(financial.get('ownership_claims') if kind=='financial_equity_gate'
        else context.get('ownership_claims') if isinstance(context,dict) else None)
    _require(isinstance(claims,list),'hrs_slot_full_ownership_claims_missing')
    return claims


def _slot_stages(records,run,symbol):
    if isinstance(records,_ArchiveFamily):rows=records.select(kind='entry_stage_inputs',run_id=run,symbol=symbol)
    else:rows=(row for row in records if row['kind']=='entry_stage_inputs' and row['run_id']==run and row.get('symbol')==symbol)
    return sorted(rows,key=lambda row:(row['available_at'],row['event_time'],row['evidence_id']))


def _raw_decision(sources,identity,checked_at):
    records=_records(sources.get('decision_evidence'))
    if isinstance(records,_ArchiveFamily):
        row=sources.archive.get_record('decision_evidence',identity)
        rows=_records([row]) if row is not None else []
    else:rows=[row for row in records if row['evidence_id']==identity]
    _require(len(rows)==1,'hrs_raw_source_missing')
    row=rows[0];_require(row['available_at']<=checked_at,'hrs_raw_source_unavailable')
    return row


def _original_records(portal):
    """Resolve verification requirements without consulting derived policy labels."""
    files=portal.manifest['files']
    if 'raw_hrs_evidence.json' not in files:
        _require('hrs_export_receipt.json' not in files,'hrs_original_evidence_missing')
        return None
    sources=snapshot_evidence_sources(portal)
    cached=getattr(portal,'_hrs_original_records',None)
    if cached is None or cached[0] is not sources:
        cached=(sources,_records(sources.get('decision_evidence')))
        portal._hrs_original_records=cached
    return cached[1]


def _original_scope(financial):
    from strategies.hrs.margin_budget import policy_margin_scope
    try:return policy_margin_scope(financial['entry_policy'])
    except (KeyError,ValueError,TypeError,AttributeError) as exc:
        raise DataBlocked(['hrs_margin_raw_source_scope_or_budget_version_invalid']) from exc


def _original_opening_scan(portal,records):
    boundary=_time(portal.window_start)
    candidates=list(_decision_rows(records,kind='scan_start',event_start=boundary,event_end=boundary))
    _require(len(candidates)==1,'hrs_bootstrap_margin_raw_source_boundary_missing_or_ambiguous')
    return candidates[0]


def _original_analysis_scan(records,symbol,decision_at,checked_at):
    candidates=[row for kind in ('analysis','lv_rm_analysis') for row in
        _decision_rows(records,kind=kind,event_start=decision_at,event_end=decision_at)
        if row.get('symbol')==symbol]
    _require(len(candidates)==1 and candidates[0]['available_at']<=checked_at,
        'hrs_margin_raw_source_analysis_missing_or_ambiguous')
    analysis=candidates[0]
    starts=(list(records.select(kind='scan_start',run_id=analysis['run_id'])) if isinstance(records,_ArchiveFamily)
        else [row for row in records if row['kind']=='scan_start' and row['run_id']==analysis['run_id']])
    _require(len(starts)==1 and starts[0]['available_at']<=checked_at,'hrs_margin_raw_source_cycle_missing_or_ambiguous')
    return analysis,starts[0]


def _legacy_boundary_only_source(portal,records):
    """Recognize pre-finance boundary metadata, never a formal financial export."""
    cached=getattr(portal,'_hrs_legacy_boundary_source',None)
    if cached is not None and cached[0] is records:return cached[1]
    result=False
    if not isinstance(records,_ArchiveFamily) and 'hrs_export_receipt.json' in portal.manifest['files']:
        receipt=portal._read_json('hrs_export_receipt.json')
        financial_keys={'financial_context','entry_policy','hrs_margin_scope','runtime_slot_scope',
            'slot_scope','slot_inputs','hrs_slot_inputs','account_available_balance','account_cash_observed_at'}
        def boundary_record(row):
            payload=row['payload']
            if not isinstance(payload,dict):return False
            if row['kind']=='scan_start':return not financial_keys.intersection(payload)
            return row['kind']=='scan_end' and set(payload)=={'status'} and payload['status']=='complete'
        if (isinstance(receipt,dict) and set(receipt)=={'boundary_resolution'}
                and records and all(boundary_record(row) for row in records)):
            opening=_original_opening_scan(portal,records)
            boundary=receipt['boundary_resolution']
            result=(isinstance(boundary,dict) and boundary.get('selected_evidence_id')==opening['evidence_id']
                and boundary.get('selected_payload_sha256')==opening['payload_sha256']
                and boundary.get('actual_start')==_iso(_time(portal.window_start)))
    portal._hrs_legacy_boundary_source=(records,result)
    return result


def _require_legacy_boundary_contract(financial,*,occupancy=None):
    from strategies.hrs.margin_budget import ALL_ACCOUNT
    from strategies.hrs.risk_budget import STRICT,policy_budget_version
    _require(_original_scope(financial)==ALL_ACCOUNT
        and financial.get('hrs_margin_scope',ALL_ACCOUNT)==ALL_ACCOUNT
        and financial.get('runtime_slot_scope') is None
        and policy_budget_version(financial['entry_policy'])==STRICT,
        'hrs_margin_raw_source_legacy_boundary_contract_invalid')
    if occupancy is not None:
        _require(occupancy.get('version')=='hrs_account_occupancy_v1' and 'slot_scope' not in occupancy,
            'hrs_margin_raw_source_legacy_boundary_contract_invalid')


def verify_bootstrap_source_contract(portal,raw):
    """Original opening scan chooses the contract before any legacy branch."""
    from strategies.hrs.margin_budget import ALL_ACCOUNT,HRS_OWNED
    records=_original_records(portal)
    if records is None:
        _require(not raw.get('history_gap_bounds'),'history_gap_bounds_original_evidence_missing')
        _require(_original_scope(raw)==ALL_ACCOUNT and raw.get('hrs_margin_scope',ALL_ACCOUNT)==ALL_ACCOUNT,
            'hrs_original_evidence_missing')
        return
    source=_original_opening_scan(portal,records)
    financial=source['payload'].get('financial_context')
    if financial is None and _legacy_boundary_only_source(portal,records):
        _require(not raw.get('history_gap_bounds'),'history_gap_bounds_original_evidence_missing')
        _require_legacy_boundary_contract(raw)
        return
    _require(isinstance(financial,dict),'hrs_bootstrap_margin_raw_source_financial_missing')
    expected=_portal_gap_projection(portal,financial,_time(raw['bootstrap_available_at']))
    _require(raw.get('history_gap_bounds')==expected,'history_gap_bounds_bootstrap_projection_mismatch')
    scope=_original_scope(financial)
    _require(_original_scope(raw)==scope and raw.get('runtime_slot_scope')==financial.get('runtime_slot_scope'),
        'hrs_bootstrap_margin_raw_source_scope_mismatch')
    if scope==HRS_OWNED:verify_bootstrap_margin_inputs(portal,raw,source=source)


def verify_bootstrap_margin_inputs(portal,raw,*,source=None):
    """Bind opening quota/cash and owner proof to the original opening scan."""
    sources=snapshot_evidence_sources(portal)
    checked=_time(raw['bootstrap_available_at'])
    source=source or _original_opening_scan(portal,_original_records(portal))
    _require(raw.get('bootstrap_source_evidence_id')==source['evidence_id'] and source['available_at']<=checked,
        'hrs_bootstrap_margin_raw_source_identity_mismatch')
    _require(source['kind']=='scan_start','hrs_bootstrap_margin_raw_source_mismatch')
    financial=source['payload']['financial_context']
    projected=_margin_inputs(financial,financial,checked_at=checked,
        observed_at=_time(financial['hrs_slot_inputs']['observed_at']),pending_source_id=source['evidence_id'])
    _require(projected and raw['account_equity']==financial['account_equity']
        and raw['entry_policy']==financial['entry_policy']
        and all(raw.get(k)==v for k,v in projected.items()),'hrs_bootstrap_margin_raw_source_mismatch')
    equities=(_EquityView(sources) if isinstance(sources,_ArchiveSources)
        else _equity(list(sources.get('equity_evidence') or [])+financial.get('equity_source_archives',[])))
    expected=_account_occupancy(financial['hrs_slot_inputs']['inventory'],source['payload'],
        dict(financial,claims=financial['ownership_claims']),_time(financial['hrs_slot_inputs']['observed_at']),equities,
        slot_scope=financial.get('runtime_slot_scope'),slot_inputs=financial['hrs_slot_inputs'],checked_at=checked,
        source_evidence_id=source['evidence_id'],claims_evidence_id=source['evidence_id'])
    _require(raw.get('bootstrap_account_occupancy')==expected,'hrs_bootstrap_margin_raw_source_mismatch')


def verify_runtime_slot_occupancy(portal,raw,checked_at):
    """Reproduce new policy proof from original manifest-bound source receipts."""
    from strategies.hrs.margin_budget import HRS_OWNED
    risk=raw.get('risk')
    _require(isinstance(risk,dict),'hrs_margin_raw_source_risk_invalid')
    occupancy=risk.get('account_occupancy')
    _require(isinstance(occupancy,dict),'hrs_margin_raw_source_occupancy_invalid')
    records=_original_records(portal)
    _require(records is not None,'hrs_original_evidence_missing')
    if _legacy_boundary_only_source(portal,records):
        _require(not risk.get('history_gap_bounds'),'history_gap_bounds_original_evidence_missing')
        _require_legacy_boundary_contract(risk,occupancy=occupancy)
        return
    analysis,start=_original_analysis_scan(records,raw['symbol'],_time(raw['decision_at']),checked_at)
    financial=start['payload'].get('financial_context')
    _require(isinstance(financial,dict),'hrs_margin_raw_source_financial_missing')
    expected=_portal_gap_projection(portal,financial,checked_at)
    _require(risk.get('history_gap_bounds')==expected,'history_gap_bounds_runtime_projection_mismatch')
    scope=_original_scope(financial)
    if start['payload'].get('market_circuit_breaker_config') is not None:
        guard=_market_guard_inputs(start,_time(raw['decision_at']),checked_at,
            _slot_stages(records,analysis['run_id'],raw['symbol']))
        _require(all(raw['risk'].get(key)==value for key,value in guard.items()),'market_guard_raw_source_mismatch')
    _require(_original_scope(raw.get('risk',{}))==scope,'hrs_margin_raw_source_scope_mismatch')
    required=scope==HRS_OWNED or financial.get('runtime_slot_scope') is not None
    if not required and occupancy.get('version')=='hrs_account_occupancy_v1' and 'slot_scope' not in occupancy:return
    _require(occupancy.get('version')=='hrs_account_occupancy_v2'
        and occupancy.get('slot_scope')==financial.get('runtime_slot_scope'), 'hrs_margin_raw_source_slot_scope_mismatch')
    ids=raw.get('evidence_ids')
    _require(isinstance(ids,list) and ids and ids[0]==analysis['evidence_id'],'hrs_margin_raw_source_analysis_identity_mismatch')
    _require(bool(occupancy.get('slot_source_evidence_id')) and bool(occupancy.get('claims_source_evidence_id')),
        'hrs_margin_raw_source_slot_identity_missing')
    sources=snapshot_evidence_sources(portal)
    slot=_raw_decision(sources,occupancy['slot_source_evidence_id'],checked_at)
    claim=_raw_decision(sources,occupancy['claims_source_evidence_id'],checked_at)
    _require(analysis['kind'] in ('analysis','lv_rm_analysis') and analysis['symbol']==raw['symbol']
        and analysis['event_time']==_time(raw['decision_at'])
        and slot['run_id']==claim['run_id']==analysis['run_id']
        and slot.get('symbol') in (None,raw['symbol']) and claim.get('symbol') in (None,raw['symbol']),
        'hrs_slot_raw_cycle_mismatch')
    if isinstance(records,_ArchiveFamily):starts=list(records.select(kind='scan_start',run_id=analysis['run_id']))
    else:starts=[row for row in records if row['kind']=='scan_start' and row['run_id']==analysis['run_id']]
    _require(len(starts)==1,'hrs_slot_raw_cycle_mismatch')
    financial=starts[0]['payload']['financial_context']
    stages=_slot_stages(records,analysis['run_id'],raw['symbol'])
    expected_slot=next((row for row in reversed(stages) if row['payload'].get('stage')=='reservation_inventory'),starts[0])
    context,gate_source,gate_kind,captured_proof=_slot_gate_context(financial,stages,starts[0])
    _require(slot['evidence_id']==expected_slot['evidence_id'] and claim['evidence_id']==gate_source,
        'hrs_slot_raw_stage_identity_mismatch')
    _raw_decision(sources,gate_source,checked_at)
    if slot['kind']=='scan_start':
        scope=financial.get('runtime_slot_scope');inputs=financial.get('hrs_slot_inputs')
    else:
        _require(slot['kind']=='entry_stage_inputs' and slot['payload'].get('stage')=='reservation_inventory','hrs_slot_raw_source_kind_invalid')
        scope=slot['payload'].get('slot_scope');inputs=slot['payload'].get('slot_inputs')
    claims=_slot_ownership_claims(financial,context,gate_kind)
    _require(isinstance(context,dict),'hrs_slot_current_gate_identity_missing')
    digest=context.get('evidence_sha256')
    if isinstance(sources,_ArchiveSources):
        view=getattr(portal,'_hrs_slot_equity_view',None)
        if view is None or view.sources is not sources:portal._hrs_slot_equity_view=view=_EquityView(sources)
        parent=view.get(digest)
    else:
        rows=list(sources.get('equity_evidence') or [])
        rows.extend(parent for row in records if row['kind']=='scan_start'
            for parent in row['payload'].get('financial_context',{}).get('equity_source_archives',[]))
        view=_equity(rows)
        parents=[row for row in view if row['sha256']==digest]
        _require(bool(parents),'hrs_slot_raw_parent_missing');parent=parents[0]
    _require(parent is not None,'hrs_slot_raw_parent_missing')
    expected=_account_occupancy(inputs['inventory'],{},dict(financial,claims=claims),_time(inputs['observed_at']),[parent],
        slot_scope=scope,slot_inputs=inputs,checked_at=checked_at,
        source_evidence_id=slot['evidence_id'],claims_evidence_id=claim['evidence_id'],
        gate_context=context,gate_source_evidence_id=gate_source,gate_source_kind=gate_kind,captured_slot_proof=captured_proof)
    projected=_margin_inputs(financial,slot['payload'] if slot['kind']=='entry_stage_inputs' else financial,
        checked_at=checked_at,observed_at=_time(inputs['observed_at']),
        pending_context=context if gate_kind!='financial_equity_gate' else None,
        pending_source_id=gate_source,require_locked_pending=slot['kind']=='entry_stage_inputs')
    if projected:
        batches=(list(records.select(kind='execution_batch',run_id=analysis['run_id'])) if isinstance(records,_ArchiveFamily)
            else [row for row in records if row['kind']=='execution_batch' and row['run_id']==analysis['run_id']])
        _require(len(batches)==1 and batches[0]['available_at']<=checked_at,'hrs_margin_raw_source_mismatch')
        hrs_equity,component_source=_financial_equity_component(starts[0]['payload'],financial,view,records,
            batches[0]['available_at'],analysis['run_id'])
        projected.update(account_equity_excluding_hrs=str(Decimal(str(financial['account_equity']))-hrs_equity),
            account_equity_component_source=component_source)
    _require(all(raw['risk'].get(k)==v for k,v in projected.items()),'hrs_margin_raw_source_mismatch')
    _require(equity_canonical(expected)[1]==equity_canonical(occupancy)[1],'hrs_slot_raw_proof_mismatch')


def verify_runtime_kline_repair(portal,raw,checked_at):
    from .hrs_kline_sources import verify_kline_repair
    sources=snapshot_evidence_sources(portal)
    analysis=_raw_decision(sources,raw['evidence_ids'][0],checked_at)
    _require(analysis['symbol']==raw['symbol'] and analysis['event_time']==_time(raw['decision_at']),
        'hrs_analysis_raw_identity_mismatch')
    _require(all(canonical_payload(raw.get('analysis_klines_'+interval))[1]==
        canonical_payload(analysis['payload']['klines_'+interval])[1] for interval in ('1h','4h')),
        'hrs_analysis_raw_arrays_mismatch')
    records=_records(sources.get('decision_evidence'))
    if isinstance(records,_ArchiveFamily):
        repairs=list(records.select(kind='kline_repair',run_id=analysis['run_id'],symbol=raw['symbol'],available_before=analysis['available_at']))
        public=records.select(kind='public_market_response',run_id=analysis['run_id'],symbol=raw['symbol'],available_before=checked_at)
    else:
        repairs=[row for row in records if row['kind']=='kline_repair' and row['run_id']==analysis['run_id']
            and row.get('symbol')==raw['symbol'] and row['available_at']<=analysis['available_at']]
        public=(row for row in records if row['kind']=='public_market_response' and row['run_id']==analysis['run_id'] and row.get('symbol')==raw['symbol'])
    if not repairs:
        _require(not raw.get('kline_repair_evidence_id'),'hrs_kline_repair_source_missing')
        return
    repair=max(repairs,key=lambda row:(row['available_at'],row['evidence_id']))
    _require(repair['evidence_id']==raw.get('kline_repair_evidence_id')
        and repair['payload_sha256']==raw.get('kline_repair_payload_sha256'),'hrs_kline_repair_identity_mismatch')
    summary=verify_kline_repair(repair,analysis,public,portal.hrs_replay_state(portal.window_start)['config'])
    _require(summary['request_source_ids']==raw['kline_repair_source_ids'],'hrs_kline_repair_source_inventory_mismatch')


def _financial_equity_component(snapshot,financial,equities,records,released,run):
    """Reproduce the captured external-equity component and its original receipts."""
    raw_ledger=_decoded(financial['ledger_state']['ledger_state'])
    component=financial.get('hrs_marked_equity_observation')
    component_source=None
    if component is not None:
        hrs_equity=Decimal(str(component['value']))
        source=[equities.get(component['evidence_sha256'])] if isinstance(equities,_EquityView) else [e for e in equities if e['sha256']==component['evidence_sha256']]
        source=[e for e in source if e is not None]
        age=(_time(financial['available_at'])-_time(component['as_of'])).total_seconds()
        _require(len(source)>=1 and component['ledger_version']==financial['ledger_state']['version']
            and source[0]['payload'].get('result',{}).get('ledger_version')==component['ledger_version']
            and _time(component['as_of'])==_time(raw_ledger['as_of'])==_time(source[0]['payload']['as_of'])
            and hrs_equity==Decimal(str(raw_ledger['equity'])) and 0<=age<=120
            and _time(component['available_at'])==_time(source[0]['payload']['available_at'])<=_time(financial['available_at']),
            'account_equity_component_observation_unproven:'+run)
        component_source=dict(component,model='ledger_sample_120s_v1',source_age_seconds=age,mark_synchrony=False)
    elif 'hrs_marked_equity' in financial:
        hrs_equity=Decimal(str(financial['hrs_marked_equity']))
        component_source=dict(model='captured_component_v1',as_of=financial['available_at'],available_at=financial['available_at'],source_age_seconds=0,mark_synchrony=False)
    else:
        _require(not snapshot.get('positions') and not financial['state_tables']['hrs_positions']['rows'],'nonflat_account_equity_component_unproven:'+run)
        ledger_at=_time(raw_ledger['as_of']);financial_at=_time(financial['available_at'])
        _require(ledger_at<=financial_at,'financial_ledger_from_future:'+run)
        if ledger_at<financial_at:
            proof,_anchor=_flat_unchanged_proof(equities,ledger_at,financial_at,records)
            _require(_time(proof['payload']['available_at'])<=released,'account_equity_component_proof_unavailable:'+run)
        hrs_equity=Decimal(str(raw_ledger['equity']))
    return hrs_equity,component_source


def _market_guard_inputs(start,decision_at,checked_at,stages):
    """Only original pre-boundary observations or exact later entry receipts qualify."""
    from shared.circuit_breaker import floor_index_hour
    snapshot=start['payload'];config=snapshot.get('market_circuit_breaker_config')
    if config is None:return dict(pool_index=None,pool_index_12h=None)
    financial=snapshot['financial_context'];observation=financial.get('market_guard_observation')
    expected_hour=floor_index_hour(_time(decision_at))-timedelta(hours=1)
    result=None
    def values(payload):
        projected={key:payload[key] for key in ('pool_index','pool_index_12h')}
        for value in projected.values():
            _require(value is None or not isinstance(value,bool),'market_guard_value_unproven')
            if value is not None:
                number=Decimal(str(value));_require(number.is_finite(),'market_guard_value_unproven')
        return projected
    try:
        if observation is not None:
            _require(isinstance(observation,dict) and observation.get('version')=='hrs_market_guard_observation_v1'
                and observation.get('account_id')==financial['entry_policy']['account_id']
                and observation.get('pool')=='hrs'
                and observation.get('config_sha256')==canonical_payload(config)[1]
                and _time(observation['index_hour'])==expected_hour
                and _time(observation['requested_at'])<=_time(observation['available_at'])<=start['event_time']
                and _time(observation['available_at'])<=_time(financial['available_at'])<=checked_at,
                'market_guard_observation_unproven')
            cache=snapshot['market_circuit_breaker_state']['index_cache']
            key=expected_hour.isoformat()
            _require(isinstance(cache,dict) and key in cache and key+':12h' in cache
                and canonical_payload(cache[key])[1]==canonical_payload(observation['pool_index'])[1]
                and canonical_payload(cache[key+':12h'])[1]==canonical_payload(observation['pool_index_12h'])[1],
                'market_guard_snapshot_cache_unproven')
            result=values(observation)
            result['market_guard_evidence']=dict(source_kind='scan_start',source_evidence_id=start['evidence_id'],
                source_payload_sha256=start['payload_sha256'],observation_sha256=canonical_payload(observation)[1])
        for stage in stages:
            payload=stage['payload']
            if payload.get('stage')!='pool_circuit':continue
            _require(stage['run_id']==start['run_id'] and stage['event_time']<=stage['available_at']<=checked_at
                and _time(payload['index_hour'])==expected_hour,'market_guard_stage_unproven')
            result=values(payload)
            result['market_guard_evidence']=dict(source_kind='entry_stage_inputs',source_evidence_id=stage['evidence_id'],
                source_payload_sha256=stage['payload_sha256'])
        _require(result is not None,'market_guard_index_inputs_missing:'+str(start.get('run_id')))
        return result
    except (KeyError,TypeError,ValueError,ArithmeticError) as exc:
        raise DataBlocked(['market_guard_source_unproven']) from exc


def _cycles(records,bootstrap,bootstrap_available,start,end,equities,*,spools=None,receipt_sources=()):
    if isinstance(records,_ArchiveFamily):groups=records.runs()
    else:
        grouped={}
        for row in records:grouped.setdefault(row['run_id'],[]).append(row)
        groups=sorted(grouped.items(),key=lambda pair:min(r['event_time'] for r in pair[1]))
    inputs,calendar,used=spools if spools is not None else ([],[],[])
    sequence=0
    for run,rows in groups:
        starts=list(_run_rows(rows,kind='scan_start'));ends=list(_run_rows(rows,kind='scan_end'))
        if not starts:continue
        # A late read-only parent/child observation is retained as raw evidence;
        # it cannot reopen a trading cycle that ended before this export window.
        activity=(r for r in rows if r['kind']!='protection_order_observation')
        if all(r['available_at']<=start for r in (*starts,*ends)) and max(r['available_at'] for r in activity)<=start:continue
        if min(r['event_time'] for r in starts)>=end:continue
        _require(len(starts)==1 and len(ends)==1 and ends[0]['payload'].get('status')=='complete','scan_incomplete:'+run)
        if starts[0]['event_time']>end:continue
        snapshot=starts[0]['payload'];final=ends[0]['payload']['state']
        config,hashes=_config(snapshot)
        _require(hashes==bootstrap['config_hashes'] and config==bootstrap['config'],'config_change_requires_partition:'+run)
        _require(snapshot['financial_context'].get('runtime_slot_scope')==bootstrap.get('runtime_slot_scope'),
            'slot_policy_change_requires_partition:'+run)
        from strategies.hrs.margin_budget import policy_margin_scope
        _require(policy_margin_scope(snapshot['financial_context']['entry_policy'])==policy_margin_scope(bootstrap['entry_policy']),
            'margin_policy_change_requires_partition:'+run)
        scopes=sorted((r for kind in ('standard_scan_scope','lv_rm_scan_scope') for r in _run_rows(rows,kind=kind)),key=lambda r:(r['available_at'],r['event_time'],r['evidence_id']))
        symbols=list(dict.fromkeys(s for r in scopes for s in r['payload']['symbols']))
        if not symbols:
            denials=list(_run_rows(rows,kind='scan_denial'))
            _require(denials,'scan_scope_missing:'+run)
            used.append(dict(run_id=run,scope=[],denial_evidence=[r['evidence_id'] for r in denials]))
            continue
        batches=list(_run_rows(rows,kind='execution_batch'))
        _require(len(batches)==1,'execution_batch_missing_or_duplicate:'+run)
        batch=batches[0];released=batch['available_at']
        _require(released<=end,'execution_batch_after_window:'+run)
        _require(released>=bootstrap_available,'bootstrap_unavailable_at_decision:'+run)
        scan=copy.deepcopy(final['candidate_scan'])
        _require(all(k in scan for k in ('as_of','short_candidates','long_candidates','dynamic_thresholds')),'candidate_snapshot_missing:'+run)
        scan['complete']=True;scan['lv_rm_symbols']=list(dict.fromkeys(s for r in scopes if r['kind']=='lv_rm_scan_scope' for s in r['payload']['symbols']))
        chosen=list(dict.fromkeys(s['symbol'] for s in batch['payload']['ordered_signals']))
        _require(set(chosen)<=set(symbols),'execution_batch_outside_scope:'+run)
        # Score-only vetoes release with the score batch. Surviving entries retain
        # the actual controller order and their later pre-entry input availability.
        order=[s for s in symbols if s not in chosen]+chosen
        financial=snapshot['financial_context']
        _require(isinstance(financial.get('exchange_positions'),list) and isinstance(financial.get('reservations'),list),'account_occupancy_inventory_missing:'+run)
        for reservation in financial['reservations']:
            if reservation.get('state')=='released':continue
            _require(reservation.get('created_at') is not None,'hrs_retained_reservation_source_time_missing:'+run)
            if _time(reservation['created_at'])>start:
                _require(any(r['payload'].get('decision',{}).get('client_order_id')==reservation.get('client_order_id') for r in _decision_rows(records,kind='entry_budget_reserved')),'hrs_retained_reservation_origin_unproven:'+run)
        policy=financial['entry_policy']
        _require(_time(policy['effective_at'])<_time(policy['expires_at']),'entry_policy_timebounds_invalid:'+run)
        hrs_equity,component_source=_financial_equity_component(snapshot,financial,equities,records,released,run)
        for symbol in order:
            analyses=[r for kind in ('analysis','lv_rm_analysis') for r in _run_rows(rows,kind=kind,symbol=symbol)]
            _require(len(analyses)==1,'raw_analysis_missing_or_duplicate:'+run+':'+symbol)
            analysis=analyses[0];decided=analysis['event_time'];payload=analysis['payload']
            _require(payload.get('klines_1h') and payload.get('klines_4h'),'analysis_bar_history_missing:'+symbol)
            providers=sorted(_run_rows(rows,kind='market_input',symbol=symbol,available_before=analysis['available_at']),key=lambda r:(r['available_at'],r['event_time'],r['evidence_id']))
            values={r['payload']['operation']:r for r in providers}
            operations={'oi_usd':'get_oi_usd','funding_rate':'get_funding_rate','volume_24h':'get_24h_volume','cap':'get_market_cap_provenance'}
            _require(all(op in values for op in operations.values()),'market_input_missing:'+run+':'+symbol)
            cap=values[operations['cap']]['payload']['result']
            cap_at=cap['as_of'];cap_at=datetime.fromtimestamp(cap_at,timezone.utc) if isinstance(cap_at,(int,float)) else _time(cap_at)
            expiry=_time(cap['expires_at']) if cap.get('expires_at') else cap_at+timedelta(seconds=config.get('market_cap',{}).get('cache_ttl_seconds',3600))
            if cap['source'] not in ('coingecko','coinmarketcap','cache_hit'):
                expiry=values[operations['cap']]['available_at']+timedelta(seconds=config.get('market_cap',{}).get('cache_ttl_seconds',3600))
            available=max(analysis['available_at'],*(r['available_at'] for r in values.values()),_time(financial['available_at']))
            repair_refs={}
            repairs=list(_run_rows(rows,kind='kline_repair',symbol=symbol,available_before=analysis['available_at']))
            if repairs:
                from .hrs_kline_sources import verify_kline_repair
                repair=max(repairs,key=lambda row:(row['available_at'],row['evidence_id']))
                proof=verify_kline_repair(repair,analysis,
                    _run_rows(rows,kind='public_market_response',symbol=symbol,available_before=analysis['available_at']),config)
                repair_refs=dict(kline_repair_evidence_id=repair['evidence_id'],kline_repair_payload_sha256=repair['payload_sha256'],
                    kline_repair_source_ids=proof['request_source_ids'])
            market={key:values[op]['payload']['result'] for key,op in operations.items() if key!='cap'}
            market.update(entry_price=payload['klines_1h'][-1]['close'],market_cap=cap['value'],has_market_cap=cap.get('is_proxy') is False and cap['source'] in ('coingecko','coinmarketcap','cache_hit') and Decimal(str(cap['value']))>0,
                market_cap_source=cap['source'],source_observed_at=_iso(max(r['available_at'] for r in values.values())),expires_at=_iso(expiry),provenance=cap)
            if market['has_market_cap']:
                _require(cap.get('provider') and cap.get('provider_asset_id'),'market_cap_provider_identity_missing:'+symbol)
            risk=dict(allocation=financial['allocation'],entry_policy=financial['entry_policy'],account_equity_excluding_hrs=str(Decimal(str(financial['account_equity']))-hrs_equity),account_equity_component_source=component_source,baseline_margin_reservations=financial['reservations'])
            bounds=project_history_gap_bounds(financial,equities,max(available,released),receipt_sources)
            if bounds is not None:risk['history_gap_bounds']=bounds
            stages=sorted(_run_rows(rows,kind='entry_stage_inputs',symbol=symbol),key=lambda r:(r['available_at'],r['event_time'],r['evidence_id']))
            facts={}
            for stage in stages:
                available=max(available,stage['available_at'])
                facts.update({k:v for k,v in stage['payload'].items() if k!='stage'})
            if 'exchange_positions' in facts:
                positions=facts['exchange_positions']
                _require(isinstance(positions,list),'entry_stage_inventory_missing:'+symbol)
                risk['exchange_position_clear']=not any(p['symbol']==symbol and Decimal(str(p['positionAmt']))!=0 for p in positions)
            if 'claims' in facts:
                claims=facts['claims'];_require(isinstance(claims,list),'entry_claim_inventory_missing:'+symbol)
                risk['claims_clear']=not any(c['symbol']==symbol and c.get('strategy')!='hrs' and c.get('claim_state') in ('ACTIVE','PENDING') and
                    (not c.get('expires_at') or _time(c['expires_at'])>available) for c in claims)
            risk.update(_market_guard_inputs(starts[0],decided,max(available,released),stages))
            for key in ('pre_entry_oi_usd','pre_entry_funding_rate'):
                if key in facts:market[key]=facts[key]
            inventory_stage=next((r for r in reversed(stages) if r['payload'].get('stage')=='reservation_inventory'),None)
            occupancy_at=inventory_stage['available_at'] if inventory_stage else _time(financial['available_at'])
            inventory=inventory_stage['payload']['exchange_positions'] if inventory_stage else financial['exchange_positions']
            event_available=max(available,released)
            scope=financial.get('runtime_slot_scope')
            if scope is not None:
                slot_source=inventory_stage or starts[0]
                if inventory_stage:
                    _require(inventory_stage['payload'].get('slot_scope')==scope,'hrs_slot_stage_scope_mismatch')
                    slot_inputs=inventory_stage['payload'].get('slot_inputs')
                else:slot_inputs=financial.get('hrs_slot_inputs')
                _require(isinstance(slot_inputs,dict),'hrs_slot_inputs_missing')
                inventory=slot_inputs['inventory'];occupancy_at=_time(slot_inputs['observed_at'])
                context,gate_source,gate_kind,captured_proof=_slot_gate_context(financial,stages,starts[0])
                claims=_slot_ownership_claims(financial,context,gate_kind)
                occupancy_financial=dict(financial,claims=claims)
                risk['account_occupancy']=_account_occupancy(inventory,snapshot,occupancy_financial,occupancy_at,equities,
                    slot_scope=scope,slot_inputs=slot_inputs,checked_at=event_available,
                    source_evidence_id=slot_source['evidence_id'],claims_evidence_id=gate_source,
                    gate_context=context,gate_source_evidence_id=gate_source,gate_source_kind=gate_kind,captured_slot_proof=captured_proof)
            else:risk['account_occupancy']=_account_occupancy(inventory,snapshot,financial,occupancy_at,equities)
            risk.update(_margin_inputs(financial,inventory_stage['payload'] if inventory_stage else financial,
                checked_at=event_available,observed_at=occupancy_at,
                pending_context=context if scope is not None and gate_kind!='financial_equity_gate' else None,
                pending_source_id=gate_source if scope is not None else starts[0]['evidence_id'],
                require_locked_pending=inventory_stage is not None))
            _require(event_available<=end,'decision_inputs_after_window:'+run+':'+symbol)
            history=(dict(analysis_evidence_id=analysis['evidence_id'],analysis_payload_sha256=analysis['payload_sha256'])
                if isinstance(records,_ArchiveFamily) else dict(analysis_klines_1h=payload['klines_1h'],analysis_klines_4h=payload['klines_4h']))
            inputs.append(dict(symbol=symbol,decision_at=_iso(decided),score_available_at=_iso(analysis['available_at']),observed_at=_iso(available),available_at=_iso(available),complete=True,candidate_scan=scan,market=market,risk=risk,config_hashes=hashes,**history,**repair_refs,
                evidence_ids=[r['evidence_id'] for r in [analysis,*values.values(),*stages]]))
            calendar.append(dict(symbol=symbol,decision_at=_iso(decided),available_at=_iso(event_available),batch_available_at=_iso(released),batch_id=run,sequence=sequence))
            sequence+=1
        used.append(dict(run_id=run,scope=symbols,batch_evidence=batch['evidence_id']))
    _require(inputs,'decision_calendar_empty_or_history_unavailable')
    return inputs,calendar,used


def _funding(records,source,symbols,start,end):
    observations=source.get('funding_observations',[])
    from strategies.hrs.funding_inventory import KIND
    if next(_decision_rows(records,kind=KIND),None) is not None:
        account=source.get('source_account_id')
        if not account:
            accounts={row['payload'].get('financial_context',{}).get('entry_policy',{}).get('account_id')
                for row in _decision_rows(records,kind='scan_start')}
            _require(len(accounts)==1 and None not in accounts,'funding_inventory_account_unproven')
            account=next(iter(accounts))
        scope=dict(version='hrs_inventory_schedule_projection_v1',account_id=account,
            window_start=_iso(start),as_of=_iso(end),symbols=sorted(symbols))
        if isinstance(source,_ArchiveSources):
            source.metadata['funding_inventory_scope']=scope
            observations=source.get(MERGED_FUNDING_FAMILY)
        else:
            view=_FundingInventoryView(observations,records,scope)
            try:
                _require(len(view)<=MAX_ROWS,'source_row_limit:derived_funding_observations')
                observations=list(view)
            finally:view.close()
    if isinstance(observations,(_ArchiveFamily,_FundingInventoryView)):
        evidence=dict(source='prospective_exchange_forecast',complete=True,observations_archive_family=MERGED_FUNDING_FAMILY if isinstance(observations,_FundingInventoryView) else 'funding_observations')
        schedule=attested_funding_schedule(dict(source='prospective_exchange_forecast',complete=True,observations=observations),symbols,start,end)
    else:
        evidence=dict(source='prospective_exchange_forecast',complete=True,observations=observations)
        schedule=attested_funding_schedule(evidence,symbols,start,end)
    published={}
    for row in _decision_rows(records,kind='public_market_response',path='/fapi/v1/fundingRate'):
        payload=row['payload']
        if row['kind']!='public_market_response' or payload['path']!='/fapi/v1/fundingRate':continue
        response=payload['response']
        for fact in response if isinstance(response,list) else [response]:
            at=datetime.fromtimestamp(int(fact['fundingTime'])/1000,timezone.utc);symbol=fact['symbol']
            if symbol not in schedule or at not in schedule[symbol]:continue
            if row['available_at']>end:continue
            _require(fact.get('markPrice') is not None,'funding_settlement_mark_missing:'+symbol)
            selected=dict(symbol=symbol,funding_time=_iso(at),mark_price=str(fact['markPrice']),mark_time=_iso(at),mark_source='binance_um_funding_rate')
            result=dict(selected,funding_rate=str(fact['fundingRate']),mark_available_at=_iso(row['available_at']),mark_payload_hash=hashlib.sha256(json.dumps(selected,sort_keys=True,separators=(',',':')).encode()).hexdigest())
            key=(symbol,at)
            if key not in published or _time(published[key]['mark_available_at'])>row['available_at']:published[key]=result
            else:_require(all(published[key][k]==result[k] for k in ('funding_rate','mark_price')),'funding_publication_conflict:'+symbol)
    for symbol,times in schedule.items():
        for at in times:_require((symbol,at) in published,'funding_settlement_publication_missing:'+symbol+':'+_iso(at))
    return evidence,[published[key] for key in sorted(published)]


def _cash_flows(source,records,terminal,start,end,segment):
    retained={}
    for record in _decision_rows(records,kind='scan_start'):
        if record['kind']!='scan_start':continue
        raw=record['payload'].get('financial_context',{}).get('ledger_state')
        if not raw:continue
        for flow in _decoded(raw['ledger_state']).get('cash_flows',[]):
            identity=flow['event_id']
            retained.setdefault(identity,[]).append((flow,record['available_at']))
    result=[];seen=set()
    for row in source.get('cash_flows',[]):
        at=_time(row['occurred_at'])
        if not start<at<=end:continue
        _require(row.get('verified') is True and row['segment_id']==segment and row['event_id'] not in seen,'cashflow_identity_or_verification_invalid')
        proofs=[(flow,available) for flow,available in retained.get(row['event_id'],[]) if
            Decimal(str(flow['amount']))==Decimal(str(row['amount'])) and _time(flow['occurred_at'])==at and flow['segment_id']==segment]
        _require(proofs,'cashflow_ledger_proof_missing:'+row['event_id'])
        observed=max(_time(row['observed_at']),min(available for _flow,available in proofs))
        _require(observed<=at,'cashflow_publication_or_verification_unproven')
        result.append(dict(row,observed_at=_iso(observed)));seen.add(row['event_id'])
    actual={identity for identity,proofs in retained.items() if any(start<_time(flow['occurred_at'])<=end for flow,_available in proofs)}
    _require(seen==actual,'cashflow_inventory_missing_or_unexpected')
    changes=[event for event in terminal['allocation_audit'].get('journal',[]) if start<_time(event['statement_at'])<=end]
    _require(not changes or result,'allocation_cashflow_mapping_unproven')
    return result


def export_evidence_bundle(sources,output_root,*,window_start,as_of,execution_model=None,monitoring_model=None,allow_inception_segment=False,start_policy=None,end_policy=None):
    """Read raw facts, validate actual adapter/engine contract, then seal once.

    Sources retain the SQL row envelopes and original hashes. The exporter never
    takes recorded signals as entry instructions. Execution models are explicit
    research assumptions; they do not manufacture market or strategy evidence.
    """
    output=Path(output_root);start,end=_time(window_start),_time(as_of)
    _require(start<end and end-start<=timedelta(days=90),'invalid_or_excessive_window')
    _require(not _has_symlink_ancestor(output) and _repo_destination_is_ignored(output/'gap_bundle'),'output_not_private_or_symlink')
    cleanup=ExitStack()
    try:
        if isinstance(sources,dict) and sources.get('evidence_archive'):
            sources=cleanup.enter_context(_ArchiveSources(sources))
        archived=isinstance(sources,_ArchiveSources)
        if not archived:_require(len(canonical_payload(sources)[0].encode())<=MAX_BYTES,'source_byte_limit')
        missing=[]
        for name,gap in (('decision_evidence','decision_evidence_missing'),('funding_observations','funding_schedule_observations_missing'),('equity_checkpoints','bootstrap_checkpoint_history_missing')):
            if not sources.get(name):
                from strategies.hrs.funding_inventory import KIND
                inventory=next(_decision_rows(sources.get('decision_evidence',()),kind=KIND),None) if name=='funding_observations' else None
                if inventory is None:missing.append(gap)
        if missing:raise DataBlocked(missing)
        records=_records(sources.get('decision_evidence'))
        if not archived:verify_forecast_source_closure(sources,records)
        boundary=None
        end_boundary=None
        if end_policy is not None:
            end_boundary=resolve_scan_start(records,end,end+timedelta(hours=1,microseconds=1),end_policy)
            end=_time(end_boundary['actual_start'])
        if start_policy is not None:
            boundary=resolve_scan_start(records,start,_time(as_of),start_policy)
            start=_time(boundary['actual_start'])
        if archived:equities=_EquityView(sources)
        else:
            equity_rows=list(sources.get('equity_evidence') or [])
            equity_rows.extend(archive for row in records if row['kind']=='scan_start'
                for archive in row['payload'].get('financial_context',{}).get('equity_source_archives',[]))
            equities=_equity(equity_rows)
        openings=[r for r in _decision_rows(records,kind='scan_start',event_start=start,event_end=start) if r['event_time']==start]
        _require(len(openings)==1,'bootstrap_capture_boundary_missing_or_duplicate')
        opening=copy.deepcopy(openings[0]['payload']);opening['_available_at']=openings[0]['available_at'];opening['_source_evidence_id']=openings[0]['evidence_id']
        bootstrap,tables,available=_bootstrap(opening,start,equities,sources.get('equity_checkpoints',[]),records,execution_model,monitoring_model,allow_inception_segment,sources.get('equity_reconciliations',()))
        scratch=Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix='hrs-conversion-spools-')))
        spools=None
        if archived:
            spools=tuple(_RowSpool(scratch/name) for name in ('inputs.jsonl','calendar.jsonl','coverage.jsonl'))
            for spool in spools:cleanup.callback(spool.close)
        inputs,calendar,coverage=_cycles(records,bootstrap,available,start,end,equities,spools=spools,receipt_sources=sources.get('equity_reconciliations',()))
        symbols=tuple(sorted({r['symbol'] for r in inputs}))
        bar_spool=_BarSpool(scratch/'bars.sqlite') if archived else None
        if bar_spool is not None:cleanup.callback(bar_spool.close)
        bars=_closed_bars(sources,records,end,spool=bar_spool)
        for symbol in symbols:
            for interval in ('1h','4h','1m'):
                _require((symbol,interval) in bars,'market_bars_missing:'+symbol+':'+interval)
        forecasts,funding=_funding(records,sources,symbols,start,end)
        complete=(e for e in _equity_rows(equities,end) if e['payload'].get('source_collection',{}).get('complete') is True and e['payload'].get('income_report',{}).get('id_match_and_coverage_complete') is True)
        terminal_source=max(complete,key=lambda e:_time(e['payload']['as_of']),default=None)
        _require(terminal_source is not None,'cashflow_and_income_inventory_through_end_unproven')
        terminal=terminal_source['payload']
        _require(terminal.get('allocation_audit',{}).get('version')==1,'allocation_journal_inventory_missing')
        flows=_cash_flows(sources,records,terminal,start,end,bootstrap['ledger']['segment_id'])
        exchange_row=max(_decision_rows(records,kind='public_market_response',path='/fapi/v1/exchangeInfo',available_before=available),key=lambda r:r['available_at'],default=None)
        _require(exchange_row is not None,'exchange_info_at_bootstrap_missing')
        exchange=exchange_row['payload']['response']
        with tempfile.TemporaryDirectory(prefix='hrs-evidence-conversion-') as temp:
            staging=Path(temp).resolve()
            execution_count=bars.count('1m',after=start,through=end) if archived else sum(1 for (symbol,interval),rows in bars.items() if interval=='1m' for row in rows if start<_time(row['close_time'])<=end)
            bar_events=bars.count(after=start,through=end) if archived else sum(1 for rows in bars.values() for row in rows if start<_time(row['close_time'])<=end)
            from .replay.clock import collect_daily_mark_events
            event_count=bar_events+len(calendar)+len(flows)+3*len(funding)+len(collect_daily_mark_events(start,end))
            _require(execution_count<=MAX_EXECUTION_BARS,'execution_bar_budget_exceeded:'+str(execution_count))
            _require(event_count<=MAX_DERIVED_EVENTS,'derived_event_budget_exceeded:'+str(event_count))
            raw_sources=sources.copy_to(staging) if archived else sources
            ages=sorted(row['risk']['account_equity_component_source']['source_age_seconds'] for row in inputs
                if row['risk'].get('account_equity_component_source',{} ) is not None
                and row['risk'].get('account_equity_component_source',{}).get('model')=='ledger_sample_120s_v1')
            distribution=dict(count=len(ages),min_seconds=ages[0] if ages else None,
                median_seconds=ages[len(ages)//2] if ages else None,
                p95_seconds=ages[max(0,(len(ages)*95+99)//100-1)] if ages else None,
                max_seconds=ages[-1] if ages else None)
            files={'hrs_replay_state.json':bootstrap,'hrs_state_tables.json':tables,
                'config_hashes.json':dict(strategy_id='hrs',as_of=_iso(end),**bootstrap['config_hashes']),
                'universe_slices.json':[dict(strategy_id='hrs',valid_from=_iso(start),valid_to=_iso(end+timedelta(microseconds=1)),observed_at=_iso(start),symbols=symbols,intervals=['1h','4h'],source='decision_evidence',config_hash=compute_config_hash(bootstrap['config']))],
                'exchange_info.json':exchange,'funding_schedule_evidence.json':forecasts,
                'hrs_export_receipt.json':dict(version=VERSION,boundary_resolution=boundary,end_boundary_resolution=end_boundary,qualification_available_at=terminal['available_at'],source_age_distribution=distribution,execution_budget=dict(one_minute_bars=execution_count,total_derived_events=event_count,max_execution_bars=MAX_EXECUTION_BARS,max_derived_events=MAX_DERIVED_EVENTS),mark_synchrony=False,exact_exchange_parity=False,qualification_limitations=['ledger_sample_120s_v1 preserves asynchronous source points; optimistic differences alone do not establish performance qualification.','The replay engine materializes derived bars/events; declared count budgets do not establish constant RAM for arbitrary universes.'],bootstrap_available_at=_iso(available),capture_coverage=list(coverage),source_attested=False,
                    decision_payload_hashes=raw_sources['evidence_archive'] if archived else {r['evidence_id']:r['payload_sha256'] for r in records},equity_payload_hashes=None if archived else [e['sha256'] for e in equities]),
                'raw_hrs_evidence.json':raw_sources}
            for name,value in files.items():_write(staging/name,value)
            for name,value in [('hrs_decision_inputs.jsonl',inputs),('hrs_decision_calendar.jsonl',calendar),('hrs_cash_flows.jsonl',flows),('funding_rates.jsonl',funding),('trade_signals.jsonl',[]),('market_snapshots.jsonl',[])]:_write(staging/name,value,jsonl=True)
            for (symbol,interval),rows in bars.items():_write(staging/f'klines/{symbol}_{interval}.jsonl',rows,jsonl=True)
            # The temporary seal and real engine preflight precede publication.
            # A missing execution fact must never leave an apparently usable
            # manifest in the requested destination.
            provisional=seal_snapshot(staging,staging/'validation','hrs',end,start,end)
            _require(provisional.get('status')=='SEALED','provisional_seal_failed:'+str(provisional.get('gaps')))
            _preflight(provisional['snapshot_dir'],start,end,tables)
            result=seal_snapshot(provisional['snapshot_dir'],output,'hrs',end,start,end)
        if result.get('status')!='SEALED':
            raise DataBlocked(result.get('gaps',['snapshot_seal_failed']))
        return dict(result,version=VERSION,performance_qualified=False)
    except (DataBlocked,FutureDataAccess,LedgerNotReady,KeyError,TypeError,ValueError,ArithmeticError,IndexError) as error:
        gaps=list(error.gaps) if isinstance(error,DataBlocked) else ['raw_evidence_invalid:'+str(error)]
        output.mkdir(parents=True,exist_ok=True)
        path=output/('hrs_export_gaps_'+start.strftime('%Y%m%dT%H%M%SZ')+'_'+end.strftime('%Y%m%dT%H%M%SZ')+'.json')
        result=dict(decision='BLOCKED_DATA',version=VERSION,source_provenance='unverified',source_attested=False,window_start=_iso(start),as_of=_iso(end),gaps=gaps,gap_bundle=str(path),performance_qualified=False,source_inventory={key:len(value) for key,value in sources.items() if isinstance(value,list)},source_artifact=sources.get('source_artifact'))
        _write(path,result)
        return result
    finally:
        cleanup.close()


def _preflight(directory,start,end,tables):
    from .replay.adapters.hrs import HrsAdapter
    from .replay.broker import VirtualBroker,SymbolFilters
    from .replay.engine import run_replay
    portal=DataPortal(directory,'hrs',end,start)
    initial=portal.hrs_replay_state(start);config=initial['config']
    filters={symbol:SymbolFilters(**{key:value for key,value in portal.symbol_filters(symbol).items() if key in ('tick_size','step_size','min_notional')}) for symbol in portal.universe().symbols}
    broker=VirtualBroker(filters,Decimal(0),Decimal(0),Decimal(0),Decimal(0),Decimal(str(initial['ledger']['history'][-1]['equity'])),Decimal(str(config.get('trading',{}).get('leverage',2))),Decimal(1))
    run_replay(portal,HrsAdapter(lambda at:tables),broker)


def _market_inventory(directory):
    root=Path(directory)
    _require(root.is_dir() and not _has_symlink_ancestor(root),'raw_market_export_path_invalid')
    manifest=json.loads((root/'raw_manifest.json').read_text())
    _require(manifest.get('strategy_id')=='hrs','raw_market_export_strategy_mismatch')
    selected={name:query for name,query in manifest['queries'].items()
        if re.fullmatch(r'btc_eth\.kline_([a-z0-9]{1,32})_(1m|1h|4h)',name)}
    return root,selected


def iter_market_export(directory):
    """Read only kline rows from the existing raw_export hash inventory.

    Its BLOCKED_DATA label is expected: raw_export alone never qualified HRS.
    Timestamp bindings were applied by that exporter; ambiguous naive rows still
    fail this converter. Existing historical-revision limitations remain visible.
    """
    root,queries=_market_inventory(directory)
    for name,query in queries.items():
        match=re.fullmatch(r'btc_eth\.kline_([a-z0-9]{1,32})_(1m|1h|4h)',name)
        if not match:continue
        relative=Path(query['file'])
        _require(not relative.is_absolute() and '..' not in relative.parts and len(relative.parts)==1,'raw_market_export_path_escape')
        path=root/relative
        _require(not _has_symlink_ancestor(path) and path.is_file() and sha256_file(str(path))==query['sha256'],'raw_market_export_hash_mismatch:'+name)
        rows=[json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        _require(len(rows)==query['row_count'] and len(rows)<=MAX_ROWS,'raw_market_export_row_count_mismatch')
        yield dict(symbol=match[1].upper(),interval=match[2],source='postgres_klines',rows=rows,
            payload_sha256=canonical_payload(rows)[1],raw_export_query=query)


def read_market_export(directory):
    return list(iter_market_export(directory))


def _archive_market_source(writer,directory,start,end):
    _root,queries=_market_inventory(directory)
    # Rows are independently counted by raw_export's retained query inventory.
    writer.declare_source('market_bars',dict(expected_count=len(queries),
        expected_item_count=sum(q['row_count'] for q in queries.values()),item_field='rows',
        query_scope=dict(source='hash_bound_raw_export',queries=queries),account_id=None,
        window_start=min((q.get('min_time',q.get('window_start',_iso(start-timedelta(days=31)))) for q in queries.values()),default=_iso(start)),
        window_end=max((q.get('max_time',q.get('as_of',_iso(end))) for q in queries.values()),default=_iso(end))))
    for batch in iter_market_export(directory):writer.write_row('market_bars',batch)


async def _stream_market_tables(connection,writer,pairs,start,end,timezones):
    """Reuse raw_export's guarded identifiers and explicit naive-time bindings.

    The archive counts source items independently, then emits <=1000-bar
    receipts. Neither the legacy 64-pair nor whole-export byte cap is reused.
    """
    from .replay.raw_export import _query_specs,_zone_for,_select_sql_and_args,_canonical_rows,_as_utc,SQL_VERSION
    pairs=tuple(pairs)
    _require(0<len(pairs)<=192 and all(interval in ('1m','1h','4h') for _,interval in pairs),'archive_market_pairs_invalid')
    lower=start-timedelta(hours=240)
    specs=[spec for spec in _query_specs('hrs',pairs) if spec[0]=='btc_eth']
    prepared=[];expected=items=0
    first,last=lower,end
    for schema,table,time_col,columns,cutoffs,sorting in specs:
        name=schema+'.'+table
        meta=await connection.fetch('SELECT column_name,data_type FROM information_schema.columns WHERE table_schema=$1 AND table_name=$2',schema,table)
        types={r['column_name']:r['data_type'] for r in meta}
        _require(set(columns)<=set(types),'archive_market_columns_missing:'+name)
        zones={column:_zone_for(name,column,types[column],timezones) for column in (time_col,*cutoffs)}
        sql,args=_select_sql_and_args(name,time_col,columns,cutoffs,sorting,types,zones,lower,end)
        sql=re.sub(r'\s+LIMIT\s+\$\d+\s*$','',sql,flags=re.IGNORECASE);args=args[:-1]
        inventory=await connection.fetchrow('SELECT count(*) AS expected_count,min('+time_col+') AS first_event,max('+time_col+') AS last_event FROM ('+sql+') AS source_inventory',*args)
        count=inventory['expected_count']
        _require(count>0,'archive_market_source_empty:'+name)
        first=min(first,_as_utc(inventory['first_event'],zones[time_col]));last=max(last,_as_utc(inventory['last_event'],zones[time_col]))
        expected+=(count+999)//1000;items+=count
        prepared.append((name,time_col,columns,cutoffs,sorting,zones,sql,args,count))
    writer.declare_source('market_bars',dict(expected_count=expected,expected_item_count=items,item_field='rows',
        query_scope=dict(sql_version=SQL_VERSION,queries=[dict(table=p[0],sql=p[6],arguments=p[7],expected_items=p[8]) for p in prepared],timezone_bindings=timezones),
        account_id=None,window_start=_iso(first),window_end=_iso(last)))
    for name,time_col,columns,cutoffs,sorting,zones,sql,args,count in prepared:
        symbol,interval=re.fullmatch(r'btc_eth\.kline_([a-z0-9]+)_(1m|1h|4h)',name).groups()
        buffer=[]
        def emit():
            rows=_canonical_rows(buffer,time_col,cutoffs,sorting,lower,end,zones,name)
            writer.write_row('market_bars',dict(symbol=symbol.upper(),interval=interval,source='postgres_klines',rows=rows,
                payload_sha256=canonical_payload(rows)[1],source_query=name))
        async for record in connection.cursor(sql,*args,prefetch=128):
            buffer.append({column:record[column] for column in columns})
            if len(buffer)==1000:emit();buffer=[]
        if buffer:emit()


def merge_market_archive(sources,directory,archive_root,*,window_start,as_of):
    from .replay.hrs_evidence_archive import EvidenceArchiveWriter
    with _ArchiveSources(sources) as original:
        _require('market_bars' not in original.archive.counts,'archive_market_source_already_present')
        with EvidenceArchiveWriter(archive_root,source_metadata={}) as writer:
            for family,metadata in original.archive.source_metadata.items():
                writer.declare_source(family,metadata)
                for row in original.archive.iter_records(family):writer.write_row(family,row)
            _archive_market_source(writer,directory,_time(window_start),_time(as_of)+timedelta(hours=1))
            return dict(sources,evidence_archive=writer.finish())


MAX_GAP_SOURCE_PARENTS=50_000
MAX_GAP_SOURCE_EDGES=4_000_000


def _gap_source_dependencies(parent,account_id):
    payload=_decoded(parent['payload'])
    _require(parent.get('account_id',account_id)==account_id and payload.get('account_id',account_id)==account_id,
        'history_gap_bounds_source_account')
    _require(equity_canonical(payload)[1]==parent['evidence_sha256'],'equity_payload_hash_mismatch')
    top=payload.get('history_gap_bounds')
    if top is None:return set()
    try:
        _require(isinstance(top,dict) and top.get('version')=='hrs_conservative_gap_bounds_v1' and isinstance(top['receipts'],list)
            and len(top['receipts'])<=4096,'history_gap_bounds_dependency_shape')
        refs={item['receipt']['source_evidence_sha256'] for item in top['receipts']}
        _require(all(isinstance(ref,str) and re.fullmatch('[0-9a-f]{64}',ref) for ref in refs),
            'history_gap_bounds_dependency_shape')
        return refs
    except (KeyError,TypeError) as exc:raise DataBlocked(['history_gap_bounds_dependency_shape']) from exc


async def _equity_source_closure(connection,query,args,account_id,forecast_cutoffs,*,archived,receipt_inventory_available=True,receipt_bindings=None):
    """Retain only needed ancestors; payloads are streamed and immediately released."""
    graph={};needed=set(receipt_bindings or {});discovered=set(needed);edge_count=0
    def visit(row):
        nonlocal edge_count
        sha=row['evidence_sha256'];refs=_gap_source_dependencies(row,account_id)
        for binding in (receipt_bindings or {}).get(sha,()):_verify_gap_receipt_source_parent(binding,row)
        _require(receipt_inventory_available or 'history_gap_bounds' not in _decoded(row['payload']),
            'history_gap_bounds_receipt_inventory_missing')
        if sha not in graph:edge_count+=len(refs)
        graph[sha]=refs;needed.update(refs);discovered.add(sha);discovered.update(refs)
        _require(len(discovered)<=MAX_GAP_SOURCE_PARENTS and edge_count<=MAX_GAP_SOURCE_EDGES,'history_gap_bounds_dependency_budget')
        _source_forecast_ref(row,forecast_cutoffs,account_id)
    if archived:
        async for row in connection.cursor(query,*args,prefetch=16):visit(row)
    else:
        for row in await connection.fetch(query,*args):visit(row)
    while needed-set(graph):
        batch=sorted(needed-set(graph))[:16]
        rows=await connection.fetch(f"""SELECT account_id,evidence_sha256,segment_id,as_of,available_at,{equity_payload_sql()}
            FROM trading.hrs_equity_evidence WHERE account_id=$1 AND evidence_sha256=ANY($2::text[])
            ORDER BY available_at,evidence_sha256""",account_id,batch)
        _require({row['evidence_sha256'] for row in rows}==set(batch),'history_gap_bounds_source_parent')
        for row in rows:visit(row)
    # Kahn's traversal rejects cyclic dependency declarations without recursive
    # Python stacks or unbounded SQL path expansion.
    incoming={sha:0 for sha in graph}
    for refs in graph.values():
        for ref in refs:incoming[ref]+=1
    queue=[sha for sha,count in incoming.items() if not count];seen=0
    while queue:
        sha=queue.pop();seen+=1
        for ref in graph[sha]:
            incoming[ref]-=1
            if not incoming[ref]:queue.append(ref)
    _require(seen==len(graph),'history_gap_bounds_dependency_cycle')
    return sorted(graph)


def _restore_public_row(row, remaining=None):
    body = row.pop('public_body', None)
    ref = row.pop('public_body_sha256', None)
    if ref is not None or body is not None:
        _require(row['kind'] == 'public_market_response' and ref == row.get('payload_sha256')
                 and isinstance(body, str) and hashlib.sha256(body.encode()).hexdigest() == ref
                 and _decoded(row['payload']) == {PUBLIC_REF: 1}, 'invalid_public_reference')
        _require(remaining is None or len(body.encode()) <= remaining, 'source_byte_limit')
        original = json.loads(body)
        _require(isinstance(original,dict) and not {PUBLIC_REF, '__hrs_public_bz2__'}.intersection(original)
                 and canonical_payload(original)[0] == body, 'invalid_public_reference')
        row['payload'] = body if isinstance(row['payload'], str) else original
        return
    if row['kind'] == 'funding_schedule_inventory':
        restore = restore_inventory_payload
    elif row['kind'] == 'public_market_response':
        value = _decoded(row['payload'])
        _require(not isinstance(value,dict) or PUBLIC_REF not in value, 'missing_public_body')
        restore = restore_public_payload
    else:
        return
    try:
        row['payload'] = restore(row['payload'], row.get('payload_sha256'), remaining=remaining)
    except OverflowError as exc:
        raise DataBlocked(['source_byte_limit']) from exc
    except (ValueError, RecursionError) as exc:
        raise DataBlocked(['invalid_compact_public_evidence']) from exc


def _bounded_decisions(rows, remaining):
    # 按原 JSON 数组逐行计费，含方括号、逗号、元数据以及字符串二次转义。
    remaining -= 2 + max(0, len(rows) - 1)
    _require(remaining >= 0, 'source_byte_limit')
    result = []
    for row in rows:
        overhead = 0
        if row['kind'] in ('public_market_response', 'funding_schedule_inventory'):
            metadata = {k:v for k,v in row.items() if k not in ('public_body','public_body_sha256')}
            overhead = len(canonical_payload(dict(metadata, payload=None))[0].encode()) - len('null')
        _restore_public_row(row, remaining - overhead)
        encoded = canonical_payload(row)[0]
        remaining -= len(encoded.encode())
        _require(remaining >= 0, 'source_byte_limit')
        result.append(json.loads(encoded))
    return result, remaining


async def read_evidence_sources(connection,account_id,*,window_start,as_of,end_policy=None,archive_root=None,raw_market_export=None,market_pairs=None,timezone_bindings=None):
    """Bounded extraction on an acquired SELECT-only connection, one snapshot.

    No secret lookup, connection ownership, DDL or writes. The caller supplies an
    already authorized read-only connection. Market rows use read_market_export
    or captured public klines; arbitrary SQL/table names are never interpolated.
    """
    start,end=_time(window_start),_time(as_of)
    nominal_end=end
    _require(start<end and end-start<=timedelta(days=90),'invalid_or_excessive_window')
    if end_policy is not None:
        end+=timedelta(seconds=_scan_delay(end_policy))
    limit=MAX_ROWS+1
    public_refs = public_storage() != 'legacy'
    extra = (',public_body_sha256,(SELECT body FROM hrs.hrs_public_bodies b '
             'WHERE b.payload_sha256=d.public_body_sha256) AS public_body' if public_refs else '')
    specs=[('decision_evidence',f"""SELECT evidence_id,run_id,kind,symbol,event_time,available_at,payload_sha256,payload{extra}
        FROM hrs.hrs_decision_evidence d WHERE run_id IN (
          SELECT run_id FROM hrs.hrs_decision_evidence WHERE kind='scan_start'
          AND event_time >= $1 AND event_time <= $2
          AND payload->'financial_context'->'entry_policy'->>'account_id'=$3)
        OR (kind='public_market_response' AND event_time >= $1 AND event_time <= $2)
        OR (kind='funding_schedule_inventory' AND available_at >= $4 AND available_at <= $2 AND payload->>'account_id'=$3)
        ORDER BY available_at,evidence_id LIMIT $5""",(start,end,account_id,start-timedelta(seconds=420),limit)),
        ('equity_reconciliations',"""SELECT account_id,segment_id,after_state_version,as_of,as_of AS event_time,
          available_at,receipt_sha256,receipt_sha256 AS evidence_id,receipt,after_state
          FROM trading.hrs_equity_reconciliation WHERE account_id=$1 AND as_of >= $2 AND available_at <= $3
          AND receipt->>'kind' IN ('automatic_constant_mark_gap_v1','automatic_event_mark_gap_v2') ORDER BY available_at,after_state_version LIMIT $4""",
          (account_id,start-timedelta(days=31),end+timedelta(seconds=120),limit)),
        ('equity_evidence',f"""SELECT account_id,evidence_sha256,segment_id,as_of,available_at,{equity_payload_sql()}
        FROM trading.hrs_equity_evidence WHERE account_id=$1 AND as_of >= $2 AND as_of <= $3
        ORDER BY available_at,evidence_sha256 LIMIT $4""",(account_id,start-timedelta(days=31),end,limit)),
        ('equity_checkpoints',"""SELECT segment_id,as_of,equity,units,nav,created_at FROM trading.hrs_risk_equity_checkpoints
        WHERE account_id=$1 AND as_of >= $2 AND as_of <= $3 ORDER BY as_of LIMIT $4""",(account_id,start-timedelta(days=31),end,limit)),
        ('funding_observations',"""SELECT symbol,source_time,received_at,next_funding_time,funding_interval_hours,payload_hash
        FROM public.ai_tuner_funding_schedule_observations WHERE received_at >= $1 AND received_at <= $2
        ORDER BY received_at,symbol LIMIT $3""",(start-timedelta(seconds=420),end,limit))]
    result={'source_query_version':VERSION,'source_account_id':account_id,'source_window_start':_iso(start),'source_as_of':_iso(end)}
    estimated=0;referenced=set();ledger_points=set();scanned=set();forecast_cutoffs={};bridge_boundaries={};receipt_bindings={};receipt_binding_count=0
    def retain_receipt(row):
        nonlocal receipt_binding_count
        reference=_reconciliation_source_reference(row,account_id)
        referenced.add(reference)
        bindings=receipt_bindings.setdefault(reference,set());binding=_gap_receipt_source_binding(_decoded(row['receipt']))
        if binding not in bindings:receipt_binding_count+=1;bindings.add(binding)
        _require(len(receipt_bindings)<=MAX_GAP_SOURCE_PARENTS and receipt_binding_count<=MAX_GAP_SOURCE_EDGES,
            'history_gap_bounds_dependency_budget')
    with ExitStack() as cleanup:
        writer=None
        if archive_root is not None:
            from .replay.hrs_evidence_archive import EvidenceArchiveWriter
            writer=cleanup.enter_context(EvidenceArchiveWriter(archive_root,source_metadata={}))
        async with connection.transaction(readonly=True,isolation='repeatable_read'):
            # Retirement leaves a complete online execution chain, but only
            # a subset of historical market and equity evidence. Never infer
            # an empty market window from a compacted source.
            partial = await connection.fetchval("""
                SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class
                  WHERE oid IN (to_regclass('hrs.hrs_decision_evidence'),
                                to_regclass('trading.hrs_equity_evidence'))
                    AND strpos(obj_description(oid,'pg_class'),'hrs-cold-v1:') > 0)
                """)
            _require(not partial, 'hrs_full_archive_required')
            receipt_table=await connection.fetchval("SELECT to_regclass('trading.hrs_equity_reconciliation')")
            for name,query,args in specs:
                if name=='equity_reconciliations' and receipt_table is None:continue
                if name=='equity_evidence':
                    query=f'''SELECT account_id,evidence_sha256,segment_id,as_of,available_at,{equity_payload_sql()}
                        FROM trading.hrs_equity_evidence WHERE account_id=$1 AND
                        (evidence_sha256=ANY($2::text[]) OR as_of=ANY($3::timestamptz[])
                         OR (as_of >= $4 AND as_of <= $5)
                         OR evidence_sha256 IN (
                           SELECT nearest.evidence_sha256
                           FROM unnest($6::timestamptz[],$7::timestamptz[]) AS boundary(at,deadline)
                           CROSS JOIN LATERAL (
                             SELECT e.evidence_sha256 FROM trading.hrs_equity_evidence e
                             WHERE e.account_id=$1 AND e.as_of>=boundary.at AND e.as_of<=boundary.deadline
                               AND e.available_at>=e.as_of AND e.available_at<=boundary.deadline
                               AND e.payload->'capture'->'local'='{{}}'::jsonb
                               AND e.payload->'source_collection'->>'complete'='true'
                               AND e.payload->'source_collection'->'gaps'='[]'::jsonb
                               AND e.payload->'income_report'->>'id_match_and_coverage_complete'='true'
                               AND e.payload->'income_report'->'coverage_gaps'='[]'::jsonb
                             ORDER BY e.available_at,e.as_of,e.evidence_sha256 LIMIT 1
                           ) nearest)) ORDER BY available_at,evidence_sha256 LIMIT $8'''
                    args=(account_id,sorted(referenced),sorted(ledger_points),nominal_end,end+timedelta(seconds=120),
                        sorted(bridge_boundaries),[bridge_boundaries[at] for at in sorted(bridge_boundaries)],limit)
                elif name=='funding_observations':
                    query='''SELECT symbol,source_time,received_at,next_funding_time,funding_interval_hours,payload_hash
                        FROM public.ai_tuner_funding_schedule_observations WHERE received_at >= $1 AND received_at <= $2
                        AND symbol=ANY($3::text[]) ORDER BY received_at,symbol LIMIT $4'''
                    args=(start-timedelta(seconds=420),end,sorted(scanned),limit)
                if name=='equity_evidence':
                    root_query=re.sub(r'\s+LIMIT\s+\$\d+\s*$','',query,flags=re.IGNORECASE) if writer is not None else query
                    root_args=args[:-1] if writer is not None else args
                    ancestors=await _equity_source_closure(connection,root_query,root_args,account_id,forecast_cutoffs,archived=writer is not None,receipt_inventory_available=receipt_table is not None,receipt_bindings=receipt_bindings)
                    query=f'''SELECT account_id,evidence_sha256,segment_id,as_of,available_at,{equity_payload_sql()}
                        FROM trading.hrs_equity_evidence WHERE account_id=$1 AND evidence_sha256=ANY($2::text[])
                        ORDER BY available_at,evidence_sha256 LIMIT $3'''
                    args=(account_id,ancestors,limit)
                if writer is not None:
                    streamed_query=re.sub(r'\s+LIMIT\s+\$\d+\s*$','',query,flags=re.IGNORECASE)
                    streamed_args=args[:-1]
                    event_column={'decision_evidence':'event_time','equity_evidence':'as_of','equity_checkpoints':'as_of','funding_observations':'source_time','equity_reconciliations':'as_of'}[name]
                    inventory=await connection.fetchrow('SELECT count(*) AS expected_count,min('+event_column+') AS first_event,max('+event_column+') AS last_event FROM ('+streamed_query+') AS source_inventory',*streamed_args)
                    writer.declare_source(name,dict(expected_count=inventory['expected_count'],query_scope=dict(sql=streamed_query,arguments=streamed_args),
                        account_id=account_id,window_start=_iso(inventory['first_event'] or start),window_end=_iso(inventory['last_event'] or end),
                        requested_window_start=_iso(start),requested_window_end=_iso(end)))
                    async for source_row in connection.cursor(streamed_query,*streamed_args,prefetch=4 if public_refs and name=='decision_evidence' else 128):
                        row=dict(source_row)
                        if name in ('decision_evidence','equity_evidence'):
                            row['payload']=_decoded(row['payload'])
                        if name == 'decision_evidence':
                            _restore_public_row(row)
                        writer.write_row(name,row)
                        if name=='decision_evidence':
                            _source_references(row,referenced,ledger_points,scanned,forecast_cutoffs,account_id,bridge_boundaries)
                        elif name=='equity_evidence':
                            _source_forecast_ref(row,forecast_cutoffs,account_id)
                        elif name=='equity_reconciliations':
                            retain_receipt(row)
                    continue
                if public_refs and name=='decision_evidence':
                    rows = []
                    estimated += 2
                    _require(estimated <= MAX_BYTES, 'source_byte_limit')
                    async for item in connection.cursor(query, *args, prefetch=4):
                        _require(len(rows) < MAX_ROWS, 'source_row_limit:'+name)
                        row = dict(item)
                        remaining = MAX_BYTES - estimated - int(bool(rows))
                        batch, rest = _bounded_decisions([row], remaining + 2)
                        estimated = MAX_BYTES - rest
                        rows.extend(batch)
                        _source_references(row,referenced,ledger_points,scanned,forecast_cutoffs,account_id,bridge_boundaries)
                    result[name] = rows
                    continue
                rows=[dict(row) for row in await connection.fetch(query,*args)]
                _require(len(rows)<=MAX_ROWS,'source_row_limit:'+name)
                # The same canonical encoder used by the recorder preserves values
                # and awareness while preventing credentials from entering an export.
                if name == 'decision_evidence':
                    result[name], remaining = _bounded_decisions(rows, MAX_BYTES - estimated)
                    estimated = MAX_BYTES - remaining
                else:
                    encoded=canonical_payload(rows)[0]
                    estimated+=len(encoded.encode())
                    _require(estimated<=MAX_BYTES,'source_byte_limit')
                    result[name]=json.loads(encoded)
                if name=='decision_evidence':
                    for row in rows:
                        _source_references(row,referenced,ledger_points,scanned,forecast_cutoffs,account_id,bridge_boundaries)
                elif name=='equity_evidence':
                    for row in rows:_source_forecast_ref(row,forecast_cutoffs,account_id)
                elif name=='equity_reconciliations':
                    for row in rows:retain_receipt(row)
            if forecast_cutoffs:
                from .hrs_forecast_sources import FAMILY,INVENTORY_VERSION
                from strategies.hrs.funding_reference import ROWS_SQL
                cutoff=forecast_cutoffs[account_id]
                inventory=await connection.fetchrow('SELECT count(*) AS expected_count,min(available_at) AS first_event,max(available_at) AS last_event FROM ('+ROWS_SQL+') AS source_inventory',account_id,cutoff)
                prefix=dict(version=INVENTORY_VERSION,account_id=account_id,available_through=cutoff.isoformat(),expected_count=inventory['expected_count'])
                if writer is not None:
                    writer.declare_source(FAMILY,dict(expected_count=inventory['expected_count'],
                        account_id=account_id,query_scope=dict(sql=ROWS_SQL,arguments=[account_id,cutoff]),
                        window_start=_iso(inventory['first_event'] or cutoff),window_end=_iso(inventory['last_event'] or cutoff),prefix_inventory=prefix))
                    async for original in connection.cursor(ROWS_SQL,account_id,cutoff,prefetch=128):
                        row=dict(original);row['payload']=_decoded(row['payload']);writer.write_row(FAMILY,row)
                else:
                    rows=[dict(row) for row in await connection.fetch(ROWS_SQL+' LIMIT $3',account_id,cutoff,limit)]
                    _require(len(rows)<=MAX_ROWS,'source_row_limit:'+FAMILY)
                    encoded=canonical_payload(rows)[0];estimated+=len(encoded.encode())
                    _require(estimated<=MAX_BYTES,'source_byte_limit')
                    result[FAMILY]=json.loads(encoded);result[FAMILY+'_inventory']=prefix
            if writer is not None:
                if market_pairs is not None:
                    _require(raw_market_export is None,'archive_market_source_duplicate')
                    pairs=tuple((symbol,interval) for symbol in sorted(scanned) for interval in ('1m','1h','4h')) if market_pairs=='scanned' else market_pairs
                    await _stream_market_tables(connection,writer,pairs,start,end,timezone_bindings or {})
                if raw_market_export is not None:_archive_market_source(writer,raw_market_export,start,end)
        if writer is not None:
            result['evidence_archive']=writer.finish()
        elif raw_market_export is not None:result['market_bars']=read_market_export(raw_market_export)
    return result


def _gap_receipt_source_binding(receipt):
    # Keep only parent constraints during SQL streaming, never whole bar receipts.
    try:
        return (receipt['source_evidence_sha256'],receipt['account_id'],receipt['segment_id'],receipt['source_ledger_version'],
            min(_time(row['requested_at']) for row in receipt['http_receipts']),
            max(_time(gap['right']) for gap in receipt['mark_gaps']),receipt.get('kind'))
    except (KeyError,TypeError,ValueError,ArithmeticError) as exc:
        raise DataBlocked(['history_gap_bounds_source_parent_shape:'+str(exc)]) from exc


def _verify_gap_receipt_source_parent(binding,origin):
    reference,account,segment,version,requested_at,right,kind=binding
    _require(origin is not None,'history_gap_bounds_source_parent')
    try:
        payload=_decoded(origin['payload'])
        _require(equity_canonical(payload)[1]==reference,'equity_payload_hash_mismatch')
        _require(payload.get('account_id')==account and payload.get('segment_id')==segment
            and payload.get('source_collection',{}).get('complete') is True
            and payload.get('result',{}).get('ledger_version')==version,'history_gap_bounds_source_parent')
        if kind==EVENT_GAP_KIND:
            _require(payload.get('income_report',{}).get('id_match_and_coverage_complete') is True
                and not payload.get('source_collection',{}).get('gaps'),'history_gap_bounds_source_economics')
        _require(_time(payload['available_at'])<=requested_at and right<=_time(payload['as_of']),
            'history_gap_bounds_source_clock')
    except (KeyError,TypeError,ValueError,ArithmeticError) as exc:
        raise DataBlocked(['history_gap_bounds_source_parent_shape:'+str(exc)]) from exc


def _reconciliation_source_reference(row,account_id):
    try:
        receipt=_decoded(row['receipt'])
        _require(isinstance(receipt,dict),'history_gap_bounds_independent_receipt_shape')
        _require(row['account_id']==account_id and equity_canonical(receipt)[1]==row['receipt_sha256']
            and receipt.get('account_id')==account_id and receipt.get('segment_id')==row['segment_id']
            and receipt.get('kind') in GAP_RECEIPT_KINDS
            and _time(receipt['as_of'])==_time(row['as_of'])<=_time(row['available_at'])==_time(receipt['available_at'])
            and type(receipt['source_ledger_version']) is int and type(row['after_state_version']) is int
            and receipt['source_ledger_version']+1==row['after_state_version'],
            'history_gap_bounds_independent_receipt_hash')
        after=_decoded(row['after_state'])
        for field,key in (('after_gate_sha256','gate'),('after_ledger_sha256','ledger')):
            _require((receipt.get('kind')!=EVENT_GAP_KIND and field not in receipt) or receipt.get(field)==equity_canonical(after[key])[1],
                'history_gap_bounds_independent_after_state_hash')
        source=receipt.get('source_evidence_sha256')
        _require(isinstance(source,str) and re.fullmatch('[0-9a-f]{64}',source),'history_gap_bounds_dependency_shape')
        return source
    except (KeyError,TypeError,ValueError,ArithmeticError) as exc:
        raise DataBlocked(['history_gap_bounds_independent_receipt_shape:'+str(exc)]) from exc


def _source_forecast_ref(parent,cutoffs,account_id):
    if 'payload' not in parent:return
    from .hrs_forecast_sources import parent_reference
    found=parent_reference(parent,account_id=account_id)
    if found is not None:
        account,cutoff,_ref=found;cutoffs[account]=max(cutoffs.get(account,cutoff),cutoff)


def _source_references(row,referenced,ledger_points,scanned,forecast_cutoffs=None,account_id=None,bridge_boundaries=None):
    payload=_decoded(row['payload'])
    _require(row.get('payload_sha256')==canonical_payload(payload)[1],'decision_payload_hash_mismatch')
    if row['kind'] in ('standard_scan_scope','lv_rm_scan_scope'):
        scanned.update(payload['symbols'])
    # A stale ledger at a flat scan needs an actual post-boundary parent.
    # Keep its original availability; retaining it never authorizes an earlier
    # decision. The normal bridge verifier still rejects changed economics.
    financial=payload.get('financial_context',{})
    if (bridge_boundaries is not None and row['kind']=='scan_start'
            and row.get('event_time') is not None and not payload.get('positions')
            and financial.get('replay_bootstrap_ready') is True
            and financial.get('ledger_state')):
        boundary=_time(row['event_time'])
        state_at=_time(_decoded(financial['ledger_state']['ledger_state'])['as_of'])
        if state_at<boundary:
            deadline=boundary+timedelta(seconds=120)
            if financial.get('account_cash_observed_at') is not None:
                deadline=min(deadline,_time(financial['account_cash_observed_at'])+timedelta(seconds=120))
            bridge_boundaries[boundary]=deadline
    financials=[financial]
    if row['kind']=='scan_end':financials.append(payload.get('state',{}).get('financial_context',{}))
    for financial in financials:
        gate=financial.get('equity_gate')
        if gate is not None and gate.get('evidence_sha256'):referenced.add(gate['evidence_sha256'])
        referenced.update(r['evidence_sha256'] for r in financial.get('equity_source_archives',[]))
        for parent in financial.get('equity_source_archives',[]):referenced.update(_gap_source_dependencies(parent,account_id))
        if forecast_cutoffs is not None:
            for parent in financial.get('equity_source_archives',[]):_source_forecast_ref(parent,forecast_cutoffs,account_id)
        component=financial.get('hrs_marked_equity_observation')
        if component:referenced.add(component['evidence_sha256'])
        raw=financial.get('ledger_state')
        if raw:ledger_points.add(_time(_decoded(raw['ledger_state'])['as_of']))
        for reservation in financial.get('reservations',[]):
            geometry=_decoded(reservation.get('geometry') or {})
            proof=geometry.get('slot_occupancy_proof')
            if proof:referenced.add(proof['equity_evidence_sha256'])
    if row['kind']=='entry_stage_inputs' and payload.get('stage')=='reservation_denial':
        context=payload.get('risk_context') or {}
        if context.get('evidence_sha256'):referenced.add(context['evidence_sha256'])
    if row['kind']=='entry_stage_inputs' and payload.get('stage')=='reservation_success':
        context=payload.get('slot_context') or {};proof=payload.get('slot_occupancy_proof') or {}
        if context.get('evidence_sha256'):referenced.add(context['evidence_sha256'])
        if proof.get('equity_evidence_sha256'):referenced.add(proof['equity_evidence_sha256'])


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sources',type=Path,help='Raw captured source bundle; absent history emits BLOCKED_DATA')
    parser.add_argument('--raw-market-export',type=Path,help='Existing replay.raw_export output containing actual 1m/1h/4h rows')
    parser.add_argument('--output-root',type=Path,required=True)
    parser.add_argument('--window-start',required=True)
    parser.add_argument('--as-of',required=True)
    parser.add_argument('--participation-rate',help='Explicit hrs_1m_volume_v1 base-volume participation assumption')
    parser.add_argument('--monitor-cadence-seconds',type=int)
    parser.add_argument('--monitor-anchor')
    parser.add_argument('--allow-inception-segment',action='store_true')
    parser.add_argument('--first-scan-max-delay-seconds',type=int,help='Preregistered first-scan lower-bound policy, at most 3600 seconds')
    parser.add_argument('--end-first-scan-max-delay-seconds',type=int,help='Preregistered terminal scan lower-bound policy; requires source facts through that actual scan')
    args=parser.parse_args(argv)
    if args.sources and args.sources.stat().st_size>MAX_BYTES:parser.error('source_byte_limit')
    sources=json.loads(args.sources.read_text()) if args.sources else {}
    if sources.get('version')=='hrs-evidence-archive-v2':
        sources=dict(evidence_archive=dict(path=str(args.sources.resolve()),manifest_sha256=sha256_file(str(args.sources))))
    elif sources.get('evidence_archive') and args.sources:
        descriptor=sources['evidence_archive']
        if not Path(descriptor['path']).is_absolute():
            descriptor['path']=str((args.sources.parent/descriptor['path']).resolve())
    if args.sources:sources['source_artifact']=dict(path=str(args.sources),sha256=sha256_file(str(args.sources)))
    if args.raw_market_export and not sources.get('evidence_archive'):
        sources.setdefault('market_bars',[]).extend(read_market_export(args.raw_market_export))
    execution=(dict(version='hrs_1m_volume_v1',participation_rate=args.participation_rate,timeout_minutes=15) if args.participation_rate else None)
    monitor=(dict(version='hrs_cycle_monitor_v1',cadence_seconds=args.monitor_cadence_seconds,anchor_at=args.monitor_anchor) if args.monitor_cadence_seconds and args.monitor_anchor else None)
    policy=(dict(version='first_scan_start_v1',max_delay_seconds=args.first_scan_max_delay_seconds)
        if args.first_scan_max_delay_seconds is not None else None)
    end_policy=(dict(version='first_scan_start_v1',max_delay_seconds=args.end_first_scan_max_delay_seconds)
        if args.end_first_scan_max_delay_seconds is not None else None)
    with ExitStack() as cleanup:
        if args.raw_market_export and sources.get('evidence_archive'):
            combined=Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix='hrs-merged-archive-'))).resolve()/'archive'
            sources=merge_market_archive(sources,args.raw_market_export,combined,window_start=args.window_start,as_of=args.as_of)
        result=export_evidence_bundle(sources,args.output_root,window_start=_time(args.window_start),as_of=_time(args.as_of),execution_model=execution,monitoring_model=monitor,allow_inception_segment=args.allow_inception_segment,start_policy=policy,end_policy=end_policy)
    print(canonical_payload(result)[0])
    return 0 if result.get('status')=='SEALED' else 2


if __name__=='__main__':
    raise SystemExit(main())
