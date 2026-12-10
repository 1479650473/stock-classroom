# -*- coding: utf-8 -*-
"""工作台单元测试（unittest；环境无 pytest，避免改动 venv）。

覆盖：
  · 协议常量与口径函数（涨跌停按日期、费用、滑点、一字板、整手）
  · 引擎：手工核算验收案例、账户恒等式、公司行动、输入校验
  · 适配器：三者一致；as_of 前视拒绝
  · 编排：三入口一致、离线重放、幂等、force 新建、存储记录、僵尸恢复
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.workbench import acceptance, adapters, engine, panel, protocol as P  # noqa: E402
from backend.workbench import runner, storage, util  # noqa: E402
from backend.workbench.models import Bar, TargetPortfolio  # noqa: E402


class TestProtocol(unittest.TestCase):
    def test_limit_pct_by_date(self):
        # 创业板：2020-08-24 前 10%，之后 20%
        self.assertAlmostEqual(P.limit_pct("300003", 20200821), 0.10)
        self.assertAlmostEqual(P.limit_pct("300003", 20200824), 0.20)
        self.assertAlmostEqual(P.limit_pct("301001", 20240102), 0.20)
        # 科创板 20%
        self.assertAlmostEqual(P.limit_pct("688001", 20200102), 0.20)
        # 北交所：2021-11-15 起 30%；此前 92 开头精选层 30%；其它 10%
        self.assertAlmostEqual(P.limit_pct("920001", 20211115), 0.30)
        self.assertAlmostEqual(P.limit_pct("920001", 20210101), 0.30)
        self.assertAlmostEqual(P.limit_pct("830001", 20210101), 0.10)
        # 主板 ST：2023-04-10 前 5%，之后 10%
        self.assertAlmostEqual(P.limit_pct("600001", 20230407, is_st=True), 0.05)
        self.assertAlmostEqual(P.limit_pct("600001", 20230410, is_st=True), 0.10)
        self.assertAlmostEqual(P.limit_pct("600001", 20240102, is_st=False), 0.10)

    def test_fee_min_commission(self):
        # 30,000 元：佣金 4.80 < 5 → 取 5.00
        f = P.fee_components(30000.0, "buy")
        self.assertEqual(f["commission"], 5.00)
        self.assertEqual(f["transfer"], 0.30)
        self.assertEqual(f["stamp"], 0.0)
        # 大额：佣金按万1.6
        f2 = P.fee_components(1_000_000.0, "sell")
        self.assertEqual(f2["commission"], 160.0)
        self.assertEqual(f2["stamp"], 500.0)

    def test_slippage_separate_from_price(self):
        self.assertAlmostEqual(P.slippage_cash(30000.0, 5.0), 15.0)
        # 成交价不因滑点改变（只按 tick 取整）
        self.assertAlmostEqual(P.round_price(10.004), 10.00)
        self.assertAlmostEqual(P.round_price(10.005), 10.01)

    def test_one_word(self):
        self.assertTrue(P.is_one_word(11.99, 11.99, 10.90))
        self.assertFalse(P.is_one_word(11.99, 11.50, 10.90))   # 有振幅
        self.assertFalse(P.is_one_word(10.10, 10.10, 10.09))   # 涨幅 < 4.5%

    def test_affordable_lot(self):
        q = P.max_affordable_qty(100_000.0, 10.0, 5.0)
        self.assertEqual(q % P.LOT, 0)
        self.assertGreater(q, 0)
        self.assertLessEqual(q * 10.0 + P.fee_total("buy", q * 10.0, 5.0), 100_000.0 + 1e-6)


class TestEngineAcceptance(unittest.TestCase):
    def test_hand_computed_case(self):
        result = acceptance.run_fixture()
        chk = acceptance.check_hand_computed(result)
        self.assertTrue(chk["fills"]["ok"], chk["fills"]["diffs"])
        self.assertTrue(chk["rejects"]["ok"], chk["rejects"]["diffs"])
        self.assertTrue(chk["nav"]["ok"], chk["nav"]["diffs"])
        self.assertTrue(chk["final"]["ok"], chk["final"]["diffs"])
        self.assertTrue(chk["invariants"]["ok"], chk["invariants"]["detail"])

    def test_invariants_all_ok(self):
        inv = acceptance.run_fixture().invariants
        self.assertTrue(inv["all_ok"])
        self.assertAlmostEqual(inv["nav_identity"]["diff"], 0.0, places=8)

    def test_reject_reasons_are_enum(self):
        for r in acceptance.run_fixture().rejects:
            self.assertIn(r.reason, P.REJECT_REASONS)

    def test_weight_sum_validation(self):
        md = acceptance.market_data()
        bad = [TargetPortfolio(20240102, {"600001": 0.7, "300003": 0.7})]
        with self.assertRaises(engine.EngineError):
            engine.run(md, bad, 20240102, 20240117)

    def test_signal_date_must_be_in_calendar(self):
        md = acceptance.market_data()
        bad = [TargetPortfolio(20240107, {"600001": 1.0})]   # 周日，不在日历
        with self.assertRaises(engine.EngineError):
            engine.run(md, bad, 20240102, 20240117)

    def test_same_marketdata_reusable(self):
        """同一个 MarketData 连跑两次必须完全一致（诊断计数要重置）。"""
        md = acceptance.market_data()
        sched = acceptance.build_inputs().schedule
        r1 = engine.run(md, sched, 20240102, 20240117, run_id="a")
        r2 = engine.run(md, sched, 20240102, 20240117, run_id="b")
        self.assertEqual(runner.result_digest(r1), runner.result_digest(r2))


class TestCorporateActions(unittest.TestCase):
    def _mini(self):
        cal = [20240102, 20240103, 20240104]
        bars = [Bar("600001", 20240102, 10.0, 10.2, 9.9, 10.0),
                Bar("600001", 20240103, 10.0, 10.2, 9.9, 10.0),
                Bar("600001", 20240104, 10.0, 10.2, 9.9, 10.0)]
        return panel.PanelInputs(bars=bars, calendar=cal, universe=["600001"])

    def test_cash_dividend_and_bonus(self):
        inp = self._mini()
        md = inp.market_data()
        sched = [TargetPortfolio(20240102, {"600001": 0.5})]
        r0 = engine.run(md, sched, 20240102, 20240104, initial_cash=100_000.0,
                        corporate_actions=[])
        r1 = engine.run(md, sched, 20240102, 20240104, initial_cash=100_000.0,
                        corporate_actions=[{"code": "600001", "ex_date": 20240104,
                                            "dividend_per_share": 0.5,
                                            "per_share_bonus": 0.0,
                                            "allotment_ratio": 0.0}])
        self.assertGreater(r1.final_cash, r0.final_cash)
        self.assertGreater(r1.invariants["dividends"], 0.0)
        self.assertTrue(r1.invariants["all_ok"])

    def test_bonus_increases_shares(self):
        inp = self._mini()
        md = inp.market_data()
        sched = [TargetPortfolio(20240102, {"600001": 0.5})]
        r = engine.run(md, sched, 20240102, 20240104, initial_cash=100_000.0,
                       corporate_actions=[{"code": "600001", "ex_date": 20240104,
                                           "dividend_per_share": 0.0,
                                           "per_share_bonus": 0.5,
                                           "allotment_ratio": 0.0}])
        self.assertTrue(r.invariants["all_ok"])
        self.assertGreater(r.final_positions.get("600001", 0), 0)

    def test_allotment_rejected_as_unsupported(self):
        inp = self._mini()
        md = inp.market_data()
        sched = [TargetPortfolio(20240102, {"600001": 0.5})]
        r = engine.run(md, sched, 20240102, 20240104, initial_cash=100_000.0,
                       corporate_actions=[{"code": "600001", "ex_date": 20240104,
                                           "dividend_per_share": 0.0,
                                           "per_share_bonus": 0.0,
                                           "allotment_ratio": 0.3}])
        self.assertGreaterEqual(r.diagnostics["unsupported_corporate_action"], 1)

    def test_suspicious_units_rejected(self):
        inp = self._mini()
        md = inp.market_data()
        sched = [TargetPortfolio(20240102, {"600001": 0.5})]
        r = engine.run(md, sched, 20240102, 20240104, initial_cash=100_000.0,
                       corporate_actions=[{"code": "600001", "ex_date": 20240104,
                                           "dividend_per_share": 50.0,
                                           "per_share_bonus": 0.0,
                                           "allotment_ratio": 0.0}])
        self.assertGreaterEqual(r.diagnostics["unsupported_corporate_action"], 1)


class TestAdapters(unittest.TestCase):
    def test_three_adapters_identical(self):
        p = acceptance.check_adapter_parity()
        self.assertTrue(p["schedules_equal"])
        self.assertTrue(p["results_equal"])

    def test_stored_model_asof_lookahead_rejected(self):
        preds = {"weight_version": "m", "as_of": 20240201,
                 "scores": {20240102: {"600001": 1.0}}}
        with self.assertRaises(adapters.AdapterError):
            adapters.stored_model_adapter(preds)

    def test_rule_momentum_deterministic(self):
        md = acceptance.market_data()
        s1 = adapters.rule_adapter(md.by_code, [20240102], acceptance.UNIVERSE,
                                   rule="momentum", top_k=2)
        s2 = adapters.rule_adapter(md.by_code, [20240102], acceptance.UNIVERSE,
                                   rule="momentum", top_k=2)
        self.assertEqual(util.digest_obj([(t.signal_date, sorted(t.weights.items()))
                                          for t in s1]),
                         util.digest_obj([(t.signal_date, sorted(t.weights.items()))
                                          for t in s2]))


class TestRunner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb_test_")
        self.kw = {"db_path": os.path.join(self.tmp, "wb.db"),
                   "runs_root": os.path.join(self.tmp, "runs")}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _payload(self, force=True, strategy="fixture-v1"):
        fixture_dir = os.path.join(self.tmp, "fixture")
        os.makedirs(fixture_dir, exist_ok=True)
        panel.to_archive(acceptance.build_inputs(), fixture_dir)
        return {
            "kind": "backtest", "strategy_version": strategy,
            "start_date": acceptance.CAL[0], "end_date": acceptance.CAL[-1],
            "universe": list(acceptance.UNIVERSE), "pool_id": "explicit",
            "schedule": [{"signal_date": t.signal_date,
                          "weights": dict(t.weights) if hasattr(t, "weights")
                          else t[1], "note": getattr(t, "note", "")}
                         for t in acceptance.SCHEDULE],
            "slippage_bps": 5.0, "initial_cash": 100_000.0,
            "params": {"case": "test"}, "force": force,
            "inputs": {"mode": "archive", "archive_dir": fixture_dir},
        }

    def test_three_entries_same_result(self):
        p = self._payload()
        a = runner.submit_from_http(dict(p), **self.kw)
        b = runner.submit_from_cli(dict(p), **self.kw)
        c = runner.submit_from_agent(dict(p), **self.kw)
        self.assertEqual(a["result_digest"], b["result_digest"])
        self.assertEqual(b["result_digest"], c["result_digest"])
        self.assertEqual(a["archive_sha256"], c["archive_sha256"])
        self.assertEqual(a["snapshot_id"], c["snapshot_id"])

    def test_replay_from_archive(self):
        out = runner.submit_from_cli(self._payload(), **self.kw)
        rep = runner.replay_run(out["run_dir"])
        self.assertTrue(rep["all_equal"],
                        {k: v for k, v in rep["files"].items() if not v["equal"]})

    def test_idempotency_reuses_run(self):
        p = self._payload(force=False)
        a = runner.submit_from_cli(dict(p), **self.kw)
        b = runner.submit_from_http(dict(p), **self.kw)
        self.assertTrue(b.get("reused"))
        self.assertEqual(a["run_id"], b["run_id"])

    def test_force_creates_new_run(self):
        p = self._payload(force=True)
        a = runner.submit_from_agent(dict(p), **self.kw)
        b = runner.submit_from_agent(dict(p), **self.kw)
        self.assertNotEqual(a["run_id"], b["run_id"])
        self.assertEqual(a["result_digest"], b["result_digest"])

    def test_storage_records(self):
        out = runner.submit_from_cli(self._payload(), **self.kw)
        con = storage.connect(self.kw["db_path"])
        try:
            storage.ensure_schema(con)
            row = storage.get_run(con, out["run_id"])
            self.assertEqual(row["status"], "succeeded")
            self.assertTrue(row["snapshot_id"].startswith("snap-"))
            names = {x["name"] for x in row["artifacts"]}
            self.assertTrue({"fills.jsonl", "rejects.jsonl", "ledger.csv",
                             "metrics.json", "manifest.json", "report.md"} <= names)
            self.assertTrue({x["name"] for x in row["inputs"]} >= {"inputs/bars.csv"})
            self.assertTrue(row["metrics"])
            self.assertTrue(row["events"])
        finally:
            con.close()

    def test_recover_interrupted_marks_only(self):
        out = runner.submit_from_cli(self._payload(), **self.kw)
        con = storage.connect(self.kw["db_path"])
        try:
            storage.ensure_schema(con)
            con.execute("UPDATE run SET status='running', heartbeat_at='2000-01-01 00:00:00'"
                        " WHERE run_id=?", (out["run_id"],))
            con.commit()
            ids = storage.recover_interrupted(con, stale_seconds=60)
            self.assertIn(out["run_id"], ids)
            row = storage.get_run(con, out["run_id"])
            self.assertEqual(row["status"], "interrupted")
        finally:
            con.close()

    def test_missing_strategy_version_rejected(self):
        p = self._payload()
        p.pop("strategy_version")
        with self.assertRaises(runner.RequestError):
            runner.build_request(p)

    def test_bad_kind_rejected(self):
        p = self._payload()
        p["kind"] = "magic"
        with self.assertRaises(runner.RequestError):
            runner.build_request(p)

    def test_unknown_archive_dir_rejected(self):
        p = self._payload()
        p["inputs"] = {"mode": "archive", "archive_dir": os.path.join(self.tmp, "nope")}
        with self.assertRaises(runner.RequestError):
            runner.submit_from_cli(p, **self.kw)


class TestAcceptanceEndToEnd(unittest.TestCase):
    def test_full_acceptance(self):
        tmp = tempfile.mkdtemp(prefix="wb_acc_")
        try:
            rep = acceptance.run_all(tmp)
            self.assertTrue(rep["hand_computed"]["all_ok"])
            self.assertTrue(rep["adapter_parity"]["all_ok"])
            self.assertTrue(rep["entry_parity"]["all_ok"])
            self.assertTrue(rep["all_ok"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
