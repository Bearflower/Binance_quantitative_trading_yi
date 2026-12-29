"""Daily fill coverage. One authoritative statement, bounded in-process block reuse."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import zlib

from shared.accounting.account_cutover import FILL_SOURCES

# A high-water id alone misses late commits, updates and removals. Fingerprint
# every block in the same snapshot that supplies its body, including failed pages.
SQL = """
WITH ordered AS (
 SELECT account_id,income_type,symbol,page_complete,request_status,covered_until_ms,
        window_start_ms,source,id,
        (row_number() OVER (PARTITION BY source,income_type,symbol
                            ORDER BY window_start_ms,id)-1)/256 AS part
 FROM trading.execution_fact_cursor
 WHERE account_id=$1 AND source=ANY($2::text[])
), chunks AS (
 SELECT source,income_type,symbol,part,count(*) AS n,
        json_agg(json_build_array(account_id,income_type,symbol,page_complete,
                 request_status,covered_until_ms,window_start_ms,source)
                 ORDER BY window_start_ms,id)::text AS body
 FROM ordered GROUP BY source,income_type,symbol,part
), signed_blocks AS (
 SELECT *,sha256(convert_to(body,'UTF8')) AS fingerprint FROM chunks
), known AS (
 SELECT DISTINCT unnest($3::bytea[]) AS hit
)
SELECT row_number() OVER w AS seq,count(n) OVER () AS total,n,fingerprint,
       CASE WHEN hit IS NULL THEN body END AS payload
FROM (VALUES(1)) AS seed(dummy) LEFT JOIN signed_blocks ON true
LEFT JOIN known ON hit=fingerprint
WINDOW w AS (ORDER BY source,income_type,symbol,part)
ORDER BY source,income_type,symbol,part
"""
_FIELDS = ('account_id','income_type','symbol','page_complete','request_status',
           'covered_until_ms','window_start_ms','source')
_CACHE_BYTES = 32 * 1024 * 1024
_CACHE_BLOCKS = 16384
_previous = {}


def require(condition):
    if not condition:
        raise ValueError('invalid daily coverage snapshot')


@dataclass(frozen=True)
class Block:
    n: int
    compressed: bytes
    intervals: tuple


def decode(body, account, key, n, encode):
    require(isinstance(body, str) and len(body) <= 1024 * 1024)
    require(hashlib.sha256(body.encode()).digest() == key)
    records = json.loads(body)
    require(isinstance(records, list) and len(records) == n)
    encoded, spans = [], []
    for values in records:
        require(isinstance(values, list) and len(values) == len(_FIELDS))
        acc, kind, symbol, complete, status, right, left, src = values
        require(acc == account and src in FILL_SOURCES)
        encoded.append(encode(dict(zip(_FIELDS, values))).encode())
        if kind is not None or complete is not True or status != 'ok' or right is None:
            continue
        require(type(left) is int and type(right) is int and left <= right)
        # Merge only overlapping intervals of one source. Leave PM/Classic
        # endpoint conversion and gap checks to the original coverage_watermark.
        if spans and spans[-1][:2] == (symbol, src) and spans[-1][2] <= left <= spans[-1][3]:
            spans[-1] = (symbol, src, spans[-1][2], max(spans[-1][3], right))
        else:
            spans.append((symbol, src, left, right))
    return Block(n, zlib.compress(b','.join(encoded), 1), tuple(spans))


async def read(db, account, result, encode, charge, check_memory):
    global _previous
    prior = _previous
    fresh = {}
    seen = total_rows = reused = cache_size = 0
    expected = None

    def consume(row):
        nonlocal seen, expected, total_rows, reused, cache_size
        check_memory('daily_coverage')
        if expected is None:
            expected = row['total']
        require(type(expected) is int and expected >= 0 and row['total'] == expected)
        require(row['seq'] == seen + 1)
        seen += 1
        key, n, body = row['fingerprint'], row['n'], row['payload']
        if expected == 0:
            require(seen == 1 and key is None and n is None and body is None)
            return
        require(seen <= expected and type(n) is int and 1 <= n <= 256)
        require(isinstance(key, bytes) and len(key) == 32)
        if body is None:
            block = prior.get((account, key))
            require(block is not None and block.n == n)
            reused += n
        else:
            block = decode(body, account, key, n, encode)
        cost = len(block.compressed) + 512 + 256 * len(block.intervals)
        charge(1 + len(block.intervals), cost)
        if len(fresh) < _CACHE_BLOCKS and cache_size + cost <= _CACHE_BYTES:
            fresh[account, key] = block
            cache_size += cost
        result.add_block(account, block)
        total_rows += n

    hints = [key for acc,key in prior if acc == account]
    await db.consume_readonly(SQL, account, list(FILL_SOURCES), hints, consume=consume)
    require(expected is not None and seen == max(1, expected))
    _previous = fresh
    logging.getLogger(__name__).info('daily_cursor_summary rows=%d reused=%d blocks=%d',
                                     total_rows, reused, expected)
    return result
