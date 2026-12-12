#!/usr/bin/env python3
"""Fixture-based unit tests for TailWatch scoring / decision / memory logic.
No network. Run: python3 -m unittest test_agent -v   (or: python3 test_agent.py)
"""
import unittest

import agent


def holding(**over):
    h = {
        "address": "TokenAddr1111111111111111111111111111111",
        "symbol": "TAIL", "name": "Tail Token",
        "balance": 1_000_000.0, "price_usd": 0.01, "value_usd": 10_000.0,
        "change_24h": 5.0, "total_reserve_usd": 200_000.0,
        "is_core": False, "image_url": None, "gt_score": 70.0,
        "mint_authority": None, "freeze_authority": None,
        "holders_count": 5000, "pool_count": 2, "enriched": True,
        "oldest_pool_at": "2025-01-01T00:00:00Z",
        "top_pool": {
            "name": "TAIL / SOL", "reserve_usd": 200_000.0,
            "volume_1h": 5_000.0, "volume_24h": 100_000.0,
            "change_1h": 1.0, "change_6h": 3.0, "change_24h": 5.0,
            "created_at": "2025-01-01T00:00:00Z",
            "buys_24h": 100, "sells_24h": 90,
        },
    }
    h.update(over)
    return h


class TestHelpers(unittest.TestCase):
    def test_fnum(self):
        self.assertEqual(agent.fnum("1.5"), 1.5)
        self.assertEqual(agent.fnum(2), 2.0)
        self.assertIsNone(agent.fnum(None))
        self.assertIsNone(agent.fnum("abc"))
        self.assertIsNone(agent.fnum(float("inf")))

    def test_fmt(self):
        self.assertEqual(agent.fmt_usd(1_500_000), "$1.50M")
        self.assertEqual(agent.fmt_usd(None), "n/a")
        self.assertTrue(agent.fmt_price(0.00001234).startswith("$0.0000123"))
        self.assertEqual(agent.fmt_pct(-3.25), "-3.2%")
        self.assertEqual(agent.fmt_pct(None), "n/a")

    def test_slippage_estimate(self):
        # selling $10k into a $200k-reserve pool: 10000/(100000+10000) = 9.09%
        self.assertAlmostEqual(agent.est_exit_slippage(10_000, 200_000), 9.09, places=2)
        self.assertIsNone(agent.est_exit_slippage(10_000, None))
        self.assertIsNone(agent.est_exit_slippage(10_000, 0))


class TestScoring(unittest.TestCase):
    def test_healthy_position_scores_low(self):
        h = holding(value_usd=1_000.0)  # 0.5% of a $200k pool, old, calm
        score, factors = agent.score_holding(h, total_value=100_000.0)
        self.assertLess(score, 35)
        self.assertEqual(len(factors), 6)
        self.assertTrue(all(f["score"] is not None for f in factors))

    def test_trapped_position_scores_critical(self):
        # $30k position, $60k pool, 2h old, +300% day, 60% of wallet
        h = holding(value_usd=30_000.0, change_24h=300.0,
                    oldest_pool_at="2026-12-12T00:00:00Z",
                    top_pool={"name": "TAIL / SOL", "reserve_usd": 60_000.0,
                              "change_1h": 40.0, "change_24h": 300.0,
                              "created_at": "2026-12-12T00:00:00Z"})
        score, _ = agent.score_holding(h, total_value=50_000.0)
        self.assertGreaterEqual(score, 75)
        self.assertAlmostEqual(h["exit_ratio"], 0.5)
        self.assertGreater(h["est_slippage_pct"], 40)

    def test_missing_data_renormalizes_not_fabricates(self):
        h = holding(top_pool=None, enriched=False, gt_score=None,
                    oldest_pool_at=None, change_24h=None)
        score, factors = agent.score_holding(h, total_value=50_000.0)
        by_key = {f["key"]: f for f in factors}
        self.assertIsNone(by_key["exit"]["score"])
        self.assertIsNone(by_key["depth"]["score"])
        self.assertIsNone(by_key["age"]["score"])
        self.assertIsNone(by_key["safety"]["score"])
        # concentration still scored (20% of wallet) -> score exists, from real data only
        self.assertIsNotNone(score)

    def test_live_authorities_raise_safety_factor(self):
        h = holding(freeze_authority="SomeAuthority111111111111111111111111111")
        _, factors = agent.score_holding(h, total_value=100_000.0)
        safety = {f["key"]: f for f in factors}["safety"]
        self.assertGreaterEqual(safety["score"], 90)
        self.assertIn("freeze authority LIVE", safety["detail"])

    def test_core_asset_low_risk(self):
        h = holding(address="EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                    symbol="USDC", is_core=True, value_usd=40_000.0, top_pool=None)
        score, _ = agent.score_holding(h, total_value=50_000.0)
        self.assertLess(score, 35)


class TestDecisions(unittest.TestCase):
    def scored(self, h, total=100_000.0):
        score, _ = agent.score_holding(h, total)
        return score

    def test_hold(self):
        h = holding(value_usd=1_000.0)
        decision, reason = agent.decide(h, self.scored(h), {})
        self.assertEqual(decision, "HOLD")
        self.assertIn("risk", reason)

    def test_core_always_hold(self):
        h = holding(is_core=True, symbol="SOL", value_usd=90_000.0)
        decision, _ = agent.decide(h, 80.0, {"liquidity_pct": -50})
        self.assertEqual(decision, "HOLD")

    def test_liquidity_drain_escalates_to_exit(self):
        h = holding(value_usd=1_000.0)
        decision, reason = agent.decide(h, self.scored(h), {"liquidity_pct": -35.0})
        self.assertEqual(decision, "EXIT-ALERT")
        self.assertIn("drained 35%", reason)

    def test_liquidity_dip_trims(self):
        h = holding(value_usd=1_000.0)
        decision, _ = agent.decide(h, self.scored(h), {"liquidity_pct": -18.0})
        self.assertEqual(decision, "TRIM-ALERT")

    def test_price_crash_exits(self):
        h = holding(value_usd=1_000.0)
        decision, _ = agent.decide(h, self.scored(h), {"price_pct": -55.0})
        self.assertEqual(decision, "EXIT-ALERT")

    def test_critical_score_exits(self):
        h = holding(value_usd=30_000.0)
        agent.score_holding(h, 50_000.0)  # fills exit_ratio etc.
        decision, reason = agent.decide(h, 82.0, {})
        self.assertEqual(decision, "EXIT-ALERT")
        self.assertIn("82/100", reason)

    def test_unknown_score_watches(self):
        h = holding()
        decision, reason = agent.decide(h, None, {})
        self.assertEqual(decision, "WATCH")
        self.assertIn("insufficient data", reason)


class TestMemory(unittest.TestCase):
    def test_diff_detects_changes(self):
        prev = {"ts": "2026-12-12T00:00:00+00:00", "wallet": "W",
                "holdings": [{"address": "A", "symbol": "TAIL", "value_usd": 1000.0,
                              "price_usd": 0.02, "reserve_usd": 100_000.0,
                              "score": 40.0, "decision": "WATCH"}]}
        h = {"address": "A", "price_usd": 0.01, "value_usd": 500.0,
             "top_pool": {"reserve_usd": 60_000.0}}
        ch = agent.diff_vs_previous(h, prev)
        self.assertAlmostEqual(ch["price_pct"], -50.0)
        self.assertAlmostEqual(ch["liquidity_pct"], -40.0)
        self.assertEqual(ch["prev_decision"], "WATCH")

    def test_diff_new_position_and_first_run(self):
        self.assertEqual(agent.diff_vs_previous({"address": "X"}, None), {})
        prev = {"holdings": []}
        self.assertTrue(agent.diff_vs_previous({"address": "X"}, prev)["new_position"])


class TestSummary(unittest.TestCase):
    def test_summary_math(self):
        state = {"total_value": 100_000.0, "holdings": [
            {"symbol": "SOL", "is_core": True, "value_usd": 40_000.0,
             "score": 5.0, "decision": "HOLD", "exit_ratio": None},
            {"symbol": "TAIL", "is_core": False, "value_usd": 60_000.0,
             "score": 80.0, "decision": "EXIT-ALERT", "exit_ratio": 0.3,
             "est_slippage_pct": 37.5},
        ]}
        s = agent.summarize(state)
        self.assertAlmostEqual(s["tail_pct"], 60.0)
        self.assertAlmostEqual(s["high_risk_pct"], 60.0)
        self.assertEqual(s["biggest_exit_risk"]["symbol"], "TAIL")
        self.assertEqual(s["counts"]["EXIT-ALERT"], 1)
        self.assertEqual(len(s["alerts"]), 1)


class TestRendering(unittest.TestCase):
    def fake_state(self):
        h = holding(value_usd=30_000.0)
        h["score"], h["factors"] = agent.score_holding(h, 50_000.0)
        h["change"] = {}
        h["decision"], h["reason"] = agent.decide(h, h["score"], {})
        state = {"wallet": "DemoWallet1111111111111111111111111111111",
                 "fetched_at": "2026-12-12T05:00:00+00:00", "previous_ts": None,
                 "holdings": [h], "dust_count": 3, "dust_value": 12.0,
                 "unvalued_count": 0, "total_value": 50_000.0,
                 "trending": [{"name": "TAIL / SOL", "reserve_usd": 200_000.0,
                               "volume_24h": 100_000.0, "change_24h": 5.0}],
                 "errors": [], "api_total_holdings": 807, "returned_holdings": 50,
                 "api_calls": 7, "cache_hits": 2}
        state["summary"] = agent.summarize(state)
        return state

    def test_dashboard_complete(self):
        page = agent.render_dashboard(self.fake_state(), label="public demo wallet")
        self.assertIn("Data by Coingecko API", page)
        self.assertIn("not Coingecko fields", page)
        self.assertIn("TAIL", page)
        self.assertIn("Decision log", page)
        self.assertIn("807 tokens", page)
        self.assertTrue(page.rstrip().endswith("</html>"))
        self.assertGreater(len(page), 5000)

    def test_cli_report_complete(self):
        text = agent.render_cli(self.fake_state(), label="public demo wallet", color=False)
        self.assertIn("Data by Coingecko API", text)
        self.assertIn("PORTFOLIO", text)
        self.assertIn("Exit feasibility", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
