import sys
from pathlib import Path
from types import SimpleNamespace
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parent))
import recover163 as rec

@pytest.mark.parametrize('span',[0,1,604799999,604800000,1209600000])
def test_pages(span):
    pages=list(rec.windows(100,100+span))
    assert pages[0][0]==100 and pages[-1][1]==100+span
    assert all(y-x<604800000 for x,y in pages)
    assert all(b+1==c for (_,b),(c,_) in zip(pages,pages[1:]))

@pytest.mark.parametrize('fail,expected',[
    ('current',[]),('owner',[]),('budget',[]),('first',[]),('expired',[]),
    ('pin',['grid-executor']),('heartbeat',['grid-executor']),('second',['grid-executor']),
    ('feed',['grid-executor','grid-realtime']),('', ['grid-executor','grid-realtime','grid-strategy'])])
def test_boot(monkeypatch,fail,expected):
    import position164
    monkeypatch.setattr(position164,"has_epoch",lambda runtime:False)
    calls=[]
    def gate(name):
        if name==fail:raise ValueError(name)
        return True
    monkeypatch.setattr(rec.r,'m',dict(boot='old',active={'grid-realtime':['rt'],'grid-strategy':['sg']}),raising=False)
    monkeypatch.setattr(rec.r,'doc',lambda p:{'boot':'old'})
    monkeypatch.setattr(rec,'boot_id',lambda:'old' if fail=='current' else 'new')
    monkeypatch.setattr(rec.Path,'read_text',lambda s:'40 80')
    monkeypatch.setattr(rec.r,'now',lambda:50000)
    monkeypatch.setattr(rec.r,'info',lambda n:{'State':{'Running':fail!='feed'},'HostConfig':{'RestartPolicy':{'Name':'no'}}})
    monkeypatch.setattr(rec.r,'report',lambda:None)
    monkeypatch.setattr(rec.time,'sleep',lambda x:None)
    monkeypatch.setattr(rec,'start',lambda k:calls.append(k) or 9)
    monkeypatch.setattr(rec,'rebind',lambda pid,start:gate('pin'))
    monkeypatch.setattr(rec,'ready',lambda f,n:rec.need(f(),'wait'))
    monkeypatch.setattr(rec,'healthy',lambda:gate('heartbeat'))
    monkeypatch.setattr(rec,'arm',lambda:gate('owner'))
    monkeypatch.setattr(rec,'acquired',lambda pid:True)
    monkeypatch.setattr(rec,'available',lambda:gate('budget'))
    def dual():
        gate('second' if calls else 'first')
        return 1 if fail=='expired' else 49000
    monkeypatch.setattr(rec,'dual',dual)
    if fail:
        with pytest.raises(ValueError):rec.boot()
    else:rec.boot()
    assert calls==expected

from first163 import reconcile
from decimal import Decimal as D

@pytest.mark.parametrize('bad',['','missing','direction','type','price','close','order','duplicate'])
def test_new_orders(bad):
    order=dict(clientOrderId='test',symbol='ETHUSDT',orderId=123,side='BUY',status='NEW',price='50',origQty='1',executedQty='0')
    stop=dict(clientAlgoId='algo',symbol='ETHUSDT',algoId=99,side='SELL',algoStatus='NEW',orderType='STOP_MARKET',workingType='MARK_PRICE',closePosition=True,triggerPrice='40')
    if bad=='direction':stop['side']='BUY'
    if bad=='type':stop['orderType']='LIMIT'
    if bad=='price':stop['triggerPrice']='39'
    if bad=='close':stop['closePosition']=False
    if bad=='order':order['origQty']='2'
    args=([order]*(2 if bad=='duplicate' else 1),[stop] if bad!='missing' else [],D('1'),{'test':['123','BUY','50','1','0']},{'algo':['99','SELL','40']} if bad!='missing' else {})
    if bad:
        with pytest.raises(ValueError):reconcile(*args)
    else:reconcile(*args)


@pytest.mark.parametrize('reason,total',[('budget',3),('equity',1),('position',1)])
def test_retry_is_budget_only(monkeypatch,reason,total):
    count=[]
    def fail():
        count.append(True)
        raise ValueError(reason)
    monkeypatch.setattr(rec,'dual',fail)
    monkeypatch.setattr(rec,'available',lambda:True)
    monkeypatch.setattr(rec.time,'sleep',lambda t:None)
    with pytest.raises(ValueError):rec.fresh_pair()
    assert len(count)==total
