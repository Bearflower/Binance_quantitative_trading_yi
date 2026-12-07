from copy import deepcopy
import pytest
from ai_tuner.research.grid_risk_replay import replay


def case():
 return dict(version=1,event_id='w1',account_identity='test',epoch_id=22,config_hash='frozen',
 evidence=dict(eligible=True,trade_complete=True,mark_complete=True,funding_complete=True,liquidity_model='frozen_crossing_budget'),
 decision_ms=1000,window_start_ms=1000,window_end_ms=2000,position='1',entry_price='100',stop_price='80',maker_fee='.001',taker_fee='.002',slippage='.001',max_gap_ms=1000,
 pairs=[dict(side='SELL',price='110',quantity='1')],funding=[],
 ticks=[dict(ms=1000,trade='100',mark='100',pair_liquidity='0'),dict(ms=2000,trade='111',mark='111',pair_liquidity='1')])

def test_rebound_pairs_reduce_only_and_fees_are_counted():
 r=replay(case());s=r['scenarios']
 assert float(s['keep_pairs']['net_pnl'])==pytest.approx(9.89)
 assert s['keep_pairs']['fills'][0]['quantity']=='1'
 assert float(s['immediate']['net_pnl'])<0
 assert r['status']=='MODEL_COMPARISON' and r['input_sha256']

def test_mark_price_stop_not_trade_price_and_partial_pairs_cap_position():
 x=case();x['pairs'][0]['quantity']='2';x['ticks'][1].update(trade='120',mark='79',pair_liquidity='2')
 r=replay(x)['scenarios']['keep_pairs']
 assert r['fills'][0]['reason']=='mark_stop' and len(r['fills'])==1
 assert r['fills'][0]['quantity']=='1'

def test_touch_without_cross_does_not_fill():
 x=case();x['ticks'][1]['trade']='110'
 assert replay(x)['scenarios']['keep_pairs']['fills'][0]['reason']=='window_end'

def test_missing_data_and_unsorted_samples_refused():
 for field in ('mark_complete','funding_complete','trade_complete','eligible'):
  x=case();x['evidence'][field]=False
  with pytest.raises(ValueError):replay(x)
 x=case();x['ticks'][1]['ms']=4000
 with pytest.raises(ValueError):replay(x)
 x=case();x['taker_fee']='NaN'
 with pytest.raises(ValueError):replay(x)

def test_funding_and_partial_fill_remaining_quantity():
 x=case();x['funding']=[dict(ms=2000,rate='.01')];x['ticks'][1]['pair_liquidity']='.4'
 r=replay(x)['scenarios']['keep_pairs']
 assert r['fills'][0]['quantity']=='0.4' and r['fills'][1]['quantity']=='0.6'
 assert float(r['funding'])==-1.11

def test_short_symmetric_and_deterministic():
 x=case();x['position']='-1';x['stop_price']='120';x['pairs']=[dict(side='BUY',price='90',quantity='1')]
 x['ticks'][1].update(trade='89',mark='89',pair_liquidity='1')
 assert replay(x)==replay(deepcopy(x))
 assert float(replay(x)['scenarios']['keep_pairs']['net_pnl'])==pytest.approx(9.91)


def test_event_before_window_or_truncated_endpoint_refused():
 for field,value in [('decision_ms',999),('window_start_ms',900),('window_end_ms',3000)]:
  x=case();x[field]=value
  with pytest.raises(ValueError):replay(x)
