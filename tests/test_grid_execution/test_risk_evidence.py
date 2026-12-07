import json
import pytest
from strategies.grid.execution.store import DecisionStore, migrate
from strategies.grid.execution.risk_evidence import capture, inspect_execution

@pytest.fixture
def store(tmp_path):
 p=tmp_path/'ledger.sqlite';migrate(p);s=DecisionStore(p)
 s.conn.execute("INSERT INTO schema_meta VALUES('account_identity','account:test')")
 yield s
 s.close()

def test_capture_persists_first_before_and_latest_after(store):
 d={'decision_id':'warning','state':'TREND_ACCELERATING','config_hash':'frozen'}
 capture(store,d,'before',1000)
 epoch=store.create_epoch('old',levels=['90','100'],stop_loss_low='80',stop_loss_high='120')
 store.prepare_order(epoch,0,'ENTRY','BUY','90','.1','eg-a')
 capture(store,d,'before',2000);capture(store,d,'after',2001)
 e=json.loads(store.conn.execute("select value from schema_meta where key='grid_risk_evidence:warning'").fetchone()[0])
 assert e['before']['observed_ms']==1000 and e['before']['epoch'] is None
 assert e['after']['epoch']['id']==epoch and e['decision']['config_hash']=='frozen'

def test_unknown_exchange_protection_not_called_safe(store):
 epoch=store.create_epoch('old',stop_loss_low='80',stop_loss_high='120')
 store.prepare_order(epoch,0,'ENTRY','BUY','90','.1','eg-a');store.record_order('eg-a','1','FILLED','.1')
 store.conn.execute("INSERT INTO fill VALUES('1','1','eg-a','.1','90',900)")
 r=inspect_execution(store.conn,1000,{'account_identity':'account:test','updated_at_ms':1000,'state':'ACTIVE','risk_status':'ALLOW','stream_ready':True}, {'status':'ok','updated_at_ms':1000,'fills_seen':1,'orders_seen':1})
 assert r['position']=='0.1' and r['protection_status']=='UNVERIFIED'
 assert any('protection' in x for x in r['failures'])

def test_flat_does_not_need_stop(store):
 r=inspect_execution(store.conn,1000,{'account_identity':'account:test','updated_at_ms':1000,'state':'FLAT','risk_status':'ALLOW','stream_ready':True}, {'status':'ok','updated_at_ms':1000,'fills_seen':0,'orders_seen':0})
 assert r['protection_status']=='NOT_REQUIRED' and not r['failures']

@pytest.mark.asyncio
async def test_observer_failure_does_not_change_decision_result(monkeypatch):
 from strategies.grid.execution import risk_evidence as r
 def fail(*a,**kw):raise OSError('disk full')
 monkeypatch.setattr(r,'capture',fail)
 class Engine:
  store=None
  @r.observe_decision
  async def apply(self,decision):return 'original result'
 assert await Engine().apply({'decision_id':'x','state':'TREND_ACCELERATING'})=='original result'

@pytest.mark.asyncio
async def test_original_exception_remains_visible(monkeypatch):
 from strategies.grid.execution import risk_evidence as r
 monkeypatch.setattr(r,'capture',lambda *a:None)
 class Engine:
  store=None
  @r.observe_decision
  async def apply(self,decision):raise RuntimeError('original')
 with pytest.raises(RuntimeError,match='original'):
  await Engine().apply({'decision_id':'x','state':'TREND_ACCELERATING'})

def test_paused_mode_requires_verified_reduce_only_pairs(store):
 epoch=store.create_epoch('old',stop_loss_low='80',stop_loss_high='120')
 store.prepare_order(epoch,0,'ENTRY','BUY','90','.1','eg-a');store.record_order('eg-a','1','FILLED','.1')
 store.conn.execute("INSERT INTO fill VALUES('1','1','eg-a','.1','90',900)")
 store.set_engine_state('PAUSED','signal_pause:TREND_ACCELERATING')
 store.conn.execute("INSERT INTO schema_meta VALUES(?,?)",
  ('grid_pause_pairs:'+str(epoch),'signal_pause:TREND_ACCELERATING'))
 store.prepare_order(epoch,1,'REVERSE','SELL','110','.1','eg-r');store.record_order('eg-r','2','NEW','0')
 store.conn.execute("INSERT INTO pair(epoch_id,source_client_order_id,reverse_client_order_id,quantity,status) VALUES(?,?,?,?,'PREPARED')",
  (epoch,'eg-a','eg-r','.1'))
 heart=dict(account_identity='account:test',updated_at_ms=1000,state='PAUSED',risk_status='ALLOW',stream_ready=True)
 r=inspect_execution(store.conn,1000,heart,{})
 assert 'paused order is not confirmed reducing in journal' in r['failures']
 store.conn.execute("INSERT INTO schema_meta VALUES(?,?)",('grid_paused_pair:eg-r','reduce_only'))
 r=inspect_execution(store.conn,1000,heart,{})
 assert 'paused order is not confirmed reducing in journal' not in r['failures']
 assert r['pair_coverage']=='JOURNAL_FULL' and float(r['paired_quantity'])==pytest.approx(0.1)

def test_verified_protection_freshness_and_identity(store):
 epoch=store.create_epoch('old',stop_loss_low='80',stop_loss_high='120')
 store.prepare_order(epoch,0,'ENTRY','BUY','90','.1','eg-a');store.record_order('eg-a','1','FILLED','.1')
 store.conn.execute("INSERT INTO fill VALUES('1','1','eg-a','.1','90',900)")
 store.conn.execute("INSERT INTO protection VALUES('eg-s-a',?,'SELL','80','NEW','123')",(epoch,))
 e=dict(identity='account:test',epoch=epoch,position='.1',observed_ms=1000,stop=dict(clientAlgoId='eg-s-a',algoId=123,algoStatus='NEW',closePosition=True,positionSide='BOTH',workingType='MARK_PRICE',orderType='STOP_MARKET',side='SELL',triggerPrice='80'))
 store.conn.execute("INSERT INTO schema_meta VALUES('grid_read_verified',?)",(json.dumps(e),))
 heart=dict(account_identity='account:test',updated_at_ms=1000,state='ACTIVE',risk_status='ALLOW',stream_ready=True)
 assert inspect_execution(store.conn,1001,heart,{})['protection_status']=='VERIFIED_RECENT'
 assert inspect_execution(store.conn,92000,heart,{})['protection_status']=='UNVERIFIED'
