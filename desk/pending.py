"""Pending paper entries: planned trades that are recorded automatically once their trigger holds.

PAPER TRADING ONLY. This never places an order anywhere; it writes to journal/ledger.json like `paper add-stock`.

Why it exists: planned entries kept going unexecuted because nothing checked them after the open
(errors E1, E3, E5, E6). A pending entry is written the evening before with exact, checkable rules:

  * valid_from / expires    trading dates the entry may fire on (it expires after `expires`)
  * not_before_et           earliest ET time to check (default 10:00, after the opening noise)
  * trigger_min/trigger_max LONG: price must be in [trigger_min, trigger_max] (max = no-chase cap);
                            SHORT: price must be in [trigger_min, trigger_max] as well (min = no-chase floor)
  * vwap                    LONG: price >= today's VWAP; SHORT: price <= VWAP
  * spy_gate                LONG: SPY >= spy_gate; SHORT: SPY <= spy_gate (optional)

At fill time the stop and target stay as planned, the entry is the live (delayed) price with its timestamp,
reward/risk is recomputed at that price and must still meet screening.min_reward_risk, and the risk engine sizes
the trade (never above the planned share count). Every check is logged on the entry, filled or not.
Nothing is ever backfilled: a check only uses prices from the moment it runs.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple

import pandas as pd

from desk.common import JOURNAL, config, market_session, now_ny, stamp

PENDING = JOURNAL / "pending.json"
MAX_BAR_AGE_MIN = 20


def load() -> List[Dict]:
    return json.loads(PENDING.read_text()) if PENDING.exists() else []


def save(items: List[Dict]) -> None:
    JOURNAL.mkdir(parents=True, exist_ok=True)
    tmp = PENDING.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, indent=2, default=str))
    tmp.replace(PENDING)


def add(ticker: str, direction: str, entry: float, stop: float, target: float, shares: int,
        trigger_min: float, trigger_max: float, valid_from: str, expires: str, setup: str, reason: str,
        catalyst: str, confidence: str = "low", vwap: bool = True, spy_gate: Optional[float] = None,
        not_before_et: str = "10:00", strategy: str = "", catalyst_category: str = "", horizon_days: Optional[int] = None,
        scorecard: Optional[int] = None, prediction_ids: str = "", regime: str = "", notes: str = "") -> Dict:
    direction = direction.upper()
    if direction not in ("LONG", "SHORT"):
        raise ValueError("direction must be LONG or SHORT")
    if direction == "LONG" and not (stop < trigger_min <= trigger_max < target):
        raise ValueError("LONG needs stop < trigger_min <= trigger_max < target")
    if direction == "SHORT" and not (target < trigger_min <= trigger_max < stop):
        raise ValueError("SHORT needs target < trigger_min <= trigger_max < stop")
    if date.fromisoformat(expires) < date.fromisoformat(valid_from):
        raise ValueError("expires is before valid_from")
    items = load()
    rec = {"id": max([x["id"] for x in items], default=0) + 1, "created": now_ny().strftime("%Y-%m-%d %H:%M"),
           "ticker": ticker.upper(), "direction": direction, "plan_entry": entry, "stop": stop, "target": target,
           "max_shares": int(shares), "trigger_min": trigger_min, "trigger_max": trigger_max, "vwap": bool(vwap),
           "spy_gate": spy_gate, "not_before_et": not_before_et, "valid_from": valid_from, "expires": expires,
           "setup": setup, "strategy": strategy, "catalyst_category": catalyst_category, "horizon_days": horizon_days,
           "scorecard": scorecard, "prediction_ids": prediction_ids, "regime": regime, "reason": reason,
           "catalyst": catalyst, "confidence": confidence, "notes": notes, "status": "pending", "checks": []}
    items.append(rec)
    save(items)
    return rec


def cancel(pid: int, reason: str) -> Dict:
    items = load()
    p = next(x for x in items if x["id"] == pid)
    if p["status"] != "pending":
        raise ValueError(f"entry {pid} is already {p['status']}")
    p.update({"status": "cancelled", "closed_note": reason, "closed_at": now_ny().strftime("%Y-%m-%d %H:%M")})
    save(items)
    return p


def _intraday(ticker: str) -> Tuple[Optional[float], Optional[float], Optional[pd.Timestamp]]:
    """Last price, today's VWAP and the last bar time from today's regular-session 1-minute bars."""
    import yfinance as yf

    h = yf.Ticker(ticker).history(period="1d", interval="1m", prepost=False)
    if h.empty:
        return None, None, None
    h = h.tz_convert("America/New_York")
    h = h[h.index.date == now_ny().date()]
    h = h[h["Volume"] > 0]
    if h.empty:
        return None, None, None
    typical = (h["High"] + h["Low"] + h["Close"]) / 3
    vwap = float((typical * h["Volume"]).sum() / h["Volume"].sum())
    return float(h["Close"].iloc[-1]), vwap, h.index[-1]


def _evaluate(p: Dict, px: float, vwap: float, spy: Optional[float]) -> List[str]:
    """Return the list of failed conditions (empty = trigger holds)."""
    fails = []
    long = p["direction"] == "LONG"
    if not p["trigger_min"] <= px <= p["trigger_max"]:
        fails.append(f"price {px:.2f} outside trigger [{p['trigger_min']}, {p['trigger_max']}]")
    if p.get("vwap") and (px < vwap if long else px > vwap):
        fails.append(f"price {px:.2f} {'below' if long else 'above'} VWAP {vwap:.2f}")
    if p.get("spy_gate") is not None:
        if spy is None:
            fails.append("SPY price unavailable for the gate")
        elif long and spy < p["spy_gate"] or not long and spy > p["spy_gate"]:
            fails.append(f"SPY {spy:.2f} fails gate {p['spy_gate']}")
    return fails


def check(dry_run: bool = False, now: Optional[datetime] = None) -> List[str]:
    """Check every pending entry once. Fills are recorded in the paper ledger unless dry_run."""
    from desk import memory, paper, risk

    now = now or now_ny()
    today = now.date()
    items = load()
    out: List[str] = []
    session = market_session(now)
    for p in items:
        if p["status"] != "pending":
            continue
        if today > date.fromisoformat(p["expires"]):
            p.update({"status": "expired", "closed_at": now.strftime("%Y-%m-%d %H:%M"),
                      "closed_note": "trigger never held before expiry"})
            out.append(f"#{p['id']} {p['ticker']}: EXPIRED (never triggered)")
    pend = [p for p in items if p["status"] == "pending" and date.fromisoformat(p["valid_from"]) <= today]
    if not pend:
        if not dry_run:
            save(items)
        return out + ["no pending entries are active today"]
    if session != "open":
        if not dry_run:
            save(items)
        return out + [f"market session is '{session}': nothing checked (entries stay pending)"]

    spy_px, _, spy_t = _intraday("SPY")
    min_rr = config()["screening"]["min_reward_risk"]
    for p in pend:
        hh, mm = map(int, p.get("not_before_et", "10:00").split(":"))
        if now.hour * 60 + now.minute < hh * 60 + mm:
            out.append(f"#{p['id']} {p['ticker']}: before {p['not_before_et']} ET, not checked")
            continue
        px, vwap, t = _intraday(p["ticker"])
        log = {"time": now.strftime("%Y-%m-%d %H:%M"), "price": px, "vwap": vwap, "spy": spy_px,
               "bar_time": stamp(t.to_pydatetime()) if t is not None else None}
        if px is None or (now - t.to_pydatetime()).total_seconds() / 60 > MAX_BAR_AGE_MIN:
            log["result"] = "skipped: no fresh intraday price"
            p["checks"].append(log)
            out.append(f"#{p['id']} {p['ticker']}: {log['result']}")
            continue
        fails = _evaluate(p, px, vwap, spy_px)
        rr = abs(p["target"] - px) / abs(px - p["stop"])
        if rr + 1e-9 < min_rr:
            fails.append(f"reward/risk {rr:.2f} at {px:.2f} is below {min_rr}")
        if fails:
            log["result"] = "not triggered: " + "; ".join(fails)
            p["checks"].append(log)
            out.append(f"#{p['id']} {p['ticker']}: {log['result']}")
            continue
        acct = paper.account(paper.load())
        sz = risk.size_stock(acct["equity"], px, p["stop"], p["target"], acct["open_risk"], p["direction"])
        qty = min(sz.quantity, p["max_shares"])
        if qty <= 0:
            log["result"] = "not filled: risk engine allows 0 shares (" + sz.binding_limit + ")"
            p["checks"].append(log)
            out.append(f"#{p['id']} {p['ticker']}: {log['result']}")
            continue
        if dry_run:
            log["result"] = f"WOULD FILL {qty} @ {px:.2f} (dry run, nothing recorded)"
            out.append(f"#{p['id']} {p['ticker']}: {log['result']}")
            continue  # dry runs leave no trace on the entry
        extra = {"strategies": [memory.check_choice(p.get("strategy"), memory.STRATEGIES, "strategy")
                                or memory.SETUP_TO_STRATEGY.get(p["setup"], "Catalyst")],
                 "catalyst_category": memory.check_choice(p.get("catalyst_category"), memory.CATALYSTS, "catalyst category"),
                 "horizon_days": p.get("horizon_days"), "system_version": memory.current_version(),
                 **memory.regime_tags(p.get("regime", "")), "scorecard_id": p.get("scorecard"), "event_ids": [],
                 "prediction_ids": [int(x) for x in str(p.get("prediction_ids") or "").split(",") if x.strip()],
                 "pending_id": p["id"], "price_time": log["bar_time"], "fill_source": "pending check (Yahoo 1m bar, delayed)"}
        tr = paper.add_trade(p["ticker"], "stock", p["direction"], qty, round(px, 2), p["stop"], p["target"],
                             p["reason"], p["catalyst"], p["setup"], p.get("regime", ""), p.get("confidence", "low"),
                             qty * abs(px - p["stop"]), abs(p["target"] - px) / px,
                             notes=f"Auto-recorded from pending entry #{p['id']} at {log['bar_time']}", extra=extra)
        log["result"] = f"FILLED {qty} @ {px:.2f} → paper trade #{tr['id']}"
        p["checks"].append(log)
        p.update({"status": "filled", "trade_id": tr["id"], "closed_at": now.strftime("%Y-%m-%d %H:%M")})
        out.append(f"#{p['id']} {p['ticker']}: {log['result']} (R:R {rr:.2f}, risk ${tr['risk']:,.0f})")
    if not dry_run:
        save(items)
    return out
