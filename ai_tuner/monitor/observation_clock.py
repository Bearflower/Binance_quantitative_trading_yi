"""Offline reconstruction of shadow clock intervals. No I/O or risk decisions."""
import hashlib
import json

TIME_URL = 'https://fapi.binance.com/fapi/v1/time'
_PROBE_KEYS = ('sent_ms', 'received_ms', 'sent_mono_ms', 'received_mono_ms', 'server_time_ms')
_MAX_RTT_MS = 2000
_MAX_AGE_MS = 120000
_MAX_CLOCK_STEP_MS = 100


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def clock_fields(probe, started, observed, start_mono, end_mono):
    """Return no augmentation when the prior, same-client time probe is unusable."""
    if not isinstance(probe, tuple) or len(probe) != len(_PROBE_KEYS):
        return {}
    if any(type(t) is not int or t <= 0 for t in (*probe, started, observed, start_mono, end_mono)):
        return {}
    sent, received, mono_sent, mono_received, exchange = probe
    wall = (sent, received, started, observed)
    mono = (mono_sent, mono_received, start_mono, end_mono)
    for i, limit in enumerate((_MAX_RTT_MS, _MAX_AGE_MS, _MAX_AGE_MS)):
        if not (0 <= wall[i+1]-wall[i] <= limit and 0 <= mono[i+1]-mono[i] <= limit):
            return {}
    # Check every pair, so opposing steps cannot cancel over the whole interval.
    deltas = [w-m for w, m in zip(wall, mono)]
    if max(deltas)-min(deltas) > _MAX_CLOCK_STEP_MS:
        return {}
    evidence = dict(zip(_PROBE_KEYS, probe), url=TIME_URL,
                    account_start_mono_ms=start_mono, account_end_mono_ms=end_mono,
                    account_started_ms=started, account_received_ms=observed)
    # No symmetric latency assumption. Allow observed wall/monotonic divergence,
    # millisecond rounding and a 1 ms/s drift allowance. This is shadow data only.
    pad = max(deltas)-min(deltas) + 2 + (end_mono-mono_sent+999)//1000
    bounds = dict(source='public:GET /fapi/v1/time', measured_at_ms=received,
                  monotonic_elapsed_ms=end_mono-start_mono,
                  offset_lower_ms=exchange-received-pad, offset_upper_ms=exchange-sent+pad,
                  source_sha256=hashlib.sha256(_canonical(evidence)).hexdigest())
    return dict(schema_version=2, clock_evidence=evidence, clock_bounds=bounds)


def valid_clock(row):
    """Re-derive all v2 fields. A new outer hash cannot repair inconsistent timing."""
    evidence = row.get('clock_evidence')
    if not isinstance(evidence, dict):
        return False
    fields = clock_fields(tuple(evidence.get(k) for k in _PROBE_KEYS),
                          row.get('request_started_at_ms'), row.get('observed_at_ms'),
                          evidence.get('account_start_mono_ms'), evidence.get('account_end_mono_ms'))
    return bool(fields) and all(_canonical(row.get(k)) == _canonical(v) for k, v in fields.items())
