"""HRS 发布器输入缓存。每次由同一个 PostgreSQL 快照证明全部旧行。"""
from contextlib import closing, contextmanager, ExitStack
import csv
import hashlib
import json
import os
from pathlib import Path
import stat

from scripts.hrs_entry_protocol_host import (
    _MAX_COPY_BYTES, _MAX_COPY_ROWS, _MAX_LINE_BYTES, _copy_json_payload,
    CopyLimitError, HostAdapterError, quote,
)


# 只对定长摘要分块聚合，避免 PG 拼接未设上限的原始 JSON。块内最多 32 KiB。
_BLOCK_ROWS = 1024
_EMPTY = hashlib.sha256().hexdigest()
_FAMILIES = {
    'facts': ('entry_activity_source_fact', 't.id',
              " AND t.kind IN ('capture_boundary','intent','legacy_intent','intent_state','protocol_window')"),
    'admissions': ('entry_protocol_runtime_admission', 't.id', ''),
    'boots': ('entry_protocol_boot_claim', 't.slot_id,t.generation', ''),
    'events': ('entry_protocol_runtime_event', 't.id', ''),
    'transports': ('entry_protocol_transport_receipt', 't.receipt_id', ''),
}


class _Digest:
    """按有序原始行、分块、整表三层计算 SHA-256，与数据库完全相同。"""

    def __init__(self):
        self.count = 0
        self.block = hashlib.sha256()
        self.total = hashlib.sha256()

    def add(self, raw):
        self.block.update(hashlib.sha256(raw).digest())
        self.count += 1
        if self.count % _BLOCK_ROWS == 0:
            self.total.update(self.block.digest())
            self.block = hashlib.sha256()

    def finish(self):
        total = self.total.copy()
        if self.count % _BLOCK_ROWS:
            total.update(self.block.digest())
        return [self.count, total.hexdigest()]


class _Inputs:
    def __init__(self, account):
        self.account = account
        self.rows = {marker: [] for marker in _FAMILIES}
        self.digests = {marker: _Digest() for marker in _FAMILIES}
        self.count = 1  # 预留时钟元数据
        self.size = 0

    def include_clock(self, stamp):
        # 原完整查询的元数据行也计入总量，避免热缓存跳过输入边界。
        raw = json.dumps({'observed_at': stamp}, ensure_ascii=False).encode('utf-8')
        self.size += len('__meta__') + len(raw) + raw.count(b'"') + 4
        if self.size > _MAX_COPY_BYTES:
            raise CopyLimitError('含时钟的累计证据字节超限')

    def add(self, marker, raw):
        if marker not in self.rows or not raw or b'\n' in raw or b'\r' in raw or b'\x00' in raw:
            raise HostAdapterError('缓存行格式无效')
        # 与完整 COPY 相同的两列 CSV 编码开销，包含双引号转义。
        length = len(marker) + len(raw) + raw.count(b'"') + 4
        self.count += 1
        self.size += length
        if (self.count > _MAX_COPY_ROWS or self.size > _MAX_COPY_BYTES
                or length > _MAX_LINE_BYTES):
            raise CopyLimitError('缓存与新增证据合计超限')
        text = raw.decode('utf-8')
        if len(text) > csv.field_size_limit():
            raise CopyLimitError('原始证据字段字符数超限')
        data = _copy_json_payload(text)
        if not isinstance(data, dict) or data.get('account_id') != self.account:
            raise HostAdapterError('证据账户不匹配')
        self.rows[marker].append(data)
        self.digests[marker].add(raw)

    def manifest(self):
        return {key: digest.finish() for key, digest in self.digests.items()}


def incremental_sql(account, manifest):
    """生成单快照查询，亦可由 asyncpg 在一次查询中执行。

    旧前缀一律取该账户当前按主键排序的前 N 行，不按最大 ID 或时间过滤。
    有一组缺行、迟到或摘要漂移时，五组都从头发送。最终按服务器全量摘要验收。
    """
    hints, scans, outputs = [], [], []
    literal = quote(account)
    for index, (marker, (table, order, extra)) in enumerate(_FAMILIES.items(), start=1):
        count, checksum = manifest[marker]
        if type(count) is not int or not 0 <= count <= _MAX_COPY_ROWS:
            raise HostAdapterError('旧快照行数无效')
        hints.append(f"('{marker}', {count}, {quote(checksum)})")
        source = f'FROM trading.{table} t WHERE t.account_id={literal}{extra}'
        scans.append(f"""SELECT '{marker}' AS tag, row_number() OVER (ORDER BY {order}) AS n,
            sha256(convert_to(to_jsonb(t)::text,'UTF8')) AS fp {source}""")
        outputs.append(f"""(SELECT {index} AS family, row_number() OVER (ORDER BY {order}) AS seq,
            '{marker}' AS tag, to_jsonb(to_jsonb(t)::text) AS body
            FROM (SELECT t.* {source} ORDER BY {order}
                  OFFSET (SELECT CASE WHEN reused THEN {count} ELSE 0 END FROM decision)) t)""")
    return f"""WITH hints(tag,prior,expected) AS (VALUES {','.join(hints)}),
        source AS ({' UNION ALL '.join(scans)}),
        blocks AS (
          SELECT tag,(n-1)/{_BLOCK_ROWS} AS part,count(*) AS nr,
            sha256(string_agg(fp,''::bytea ORDER BY n)) AS actual,
            sha256(string_agg(fp,''::bytea ORDER BY n) FILTER(WHERE n<=prior)) AS previous
          FROM source JOIN hints USING(tag) GROUP BY tag,(n-1)/{_BLOCK_ROWS}),
        totals AS (
          SELECT tag,prior,expected,coalesce(sum(nr),0)::bigint AS total,
            coalesce(encode(sha256(string_agg(actual,''::bytea ORDER BY part)), 'hex'),'{_EMPTY}') AS digest,
            coalesce(encode(sha256(string_agg(previous,''::bytea ORDER BY part)), 'hex'),'{_EMPTY}') AS old
          FROM hints LEFT JOIN blocks USING(tag) GROUP BY tag,prior,expected),
        decision AS MATERIALIZED (
          SELECT bool_and(total>=prior AND expected=old) AS reused,
            jsonb_object_agg(tag,jsonb_build_array(total,digest)) AS manifest FROM totals)
        SELECT tag,body FROM (
          SELECT 0 AS family, 0 AS seq, '__meta__' AS tag,
            jsonb_build_object('observed_at',clock_timestamp(),'reused',reused,'manifest',manifest) AS body
          FROM decision UNION ALL {' UNION ALL '.join(outputs)}
        ) AS output ORDER BY family,seq"""


@contextmanager
def _locked_cache(directory, account):
    """缓存不可用就走原完整路径。目录锁只约束合作写者，不参与账户围栏。"""
    with ExitStack() as stack:
        try:
            import fcntl
            path = Path(directory)
            if not path.is_absolute() or path.resolve(strict=True) != path:
                raise ValueError('需要无符号链接的绝对路径')
            parent = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
            stack.callback(os.close, parent)
            info = os.fstat(parent)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError('仅允许私有目录')
            fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
            name = 'hrs-prefix-v1-' + hashlib.sha256(account.encode('utf-8')).hexdigest()
            fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT | os.O_NONBLOCK,
                         0o600, dir_fd=parent)
            stream = stack.enter_context(os.fdopen(fd, 'r+b'))
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > _MAX_COPY_BYTES):
                raise ValueError('非专用输入缓存')
        except (ImportError, OSError, ValueError, RuntimeError):
            yield None
            return
        yield stream


def _load(stream, account):
    inputs = _Inputs(account)
    try:
        while True:
            line = stream.readline(_MAX_LINE_BYTES + 1)
            if not line:
                return inputs
            if not line.endswith(b'\n'):
                raise ValueError('不完整行')
            marker, raw = line[:-1].split(b'\t', 1)
            inputs.add(marker.decode('ascii'), raw)
    except (HostAdapterError, OSError, ValueError):
        return None


def snapshot(session, account, directory, full_read):
    """缓存不提供准入结论，所有行复原后继续执行现有证书与围栏验证。"""
    with _locked_cache(directory, account) as stream:
        if stream is None:
            return full_read(session, account)
        inputs = _load(stream, account)
        rebuild = inputs is None
        if rebuild:
            inputs = _Inputs(account)
        sql = 'COPY (' + incremental_sql(account, inputs.manifest()) + ') TO STDOUT'
        with closing(session.copy_json_stream(sql)) as records:
            marker, meta = next(records, (None, None))
            if (marker != '__meta__' or not isinstance(meta, dict)
                    or not isinstance(meta.get('observed_at'), str) or not meta['observed_at']
                    or type(meta.get('reused')) is not bool
                    or not isinstance(meta.get('manifest'), dict) or set(meta['manifest']) != set(_FAMILIES)):
                raise HostAdapterError('增量证明无效')
            if not meta['reused'] or rebuild:
                inputs = _Inputs(account)
                stream.seek(0)
                stream.truncate()
            inputs.include_clock(meta['observed_at'])
            for marker, body in records:
                if not isinstance(body, str):
                    raise HostAdapterError('增量行不是原始 JSON 文本')
                raw = body.encode('utf-8')
                inputs.add(marker, raw)
                stream.write(marker.encode('ascii') + b'\t' + raw + b'\n')
            for tag, proof in meta['manifest'].items():
                if (type(proof) is not list or len(proof) != 2 or type(proof[0]) is not int
                        or proof != inputs.digests[tag].finish()):
                    raise HostAdapterError('重组证据与数据库快照不符')
            rows = inputs.rows
            return dict(observed_at=meta['observed_at'], facts=rows.pop('facts'), runtime=rows)
