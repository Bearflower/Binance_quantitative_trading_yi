"""Simulation only. The approved pure calculation is shared with receipt verification."""
import sqlite3
import json
from datetime import date
from shared.live_portfolio import MAIN
from shared.accounting.monthly_math import (approved_rule, require, units, money, digest,
                                           split, monthly, SCALE, WEIGHTS)


class Simulation:
    """Replay immutable input snapshots into an isolated event log."""
    def __init__(self):
        self.db=sqlite3.connect(':memory:')
        self.db.execute('CREATE TABLE events (key TEXT UNIQUE, fingerprint TEXT, payload TEXT)')

    def _last(self):
        row=self.db.execute('SELECT payload FROM events ORDER BY rowid DESC LIMIT 1').fetchone()
        return json.loads(row[0]) if row else None

    def _record(self,key,data,calculate):
        fingerprint=digest(data)
        with self.db:
            existing=self.db.execute('SELECT fingerprint,payload FROM events WHERE key=?',(key,)).fetchone()
            if existing:
                require(existing[0]==fingerprint)
                return json.loads(existing[1])
            last=self._last()
            row=calculate(last)
            row.update(active=False,simulation_only=True,prior=last['digest'] if last else None)
            row['digest']=digest([key,fingerprint,row])
            self.db.execute('INSERT INTO events VALUES(?,?,?)',(key,fingerprint,json.dumps(row)))
            return row

    def month(self,period,data):
        return self._record('M'+period,data,lambda last:monthly(period,data,last))

    def refresh(self,day,gross,*,verified,frozen=None,gaps=None):
        require(verified is True and frozen is False and type(gaps) is int and gaps==0)
        def compute(last):
            require(date.fromisoformat(day).isoformat()==day and last is not None
                    and last['period']==day[:7] and last.get('day','')<day)
            prior=[units(last['amounts'][k]) for k in MAIN]
            pool=min(sum(prior),units(gross)*85//100)
            scaled=split(pool,prior)
            require(all(n<=cap for n,cap in zip(scaled,prior)))
            return dict(period=day[:7],day=day,amounts=dict(zip(MAIN,map(money,scaled))))
        return self._record('D'+day,gross,compute)

    def rollback(self,expected):
        with self.db:
            last=self._last()
            require(last is not None and last['digest']==expected)
            self.db.execute('DELETE FROM events WHERE rowid=(SELECT max(rowid) FROM events)')


def replay(events):
    """Reproduce a scenario from ordered JSON records. No scheduler or live credentials."""
    book = Simulation()
    try:
        for event in events:
            if event['kind']=='month':
                yield book.month(event['period'],event['data'])
            elif event['kind']=='day':
                yield book.refresh(event['day'],event['gross'],verified=event.get('verified'),
                                   frozen=event.get('frozen'),gaps=event.get('gaps'))
            else:
                raise ValueError('unknown simulation event')
    finally:
        book.db.close()


if __name__=='__main__':
    import sys
    print(json.dumps(list(replay(json.load(sys.stdin))),indent=2))
