#!/usr/bin/env python3
"""eToro, read only, for trader-broker. Standard library only.

eToro's connector for Claude reads the account and places nothing. This tool
turns what it returns into the files the rest of the pack already reads, so
trader-budget and trader-risk size and check against the real account:

  portfolio  get-my-portfolio-summary JSON  -> trader/portfolio.json
             (available cash, and one position per holding with its
             invested amount as the cost) and the holdings' current rates
             -> trader/prices.json.
  today      get-my-trading-history JSON (closed trades) and, optionally,
             get-my-positions-and-orders JSON (open positions)
             -> trader/state/etoro.json: today's trades and today's losses,
             which trader-risk adds to its daily limits.

    python3 etoro.py portfolio summary.json --write
    python3 etoro.py today history.json --positions positions.json --write

Save the connector's answer to a file first (Claude does this), then run the
tool on it. Amounts must be in USD, like the rest of the pack: an account in
another currency is refused, never converted. Dates are New York dates;
--now "2026-12-07 15:00" pins the clock.
"""

import argparse
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ticket import parse_now, to_eastern, read_json, write_json, TicketError  # noqa: E402

PLACEHOLDER = 0.01  # a stop/take-profit rate at or under this is eToro's "not set"


class EtoroError(Exception):
    pass


def _f(x):
    try:
        return None if x is None or isinstance(x, bool) else float(x)
    except (TypeError, ValueError):
        return None


def money(x):
    x = float(x)
    return "%s$%s" % ("-" if x < 0 else "", "{:,.2f}".format(abs(x)))


def _check_answer(doc, what):
    if not isinstance(doc, dict):
        raise EtoroError("%s is not an eToro connector answer (expected a JSON object)" % what)
    if doc.get("error"):
        raise EtoroError("%s carries an error from eToro: %s" % (what, doc["error"]))
    code = doc.get("statusCode")
    if code not in (None, 200):
        raise EtoroError("%s has statusCode %s: eToro could not be read. Nothing is assumed; "
                         "ask the connector again" % (what, code))


def _check_currency(doc, what):
    cur = str(doc.get("accountCurrency") or "USD").upper()
    if cur != "USD":
        raise EtoroError("%s is in %s; this pack counts in USD and does not convert. "
                         "Not imported" % (what, cur))


def _et_date(text):
    """eToro time (UTC, with or without Z) -> New York date as YYYY-MM-DD, or None."""
    if not text:
        return None
    t = str(text).strip().replace("Z", "")
    try:
        dt = datetime.datetime.fromisoformat(t[:26])
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = (dt - dt.utcoffset()).replace(tzinfo=None)
    return to_eastern(dt).date().isoformat()


def _real_rate(x):
    v = _f(x)
    return v if v is not None and v > PLACEHOLDER else None


# ---------------------------------------------------------------- portfolio

def portfolio_from_summary(doc, now):
    """get-my-portfolio-summary -> (portfolio, prices, warnings)."""
    _check_answer(doc, "the portfolio summary")
    _check_currency(doc, "the portfolio summary")
    totals = doc.get("totals") or {}
    cash = _f(totals.get("availableCash"))
    if cash is None:
        raise EtoroError("the portfolio summary has no totals.availableCash: read it again with the "
                         "default arguments (not limit 0)")
    page = doc.get("page") or {}
    if page.get("complete") is False:
        raise EtoroError("the portfolio summary is one page of several (page.complete is false): "
                         "read it again without limit so every holding comes back")
    as_of = doc.get("timestamp") or page.get("asOf")
    day = _et_date(as_of) or to_eastern(now).date().isoformat()
    positions, prices, detail, warnings = [], {}, {}, []
    for h in doc.get("holdings") or []:
        m = h.get("market") or {}
        sym = str(m.get("symbol") or "").upper()
        units = _f(h.get("units"))
        if not sym or units is None:
            continue
        invested = _f(h.get("invested")) or 0.0
        lev = _f(h.get("avgLeverage")) or 1.0
        if h.get("hasLongAndShort"):
            warnings.append("%s holds both long and short positions: imported as %s units; check it in eToro"
                            % (sym, units))
        if lev > 1:
            warnings.append("%s is leveraged x%g: the cost is the %s margin, the exposure is %s"
                            % (sym, lev, money(invested), money(_f(h.get("exposure")) or 0)))
        positions.append({"ticker": sym, "shares": round(units, 6),
                          "lots": [{"id": "%s-etoro" % sym, "date": day, "shares": round(units, 6),
                                    "cost": round(invested, 2)}],
                          "etoro": {"instrumentId": m.get("instrumentId"), "leverage": lev,
                                    "avg_open_rate": _f(h.get("avgOpenRate"))}})
        rate = _f(h.get("currentRate"))
        if rate:
            prices[sym] = rate
            detail[sym] = {"source": "etoro", "time": as_of}
    if (_f(totals.get("frozenCash")) or 0) > 0:
        warnings.append("%s of cash is frozen (pending orders): not counted as available"
                        % money(totals["frozenCash"]))
    pf = {"cash": round(cash, 2), "positions": positions,
          "source": {"broker": "etoro", "account": doc.get("account", "real"), "currency": "USD",
                     "as_of": as_of, "total_value": _f(totals.get("totalValue"))}}
    pdoc = {"as_of": as_of, "prices": prices, "detail": detail}
    return pf, pdoc, warnings


def cmd_portfolio(a):
    now = parse_now(a.now)
    doc = read_json(a.summary, "eToro portfolio summary")
    pf, pdoc, warnings = portfolio_from_summary(doc, now)
    lines = ["eToro %s account, as of %s: available cash %s, %d holding(s)."
             % (pf["source"]["account"], pf["source"]["as_of"], money(pf["cash"]), len(pf["positions"]))]
    for p in pf["positions"]:
        lines.append("  %-8s %s units, cost %s" % (p["ticker"], p["shares"], money(p["lots"][0]["cost"])))
    lines += ["  note: %s" % w for w in warnings]
    if a.write:
        write_json(a.portfolio, pf)
        prev = read_json(a.prices, "prices", required=False)
        if isinstance(prev, dict) and isinstance(prev.get("prices"), dict):
            merged = dict(prev)
            merged["prices"] = dict(prev["prices"], **pdoc["prices"])
            merged["detail"] = dict(prev.get("detail") or {}, **pdoc["detail"])
            pdoc = merged
        write_json(a.prices, pdoc)
        lines.append("Wrote %s and %s." % (a.portfolio, a.prices))
    print("\n".join(lines))
    return 0


# ---------------------------------------------------------------- today

def today_from_answers(history, positions, cfg, today):
    """Closed trades + open positions -> today's trades and losses."""
    _check_answer(history, "the trading history")
    trades, warnings = [], []
    realized_loss = realized = 0.0
    for t in history.get("trades") or []:
        sym = str((t.get("market") or {}).get("symbol") or "").upper()
        opened, closed = _et_date(t.get("openTime")), _et_date(t.get("closeTime"))
        if closed != today and opened != today:
            continue
        net = (_f(t.get("netProfit")) or 0.0) - (_f(t.get("fees")) or 0.0)
        if closed == today:
            realized += net
            if net < 0:
                realized_loss += -net
        trades.append({"symbol": sym, "status": "closed", "opened": opened, "closed": closed,
                       "direction": t.get("direction"), "leverage": _f(t.get("leverage")),
                       "net": round(net, 2), "position_id": t.get("positionId")})
    if history.get("hasMore") and trades:
        warnings.append("the trading history has more pages: read the next page too, or today's count "
                        "may be short")
    at_risk = 0.0
    if positions is not None:
        _check_answer(positions, "the open positions")
        _check_currency(positions, "the open positions")
        rows = list(((positions.get("direct") or {}).get("positions")) or [])
        for mirror in positions.get("mirrors") or []:
            rows += list(mirror.get("positions") or [])
        for p in rows:
            if _et_date(p.get("openTime")) != today:
                continue
            sym = str((p.get("market") or {}).get("symbol") or "").upper()
            units, rate = _f(p.get("units")) or 0.0, _f(p.get("openRate"))
            stop = _real_rate(p.get("stopLossRate"))
            long = str(p.get("direction") or "long").lower() != "short"
            max_loss = None
            if stop and rate:
                per = (rate - stop) if long else (stop - rate)
                max_loss = round(max(per, 0) * units, 2)
                at_risk += max_loss
            else:
                warnings.append("%s opened today with no stop: its loss is not capped, so it is not counted "
                                "in the daily loss" % sym)
            trades.append({"symbol": sym, "status": "open", "opened": today, "closed": None,
                           "direction": p.get("direction"), "leverage": _f(p.get("leverage")),
                           "max_loss": max_loss, "position_id": p.get("positionId")})
    entries = sum(1 for t in trades if t["opened"] == today)
    loss_used = round(realized_loss + at_risk, 2)
    c = cfg or {}
    stops = []
    cap_t = int(c.get("max_trades_per_day") or 0)
    if cap_t and entries >= cap_t:
        stops.append("trades: %d opened today on eToro; your limit is %d a day" % (entries, cap_t))
    daily = _f(c.get("max_daily_loss_usd"))
    if daily and loss_used >= daily - 0.005:
        stops.append("daily loss: %s used today on eToro (losses taken %s + at risk on open stops %s); "
                     "your limit is %s" % (money(loss_used), money(realized_loss), money(at_risk), money(daily)))
    return {"broker": "etoro", "date": today, "entries": entries, "realized": round(realized, 2),
            "realized_loss": round(realized_loss, 2), "at_risk": round(at_risk, 2), "loss_used": loss_used,
            "trades": trades, "stop": stops, "warnings": warnings}


def cmd_today(a):
    now = parse_now(a.now)
    today = a.date or to_eastern(now).date().isoformat()
    history = read_json(a.history, "eToro trading history")
    positions = read_json(a.positions, "eToro open positions") if a.positions else None
    cfg = read_json(a.config, "config", required=False) or {}
    res = today_from_answers(history, positions, cfg, today)
    lines = ["eToro, %s (New York): %d trade(s) opened today, realized %s, losses taken %s, at risk on "
             "today's open stops %s." % (today, res["entries"], money(res["realized"]),
                                         money(res["realized_loss"]), money(res["at_risk"]))]
    for t in res["trades"]:
        tail = ("net %s" % money(t["net"])) if t["status"] == "closed" else (
            "open, max loss %s" % (money(t["max_loss"]) if t["max_loss"] is not None else "uncapped"))
        lines.append("  %-8s %-5s x%s  %s" % (t["symbol"], t["direction"] or "", _num(t["leverage"]), tail))
    lines += ["  note: %s" % w for w in res["warnings"]]
    lines.append("STOP for today: " + "; ".join(res["stop"]) if res["stop"] else
                 "OK: within your daily limits.")
    if a.write:
        write_json(a.out, res)
        lines.append("Wrote %s (trader-risk counts it)." % a.out)
    print("\n".join(lines))
    return 3 if res["stop"] else 0


def _num(x):
    return "?" if x is None else ("%g" % x)


def main(argv=None):
    ap = argparse.ArgumentParser(description="eToro, read only, for trader-broker.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("portfolio", help="portfolio summary -> trader/portfolio.json and trader/prices.json")
    p.add_argument("summary", help="the JSON answer of get-my-portfolio-summary")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--prices", default="trader/prices.json")
    p.add_argument("--write", action="store_true")
    p.add_argument("--now")
    p.set_defaults(fn=cmd_portfolio)
    p = sub.add_parser("today", help="today's trades and losses -> trader/state/etoro.json")
    p.add_argument("history", help="the JSON answer of get-my-trading-history")
    p.add_argument("--positions", help="the JSON answer of get-my-positions-and-orders")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--out", default="trader/state/etoro.json")
    p.add_argument("--date", help="YYYY-MM-DD (default: today in New York)")
    p.add_argument("--write", action="store_true")
    p.add_argument("--now")
    p.set_defaults(fn=cmd_today)
    a = ap.parse_args(argv)
    try:
        return a.fn(a)
    except (EtoroError, TicketError) as e:
        print("etoro.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
