"""Limit speculative reads. Never truncate the authoritative ownership replay."""
from pathlib import Path
import os


class ReplayPressure(Exception):
    pass


def pressure(root=Path('/sys/fs/cgroup')):
    try:
        limit=int((root/'memory.max').read_text())
        used=int((root/'memory.current').read_text())
        return limit>0 and used*5>=limit*4
    except (ValueError,OSError):
        return False


async def materialize(conn,sql,*params,first_time=None):
    if os.getenv('AI_RISK_OWNER')!='worker':
        return [dict(row) for row in await conn.fetch(sql,*params)]
    rows=[]
    first={}
    n=0
    async for row in conn.cursor(sql,*params,prefetch=256):
        if n%256==0 and pressure():
            raise ReplayPressure('attribution_memory_pressure')
        n+=1
        if first_time is None:
            rows.append(dict(row))
        else:
            # Preliminary query only determines symbol membership before a
            # common cutoff. Earliest timestamp suffices, including unordered pages.
            symbol=row['symbol']
            if symbol and (symbol not in first or row[first_time]<first[symbol][first_time]):
                first[symbol]={'symbol':symbol,first_time:row[first_time]}
    return rows if first_time is None else list(first.values())
