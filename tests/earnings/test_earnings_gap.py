from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from equity_valuation_risk.common.paths import earnings_examples_dir
from equity_valuation_risk.earnings.application.daily_pipeline import (
    DailyEarningsGapPipeline,
)
from equity_valuation_risk.earnings.application.oos_backtester import OOSBacktester
from equity_valuation_risk.earnings.domain.forensics_adapter import ForensicsAdapter
from equity_valuation_risk.earnings.domain.gates import FailureModeGates, GateConfig
from equity_valuation_risk.earnings.domain.models import (
    EarningsEventSnapshot,
    GateAction,
)
from equity_valuation_risk.earnings.domain.scorer import ExpectationGapScorer
from equity_valuation_risk.earnings.storage.lixinger_provider import (
    LixingerEarningsProvider,
    _normalize_code,
    compute_forensics_from_lixinger_fs,
    extract_valuation_percentile,
)
from equity_valuation_risk.earnings.storage.local_file_provider import LocalFileProvider
from equity_valuation_risk.earnings.storage.providers import (
    MarketDataProvider,
    map_notice_to_t0,
)
from equity_valuation_risk.earnings.storage.snapshot_store import SnapshotStore
from equity_valuation_risk.earnings.storage.tushare_akshare_provider import (
    resolve_candidate_periods,
)

REPO_SRC = Path(__file__).resolve().parents[2] / "src"


def _cli_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_SRC}{os.pathsep}{existing}" if existing else str(REPO_SRC)
    return env


def _make_event(**overrides) -> EarningsEventSnapshot:
    base = {
        "stock_code": "000001.SZ",
        "stock_name": "测试股",
        "notice_datetime": datetime(2026, 1, 15, 18, 0),
        "t0_trade_date": date(2026, 1, 16),
        "report_period": "20251231",
        "forecast_np_mid": 15000.0,
        "forecast_np_yoy": 0.50,
        "forecast_deducted_np_yoy": 0.48,
        "consensus_np": 10000.0,
        "analyst_count": 8,
        "days_since_consensus_update": 15,
        "pre_10d_return": 0.05,
        "t0_open_gap": 0.02,
        "t0_intraday_return": 0.025,
        "t0_close_return": 0.045,
        "t0_upper_shadow_ratio": 0.3,
        "t0_vol_ratio_20d": 1.6,
        "t0_is_limit_up_one_word": False,
        "on_lhb": False,
        "ttm_ocf_to_np": 1.1,
        "goodwill_to_equity": 0.05,
    }
    base.update(overrides)
    return EarningsEventSnapshot(**base)


class TestEarningsExpectationGap(unittest.TestCase):
    def test_pit_mapping_boundaries(self):
        cal = [date(2026, 1, 15), date(2026, 1, 16), date(2026, 1, 19)]
        self.assertEqual(map_notice_to_t0(datetime(2026, 1, 15, 9, 14, 59), cal), date(2026, 1, 15))
        self.assertEqual(map_notice_to_t0(datetime(2026, 1, 15, 9, 15, 0), cal), date(2026, 1, 16))
        self.assertEqual(map_notice_to_t0(datetime(2026, 1, 16, 19, 0), cal), date(2026, 1, 19))
        self.assertEqual(map_notice_to_t0(datetime(2026, 1, 17, 10, 0), cal), date(2026, 1, 19))

    def test_forensics_vetoes_non_recurring_and_missing_safe(self):
        adapter = ForensicsAdapter()
        g_none, s_none, w_none = adapter.evaluate(_make_event(forecast_deducted_np_yoy=None))
        self.assertEqual(g_none.action, GateAction.PASS)
        self.assertEqual(s_none, 80.0)
        self.assertEqual(w_none, 0.10)
        self.assertIn("missing_deducted_np", g_none.risk_tags)

        g_veto, s_veto, w_veto = adapter.evaluate(
            _make_event(forecast_np_yoy=0.80, forecast_deducted_np_yoy=0.10, goodwill_to_equity=0.45)
        )
        self.assertEqual(g_veto.action, GateAction.HARD_VETO)
        self.assertEqual(s_veto, 0.0)
        self.assertEqual(w_veto, 0.0)
        self.assertIn("oneoff_gain", g_veto.risk_tags)
        self.assertTrue(any("高商誉" in tag for tag in g_veto.risk_tags))

        g_neg, _, _ = adapter.evaluate(_make_event(forecast_np_yoy=0.25, forecast_deducted_np_yoy=0.0))
        self.assertEqual(g_neg.action, GateAction.HARD_VETO)

    def test_forensics_loss_veto_deducted_ratio_and_research_tags(self):
        adapter = ForensicsAdapter()

        # 1. 无条件亏损一票否决（即使缺失扣非字段）
        g_loss, s_loss, _ = adapter.evaluate(
            _make_event(forecast_np_mid=-5000.0, forecast_deducted_np_mid=None, forecast_deducted_np_yoy=None)
        )
        self.assertEqual(g_loss.action, GateAction.HARD_VETO)
        self.assertEqual(s_loss, 0.0)

        # 2. 扣非/归母金额比 < 65% 触发一票否决（即便两者同比增速都很高）
        g_ratio, _, _ = adapter.evaluate(
            _make_event(
                forecast_np_mid=20000.0,
                forecast_deducted_np_mid=8000.0,
                forecast_np_yoy=1.80,
                forecast_deducted_np_yoy=1.60,
            )
        )
        self.assertEqual(g_ratio.action, GateAction.HARD_VETO)
        self.assertIn("oneoff_gain", g_ratio.risk_tags)

        # 3. 高扣非占比 (>150%) 仅打 large_nonop_loss 标签不误杀
        g_nonop, _, _ = adapter.evaluate(
            _make_event(
                forecast_np_mid=15000.0,
                forecast_deducted_np_mid=25000.0,
                forecast_np_yoy=0.60,
                forecast_deducted_np_yoy=0.70,
            )
        )
        self.assertEqual(g_nonop.action, GateAction.PASS)
        self.assertTrue(any(t.startswith("large_nonop_loss") for t in g_nonop.risk_tags))

    def test_forensics_cashflow_goodwill_inventory(self):
        adapter = ForensicsAdapter()
        ev = _make_event(
            forecast_deducted_np_yoy=None,
            ttm_ocf_to_np=0.20,
            ar_yoy_minus_rev_yoy=0.30,
            goodwill_to_equity=0.38,
            inventory_days_yoy=0.25,
        )
        gate, score, w_cap = adapter.evaluate(ev)
        self.assertEqual(gate.action, GateAction.SOFT_DOWNGRADE)
        self.assertAlmostEqual(gate.multiplier, 0.70)
        self.assertEqual(w_cap, 0.05)
        self.assertEqual(score, 30.0)
        self.assertGreaterEqual(len(gate.risk_tags), 2)

    def test_gates_all_failure_modes_and_st_tiny_profit(self):
        gates = FailureModeGates()
        self.assertEqual(gates.evaluate(_make_event(stock_name="*ST问题")).action, GateAction.HARD_VETO)
        self.assertEqual(gates.evaluate(_make_event(stock_name="退市某股")).action, GateAction.HARD_VETO)

        res_tiny = gates.evaluate(_make_event(forecast_np_mid=600.0, consensus_np=300.0))
        self.assertEqual(res_tiny.action, GateAction.SOFT_DOWNGRADE)
        self.assertIn("tiny_profit_base", res_tiny.risk_tags)

        res_low_base = gates.evaluate(_make_event(implied_anchor_np=400.0, consensus_np=None))
        self.assertTrue(any(t.startswith("low_prior_base") for t in res_low_base.risk_tags))

        self.assertEqual(gates.evaluate(_make_event(t0_is_limit_up_one_word=True)).action, GateAction.HARD_VETO)
        self.assertEqual(gates.evaluate(_make_event(pre_10d_return=0.25)).action, GateAction.HARD_VETO)
        self.assertEqual(
            gates.evaluate(_make_event(t0_open_gap=0.07, t0_intraday_return=-0.04)).action,
            GateAction.HARD_VETO,
        )
        self.assertEqual(
            gates.evaluate(_make_event(t0_upper_shadow_ratio=2.5, t0_vol_ratio_20d=3.0)).action,
            GateAction.HARD_VETO,
        )
        self.assertEqual(
            gates.evaluate(_make_event(on_lhb=True, lhb_inst_buy_exists=False, lhb_inst_sell_exists=True)).action,
            GateAction.HARD_VETO,
        )
        self.assertEqual(
            gates.evaluate(_make_event(on_lhb=True, lhb_inst_buy_exists=False, lhb_net_buy_amount=-100.0)).action,
            GateAction.HARD_VETO,
        )
        self.assertEqual(
            gates.evaluate(_make_event(on_lhb=True, lhb_inst_buy_exists=True, lhb_inst_sell_exists=True)).action,
            GateAction.PASS,
        )
        res_stale = gates.evaluate(_make_event(analyst_count=1, days_since_consensus_update=120))
        self.assertEqual(res_stale.action, GateAction.SOFT_DOWNGRADE)
        self.assertAlmostEqual(res_stale.multiplier, 0.60)

        res_val = gates.evaluate(_make_event(valuation_percentile=0.95))
        self.assertEqual(res_val.action, GateAction.SOFT_DOWNGRADE)
        self.assertAlmostEqual(res_val.multiplier, 0.75)
        self.assertIn("valuation_ceiling", res_val.risk_tags)

        gates_off = FailureModeGates(GateConfig(enable_stale_consensus_gate=False))
        self.assertEqual(
            gates_off.evaluate(_make_event(analyst_count=0, days_since_consensus_update=300)).action,
            GateAction.PASS,
        )

    def test_fundamental_only_mode_ignores_short_term_microstructure(self):
        scorer = ExpectationGapScorer(enable_forensics=True, mode="fundamental")
        ev = _make_event(
            stock_code="600519.SH",
            forecast_np_mid=16000.0,
            consensus_np=10000.0,
            t0_is_limit_up_one_word=True,
            on_lhb=True,
            lhb_inst_buy_exists=False,
            lhb_net_buy_amount=-500.0,
            valuation_percentile=0.30,
        )
        outcome = scorer.evaluate_all([ev])
        self.assertEqual(len(outcome.passed), 1)
        self.assertEqual(len(outcome.vetoed), 0)
        self.assertEqual(outcome.passed[0].details["mode"], "fundamental")

    def test_single_stock_scoring_does_not_collapse_to_50(self):
        scorer = ExpectationGapScorer(enable_forensics=True, mode="fundamental")
        mild = scorer.rank([_make_event(forecast_np_mid=11000.0, consensus_np=10000.0, valuation_percentile=0.50)])[0]
        strong = scorer.rank([_make_event(forecast_np_mid=16000.0, consensus_np=10000.0, valuation_percentile=0.20)])[0]
        self.assertEqual(mild.details["scoring_method"], "absolute_anchor")
        self.assertGreater(strong.final_score, mild.final_score)

    def test_scorer_edge_cases_and_ranking(self):
        scorer = ExpectationGapScorer(enable_forensics=True)
        self.assertEqual(scorer.rank([]), [])
        self.assertEqual(scorer.rank([_make_event(forecast_np_mid=10400.0, consensus_np=10000.0)]), [])
        self.assertEqual(scorer.rank([_make_event(consensus_np=0.0, implied_anchor_np=None)]), [])
        self.assertEqual(scorer.rank([_make_event(consensus_np=float("nan"), implied_anchor_np=None)]), [])

        turnaround = scorer.rank([_make_event(forecast_np_mid=5000.0, consensus_np=-1000.0)])
        self.assertEqual(len(turnaround), 1)
        self.assertEqual(turnaround[0].gap_magnitude_raw, 3.0)

        strong = _make_event(stock_code="000001.SZ", forecast_np_mid=18000.0, analyst_count=10)
        stale = _make_event(stock_code="000002.SZ", forecast_np_mid=18000.0, analyst_count=1, days_since_consensus_update=150)
        ranked = scorer.rank([stale, strong])
        self.assertEqual([c.snapshot.stock_code for c in ranked], ["000001.SZ", "000002.SZ"])
        self.assertGreater(ranked[0].final_score, ranked[1].final_score)

    def test_resolve_candidate_periods_all_seasons(self):
        self.assertEqual(resolve_candidate_periods(date(2026, 1, 20)), ["20251231", "20260331"])
        self.assertEqual(resolve_candidate_periods(date(2026, 4, 15)), ["20251231", "20260331"])
        self.assertEqual(resolve_candidate_periods(date(2026, 7, 15)), ["20260630"])
        self.assertEqual(resolve_candidate_periods(date(2026, 10, 15)), ["20260930"])
        self.assertEqual(resolve_candidate_periods(date(2026, 12, 20)), ["20261231"])

    def test_code_normalization_bse_and_b_share_filtering(self):
        self.assertEqual(_normalize_code("920019"), ("920019", "920019.BJ"))
        self.assertEqual(_normalize_code("830799"), ("830799", "830799.BJ"))
        self.assertEqual(_normalize_code("600519"), ("600519", "600519.SH"))
        self.assertEqual(_normalize_code("000001"), ("000001", "000001.SZ"))

        mock_yjyg = pd.DataFrame(
            [
                {
                    "股票代码": "200012",
                    "股票简称": "南玻B",
                    "预测指标": "归属于上市公司股东的净利润",
                    "预测数值": 500000000.0,
                    "业绩变动幅度": 30.0,
                    "上年同期值": 380000000.0,
                    "公告日期": "2026-01-15",
                },
                {
                    "股票代码": "920019",
                    "股票简称": "北交所样例",
                    "预测指标": "归属于上市公司股东的净利润",
                    "预测数值": 120000000.0,
                    "业绩变动幅度": 50.0,
                    "上年同期值": 80000000.0,
                    "公告日期": "2026-01-15",
                },
            ]
        )
        provider = LixingerEarningsProvider(
            lixinger_token="",
            lixinger_post_fn=lambda ep, params: [],
            yjyg_fetcher=lambda period: mock_yjyg,
            consensus_fetcher=lambda code, yr: (None, 0, 999),
        )
        events = provider.fetch_forecast_batch("20251231")
        self.assertEqual([e.stock_code for e in events], ["920019.BJ"])

    def test_lixinger_provider_forensics_valuation_and_yjyg_parsing(self):
        fs_rows = [
            {
                "date": "2024-09-30",
                "q": {
                    "ps": {"oi": {"t": 1000.0}, "oc": {"t": 600.0}, "npatoshopc": {"t": 100.0}},
                    "bs": {"teatoshopc": {"t": 500.0}, "ar": {"t": 100.0}, "inv": {"t": 60.0}, "gw": {"t": 50.0}},
                    "cfs": {"ncffoa": {"t": 110.0}},
                },
            },
            {
                "date": "2025-09-30",
                "q": {
                    "ps": {"oi": {"t": 1100.0}, "oc": {"t": 600.0}, "npatoshopc": {"t": 120.0}},
                    "bs": {"teatoshopc": {"t": 500.0}, "ar": {"t": 140.0}, "inv": {"t": 78.0}, "gw": {"t": 200.0}},
                    "cfs": {"ncffoa": {"t": 48.0}},
                },
            },
            {
                "date": "2026-03-31",
                "q": {"ps": {"oi": {"t": 9999.0}}, "bs": {"gw": {"t": 0.0}}, "cfs": {"ncffoa": {"t": 9999.0}}},
            },
        ]
        f = compute_forensics_from_lixinger_fs(fs_rows, date(2026, 1, 15))
        self.assertAlmostEqual(f["ttm_ocf_to_np"], 0.40)
        self.assertAlmostEqual(f["goodwill_to_equity"], 0.40)
        self.assertAlmostEqual(f["ar_yoy_minus_rev_yoy"], 0.30)
        self.assertAlmostEqual(f["inventory_days_yoy"], 0.30)

        self.assertAlmostEqual(extract_valuation_percentile({"pe_ttm.y5.cvpos": 0.82}), 0.82)
        self.assertAlmostEqual(extract_valuation_percentile({"pe_ttm": {"y5": {"cvpos": 92.0}}}), 0.92)

        mock_yjyg = pd.DataFrame(
            [
                {
                    "股票代码": "600519",
                    "股票简称": "测试白酒",
                    "预测指标": "归属于上市公司股东的净利润",
                    "预测数值": 1850000000.0,
                    "业绩变动幅度": 42.0,
                    "上年同期值": 1300000000.0,
                    "公告日期": "2026-01-15",
                },
                {
                    "股票代码": "600519",
                    "股票简称": "测试白酒",
                    "预测指标": "扣除非经常性损益后的净利润",
                    "预测数值": 1820000000.0,
                    "业绩变动幅度": 41.0,
                    "上年同期值": 1290000000.0,
                    "公告日期": "2026-01-15",
                },
            ]
        )

        def mock_post(endpoint: str, params: dict):
            if "fs/non_financial" in endpoint:
                return fs_rows
            if "fundamental/non_financial" in endpoint:
                return [{"pe_ttm.y5.cvpos": 0.35}]
            return []

        provider = LixingerEarningsProvider(
            lixinger_token="dummy_token",
            lixinger_post_fn=mock_post,
            yjyg_fetcher=lambda period: mock_yjyg,
            consensus_fetcher=lambda code, yr: (140000.0, 10, 12),
        )
        events = provider.fetch_forecast_batch("20251231", stock_codes=["600519.SH"])
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev.stock_code, "600519.SH")
        self.assertAlmostEqual(ev.forecast_np_mid, 185000.0)
        self.assertAlmostEqual(ev.forecast_deducted_np_mid, 182000.0)
        self.assertAlmostEqual(ev.forecast_deducted_np_yoy, 0.41)
        self.assertAlmostEqual(ev.valuation_percentile, 0.35)
        self.assertAlmostEqual(ev.goodwill_to_equity, 0.40)

    def test_evr_earnings_cli_e2e(self):
        sample_path = earnings_examples_dir() / "sample_events.json"
        provider = LocalFileProvider(sample_path)
        env = _cli_env()
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SnapshotStore(base_dir=tmpdir)
            pipe = DailyEarningsGapPipeline(provider=provider, store=store, top_n=10, mode="fundamental")
            outcome = pipe.run_full(date(2026, 1, 16))
            self.assertEqual(len(outcome.passed), 4)
            self.assertEqual(outcome.passed[0].snapshot.stock_code, "600519.SH")
            self.assertEqual([v.snapshot.stock_code for v in outcome.vetoed], ["300001.SZ"])
            self.assertEqual([b.snapshot.stock_code for b in outcome.below_threshold], ["601318.SH"])

            # 批量 CLI: evr earnings rank
            proc_batch = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "equity_valuation_risk.cli",
                    "earnings",
                    "rank",
                    "--input",
                    str(sample_path),
                    "--mode",
                    "fundamental",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            data = json.loads(proc_batch.stdout)
            self.assertEqual(data["meta"]["passed_count"], 4)
            self.assertEqual(data["meta"]["vetoed_count"], 1)
            self.assertEqual(data["candidates"][0]["stock_code"], "600519.SH")

            # 单股 CLI: evr earnings score（通过 & 否决）
            proc_pass = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "equity_valuation_risk.cli",
                    "earnings",
                    "score",
                    "--symbol", "600519.SH",
                    "--guidance-mid", "185000",
                    "--cons-fy0", "140000",
                    "--np-yoy", "0.42",
                    "--deducted-np-yoy", "0.41",
                    "--valuation-percentile", "0.35",
                    "--ocf-to-np", "1.15",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            pass_out = json.loads(proc_pass.stdout)
            self.assertEqual(pass_out["status"], "PASSED")
            self.assertEqual(pass_out["grade"], "A")
            self.assertGreater(pass_out["final_score"], 70.0)

            proc_veto = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "equity_valuation_risk.cli",
                    "earnings",
                    "score",
                    "--symbol", "300001.SZ",
                    "--guidance-mid", "32000",
                    "--cons-fy0", "22000",
                    "--np-yoy", "0.85",
                    "--deducted-np-yoy", "0.05",
                    "--goodwill-to-equity", "0.42",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            veto_out = json.loads(proc_veto.stdout)
            self.assertEqual(veto_out["status"], "VETOED")
            self.assertEqual(veto_out["grade"], "VETO")
            self.assertIn("oneoff_gain", veto_out["risk_tags"])
            self.assertTrue(any("高商誉" in t for t in veto_out["risk_tags"]))

    def test_daily_pipeline_snapshot_and_ablation_e2e(self):
        class MockProvider(MarketDataProvider):
            def fetch_daily_events(self, trade_date: date):
                return [
                    _make_event(stock_code="000001.SZ", t0_trade_date=trade_date, forecast_np_mid=18000.0),
                    _make_event(stock_code="000002.SZ", t0_trade_date=trade_date, forecast_np_mid=18000.0, analyst_count=1, days_since_consensus_update=120),
                    _make_event(stock_code="000003.SZ", t0_trade_date=trade_date, forecast_np_yoy=0.90, forecast_deducted_np_yoy=0.05),
                    _make_event(stock_code="000004.SZ", t0_trade_date=trade_date, t0_open_gap=0.08, t0_intraday_return=-0.05),
                ]

            def fetch_forward_returns(self, stock_code: str, t0_date: date, horizons=None):
                if horizons is None:
                    horizons = [5, 10, 20]
                return {
                    "000001.SZ": {5: 0.04, 10: 0.08, 20: 0.12},
                    "000002.SZ": {5: 0.01, 10: 0.02, 20: 0.01},
                    "000003.SZ": {5: -0.05, 10: -0.08, 20: -0.10},
                    "000004.SZ": {5: -0.06, 10: -0.09, 20: -0.12},
                }[stock_code]

        provider = MockProvider()
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SnapshotStore(base_dir=tmpdir)
            pipe = DailyEarningsGapPipeline(provider=provider, store=store, top_n=5)
            picks = pipe.run(date(2026, 1, 16))
            self.assertEqual([p.snapshot.stock_code for p in picks], ["000001.SZ", "000002.SZ"])

            pq_path = Path(tmpdir) / "events_2026-01-16.parquet"
            csv_path = Path(tmpdir) / "events_2026-01-16.csv"
            js_path = Path(tmpdir) / "signals_2026-01-16.json"
            self.assertTrue(pq_path.exists() or csv_path.exists())
            self.assertTrue(js_path.exists())
            df_snap = pd.read_parquet(pq_path) if pq_path.exists() else pd.read_csv(csv_path)
            self.assertEqual(len(df_snap), 4)
            saved_signals = json.loads(js_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_signals["count"], 2)
            self.assertEqual(saved_signals["vetoed_count"], 2)

        bt = OOSBacktester(provider=provider)
        df_ab = bt.run_ablation_study([date(2026, 1, 16), date(2026, 1, 19)], top_n_per_day=5)
        self.assertEqual(len(df_ab), 3)
        base_10d = df_ab.loc[df_ab["Experiment"] == "1_Baseline", "10D_Mean"].values[0]
        full_10d = df_ab.loc[df_ab["Experiment"] == "3_+Full_Gates", "10D_Mean"].values[0]
        self.assertGreater(full_10d, base_10d)


    def test_tied_score_tie_breaker_prefers_clean_base_and_larger_profit(self):
        scorer = ExpectationGapScorer(enable_forensics=True, mode="fundamental")
        # 4 只超高增速（触及 50x 上限）且同为高扣非纯度、无一致预期/估值分位的标的
        low_small = _make_event(
            stock_code="002297.SZ",
            stock_name="低基数小体量",
            forecast_np_mid=12000.0,
            forecast_deducted_np_mid=11800.0,
            consensus_np=None,
            implied_anchor_np=100.0,  # < 500万 -> low_prior_base
            analyst_count=0,
            days_since_consensus_update=999,
        )
        low_large = _make_event(
            stock_code="300390.SZ",
            stock_name="低基数大体量",
            forecast_np_mid=95000.0,
            forecast_deducted_np_mid=94000.0,
            consensus_np=None,
            implied_anchor_np=300.0,  # < 500万 -> low_prior_base
            analyst_count=0,
            days_since_consensus_update=999,
        )
        clean_mid = _make_event(
            stock_code="300475.SZ",
            stock_name="常规基数中体量",
            forecast_np_mid=130000.0,
            forecast_deducted_np_mid=128000.0,
            consensus_np=None,
            implied_anchor_np=1000.0,  # >= 500万 -> 无 low_prior_base
            analyst_count=0,
            days_since_consensus_update=999,
        )
        clean_giant = _make_event(
            stock_code="001309.SZ",
            stock_name="常规基数大体量",
            forecast_np_mid=340000.0,
            forecast_deducted_np_mid=339000.0,
            consensus_np=None,
            implied_anchor_np=2000.0,  # >= 500万 -> 无 low_prior_base
            analyst_count=0,
            days_since_consensus_update=999,
        )
        ranked = scorer.rank([low_small, low_large, clean_mid, clean_giant])
        # 分数并列时：非 low_prior_base 优先，其次按预告净利润绝对体量降序
        self.assertEqual(len({c.final_score for c in ranked}), 1)
        self.assertEqual(
            [c.snapshot.stock_code for c in ranked],
            ["001309.SZ", "300475.SZ", "300390.SZ", "002297.SZ"],
        )

if __name__ == "__main__":
    unittest.main()
