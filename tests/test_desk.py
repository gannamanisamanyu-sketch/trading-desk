"""Offline unit tests for the deterministic parts of the desk."""
import math

import numpy as np
import pandas as pd
import pytest

from desk import options as O
from desk import paper, risk
from desk.analysis import market_regime, rsi
from desk.news import score, source_weight, tag


# ------------------------------------------------------------------ risk engine
def test_stock_sizing_respects_one_percent_rule():
    s = risk.size_stock(30_000, entry=100, stop=95, target=112)
    assert s.ok and s.quantity == 45            # floor(300 / 5) = 60, but 15% cap = 45 shares
    assert s.binding_limit == "15% max position"
    s2 = risk.size_stock(30_000, entry=100, stop=90, target=125)
    assert s2.quantity == 30 and s2.risk == pytest.approx(300)   # 1% rule binds
    assert s2.reward_risk == pytest.approx(2.5)


def test_stock_sizing_rejects_bad_stops_and_full_book():
    assert not risk.size_stock(30_000, 100, 101, 110, direction="LONG").ok
    assert risk.size_stock(30_000, 100, 101, 90, direction="SHORT").ok
    full = risk.size_stock(30_000, 100, 90, 125, open_risk=1_500)
    assert not full.ok and "5%" in full.binding_limit


def test_option_sizing_uses_full_premium_as_risk():
    s = risk.size_option(30_000, max_loss_per_contract=243, profit_at_target_per_contract=318)
    assert s.quantity == 1 and s.risk == 243
    too_big = risk.size_option(30_000, max_loss_per_contract=560, profit_at_target_per_contract=700)
    assert not too_big.ok and too_big.notes
    capped = risk.size_option(30_000, 100, 200, options_exposure=4_450)
    assert capped.quantity == 0                 # 15% options cap ($4,500) nearly used


def test_portfolio_check_flags_breaches():
    issues = risk.portfolio_check(30_000, [{"ticker": "X", "instrument": "stock", "risk": 400, "market_value": 6_000}])
    assert any("1% limit" in i for i in issues) and any("15% limit" in i for i in issues)


# ------------------------------------------------------------------ options math
def test_black_scholes_put_call_parity_and_iv_roundtrip():
    S, K, T, r, v = 100, 105, 0.5, 0.04, 0.3
    c, p = O.bs_price(S, K, T, r, v, True), O.bs_price(S, K, T, r, v, False)
    assert c - p == pytest.approx(S - K * math.exp(-r * T), abs=1e-9)
    assert O.implied_vol(c, S, K, T, r, True) == pytest.approx(v, abs=1e-6)
    g = O.bs_greeks(S, K, T, r, v, True)
    assert 0 < g["delta"] < 1 and g["gamma"] > 0 and g["theta"] < 0 and g["vega"] > 0
    assert O.implied_vol(0.0, S, K, T, r, True) is None   # below intrinsic / no price


def test_probability_beyond_is_half_at_the_forward_for_zero_vol_drift():
    assert O.prob_beyond(100, 100, 0.25, 0.2, True) == pytest.approx(0.48, abs=0.02)
    assert O.prob_beyond(100, 150, 0.1, 0.2, True) < 0.01


# ------------------------------------------------------------------ news tagging
def test_ambiguous_tickers_need_explicit_form():
    assert tag("RBI MPC hikes repo rate")["tickers"] == []
    assert tag("Visa rules tighten for students")["tickers"] == []
    assert tag("Nvidia (NVDA) jumps on AI demand")["tickers"] == ["NVDA"]
    assert "TGT" in tag("Target Corp shares slump")["tickers"]


def test_news_score_prefers_major_sources_and_fades_with_age():
    assert source_weight("Reuters") > source_weight("Some Blog") > source_weight("디지털투데이")
    fresh = score("Nvidia shares surge on earnings beat", ["earnings"], ["NVDA"], 1, "Reuters")
    old = score("Nvidia shares surge on earnings beat", ["earnings"], ["NVDA"], 40, "Reuters")
    assert fresh > old


# ------------------------------------------------------------------ regime
def _fake_data(trend: float, n: int = 300):
    idx = pd.bdate_range("2025-01-01", periods=n)
    rng = np.random.default_rng(0)
    cols = {t: 100 * np.exp(np.cumsum(trend + rng.normal(0, 0.008, n))) for t in ["SPY", "AAPL", "MSFT", "XOM"]}
    return {"close": pd.DataFrame(cols, index=idx)}


def test_regime_bull_vs_panic():
    assert market_regime(_fake_data(0.002), vix=13, vix3m=16)["regime"] in ("STRONG BULL", "BULL")
    assert market_regime(_fake_data(-0.002), vix=35, vix3m=28)["regime"] == "PANIC / RISK-OFF"


def test_rsi_bounds():
    x = pd.DataFrame({"a": np.linspace(1, 2, 60)})
    assert rsi(x).iloc[-1, 0] > 95


# ------------------------------------------------------------------ paper ledger
@pytest.fixture()
def tmp_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(paper, "LEDGER", tmp_path / "ledger.json")
    monkeypatch.setattr(paper, "EQUITY", tmp_path / "equity.csv")
    return tmp_path


def test_paper_add_close_and_stats(tmp_ledger):
    t = paper.add_trade("ABC", "stock", "LONG", 30, 100.0, 90.0, 125.0, "test", "none", "breakout", "BULL", "medium",
                        risk=300, expected_return=0.25)
    book = paper.load()
    assert paper.account(book)["cash"] == pytest.approx(27_000)
    paper.close_trade(book, book["trades"][0], 125.0, "target", "2026-10-20")
    paper.save(book)
    st = paper.statistics()
    assert st["closed_trades"] == 1 and st["win_rate"] == 1.0 and st["total_pnl"] == pytest.approx(750)
    assert book["trades"][0]["r_multiple"] == pytest.approx(2.5)


def test_paper_rejects_limit_breach(tmp_ledger):
    with pytest.raises(ValueError):
        paper.add_trade("BIG", "stock", "LONG", 100, 100.0, 90.0, 120.0, "too big", "", "x", "", "", risk=1_000,
                        expected_return=0.2)


def test_short_stock_pnl(tmp_ledger):
    paper.add_trade("SHRT", "stock", "SHORT", 20, 50.0, 55.0, 40.0, "t", "", "breakdown", "", "", risk=100,
                    expected_return=0.2)
    book = paper.load()
    acct = paper.account(book, marks={1: 45.0})
    assert acct["unrealized_pnl"] == pytest.approx(100)    # (50 - 45) x 20
    paper.close_trade(book, book["trades"][0], 40.0, "target")
    assert book["trades"][0]["pnl"] == pytest.approx(200)


def _isolate(tmp_path, monkeypatch):
    """Point journal files at a temp dir so tests never touch the real memory."""
    from desk import learning, memory

    for name in ("PREDICTIONS", "EVENTS", "VERSIONS", "SIGNALS", "REGIME_LOG"):
        monkeypatch.setattr(memory, name, tmp_path / getattr(memory, name).name)
    monkeypatch.setattr(learning, "LEARNING", tmp_path / "learning.json")


def _bars(days, ticker, closes, highs=None, lows=None, opens=None):
    import pandas as pd

    idx = pd.bdate_range(days, periods=len(closes))
    f = lambda v: pd.DataFrame({ticker: v if v is not None else closes}, index=idx)
    return {"open": f(opens), "high": f(highs), "low": f(lows), "close": f(closes)}


def test_evidence_levels_never_conclude_on_small_samples():
    import pandas as pd
    from desk import learning

    small = learning.perf(pd.DataFrame({"r": [2.0] * 10, "ticker": ["A"] * 10}))
    assert small["evidence"].startswith("INSUFFICIENT")
    mid = learning.perf(pd.DataFrame({"r": [1.0, -0.5] * 15, "ticker": list("ABCDEFGHIJKLMNO") * 2}))
    assert mid["evidence"].startswith("PRELIMINARY")
    # 60 winners in ONE ticker and ONE regime: positive but not robust -> not "established positive"
    big = learning.perf(pd.DataFrame({"r": [1.0, 0.5, -0.4] * 20, "ticker": ["A"] * 60, "regime_trend": ["BULL"] * 60,
                                      "month": ["2026-10"] * 60}))
    assert big["evidence"].startswith("NOT PROVEN")
    assert not big["robust"]


def test_forward_test_stop_first_and_next_open_entry(tmp_path, monkeypatch):
    import pandas as pd
    from desk import learning, memory

    _isolate(tmp_path, monkeypatch)
    # signal logged after the open on day 0 -> enters at day 1 open (100); day 2 touches both stop and target -> stop first
    pd.DataFrame([{"date": "2026-01-05", "generated": "2026-01-05 15:00 ET", "session": "open", "ticker": "AAA", "direction": "LONG",
                   "setups": "breakout", "entry_ref": 99, "stop": 95, "target": 110, "reward_risk": 2, "score": 1,
                   "regime_rule": "BULL", "system_version": "1.0"}]).to_csv(memory.SIGNALS, index=False)
    P = _bars("2026-01-05", "AAA", [99, 101, 100, 100], highs=[99, 102, 111, 101], lows=[98, 99, 94, 99], opens=[99, 100, 101, 100])
    ft = learning.forward_test(P)
    row = ft.iloc[0]
    assert row["status"] == "resolved" and row["exit_reason"] == "stop"
    assert row["entry"] == 100 and abs(row["r"] - (-1.0)) < 1e-9


def test_prediction_scoring_uses_anchored_price(tmp_path, monkeypatch):
    from desk import learning, memory

    _isolate(tmp_path, monkeypatch)
    memory.save_predictions([{"id": 1, "created": "2026-01-05 10:00", "ticker": "AAA", "direction": "UP", "due": "2026-01-07",
                              "start_price": 100.0, "benchmark": None, "bench_start": None, "magnitude": 0.05,
                              "confidence": "high", "status": "pending"}])
    P = _bars("2026-01-05", "AAA", [101, 102, 103, 104])
    p = learning.score_predictions(P)[0]
    assert p["status"] == "scored" and p["correct"] and abs(p["actual_return"] - 0.03) < 1e-9
    assert p["magnitude_met"] is False


def test_version_check_flags_undocumented_change(tmp_path, monkeypatch):
    from desk import memory

    _isolate(tmp_path, monkeypatch)
    snap = memory.param_snapshot()
    memory._save(memory.VERSIONS, [{"version": memory.current_version(), "params": snap}])
    assert memory.version_check()["ok"]
    changed = {**snap, "risk": {**snap["risk"], "max_risk_per_trade": 0.02}}
    memory._save(memory.VERSIONS, [{"version": memory.current_version(), "params": changed}])
    r = memory.version_check()
    assert not r["ok"] and any("max_risk_per_trade" in d for d in r["diffs"])


def test_obsidian_sync_preserves_manual_notes(tmp_path, monkeypatch):
    from desk import obsidian

    folder = tmp_path / "Trading"
    monkeypatch.setenv("TRADING_DESK_VAULT", str(folder))
    first = obsidian.sync(quiet=True)
    assert (folder / "Trading Dashboard.md").exists() and (folder / "00 - System" / "Trading Constitution.md").exists()
    dash = folder / "Trading Dashboard.md"
    dash.write_text(dash.read_text() + "\n- my own note\n")
    pipe = folder / "09 - Strategy Research" / "Improvement Pipeline.md"
    pipe.write_text(pipe.read_text() + "\n- my observation\n")
    obsidian.sync(quiet=True)
    assert "my own note" in dash.read_text() and dash.read_text().count(obsidian.START) == 1
    assert "my observation" in pipe.read_text()
    assert first["changed"]


def test_independent_signals_drop_overlaps():
    import pandas as pd
    from desk import learning

    df = pd.DataFrame([
        {"date": "2026-01-05", "ticker": "AAA", "direction": "LONG", "status": "resolved", "exit_date": "2026-01-09"},
        {"date": "2026-01-06", "ticker": "AAA", "direction": "LONG", "status": "resolved", "exit_date": "2026-01-09"},  # overlap
        {"date": "2026-01-12", "ticker": "AAA", "direction": "LONG", "status": "resolved", "exit_date": "2026-01-15"},  # new
        {"date": "2026-01-06", "ticker": "BBB", "direction": "LONG", "status": "resolved", "exit_date": "2026-01-08"},
    ])
    assert list(learning.independent(df)) == [True, False, True, True]


def test_rejection_is_simulated_like_everything_else(tmp_path, monkeypatch):
    from desk import intelligence, learning, memory

    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(memory, "REJECTIONS", tmp_path / "rejections.json")
    memory._save(memory.REJECTIONS, [{"id": 1, "decided": "2026-01-05 15:00", "ticker": "AAA", "direction": "LONG",
                                      "instrument": "stock", "entry": 100, "stop": 95, "target": 110, "quantity": 10,
                                      "risk_usd": 50.0, "reason": "Weak catalyst"}])
    learning._ARR.clear()
    P = _bars("2026-01-05", "AAA", [100, 104, 111, 111], highs=[100, 105, 112, 112], lows=[99, 99, 103, 110],
              opens=[100, 100, 104, 111])
    rj = intelligence.rejection_outcomes(P)
    r = rj.iloc[0]
    assert r["status"] == "resolved" and r["sim_exit_reason"] == "target"
    assert abs(r["hypothetical_r"] - 2.0) < 1e-9 and abs(r["hypothetical_pnl"] - 100.0) < 1e-9
    assert "judge the PROCESS" in r["outcome_note"]


def test_calibration_flags_overconfidence():
    from desk import intelligence

    ps = [{"status": "scored", "confidence_pct": 90, "correct": i < 4} for i in range(20)]   # 20% hit at 90%
    cal = intelligence.calibration(ps)
    b = next(x for x in cal["buckets"] if x["bucket"].startswith("90"))
    assert b["n"] == 20 and b["flag"].startswith("OVERCONFIDENT")


def test_scorecard_weights_and_gate(tmp_path, monkeypatch):
    from desk import memory

    monkeypatch.setattr(memory, "SCORECARDS", tmp_path / "scorecards.json")
    base = {f: 8 for f in memory.SCORE_FACTORS}
    c = memory.add_scorecard("AAA", "LONG", "Breakout", base)
    assert c["overall"] == 8 and not c["gated_by"]
    c2 = memory.add_scorecard("AAA", "LONG", "Breakout", {**base, "risk_reward": 2})
    assert c2["gated_by"] == ["risk_reward"] and c2["overall"] <= 4


def test_experiment_filters_and_suggestion():
    import pandas as pd
    from desk import intelligence

    df = pd.DataFrame({"r": [1.0, -1.0] * 10 + [2.0, 1.5] * 10, "setup_list": [["a"]] * 20 + [["b"]] * 20,
                       "risk": ["Mixed"] * 20 + ["Risk-On"] * 20})
    assert len(intelligence._filter(df, "setup_list=b;risk=Risk-On")) == 20
    assert len(intelligence._filter(df, "risk!=Risk-On")) == 20


# ------------------------------------------------------------------ pending entries (auto-executor)
def _pending_env(tmp_path, monkeypatch, prices):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from desk import memory, pending

    monkeypatch.setattr(paper, "LEDGER", tmp_path / "ledger.json")
    monkeypatch.setattr(paper, "EQUITY", tmp_path / "equity.csv")
    monkeypatch.setattr(pending, "PENDING", tmp_path / "pending.json")
    monkeypatch.setattr(memory, "regime_tags", lambda *a, **k: {})
    monkeypatch.setattr(memory, "current_version", lambda: "1.1")
    now = datetime(2026, 12, 7, 10, 5, tzinfo=ZoneInfo("America/New_York"))   # a Monday
    bar = pd.Timestamp(now) - pd.Timedelta(minutes=1)
    monkeypatch.setattr(pending, "_intraday", lambda t: (*prices[t], bar))
    return pending, now


def _add(pending, **kw):
    base = dict(ticker="AAA", direction="LONG", entry=100, stop=95, target=115, shares=40, trigger_min=100,
                trigger_max=102, valid_from="2026-12-07", expires="2026-12-08", setup="pullback", reason="r",
                catalyst="c", spy_gate=700)
    base.update(kw)
    return pending.add(**base)


def test_pending_fills_at_live_price_and_respects_risk_engine(tmp_path, monkeypatch):
    pending, now = _pending_env(tmp_path, monkeypatch, {"AAA": (101.0, 100.5), "SPY": (710.0, 709.0)})
    _add(pending)
    out = pending.check(now=now)
    assert "FILLED" in out[0]
    t = paper.load()["trades"][0]
    assert t["entry_price"] == 101.0 and t["stop"] == 95 and t["target"] == 115
    assert t["quantity"] == 40                      # planned cap (risk engine would allow 44 by the 15% cap)
    assert t["risk"] <= 300 + 1e-9 and t["pending_id"] == 1
    assert pending.load()[0]["status"] == "filled"
    assert "no pending entries" in pending.check(now=now)[0]    # never fills twice


def test_pending_does_not_fill_on_failed_gate_vwap_chase_or_rr(tmp_path, monkeypatch):
    pending, now = _pending_env(tmp_path, monkeypatch, {"AAA": (101.0, 101.5), "SPY": (690.0, 700.0),
                                                        "BBB": (106.0, 105.0)})
    _add(pending)                                                          # below VWAP and SPY under gate
    _add(pending, ticker="BBB", trigger_min=105, trigger_max=107, target=114, stop=101)     # in range, but R:R 8/5 = 1.6 < 2
    out = pending.check(now=now)
    assert "VWAP" in out[0] and "SPY" in out[0]
    assert "reward/risk" in out[1]
    assert paper.load()["trades"] == [] and all(p["status"] == "pending" for p in pending.load())


def test_pending_waits_until_10_and_expires(tmp_path, monkeypatch):
    pending, now = _pending_env(tmp_path, monkeypatch, {"AAA": (101.0, 100.5), "SPY": (710.0, 709.0)})
    _add(pending)
    assert "before 10:00" in pending.check(now=now.replace(hour=9, minute=40))[0]
    assert "EXPIRED" in pending.check(now=now.replace(day=9))[0]
    assert pending.load()[0]["status"] == "expired" and paper.load()["trades"] == []


def test_pending_dry_run_records_nothing(tmp_path, monkeypatch):
    pending, now = _pending_env(tmp_path, monkeypatch, {"AAA": (101.0, 100.5), "SPY": (710.0, 709.0)})
    _add(pending)
    assert "WOULD FILL" in pending.check(dry_run=True, now=now)[0]
    assert paper.load()["trades"] == [] and pending.load()[0]["checks"] == []
