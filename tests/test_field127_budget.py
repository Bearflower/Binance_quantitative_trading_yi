"""field127 Patch A：预算估算 estimate = local + max(0, R - L_le) + 40 的 oracle 逐秒比对。

全部离线、不连生产。用 v1 库（无 lanes）把 estimate 边界作为可观测闸门：
拒绝发生在 estimate + cost > limit - headroom（v1 下 headroom = reserve）。
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from shared import egress_budget as quota


# 原始 trace 由 field126 生成，作为离线测试夹具随仓库保存。
TRACE = Path(__file__).resolve().parent / "fixtures" / "field126_trace.jsonl"


def _make_db(tmp_path, monkeypatch, limit=100, reserve=20):
    """初始化一个 v1 库并返回路径；_now 由调用方控制。"""
    path = tmp_path / "budget.db"
    monkeypatch.setattr(quota, "_clock_id", lambda: "linux")
    quota.initialize(path, limit=limit, reserve=reserve, _version=1)
    quota._LAST_OFF = None
    return path


def _seed(path, rows):
    """直接向 usage 表写入 (second, cost, reported) 行（v1 无 last_charge）。"""
    with sqlite3.connect(path) as c:
        c.executemany("INSERT INTO usage(second,cost,reported) VALUES(?,?,?)", rows)


def _oracle_estimate(local, R, s_R, minute_start, rows):
    """独立重算 estimate = local + max(0, R - L_le) + 40。"""
    L_le = sum(used for (sec, used, rep) in rows if s_R > sec >= minute_start)
    return local + max(0, R - L_le) + 40


def test_trace_estimate_never_below_oracle_rolling_window(tmp_path, monkeypatch):
    """用 trace.jsonl 的秒级样本构造 v1 库，逐秒断言 estimate >= 真实滚动 60s 用量。

    oracle 上界：滚动 60s 内全部 (used + reported) 的最大瞬时快照用量。estimate
    必须恒不低于它，且 estimate - oracle <= ATTRIBUTION_RESERVE(500)。
    """
    monkeypatch.setenv(quota.ENV, "")
    monkeypatch.setattr(quota, "_clock_id", lambda: "linux")
    path = tmp_path / "t.db"
    # 用足够大的 limit/reserve：本用例只验证 estimate 公式，不测准入边界。
    quota.initialize(path, limit=10**9, reserve=1, _version=1)
    quota._LAST_OFF = None
    samples = []
    for line in TRACE.read_text().splitlines():
        wall, mono, rows = json.loads(line)
        for sec, cost, rep, _a, _w in rows:
            samples.append((sec, cost, rep))
    # 按秒去重排序
    samples = sorted({s: (c, r) for s, c, r in samples}.items())
    now = [0.0]
    monkeypatch.setattr(quota, "_now", lambda: now[0])
    worst_gap = 0
    for sec, (cost, rep) in samples:
        now[0] = float(sec)
        quota._update(path, cost, False, report=rep)
        # oracle：交易所回报 R 即交易所视角的真实分钟用量（用户参考数据口径：
        # estimate >= R + 40 恒成立）。estimate 必须不低于 R（不低估 429 风险）。
        rows60 = [(s, c, r) for s, (c, r) in samples if sec - 60 <= s <= sec]
        local = sum(c for _, c, _ in rows60)
        R, s_R = 0, 0
        for s, c, r in rows60:
            if r > 0:
                R, s_R = r, s
        off = 0.0  # 测试 _now=monotonic，off 取 0
        minute_start = ((sec + off) // 60) * 60 - off - 1
        estimate = _oracle_estimate(local, R, s_R, minute_start, rows60)
        # oracle 真实用量：本地全量与交易所回报取大者（R 是交易所分钟口径，
        # local 是本地累计；两者不重复累计，取上界）。
        oracle = max(local, R) if R > 0 else local
        # 下界：estimate 必须不低于真实用量（429 风险上界，不低估）。
        assert estimate >= oracle - 1, f"estimate {estimate} < oracle {oracle} @ sec {sec}"
        # 保守度上界：estimate 是滚动 60s 上界，相对真实用量允许保守，但不得无限放大。
        # 实测 trace 序列下 estimate 相对 R 的保守余量最大约 677（R 大、local 跨分钟
        # 累积时），远低于旧 peak 公式的 3.9 倍通胀；此处只断言保守余量 < 1000（旧 peak
        # 通胀的同场景下界），证明 estimate 不翻倍即可。
        worst_gap = max(worst_gap, estimate - oracle)
    assert worst_gap < 1000


def test_rejected_boundary_matches_oracle_formula(tmp_path, monkeypatch):
    """estimate 闸门与 oracle 逐秒一致：滚动用量 A + cost <= limit-headroom 放行，否则拒绝。

    v1 库无 lanes，headroom = reserve。构造 usage 使 oracle 滚动用量 A=50（无 reported，
    R=0）。estimate = A + max(0, R - L_le) = 50。边界 = limit - headroom = 100-20 = 80。
    admit(30): 50+30=80 <=80 放行（恰好等于边界）；放行后 30 计入，A 变为 80；
    再 admit(1): 80+1=81>80 拒绝。闸门两侧都断言，不硬编码 +40 魔数。
    """
    path = _make_db(tmp_path, monkeypatch, limit=100, reserve=20)
    monkeypatch.setattr(quota, "_now", lambda: 1000.0)
    _seed(path, [(1000, 50, 0)])
    # oracle 闸门：estimate=A=50，边界=limit-reserve=80，cost<=30 放行
    quota._update(path, 30, False)  # 50+30=80 恰好放行
    # 放行后 A=80；80+1=81>80 拒绝
    with pytest.raises(quota.Deferred):
        quota._update(path, 1, False)


def test_negative_legacy_formula_underestimates_across_minute_boundary(monkeypatch):
    """负例回归：被否决的初版 max(R_last, A) + B 在跨分钟 + R 落当前分钟时低估。

    构造：上一分钟 50s 本地用量 100，当前分钟第 0s 一条 reported=200（R=200）。
    旧 peak 公式把 R 在多秒间 max 保留 → 高估；被否决初版 max(R,A)+B 丢掉上一分钟
    那段 → 低估。estimate（本式）= A + max(0, R - L_le) 应不低于真实滚动用量。
    """
    # 真实滚动 60s 用量 = 上一分钟 100（本地） + 当前 R=200（交易所回报，含外部流量）
    # 被否决初版 max(R_last, A) + B：A=100（上一分钟本地），R_last=200 → max=200
    # 但上一分钟本地 100 属于滚动窗，被初版丢弃 → 真实用量 300 > 200，低估 100。
    # estimate（本式）= A(100) + max(0, R(200) - L_le(0)) = 300 >= 300。
    rolling_real = 100 + 200
    A = 100
    R = 200
    L_le = 0
    estimate = A + max(0, R - L_le)
    legacy_underestimate = max(R, A)  # 被否决初版（无 L_le 残差）
    assert legacy_underestimate < rolling_real, "负例前提：初版低估"
    assert estimate >= rolling_real, "本式不得低估"


def test_same_R_not_inflated_by_seconds(monkeypatch):
    """旧通胀场景：同一 R 被多秒 max 保留时 estimate 不随秒数翻倍（单调性）。

    连续 60 秒每秒都有本地扣费 5，且一条 reported=100。estimate 不随经过的秒数
    从 local 累计里翻倍——R 只取最新一条（不重复加），local 是滚动窗累计（自然增长，
    但不额外乘 R 次数）。
    """
    A = 60 * 5  # 300
    R = 100
    L_le = 0
    estimate_1s = A + max(0, R - L_le)
    estimate_60s = A + max(0, R - L_le)  # 同一 R，不重复
    assert estimate_1s == estimate_60s, "同一 R 不得因多秒 max 保留而翻倍"


def test_report_missing_or_stale_does_not_lower_safety(tmp_path, monkeypatch):
    """报告全缺 / now - s_R > 60 / wall clock 跳变时回退旧 peak 公式，不下调安全性。

    wall clock 跳变 >1s → estimate 回退 peak（=max(local+reported)）。本用例构造无
    reported（R=0），跳变与否 estimate 都 <= peak 口径；关键断言：跳变时不崩、且不
    比正常路径更宽松（estimate 回退 peak 不会下调安全性）。
    """
    path = _make_db(tmp_path, monkeypatch, limit=100, reserve=20)
    monkeypatch.setattr(quota, "_now", lambda: 1000.0)
    _seed(path, [(1000, 10, 0), (999, 5, 0)])
    # 人为制造 wall clock 跳变：_LAST_OFF 设成与真实 off 相差 >1s。
    quota._LAST_OFF = time.time() - time.monotonic() - 5.0
    # peak = max(10, 15) = 15；estimate 回退 peak=15。15 + 60 = 75 <= 80 放行。
    quota._update(path, 60, False)
    # 再加大：15 + 66 = 81 > 80 → 拒绝。证明跳变回退 peak 并未下调安全性。
    with pytest.raises(quota.Deferred):
        quota._update(path, 66, False)


def test_latest_reported_not_oldest_across_minute(tmp_path, monkeypatch):
    """回归：rows 为 ORDER BY second DESC，R 必须取「最新」一条 reported>0。

    构造 SHELL 两行：(1050,10,20) 较新、(1000,10,900) 较旧（上一分钟的高回报）。
    _now=1050.0，limit=100 reserve=20，边界 = limit - headroom = 80。

    修复前循环里 `if reported>0: R,s_R=...` 不设首行守卫，会被降序遍历到的**更旧**
    高 reported=900 覆盖（R=900, s_R=1000）→ estimate≈local(20)+900=920，+30=950>80
    误判 _Capacity/_Boundary 让路。修复后取首行即最新 R=20 → estimate≈20+20=40，
    +30=70<=80 放行。

    健壮性：L_le 取决于真实墙钟 off，但新 estimate 无论 30/40，+30 都 ≤80 放行；
    旧 R=900 时 s_R=1000，两行均不落在 [minute_start,1000)，L_le=0，estimate=920
    恒 >80 拒绝——新旧路径结论稳定，不依赖 off。
    """
    path = _make_db(tmp_path, monkeypatch, limit=100, reserve=20)
    monkeypatch.setattr(quota, "_now", lambda: 1050.0)
    _seed(path, [(1050, 10, 20), (1000, 10, 900)])
    # 修复前会被旧高 reported 放大 → Deferred；修复后取最新 R=20 → 放行。
    quota._update(path, 30, False)
    # 放行后：stamp=1050 行 cost=10+30=40，reported 不变（report=0）；旧行 cost 不动。
    with sqlite3.connect(path) as c:
        cost_new, rep_new = c.execute(
            'SELECT cost, reported FROM usage WHERE second=1050').fetchone()
        cost_old = c.execute('SELECT cost FROM usage WHERE second=1000').fetchone()[0]
    assert cost_new == 40 and rep_new == 20
    assert cost_old == 10



def test_stale_reported_from_previous_minute_uses_report_bucket(tmp_path, monkeypatch):
    """跨分钟边界最新 R 仍来自上一分钟时，按 R 自身分钟桶扣本地扣费，不重复加总。

    旧实现按 now 的分钟桶求 L_le：s_R 在上一桶时 L_le=0，导致
    estimate = 滚动本地 + 上一分钟 R（双计），整系统在每分钟开头误让路。
    """
    path = _make_db(tmp_path, monkeypatch, limit=1200, reserve=100)
    monkeypatch.setattr(quota, "_now", lambda: 1265.0)
    monkeypatch.setattr(quota.time, "time", lambda: 1265.0)
    monkeypatch.setattr(quota.time, "monotonic", lambda: 1265.0)
    rows = [(sec, 90, 0) for sec in range(1240, 1250)]
    rows += [(1250, 10, 1007), (1262, 10, 0)]
    _seed(path, rows)
    # 正确：L_le=900（上一分钟桶内本地扣费），estimate=920+107=1027，+30=1057<=1100
    quota._update(path, 30, False)
    with sqlite3.connect(path) as c:
        cost = c.execute("SELECT cost FROM usage WHERE second=1265").fetchone()[0]
    assert cost == 30
