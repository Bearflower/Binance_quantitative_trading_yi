import contextlib
from decimal import Decimal
from pathlib import Path
import runpy

import pytest

m = runpy.run_path(str(Path(__file__).resolve().parents[2]/'deployment/grid-locked/business.py'))
account = m['KEY']+':classic'
pg = m['pg']


class Conn:
    def __init__(self,rows):
        self.rows = rows
        self.writes = []

    def transaction(self,**kw):
        self.readonly = kw['readonly']
        return contextlib.nullcontext()

    async def fetch(self,query,*args):
        return self.rows if query==m['ORDERS'] else []

    async def fetchval(self,*a):
        return 0

    async def execute(self,sql,*args):
        assert not self.readonly and 'ON CONFLICT' not in sql
        self.writes.append(args)
        return 'INSERT 0 1'


@pytest.mark.asyncio
@pytest.mark.parametrize('checking',[False,True])
async def test_projection_no_historical_rewrite(checking):
    row=(account,'order1',Decimal('3.00'))
    c=Conn([row])
    w=m['CheckedProjection'](c,checking)
    async with w.transaction():
        await w.execute(pg.ORDER_UPSERT,*row)
        assert w.matched==1 and not c.writes
        with pytest.raises(ValueError):
            await w.execute(pg.ORDER_UPSERT,account,'order1',Decimal('4.0'))
        with pytest.raises(PermissionError):
            await w.execute(pg.ORDER_UPSERT,'other','order2')
        if checking:
            with pytest.raises(ValueError):
                await w.execute(pg.FILL_UPSERT,account,1)
        else:
            await w.execute(pg.FILL_UPSERT,account,1)
        assert len(c.writes)==int(not checking)
