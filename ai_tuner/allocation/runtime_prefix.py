"""AI 活动读者的 HRS 四表增量传输。缓存只提供原始字节，不提供证书结论。"""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from uuid import UUID


# 对照 2026-12-04-hrs-entry-protocol.sql。内建类型 OID 独立于会话搜索路径。
_BIGINT, _TEXT, _UUID, _STAMP, _JSONB, _NUMERIC = 20, 25, 2950, 1184, 3802, 1700
_COMMON = dict(account_id=_TEXT, slot_id=_UUID, generation=_BIGINT, created_by=_TEXT)
_COLUMNS = {
    'admissions': dict(_COMMON, id=_BIGINT, container_id=_TEXT, profile_boundary_id=_BIGINT,
        profile_hash=_TEXT, credential_fingerprint=_TEXT, producer_started_at=_STAMP,
        admitted_at=_STAMP, runtime_metadata=_JSONB),
    'boots': dict(_COMMON, boot_id=_UUID, credential_fingerprint=_TEXT, claimed_at=_STAMP),
    'events': dict(_COMMON, id=_BIGINT, kind=_TEXT, event_time=_STAMP, observed_at=_STAMP,
        event_key=_TEXT, payload=_JSONB),
    'transports': dict(_COMMON, receipt_id=_UUID, client_order_id=_TEXT, intent_fact_id=_BIGINT,
        boot_id=_UUID, profile_hash=_TEXT, symbol=_TEXT, side=_TEXT, quantity=_NUMERIC,
        order_type=_TEXT, limit_price=_NUMERIC, admitted_at=_STAMP),
}
_TABLES = {
    'admissions': ('runtime_admission', 't.id'),
    'boots': ('boot_claim', 't.slot_id,t.generation'),
    'events': ('runtime_event', 't.id'),
    'transports': ('transport_receipt', 't.receipt_id'),
}
# 只限制本地物理行（表名、分隔符、原文和换行），不改变数据库证据准入。
_MAX_CACHE_LINE_BYTES = 1024 * 1024
_MAX_TAG_BYTES = max(map(len, _TABLES))
_BLOCK = 1024
_EMPTY = hashlib.sha256().hexdigest()
_SUBSECOND = re.compile(r'(?<=\d{2}:\d{2}:\d{2}\.)[0-9]{1,6}(?=[+-])')


def _decode(tag, raw, account):
    row = json.loads(raw)
    columns = _COLUMNS[tag]
    if not isinstance(row, dict) or row.keys() != columns.keys() or row['account_id'] != account:
        raise ValueError('运行证据列或账户不匹配')
    for name, kind in columns.items():
        value = row[name]
        if kind == _BIGINT and type(value) is int:
            continue
        if name == 'limit_price' and value is None:
            continue
        if type(value) is not str:
            raise ValueError('运行证据字段类型异常')
        if kind == _UUID:
            row[name] = UUID(value)
        elif kind == _STAMP:
            padded = _SUBSECOND.sub(lambda match: match[0].ljust(6, '0'), value)
            stamp = datetime.fromisoformat(padded)
            if stamp.tzinfo is None:
                raise ValueError('证据缺少时区')
            row[name] = stamp.astimezone(timezone.utc)
        elif kind == _NUMERIC:
            row[name] = Decimal(value)
            if not row[name].is_finite():
                raise ValueError('运行证据金额无效')
        elif kind not in (_JSONB, _TEXT):
            raise ValueError('运行证据不支持的类型')
    # 与 asyncpg 记录一样复用列名，避免每个事件单独持有整套字段字符串。
    # 账号已与请求方逐行核对，只复用这一已知值，不驻留任意输入内容。
    row['account_id'] = account
    return {name: row[name] for name in columns}


def _query():
    """四组共享一条只读语句。只传绑定参数，不把文件内容拼进 SQL。"""
    scans, tails, schema = [], [], []
    for i, (tag, (suffix, order)) in enumerate(_TABLES.items(), 1):
        table = 'trading.entry_protocol_' + suffix
        schema.append(f"('{tag}','{table}'::regclass)")
        # JSONB 和 numeric 用文本封装，避免 JSON 再解析改变格式与金额精度。
        extra = ','.join(f"'{k}',t.{k}::text" for k,kind in _COLUMNS[tag].items()
                         if kind in (_JSONB, _NUMERIC))
        value = 'to_jsonb(t)' + (' || jsonb_build_object('+extra+')' if extra else '')
        projection = '('+value+')::text'
        scans.append(f"""s{i} AS (
          SELECT '{tag}' AS tag, row_number() OVER (ORDER BY {order}) AS n,
                 sha256(convert_to({projection},'UTF8')) AS fp
          FROM {table} t WHERE account_id=$1)""")
        tails.append(f"""d{i} AS (
          SELECT {i} AS family,row_number() OVER (ORDER BY {order}) AS seq,
                 '{tag}' AS tag,{projection} AS body
          FROM (SELECT t.* FROM {table} t WHERE account_id=$1 ORDER BY {order}
                OFFSET (SELECT CASE WHEN reused THEN ($2::jsonb->'{tag}'->>0)::bigint
                        ELSE 0 END FROM decision)) t)""")
    source = ' UNION ALL '.join(f'TABLE s{i}' for i in range(1,len(scans)+1))
    output = ' UNION ALL '.join(f'TABLE d{i}' for i in range(1,len(tails)+1))
    return f"""WITH relations(tag,rel) AS (VALUES {','.join(schema)}),
        hints AS (
          SELECT tag,($2::jsonb->tag->>0)::bigint AS prior,$2::jsonb->tag->>1 AS expected,
                 (SELECT jsonb_object_agg(attname,CASE WHEN atttypmod=-1 THEN atttypid::int END)
                  FROM pg_catalog.pg_attribute
                  WHERE attrelid=rel AND attnum>0 AND NOT attisdropped) AS cols
          FROM relations),
        {','.join(scans)}, source AS ({source}),
        blocks AS (
          SELECT tag,(n-1)/{_BLOCK} AS part,count(*) AS nr,
            sha256(string_agg(fp,''::bytea ORDER BY n)) AS actual,
            sha256(string_agg(fp,''::bytea ORDER BY n) FILTER(WHERE n<=prior)) AS previous
          FROM source JOIN hints USING(tag) GROUP BY tag,(n-1)/{_BLOCK}),
        totals AS (
          SELECT tag,prior,expected,cols,coalesce(sum(nr),0)::bigint AS total,
            coalesce(encode(sha256(string_agg(actual,''::bytea ORDER BY part)), 'hex'),'{_EMPTY}') AS digest,
            coalesce(encode(sha256(string_agg(previous,''::bytea ORDER BY part)), 'hex'),'{_EMPTY}') AS old
          FROM hints LEFT JOIN blocks USING(tag) GROUP BY tag,prior,expected,cols),
        decision AS MATERIALIZED (
          SELECT bool_and(total>=prior AND expected=old) AS reused,
            jsonb_object_agg(tag,cols) AS schema,
            jsonb_object_agg(tag,jsonb_build_array(total,digest)) AS manifest FROM totals),
        head AS (
          SELECT 0 AS family, 0 AS seq, '__meta__' AS tag, to_jsonb(decision)::text AS body FROM decision),
        {','.join(tails)}, entries AS (TABLE head UNION ALL {output})
        SELECT tag,body FROM entries ORDER BY family,seq"""


_SQL = _query()


class _Digest:
    def __init__(self):
        self.count = 0
        self.part = hashlib.sha256()
        self.root = hashlib.sha256()

    def add(self, raw):
        self.part.update(hashlib.sha256(raw).digest())
        self.count += 1
        if self.count % _BLOCK == 0:
            self.root.update(self.part.digest())
            self.part = hashlib.sha256()

    def finish(self):
        root = self.root.copy()
        if self.count % _BLOCK:
            root.update(self.part.digest())
        return [self.count, root.hexdigest()]


async def _offload(fn):
    """调用者取消时也等文件操作退出，不能把锁或证据留给脱离槽位的工作线程。"""
    task = asyncio.create_task(asyncio.to_thread(fn))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


class _Cache:
    def __init__(self, path, account, charge, max_rows, max_bytes):
        self.stack = ExitStack()
        self.path, self.account, self.charge = Path(path), account, charge
        self.max_rows, self.max_bytes = max_rows, max_bytes
        self.delta = deque()
        self.meta = None
        self.rebuild = False
        self.cacheable = True

    def _lines(self):
        self.stream.seek(0)
        length = count = 0
        while True:
            # 先限制读取量，损坏的无换行文件不能按整个文件上限分配内存。
            limit = min(_MAX_CACHE_LINE_BYTES, self.max_bytes - length)
            line = self.stream.readline(limit + 1)
            if not line:
                return
            length += len(line)
            count += 1
            if count > self.max_rows or len(line) > limit or not line.endswith(b'\n'):
                raise ValueError('运行输入缓存超限或截断')
            split = line.find(b'\t', 0, _MAX_TAG_BYTES + 1)
            if split < 1:
                raise ValueError('运行缓存缺少有效表名')
            tag = line[:split].decode('ascii')
            if tag not in _TABLES:
                raise ValueError('未知的运行证据表')
            yield tag, line[split+1:-1]

    def prepare(self):
        try:
            import fcntl
            if not self.path.is_absolute() or self.path.resolve(strict=True) != self.path:
                return None
            parent = os.open(self.path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
            self.stack.callback(os.close, parent)
            st = os.fstat(parent)
            if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
                return None
            fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
            name = 'activity-v1-' + hashlib.sha256(self.account.encode()).hexdigest()
            fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                         0o600, dir_fd=parent)
            self.stream = self.stack.enter_context(os.fdopen(fd, 'r+b'))
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid()
                    or stat.S_IMODE(st.st_mode) != 0o600 or st.st_size > self.max_bytes):
                return None
        except (ImportError, OSError, ValueError, RuntimeError):
            return None
        digests = {key: _Digest() for key in _TABLES}
        try:
            for tag, raw in self._lines():
                digests[tag].add(raw)
        except ValueError:
            self.rebuild = True
            digests = {key: _Digest() for key in _TABLES}
        return {key: digest.finish() for key,digest in digests.items()}

    def consume(self, record):
        tag, body = record['tag'], record['body']
        if self.meta is None:
            if tag != '__meta__':
                raise ValueError('运行快照缺少证明')
            self.meta = json.loads(body)
            if (self.meta['schema'] != _COLUMNS or type(self.meta['reused']) is not bool
                    or self.meta['manifest'].keys() != _TABLES.keys()):
                raise ValueError('运行快照列、类型或证明异常')
            for count, digest in self.meta['manifest'].values():
                if type(count) is not int or count < 0 or not isinstance(digest, str):
                    raise ValueError('运行快照计数或摘要异常')
            return
        raw = body.encode('utf-8')
        # 驱动回调只能同步执行。先以还原后的原行计入活动总预算，再保留新增
        # 原始字节。文件操作和最终对象构造在读完后交给工作线程逐条转换。
        self.charge(tag, _decode(tag, raw, self.account))
        # 整批都能安全写入才扩展前缀，不能跳过一条后写入其后的记录。
        if len(tag) + len(raw) + 2 > _MAX_CACHE_LINE_BYTES:
            self.cacheable = False
        self.delta.append((tag, raw))

    def finish(self):
        if self.meta is None:
            raise ValueError('未返回运行证据证明')
        digests = {key: _Digest() for key in _TABLES}
        rows = {key: [] for key in _TABLES}
        if self.meta['reused'] and not self.rebuild:
            for tag, raw in self._lines():
                row = _decode(tag, raw, self.account)
                self.charge(tag, row)
                rows[tag].append(row)
                digests[tag].add(raw)
        elif self.cacheable:
            self.stream.seek(0)
            self.stream.truncate()
        size = self.stream.tell()
        while self.delta:
            tag, raw = self.delta.popleft()
            rows[tag].append(_decode(tag, raw, self.account))
            digests[tag].add(raw)
            size += len(tag) + len(raw) + 2
            if self.cacheable and size <= self.max_bytes:
                self.stream.write(tag.encode('ascii')+b'\t'+raw+b'\n')
        if {key: digest.finish() for key,digest in digests.items()} != self.meta['manifest']:
            raise ValueError('运行证据重组与服务端摘要不符')
        return rows


async def read_runtime(db, account, directory, charge, *, max_rows, max_bytes):
    cache = _Cache(directory, account, charge, max_rows, max_bytes)
    try:
        hints = await _offload(cache.prepare)
        if hints is None:
            return None
        await db.consume_readonly(_SQL, account, json.dumps(hints), consume=cache.consume)
        return await _offload(cache.finish)
    finally:
        await _offload(cache.stack.close)
