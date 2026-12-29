import pytest
from scripts.gap_mark_bounds import review


def fixture():
    point=dict(balance='100',pnl='0',positions=[['A','1',None,'0'],['B','-2',None,'0']])
    return dict(a=60001,b=120001,fills=0,income=0,
                samples=[dict(point,time=60001),dict(point,time=120001)])


trades=[['A','BUY','1','20','0',1],['B','SELL','2','10','0',2]]
marks={(s,k):(n-1,n+1) for s,n in [('A',20),('B',10)] for k in [60000,120000]}


def test_two_sided_bounds_not_authorization():
    r=review(fixture(),trades,marks)
    assert r['lower']=='97' and r['upper']=='103'
    assert r['official'] is False and not r['missing']


def test_missing_or_activity_is_not_flat():
    r=review(fixture(),trades,{})
    assert r['missing']==4 and r['lower'] is None
    for field in ['income','fills']:
        with pytest.raises(ValueError):
            review(dict(fixture(),**{field:1}),trades,marks)
    with pytest.raises(ValueError):
        review(fixture(),trades[:1],marks)
    with pytest.raises(ValueError):
        review(fixture(),trades,dict(marks,**{})|{('A',60000):(0,5)})


def test_offsetting_endpoint_errors_and_ambiguous_fill():
    row=fixture()
    row['samples'][0]['positions']=[['A','1',None,'100'],['B','-2',None,'-100']]
    with pytest.raises(ValueError):
        review(row,trades,marks)
    with pytest.raises(ValueError):
        review(fixture(),trades+[trades[0]],marks)
