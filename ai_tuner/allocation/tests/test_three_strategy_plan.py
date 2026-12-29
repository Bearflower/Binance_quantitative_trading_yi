import pytest
from ai_tuner.allocation.three_strategy_plan import Simulation
from shared.live_portfolio import MAIN


def inputs():
    return dict(account='default', source_month='2026-12', verified=True,frozen=False,gaps=0, gross='1000',
                distributable='333.20203353',
                closing=dict(zip((*MAIN,'hrs'),['74.88930191','112.34110424','93.61162738','52.36'])),
                metrics={s:dict(realized=str(3-i),funding='0',fees='0',base='100',limit='500',
                                allowed=True) for i,s in enumerate(MAIN)})


def test_rollover_daily_and_rollback():
    book=Simulation()
    x=inputs()
    p=book.month('2027-01',x)
    assert book.month('2027-01',x)==p
    assert list(p['amounts'].values())==['133.28081341','111.06734451','88.85387561']
    assert p['retired_in_pool']=='52.36000000'
    with pytest.raises(ValueError):book.month('2027-01',dict(x,gross='900'))
    low=book.refresh('2027-01-02','100',verified=True,frozen=False,gaps=0)
    assert book.refresh('2027-01-03','1000',verified=True,frozen=False,gaps=0)['amounts']==low['amounts']
    with pytest.raises(ValueError):book.refresh('2027-01-01','999',verified=True,frozen=False,gaps=0)
    y=dict(x,source_month='2027-01',closing=p['amounts'],distributable='850')
    with pytest.raises(ValueError):book.month('2027-02',y)
    y['closing']=low['amounts']
    q=book.month('2027-02',y)
    assert q['retired_in_pool']=='0.00000000' and q['pool']=='850.00000000'
    with pytest.raises(ValueError):book.rollback(p['digest'])
    book.rollback(q['digest'])
    assert book.month('2027-02',y)==q


def test_limits_and_ranking():
    x=inputs()
    x['metrics'][MAIN[0]].update(fees='6',limit='1')
    x['distributable']='1000'
    p=Simulation().month('2027-01',x)
    assert p['pool']=='850.00000000'
    assert p['amounts'][MAIN[0]]=='1.00000000'
    assert p['amounts'][MAIN[1]]=='340.00000000'
    assert p['retained']=='225.66666667'


@pytest.mark.parametrize('change',[
    lambda x:x.update(frozen=True), lambda x:x.update(gaps=1),
    lambda x:x.update(account='grid'), lambda x:x.update(verified=False),
    lambda x:x['closing'].update(hrs='52.37'), lambda x:x['metrics'].pop(MAIN[1]),
    lambda x:x['metrics'][MAIN[0]].update(allowed=False),
    lambda x:x['metrics'][MAIN[0]].update(base='0'),
    lambda x:x['metrics'][MAIN[0]].update(fees='NaN'),
    lambda x:x['metrics'][MAIN[0]].pop('limit'),lambda x:x['closing'].update(grid='1'),
])
def test_block(change):
    x=inputs()
    change(x)
    with pytest.raises(ValueError):Simulation().month('2027-01',x)


def test_transaction_abort():
    import sqlite3
    book=Simulation()
    book.db.execute("create trigger fault after insert on events begin select raise(abort,'fault'); end")
    with pytest.raises(sqlite3.IntegrityError):book.month('2027-01',inputs())
    assert book.db.execute('select count(*) from events').fetchone()[0]==0


def test_unverified_day_rejected_and_zero_budget_latches():
    book=Simulation()
    book.month('2027-01',inputs())
    with pytest.raises(ValueError):
        book.refresh('2027-01-01','100',verified=False)
    zero=book.refresh('2027-01-01','0',verified=True,frozen=False,gaps=0)
    assert all(float(n)==0 for n in zero['amounts'].values())
    assert book.refresh('2027-01-02','1000',verified=True,frozen=False,gaps=0)['amounts']==zero['amounts']


def test_ties_use_main_order_and_no_duplicate_deduction():
    x=inputs()
    for r in x['metrics'].values():
        r.update(realized='1')
    x.update(gross='1000',distributable='850')
    p=Simulation().month('2027-01',x)
    assert p['order']==list(MAIN) and p['pool']=='850.00000000'
