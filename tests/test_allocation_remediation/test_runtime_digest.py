from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

import pytest

from ai_tuner.allocation.entry_protocol import _runtime_digest, build_certificate
from strategies.hrs.entry_protocol_contract import digest


@pytest.mark.parametrize("size", [0, 1, 257])
def test_hash_matches_canonical_contract(size):
    admissions = [dict(slot_id=UUID(int=1), admitted_at=datetime(2026,1,1,tzinfo=timezone.utc))]
    boots = [dict(k='\\n"雪', payload='{"quantity":"12.400","side":"buy"}')]
    events = [dict(event_key=str(n), quantity=Decimal('1.2400'), payload={'line':'x\ny','n':n})
              for n in range(size)]
    for rows in [events, events[::-1]]:
        assert _runtime_digest(admissions, boots, iter(rows)) == digest(
            dict(events=rows, boots=boots, admissions=admissions))
    assert _runtime_digest([], [], []) == digest(dict(events=[], boots=[], admissions=[]))


def test_runtime_digest_rejects_malformed_input():
    with pytest.raises(ValueError):
        _runtime_digest([], [], [{'payload':'{'}])


def test_unselected_facts_still_participate_in_identity_check():
    facts = (dict(account_id='default', id=1, kind=kind, payload='{')
             for kind in ['collection_batch', 'capture_boundary'])
    with pytest.raises(ValueError, match='duplicate source identity'):
        build_certificate(facts, {}, account_id='default', boundary_id=1, start_ms=0,
                          end_ms=1, cutoff_ms=120001)


def test_reordered_event_prefix_binds_all_rows_and_rejects_late_collisions():
    from ai_tuner.allocation.entry_protocol import _event_prefix, _prefix
    from tests.test_allocation_remediation.test_entry_protocol import fixture
    _, runtime = fixture()
    seed = runtime['events'][0]
    rows = [dict(seed, event_key=f'{i:064x}', payload={'price':Decimal('100.1000')},
                 slot_id=UUID(int=2), event_time=f'2026-01-01T00:00:0{i%9}Z')
            for i in range(2048, 0, -1)]
    rows.append(dict(seed, kind='stopped', event_key='e'*64))
    later = dict(seed, observed_at='2026-03-01T00:00:00Z')
    rows.append(later)
    cutoff = 1767225721001
    expected = _prefix(rows, 'default', 'observed_at', cutoff, ('event_key',))
    stopped, observed, ordered = _event_prefix(rows, 'default', cutoff)
    assert len(stopped) == 1
    assert observed == {(str(UUID(int=2)), 1):1767225608000}
    assert _runtime_digest([], [], ordered) == _runtime_digest([], [], expected)
    with pytest.raises(ValueError, match='duplicate immutable identity'):
        _event_prefix(rows+[later], 'default', cutoff)


def test_stop_index_uses_original_identity_and_keeps_late_contrary_rows():
    from ai_tuner.allocation.entry_protocol import _events_by_runtime
    slot = UUID(int=123456789)
    rows = [dict(account_id="a", slot_id=slot, generation=g, kind=k,
                 observed_at="2030-01-01T00:00:00Z", payload={"runtime_metadata":{"running":True}})
            for g,k in [(1,"observed"), (2,"missing"), (1,"source_denied"), ([], "observed")]]
    rows.extend([dict(rows[0], account_id="b"), dict(rows[0], slot_id=str(slot).upper())])
    admissions = [dict(slot_id=str(slot), generation=i) for i in range(1,101)]
    class Counted(list):
        scans = 0
        def __iter__(self):
            self.scans += 1
            return super().__iter__()
    counted = Counted(rows)
    index = _events_by_runtime(counted, "a", admissions)
    assert counted.scans == 1
    assert index[str(slot),1] == [rows[0],rows[2]]
    assert index[str(slot),1][1] is rows[2]
    assert index[str(slot),2] == [rows[1]]
    assert sum(map(len,index.values())) == 3
