from io import BytesIO
from datetime import datetime
import shutil
import pytest
from database.postgres.scripts import hrs_tier as t


def data():
    out = b''
    for table, rows in [
        (t.DEC, [b'id\trun\tk\ts\t2026-11-19 10:00:00+00\t2026-11-19 11:00:00+00\th\t{}\t2026-11-29 16:00:00+00\n']),
        (t.EQ, [b'a\th\ts\t2026-11-20 10:00:00+00\t2026-11-29 15:59:59+00\t{}\n']),
        (t.SKIP, [b'1\n'])
    ]:
        cols = ', '.join(t.COLUMNS.get(table, 'id').split())
        out += f'COPY {table} ({cols}) FROM stdin;\n'.encode()+b''.join(rows)+b'\\.\n'
    return out


def test_calendar_and_late_record():
    counts = {}
    rows = list(t.records(BytesIO(data()), counts))
    assert counts == {t.DEC: 1, t.EQ: 1, t.SKIP: 1}
    assert [r[1] for r in rows] == ['2026-11-30', '2026-11-29']


@pytest.mark.parametrize('raw', [data()[:-3], data()*2, data().replace(b'payload,', b'missing,'),
                                 data().replace(b'+00',b''), data().replace(b'run\t', b'')])
def test_invalid_bulk(raw):
    with pytest.raises((RuntimeError, ValueError)):
        list(t.records(BytesIO(raw), {}))


def test_cold_roundtrip(tmp_path, monkeypatch):
    tool = shutil.which('zstd')
    if not tool:
        pytest.skip('needs zstd')
    monkeypatch.setattr(t.c, 'ZSTD', tool)
    expected = {t.DEC: 1, t.EQ: 1, t.SKIP: 1}
    stamp = datetime(2026,12,14,2,tzinfo=t.TZ).timestamp()
    manifest = t.split(BytesIO(data()),tmp_path,expected,stamp)
    assert manifest['boundary'] == '2026-11-30'
    manifest['source'] = {}
    pin = dict(source={},head=t.b.fingerprint(manifest))
    t.b.publish(tmp_path/(pin['head']+'.json'),manifest)
    for e in manifest['entries']:
        (tmp_path/(e['table']+'.'+e['date'])).rename(tmp_path/e['object'])
    assert t.verify(tmp_path,pin) == manifest
    cache = tmp_path/'cache'
    cache.mkdir(mode=0o700)
    hot,cold = [t.cache_day(tmp_path,pin,cache,e['table'],e['date']) for e in manifest['entries']]
    before = cold.read_bytes()
    assert t.reclaim(tmp_path,pin,cache)==len(before) and hot.exists() and not cold.exists()
    assert t.cache_day(tmp_path,pin,cache,t.EQ,'2026-11-29').read_bytes()==before
    with pytest.raises(RuntimeError):
        t.catalog_at(tmp_path,dict(pin,source={'x':1}))
    (tmp_path/manifest['entries'][1]['object']).write_bytes(b'bad')
    with pytest.raises(RuntimeError):
        t.reclaim(tmp_path,pin,cache)
    assert cold.exists()
    with pytest.raises(RuntimeError, match='count mismatch'):
        t.split(BytesIO(data()),tmp_path,dict(expected,**{t.EQ:2}),stamp)


def test_retired_root_commits_to_bytes_and_multiplicity():
    from database.postgres.scripts import hrs_retirement as r
    x, y = b'a\t1\n', b'b\t1\n'
    assert r.root([x,y],2) == r.root([y,x],2) != r.root([y,y],2)
    for rows in ([x], [x,y,x]):
        with pytest.raises(RuntimeError):
            r.root(rows,2)


def test_sealed_transition_checks_same_count_drift_and_both_tables(tmp_path, monkeypatch):
    from database.postgres.scripts import hrs_retirement as r
    old = dict(counts={t.DEC:2,t.EQ:2})
    new = dict(counts={t.DEC:1,t.EQ:1},source={'started':1797220800})
    raw = {t.DEC:[b'a\n'], t.EQ:[b'b\n']}
    pin = dict(base={'head':t.b.fingerprint(old)})
    monkeypatch.setattr(r,'SEAL',t.b.fingerprint(pin))
    monkeypatch.setattr(r,'BASE',pin['base']['head'])
    monkeypatch.setattr(r,'RETAINED',{k:(1,r.root(rows,1)) for k,rows in raw.items()})
    monkeypatch.setattr(r,'verify',lambda folder,pin:old)
    monkeypatch.setattr(r,'from_catalog',lambda folder,catalog,k:raw[k])
    with pytest.raises(RuntimeError):
        t.transition(tmp_path,old,new,None)
    with pytest.raises(RuntimeError):
        t.transition(tmp_path,old,new,dict(pin,x=1))
    with pytest.raises(RuntimeError):
        t.transition(tmp_path,dict(old,unexpected=True),new,pin)
    head=t.transition(tmp_path,old,new,pin)
    prior=t.b.load_json(tmp_path/(head+'.json'))
    assert prior['hrs_retirement']==r.SEAL
    raw[t.EQ]=[b'changed\n']
    with pytest.raises(RuntimeError):
        t.transition(tmp_path,prior,new,pin)
    with pytest.raises(RuntimeError):
        t.transition(tmp_path,prior,new,None)
    assert t.transition(tmp_path,old,old,None) is None


def test_tail_requires_one_complete_section(monkeypatch):
    from database.postgres.scripts import hrs_retirement as r
    marker=b'@'+r.DEC.encode()+b'\n'
    end=b'@end\n'
    for data in ([end],[marker,marker,end],[marker,b'a\n']):
        monkeypatch.setattr(r,'lines',lambda path:data)
        with pytest.raises(RuntimeError):
            list(r.last_day(None,r.DEC))
    monkeypatch.setattr(r,'lines',lambda path:[marker,b'a\n',b'@next\n',b'b\n',end])
    assert list(r.last_day(None,r.DEC))==[b'a\n']


def test_exact_retirement_is_order_independent_but_not_substitutable(monkeypatch):
    from database.postgres.scripts import hrs_retirement as r
    market = b'p\tx\tpublic_market_response\tdoc\n'
    gate = b'g\tx\tequity_gate\told\n'
    scan = b's\tx\tscan_start\tnow\n'
    cold = b'default\tc\tseg\told\n'
    active = b'default\ta\tseg\tnow\n'
    index = {b'c':b'g'}
    def seal(row):
        return 1,r.root([row],1)
    monkeypatch.setattr(r, 'RETAINED',{t.DEC:seal(scan),t.EQ:seal(active)})
    monkeypatch.setattr(r, 'MOVED',{'public_market_response':seal(market),
                                      'equity_gate':seal(gate),t.EQ:seal(cold)})
    assert r.partition([scan,gate,market],t.DEC,index)==3
    assert r.partition([cold,active],t.EQ,index)==2
    assert index=={b'c':b'g'}
    for table,rows in [(t.DEC,[gate,gate,market]),(t.DEC,[market,scan]),
                       (t.DEC,[scan,gate,market.replace(b'doc',b'changed')]),
                       (t.EQ,[cold,active.replace(b'default',b'grid')]),
                       (t.EQ,[cold,active.replace(b'now',b'past')])]:
        with pytest.raises(RuntimeError):
            r.partition(rows,table,index)
