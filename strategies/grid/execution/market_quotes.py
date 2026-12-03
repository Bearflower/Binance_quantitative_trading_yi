"""Typed public WS quotes, atomic publication and conservative read-only TTL."""
import fcntl
import json
import os
import time
import uuid
from decimal import Decimal
from pathlib import Path


def _positive(value):
    value=Decimal(str(value))
    if not value.is_finite() or value<=0:raise ValueError('invalid quote')
    return value


class QuotePublisher:
    def __init__(self,path,*,clock=None):
        self.path=Path(path);self.path.parent.mkdir(parents=True,exist_ok=True)
        self.clock=clock or (lambda:int(time.time()*1000))
        self.lock=self.path.with_suffix('.lock').open('a')
        try:fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BaseException:self.lock.close();raise
        self.generation=None;self.quotes={};self.live=False;self.last_write=0

    def begin(self):
        self.generation=uuid.uuid4().hex;self.quotes={};self.live=True
        self._write();return self.generation

    def update(self,generation,symbol,kind,price,event_ms,*,force=False):
        if generation!=self.generation or not self.live:return
        if symbol!='ETHUSDT' or kind not in ('last','mark'):return
        try:price=_positive(price)
        except (ValueError,ArithmeticError):return
        now=self.clock()
        if type(event_ms) is not int or not -1000<=now-event_ms<=3000:return
        previous=self.quotes.get(kind)
        if previous and event_ms<previous['event_ms']:return
        self.quotes[kind]=dict(symbol=symbol,kind=kind,price=str(price),event_ms=event_ms,received_ms=now,generation=generation)
        if force or now-self.last_write>=200:self._write()

    def invalidate(self,generation):
        if generation!=self.generation:return
        self.live=False;self._write()

    def _write(self):
        payload=dict(version=1,symbol='ETHUSDT',generation=self.generation,live=self.live,quotes=self.quotes)
        temporary=self.path.with_suffix('.tmp')
        with temporary.open('w') as f:json.dump(payload,f,separators=(',',':'))
        os.replace(temporary,self.path);self.last_write=self.clock()

    def close(self):
        if self.lock.closed:return
        self.invalidate(self.generation)
        self.lock.close()


class QuoteReader:
    def __init__(self,path,*,clock=None,max_age_ms=3000):
        self.path=Path(path) if path else None
        self.clock=clock or (lambda:int(time.time()*1000));self.max_age_ms=max_age_ms

    def get(self,kind):
        if not self.path or kind not in ('last','mark'):return None
        try:
            data=json.loads(self.path.read_text())
            if data['version']!=1 or data['symbol']!='ETHUSDT' or data['live'] is not True:return None
            generation=data['generation'];quote=data['quotes'][kind]
            if (not isinstance(generation,str) or not generation or quote['generation']!=generation
                    or quote['symbol']!='ETHUSDT' or quote['kind']!=kind):return None
            now=self.clock();event=quote['event_ms'];received=quote['received_ms']
            if type(event) is not int or type(received) is not int:return None
            if not 0<=now-received<=self.max_age_ms or not -1000<=now-event<=self.max_age_ms:return None
            return _positive(quote['price'])
        except (OSError,KeyError,ValueError,TypeError,ArithmeticError):return None
