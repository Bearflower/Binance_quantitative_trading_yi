"""Offline rehearsal only. No write authority or runtime controls."""
from dataclasses import dataclass
import re
from .handoff import _snapshot
from .incremental_audit import verify_pair


@dataclass(frozen=True)
class Notice:
    account: str
    observed_ms: int
    sent_and_retry_digest: str
    outstanding: int
    uncertain: int
    in_flight: int
    exclusive: bool


def rehearse(staged, samples, notices, images, read_version, clock_ms):
    """Use a disposable ledger copy. A clean result expires with this invocation."""
    try:
        if len(images) != 3 or len(set(images)) != 3 or not all(
                re.fullmatch(r'sha256:[a-f0-9]{64}', x) for x in images):
            return ['image_identity']
        if len(samples) != 2 or len(notices) != 2:
            return ['observations']
        before = _snapshot(staged)
        for (obs, _), notice in zip(samples, notices):
            if (obs.positions != (0,0,0) or obs.orders or obs.stops):
                return ['wait_natural_end']
            if (notice.account != before[0] or notice.exclusive is not True
                    or type(notice.observed_ms) is not int
                    or not obs.observed_ms <= notice.observed_ms <= clock_ms()
                    or not re.fullmatch('[a-f0-9]{64}', notice.sent_and_retry_digest)
                    or any(type(x) is not int or x != 0 for x in (
                        notice.outstanding, notice.uncertain, notice.in_flight))):
                return ['notice_unsettled']
        if (notices[0].observed_ms >= notices[1].observed_ms or
                notices[0].sent_and_retry_digest != notices[1].sent_and_retry_digest):
            return ['notice_changed']
        for pair in (('deployed','F9'), ('F9','deployed')):
            it = iter(samples)
            blockers = verify_pair(staged, pair, lambda: next(it), read_version, clock_ms, 30000)
            if blockers:
                return list(blockers)
            if _snapshot(staged) != before:
                return ['ledger_changed']
        now = clock_ms()
        if any(not 0 <= now-o.observed_ms <= 30000 for o, _ in samples):
            return ['expired']
        return []
    except Exception:
        return ['unverified']


def observed(beats, after_ms):
    """Only assess simulated post-handoff health. No automatic fallback."""
    return (len(beats) >= 3 and all(type(t) is int and t > prev and healthy is True
            for (t, healthy), prev in zip(beats,[after_ms]+[b[0] for b in beats[:-1]])))
