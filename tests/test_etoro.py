import datetime
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT, FIX

etoro = load("trader-broker", "etoro")
check = load("trader-risk", "check")

D = os.path.join(FIX, "trader-broker")
SUMMARY = os.path.join(D, "etoro-summary.json")
HISTORY = os.path.join(D, "etoro-history.json")
POSITIONS = os.path.join(D, "etoro-positions.json")
CFG_PATH = os.path.join(ROOT, "trader-budget", "config.example.json")
ORDERS_PATH = os.path.join(FIX, "trader-risk", "orders-tsla.json")
TODAY = "2026-12-07"


def js(path):
    with open(path) as fh:
        return json.load(fh)


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = etoro.main(argv)
    return code, out.getvalue(), err.getvalue()


class Portfolio(unittest.TestCase):
    def test_summary_to_portfolio(self):
        pf, pdoc, warns = etoro.portfolio_from_summary(js(SUMMARY), datetime.datetime(2026, 12, 7, 15, 30))
        self.assertEqual(pf["cash"], 3700.0)
        self.assertEqual([p["ticker"] for p in pf["positions"]], ["TSLA", "NSDQ100"])
        tsla = pf["positions"][0]
        self.assertEqual(tsla["shares"], 4.0)
        self.assertEqual(tsla["lots"], [{"id": "TSLA-etoro", "date": TODAY, "shares": 4.0, "cost": 1456.0}])
        self.assertEqual(pdoc["prices"]["TSLA"], 367.125)
        self.assertEqual(pdoc["detail"]["TSLA"]["source"], "etoro")
        self.assertTrue(any("NSDQ100 is leveraged x20" in w for w in warns))

    def test_risk_reads_the_imported_portfolio(self):
        pf, pdoc, _ = etoro.portfolio_from_summary(js(SUMMARY), datetime.datetime(2026, 12, 7, 15, 30))
        acct, warns = check.account({}, pf, pdoc["prices"])
        self.assertEqual(acct["cash"], 3700.0)
        self.assertAlmostEqual(acct["values"]["TSLA"], 4 * 367.125)
        self.assertEqual(warns, [])

    def test_refuses_other_currency(self):
        doc = js(SUMMARY)
        doc["accountCurrency"] = "EUR"
        with self.assertRaisesRegex(etoro.EtoroError, "EUR"):
            etoro.portfolio_from_summary(doc, datetime.datetime(2026, 12, 7))

    def test_refuses_failed_read_and_partial_page(self):
        doc = js(SUMMARY)
        doc["statusCode"] = 502
        with self.assertRaisesRegex(etoro.EtoroError, "could not be read"):
            etoro.portfolio_from_summary(doc, datetime.datetime(2026, 12, 7))
        doc = js(SUMMARY)
        doc["page"]["complete"] = False
        with self.assertRaisesRegex(etoro.EtoroError, "one page of several"):
            etoro.portfolio_from_summary(doc, datetime.datetime(2026, 12, 7))

    def test_write_merges_prices(self):
        tmp = tempfile.mkdtemp()
        try:
            prices = os.path.join(tmp, "prices.json")
            with open(prices, "w") as fh:
                json.dump({"as_of": "x", "prices": {"AAPL": 200.0}, "detail": {}}, fh)
            pf = os.path.join(tmp, "portfolio.json")
            code, out, _ = run(["portfolio", SUMMARY, "--write", "--portfolio", pf, "--prices", prices])
            self.assertEqual(code, 0, out)
            self.assertEqual(js(pf)["cash"], 3700.0)
            self.assertEqual(set(js(prices)["prices"]), {"AAPL", "TSLA", "NSDQ100"})
        finally:
            shutil.rmtree(tmp)


class Today(unittest.TestCase):
    def test_counts_today_only(self):
        res = etoro.today_from_answers(js(HISTORY), js(POSITIONS), js(CFG_PATH), TODAY)
        self.assertEqual(res["entries"], 3)          # two closed today + one opened today, not NVDA or TTWO
        self.assertEqual(res["realized"], -9.52)     # -25 - 0.50 fees + 15.98
        self.assertEqual(res["realized_loss"], 25.5)  # wins never offset a loss
        self.assertEqual(res["at_risk"], 24.0)       # 4 x (364 - 358)
        self.assertEqual(res["loss_used"], 49.5)
        self.assertTrue(any(s.startswith("trades: 3 opened") for s in res["stop"]))

    def test_open_position_without_stop_is_flagged(self):
        pos = js(POSITIONS)
        pos["direct"]["positions"][0]["stopLossRate"] = 0.0001
        res = etoro.today_from_answers(js(HISTORY), pos, {}, TODAY)
        self.assertEqual(res["at_risk"], 0.0)
        self.assertTrue(any("no stop" in w for w in res["warnings"]))
        self.assertEqual(res["stop"], [])

    def test_cli_exit_codes(self):
        code, out, _ = run(["today", HISTORY, "--positions", POSITIONS, "--config", CFG_PATH, "--date", TODAY])
        self.assertEqual(code, 3)
        self.assertIn("STOP for today", out)
        code, out, _ = run(["today", HISTORY, "--config", CFG_PATH, "--date", "2026-12-04"])
        self.assertEqual(code, 0)
        self.assertIn("OK", out)


class RiskCountsEtoro(unittest.TestCase):
    def setUp(self):
        self.cfg = js(CFG_PATH)
        self.order = js(ORDERS_PATH)["orders"]
        self.now = check.parse_now("2026-10-19 10:15")

    def test_outside_trades_hit_the_trade_limit(self):
        base = check.check(self.order, self.cfg, None, {"TSLA": 364.18}, None, "2026-10-19", self.now)
        self.assertEqual(base["pass"], 1)
        outside = {"broker": "etoro", "date": "2026-10-19", "entries": 3, "loss_used": 10.0}
        res = check.check(self.order, self.cfg, None, {"TSLA": 364.18}, None, "2026-10-19", self.now,
                          outside=outside)
        self.assertEqual(res["block"], 1)
        self.assertTrue(any("trades" in r for r in res["results"][0]["reasons"]))

    def test_outside_loss_hits_the_daily_limit(self):
        outside = {"broker": "etoro", "date": "2026-10-19", "entries": 0, "loss_used": 120.0}
        res = check.check(self.order, self.cfg, None, {"TSLA": 364.18}, None, "2026-10-19", self.now,
                          outside=outside)
        self.assertEqual(res["block"], 1)
        self.assertTrue(any("daily loss" in r for r in res["results"][0]["reasons"]))

    def test_stale_outside_file_is_ignored(self):
        outside = {"broker": "etoro", "date": "2026-10-16", "entries": 9, "loss_used": 999.0}
        res = check.check(self.order, self.cfg, None, {"TSLA": 364.18}, None, "2026-10-19", self.now,
                          outside=outside)
        self.assertEqual(res["pass"], 1)
        self.assertTrue(any("not today" in w for w in res["warnings"]))


if __name__ == "__main__":
    unittest.main()
