#!/usr/bin/env python3
"""Multi-source FeatureBuilder with board-aware A-share metrics and per-security fault isolation."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from equity_valuation_risk.risk_monitor.engine.registry import FeatureRegistry, FeatureValue
from equity_valuation_risk.risk_monitor.engine.security_normalizer import SecurityInfo, normalize_security
from .akshare_adapter import AkShareAdapter
from .lixinger_adapter import LixingerAdapter
from equity_valuation_risk.common.numerics import finite_float, safe_float


@dataclass
class SecurityFeatureBundle:
    security: SecurityInfo
    as_of_date: str
    features: dict[str, FeatureValue] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    suspended: bool = False

    @property
    def coverage_rate(self) -> float:
        if not self.features:
            return 0.0
        ok = sum(1 for fv in self.features.values() if fv.quality in {"ok", "stale"} and fv.value is not None)
        return round(ok / len(self.features), 4)


class FeatureBuilder:
    """Builds canonical risk features per security from Lixinger + AkShare + optional overrides."""

    def __init__(
        self,
        lixinger: LixingerAdapter | None = None,
        akshare: AkShareAdapter | None = None,
        registry: FeatureRegistry | None = None,
    ) -> None:
        self.lixinger = lixinger or LixingerAdapter()
        self.akshare = akshare or AkShareAdapter()
        self.registry = registry or FeatureRegistry()

    def build_batch(
        self,
        watchlist: list[str],
        as_of_date: str,
        external_features: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, SecurityFeatureBundle]:
        """Build feature bundles for all securities with batch API calls and fault isolation."""
        sec_infos: list[SecurityInfo] = []
        batch_errors: list[str] = []
        for w in watchlist:
            try:
                sec_infos.append(normalize_security(w))
            except Exception as exc:
                batch_errors.append(f"normalize_security({w!r}) failed: {exc}")
        codes = [s.code for s in sec_infos]

        # Batch fetch Lixinger endpoints first (1 call per 50 codes instead of N calls)
        basic_map = self._safe_call(lambda: self.lixinger.fetch_company_basic(codes), {}, batch_errors, "company_basic")
        fund_map = self._safe_call(
            lambda: self.lixinger.fetch_fundamental(codes, as_of_date, basic_map=basic_map),
            {},
            batch_errors,
            "fundamental",
        )
        fs_map = self._safe_call(
            lambda: self.lixinger.fetch_financial_statements(codes, as_of_date, basic_map=basic_map),
            {},
            batch_errors,
            "financial_statements",
        )
        st_set = self._safe_call(self.akshare.fetch_st_codes, set(), batch_errors, "akshare_st_list")
        if getattr(self.akshare, "last_error", None):
            batch_errors.append(str(self.akshare.last_error))

        bundles: dict[str, SecurityFeatureBundle] = {}
        ext = external_features or {}

        for info in sec_infos:
            basic = basic_map.get(info.code, {})
            name = str(basic.get("name") or info.name or "")
            from equity_valuation_risk.common.numerics import is_cn_st_name

            is_st = is_cn_st_name(name) or (info.code in st_set) or info.is_st
            enriched = normalize_security(info.raw, name=name, is_st=is_st)
            bundle = SecurityFeatureBundle(security=enriched, as_of_date=as_of_date, errors=list(batch_errors))

            # 1. ST flag
            bundle.features["st_flag"] = FeatureValue(
                value=enriched.is_st,
                as_of=as_of_date,
                source="lixinger:cn/company" if basic else "security_normalizer",
                quality="ok" if (basic or st_set) else "stale",
            )

            # 2. Fundamental float mktcap & free float
            fund = fund_map.get(info.code, {})
            float_mc = fund.get("fmc") or fund.get("cmc") or fund.get("mc")
            total_mc = fund.get("mc")
            if float_mc is not None:
                bundle.features["current_float_mktcap"] = FeatureValue(
                    value=float(float_mc),
                    as_of=as_of_date,
                    source="lixinger:fundamental",
                    quality="ok",
                )
            if float_mc and total_mc and float(total_mc) > 0:
                bundle.features["free_float_ratio"] = FeatureValue(
                    value=round(float(float_mc) / float(total_mc), 4),
                    as_of=as_of_date,
                    source="lixinger:fundamental",
                    quality="ok",
                )

            # 3. Candlestick-derived market & board-aware limit-up/down features
            self._populate_candlestick_features(bundle)

            # 4. Financial statements (strictly PIT)
            self._populate_financial_features(bundle, fs_map.get(info.code, []))

            # 5. Pledge, Margin, Shareholders, Block deals, Announcements, Lockups
            self._populate_pledge_features(bundle)
            self._populate_margin_features(bundle, float_mc)
            self._populate_shareholder_features(bundle)
            for _pop_name, _pop_fn in (
                ("block_deal", self._populate_block_deal_features),
                ("announcement_compliance", self._populate_announcement_and_compliance_features),
                ("lockup_depth", self._populate_lockup_and_depth_features),
            ):
                try:
                    _pop_fn(bundle)
                except Exception as exc:
                    bundle.errors.append(f"{_pop_name}({enriched.symbol}) failed: {exc}")

            # 6. Merge externally injected features (offline fixtures / custom overrides take precedence)
            override = ext.get(enriched.symbol) or ext.get(enriched.code) or ext.get(info.raw)
            if override:
                for k, v in override.items():
                    canonical = self.registry.resolve(k) or k
                    bundle.features[canonical] = (
                        v
                        if isinstance(v, FeatureValue)
                        else FeatureValue(
                            value=v,
                            as_of=as_of_date,
                            source="injected",
                            quality="missing" if v is None else "ok",
                        )
                    )

            bundles[enriched.symbol] = bundle

        return bundles

    @staticmethod
    def _safe_call(
        fn: Any,
        default: Any,
        errors_out: list[str] | None = None,
        label: str = "",
    ) -> Any:
        try:
            return fn()
        except Exception as exc:
            if errors_out is not None:
                prefix = f"{label} error: " if label else "adapter error: "
                errors_out.append(f"{prefix}{exc}")
            return default

    def _populate_candlestick_features(self, bundle: SecurityFeatureBundle) -> None:
        try:
            bars = self.lixinger.fetch_candlestick(bundle.security.code, bundle.as_of_date)
        except Exception as exc:
            bundle.errors.append(f"candlestick error: {exc}")
            return
        if not bars:
            return

        last_bar = bars[-1]
        if safe_float(last_bar.get("volume", 0), 0) == 0:
            bundle.suspended = True

        recent20 = bars[-20:]
        amounts = [safe_float(b.get("amount", 0), 0) for b in recent20 if safe_float(b.get("amount", 0), 0) > 0]
        if amounts:
            adv20 = sum(amounts) / len(amounts)
            bundle.features["adv20"] = FeatureValue(
                value=round(adv20, 2), as_of=bundle.as_of_date, source="lixinger:candlestick", quality="ok"
            )

        turnovers = [safe_float(b.get("to_r", b.get("turnoverRate", 0)), 0) for b in recent20]
        if any(t > 0 for t in turnovers):
            bundle.features["avg_daily_turnover_20d"] = FeatureValue(
                value=round(sum(turnovers) / len(turnovers), 6),
                as_of=bundle.as_of_date,
                source="lixinger:candlestick",
                quality="ok",
            )
            bundle.features["turnover_ratio"] = FeatureValue(
                value=round(turnovers[-1], 6),
                as_of=bundle.as_of_date,
                source="lixinger:candlestick",
                quality="ok",
            )
            recent5_to = turnovers[-5:]
            bundle.features["turnover_ratio_5d"] = FeatureValue(
                value=round(sum(recent5_to) / len(recent5_to), 6),
                as_of=bundle.as_of_date,
                source="lixinger:candlestick",
                quality="ok",
            )

        closes = [safe_float(b.get("close", 0), 0) for b in bars]
        if len(closes) >= 6 and closes[-6] > 0:
            bundle.features["price_return_5d"] = FeatureValue(
                value=round(closes[-1] / closes[-6] - 1.0, 6),
                as_of=bundle.as_of_date,
                source="lixinger:candlestick",
                quality="ok",
            )
        if len(closes) >= 21 and closes[-21] > 0:
            bundle.features["price_return_20d"] = FeatureValue(
                value=round(closes[-1] / closes[-21] - 1.0, 6),
                as_of=bundle.as_of_date,
                source="lixinger:candlestick",
                quality="ok",
            )

        # 20d annualized volatility
        if len(closes) >= 6:
            rets = [
                (closes[i] / closes[i - 1] - 1.0)
                for i in range(max(1, len(closes) - 20), len(closes))
                if math.isfinite(closes[i]) and math.isfinite(closes[i - 1]) and closes[i - 1] > 0
            ]
            if len(rets) >= 2:
                mean_r = sum(rets) / len(rets)
                var = sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1)
                if math.isfinite(var) and var >= 0.0:
                    bundle.features["volatility_20d"] = FeatureValue(
                        value=round(math.sqrt(var) * math.sqrt(252), 6),
                        as_of=bundle.as_of_date,
                        source="lixinger:candlestick",
                        quality="ok",
                    )

        # Board-aware limit-down streak, limit-up open board count, upper shadow, open gap, intraday drawdown
        limit_pct = bundle.security.limit_pct
        tol = 0.005
        ld_streak = 0
        for i in range(len(bars) - 1, 0, -1):
            prev_c = safe_float(bars[i - 1].get("close", 0), 0)
            curr_c = safe_float(bars[i].get("close", 0), 0)
            if prev_c > 0 and (curr_c / prev_c - 1.0) <= -(limit_pct - tol):
                ld_streak += 1
            else:
                break
        bundle.features["consecutive_limit_down_days"] = FeatureValue(
            value=ld_streak,
            as_of=bundle.as_of_date,
            source=f"lixinger:candlestick({bundle.security.board}:{int(limit_pct*100)}%)",
            quality="ok",
        )

        recent5_idx = range(max(1, len(bars) - 5), len(bars))
        open_board_cnt = 0
        max_upper_shadow = 0.0
        min_intraday_dd = 0.0
        for i in recent5_idx:
            prev_c = safe_float(bars[i - 1].get("close", 0), 0)
            o = safe_float(bars[i].get("open", 0), 0)
            h = safe_float(bars[i].get("high", 0), 0)
            low_px = safe_float(bars[i].get("low", 0), 0)
            c = safe_float(bars[i].get("close", 0), 0)
            if prev_c <= 0:
                continue
            hit_limit_up = (h / prev_c - 1.0) >= (limit_pct - tol)
            closed_limit_up = (c / prev_c - 1.0) >= (limit_pct - tol)
            if hit_limit_up and not closed_limit_up:
                open_board_cnt += 1
            upper_shadow = (h - max(o, c)) / prev_c
            max_upper_shadow = max(max_upper_shadow, upper_shadow)
            if h > 0:
                dd = (low_px - h) / h
                min_intraday_dd = min(min_intraday_dd, dd)

        bundle.features["limit_up_open_board_count_5d"] = FeatureValue(
            value=open_board_cnt, as_of=bundle.as_of_date, source="lixinger:candlestick", quality="ok"
        )
        bundle.features["upper_shadow_ratio_5d"] = FeatureValue(
            value=round(max_upper_shadow, 6), as_of=bundle.as_of_date, source="lixinger:candlestick", quality="ok"
        )
        bundle.features["intraday_max_drawdown_5d"] = FeatureValue(
            value=round(min_intraday_dd, 6), as_of=bundle.as_of_date, source="lixinger:candlestick", quality="ok"
        )

        if len(bars) >= 2:
            prev_c = safe_float(bars[-2].get("close", 0), 0)
            curr_o = safe_float(bars[-1].get("open", 0), 0)
            if prev_c > 0:
                bundle.features["open_auction_gap"] = FeatureValue(
                    value=round(curr_o / prev_c - 1.0, 6),
                    as_of=bundle.as_of_date,
                    source="lixinger:candlestick",
                    quality="ok",
                )

    def _populate_financial_features(
        self, bundle: SecurityFeatureBundle, fs_rows: list[dict[str, Any]]
    ) -> None:
        if not fs_rows:
            return
        def _section(row: dict[str, Any], *sec_names: str) -> dict[str, Any]:
            q_node = row.get("q")
            if isinstance(q_node, dict):
                for sec in sec_names:
                    sub = q_node.get(sec)
                    if isinstance(sub, dict):
                        return sub
            for sec in sec_names:
                sub = row.get(sec)
                if isinstance(sub, dict):
                    return sub
            return row

        def _extract(row: dict[str, Any], sec_dict: dict[str, Any], *keys: str) -> float | None:
            for d in (sec_dict, row):
                for k in keys:
                    val = d.get(k)
                    if isinstance(val, dict):
                        val = val.get("t")
                    if val is not None:
                        return float(val)
            return None

        latest = fs_rows[-1]
        bs = _section(latest, "bs")
        ps = _section(latest, "ps")
        cf = _section(latest, "cfs", "cf")

        gw = _extract(latest, bs, "gw", "g", "q.bs.gw.t", "q.bs.g.t", "bs.gw.t")
        eq = _extract(latest, bs, "teatoshopc", "te", "tse", "q.bs.teatoshopc.t", "eq_att_p", "bs.eq_att_p.t")
        np_val = _extract(latest, ps, "npatoshopc", "np", "q.ps.npatoshopc.t", "np_att_p", "ps.np_att_p.t")
        ocf = _extract(latest, cf, "ncffoa", "oncf", "q.cfs.ncffoa.t", "ncf_from_oa", "cf.ncf_from_oa.t")

        if gw is not None and eq is not None and eq > 0:
            bundle.features["goodwill_to_equity"] = FeatureValue(
                value=round(gw / eq, 4), as_of=bundle.as_of_date, source="lixinger:fs", quality="ok"
            )
        if eq is not None:
            bundle.features["net_assets_negative"] = FeatureValue(
                value=eq < 0, as_of=bundle.as_of_date, source="lixinger:fs", quality="ok"
            )
        if ocf is not None and np_val is not None and np_val != 0:
            bundle.features["cashflow_to_netprofit_ttm"] = FeatureValue(
                value=round(ocf / abs(np_val), 4), as_of=bundle.as_of_date, source="lixinger:fs", quality="ok"
            )

        # Annual reports only for consecutive loss & revenue delist floor (never substitute interim rows)
        annuals = [r for r in fs_rows if str(r.get("date", ""))[5:10] == "12-31"]
        neg_years = 0
        for row in reversed(annuals):
            rps = _section(row, "ps")
            r_np = _extract(row, rps, "npatoshopc", "np", "q.ps.npatoshopc.t", "np_att_p", "ps.np_att_p.t")
            r_ded = _extract(
                row,
                rps,
                "npadnrpatoshaopc",
                "q.ps.npadnrpatoshaopc.t",
                "npatoshopc_nrgal",
                "q.ps.npatoshopc_nrgal.t",
                "np_att_p_deduct",
                "ps.np_att_p_deduct.t",
            )
            candidates = [x for x in (r_np, r_ded) if x is not None]
            if candidates and min(candidates) < 0:
                neg_years += 1
            else:
                break
        bundle.features["net_profit_negative_years"] = FeatureValue(
            value=neg_years, as_of=bundle.as_of_date, source="lixinger:fs", quality="ok"
        )

        # Use latest full-year annual report revenue for delisting threshold (avoid Q1/Q2/Q3 false positives)
        annuals_strict = [r for r in fs_rows if str(r.get("date", ""))[5:10] == "12-31"]
        rev_source_row = annuals_strict[-1] if annuals_strict else (
            latest if not str(latest.get("date", "")) else None
        )
        if rev_source_row is not None:
            rev_ps = _section(rev_source_row, "ps")
            annual_rev = _extract(rev_source_row, rev_ps, "oi", "toi", "q.ps.oi.t", "or", "ps.or.t")
            if annual_rev is not None:
                floor = bundle.security.revenue_delist_floor_cny
                bundle.features["operating_revenue_below_threshold"] = FeatureValue(
                    value=annual_rev < floor,
                    as_of=bundle.as_of_date,
                    source=f"lixinger:fs({bundle.security.board})",
                    quality="ok",
                )

        # YoY profit growth from last 2 comparable periods
        if len(annuals) >= 2:
            prev_ps = _section(annuals[-2], "ps")
            prev_np = _extract(annuals[-2], prev_ps, "npatoshopc", "np", "q.ps.npatoshopc.t", "np_att_p", "ps.np_att_p.t")
            curr_ps = _section(annuals[-1], "ps")
            curr_np = _extract(annuals[-1], curr_ps, "npatoshopc", "np", "q.ps.npatoshopc.t", "np_att_p", "ps.np_att_p.t")
            if prev_np is not None and curr_np is not None and prev_np != 0:
                bundle.features["profit_growth_yoy"] = FeatureValue(
                    value=round((curr_np - prev_np) / abs(prev_np), 4),
                    as_of=bundle.as_of_date,
                    source="lixinger:fs",
                    quality="ok",
                )

    def _populate_pledge_features(self, bundle: SecurityFeatureBundle) -> None:
        try:
            rows = self.lixinger.fetch_pledge(bundle.security.code, bundle.as_of_date)
        except Exception as exc:
            bundle.errors.append(f"pledge error: {exc}")
            return
        if not rows:
            return
        latest = rows[-1]
        from equity_valuation_risk.common.numerics import first_finite
        ratio = first_finite(
            latest.get("accumulatedPledgeRatioOfControllingShareholder"),
            latest.get("accumulatedPledgePercentageOfTotalEquity"),
            latest.get("pledgePercentageOfTotalEquity"),
            latest.get("pledgeRatio"),
        )
        if ratio is not None:
            bundle.features["pledge_ratio_controller"] = FeatureValue(
                value=float(ratio), as_of=str(latest.get("date", bundle.as_of_date))[:10], source="lixinger:pledge", quality="ok"
            )

    def _populate_margin_features(
        self, bundle: SecurityFeatureBundle, float_mc: Any
    ) -> None:
        try:
            rows = self.lixinger.fetch_margin(bundle.security.code, bundle.as_of_date)
        except Exception as exc:
            bundle.errors.append(f"margin error: {exc}")
            return
        if not rows:
            return
        bals = [safe_float(r.get("financingBalance", r.get("marginBalance", 0)), 0) for r in rows]
        if not bals or bals[-1] <= 0:
            return
        if float_mc and float(float_mc) > 0:
            bundle.features["margin_balance_to_float_mktcap"] = FeatureValue(
                value=round(bals[-1] / float(float_mc), 6),
                as_of=bundle.as_of_date,
                source="lixinger:margin",
                quality="ok",
            )
        for window, fname in (
            (3, "margin_balance_change_3d"),
            (10, "financing_balance_change_10d"),
            (20, "financing_balance_change_20d"),
        ):
            if len(bals) > window and bals[-(window + 1)] > 0:
                chg = bals[-1] / bals[-(window + 1)] - 1.0
                bundle.features[fname] = FeatureValue(
                    value=round(chg, 6), as_of=bundle.as_of_date, source="lixinger:margin", quality="ok"
                )

    def _populate_shareholder_features(self, bundle: SecurityFeatureBundle) -> None:
        try:
            rows = self.lixinger.fetch_shareholders(bundle.security.code, bundle.as_of_date)
        except Exception as exc:
            bundle.errors.append(f"shareholders error: {exc}")
            return
        if not rows:
            return
        # Group by report date
        by_date: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            dt = str(r.get("date", ""))[:10]
            by_date.setdefault(dt, []).append(r)
        dates = sorted(by_date.keys())
        latest_holders = sorted(
            by_date[dates[-1]],
            key=lambda x: safe_float(x.get("holdingsRatio", x.get("ratio", 0)), 0),
            reverse=True,
        )
        if latest_holders:
            top1 = safe_float(latest_holders[0].get("holdingsRatio", latest_holders[0].get("ratio", 0)), 0)
            bundle.features["top1_holder_share_pct"] = FeatureValue(
                value=round(top1, 4), as_of=dates[-1], source="lixinger:shareholders", quality="ok"
            )
            if len(latest_holders) >= 2:
                top2 = safe_float(latest_holders[1].get("holdingsRatio", latest_holders[1].get("ratio", 0)), 0)
                bundle.features["controller_stability_gap"] = FeatureValue(
                    value=round(top1 - top2, 4), as_of=dates[-1], source="lixinger:shareholders", quality="ok"
                )
        if len(dates) >= 2:
            old_names = {str(h.get("name", "")) for h in by_date[dates[0]][:10]}
            new_names = {str(h.get("name", "")) for h in latest_holders[:10]}
            if old_names:
                turnover = len(new_names - old_names) / max(len(old_names), 1)
                bundle.features["top10_holder_turnover_4q"] = FeatureValue(
                    value=round(turnover, 4), as_of=dates[-1], source="lixinger:shareholders", quality="ok"
                )

    def _populate_block_deal_features(self, bundle: SecurityFeatureBundle) -> None:
        try:
            rows = self.lixinger.fetch_block_deals(bundle.security.code, bundle.as_of_date)
        except Exception as exc:
            bundle.errors.append(f"block_deal error: {exc}")
            return
        if not rows:
            return
        discounts = [safe_float(r.get("discountRate", r.get("premiumRate", 0)), 0) for r in rows if r.get("discountRate") is not None or r.get("premiumRate") is not None]
        if discounts:
            bundle.features["block_trade_discount"] = FeatureValue(
                value=round(sum(discounts) / len(discounts), 4),
                as_of=bundle.as_of_date,
                source="lixinger:block-deal",
                quality="ok",
            )

    def _populate_announcement_and_compliance_features(self, bundle: SecurityFeatureBundle) -> None:
        try:
            anns = self.lixinger.fetch_announcements(bundle.security.code, bundle.as_of_date, lookback_days=180)
            inquiries, measures = self.lixinger.fetch_inquiries_and_measures(bundle.security.code, bundle.as_of_date)
        except Exception as exc:
            bundle.errors.append(f"announcement/compliance error: {exc}")
            return

        titles = [str(a.get("title") or a.get("name") or "") for a in anns]
        if titles or inquiries or measures:
            bundle.features["pledge_warning_announcement"] = FeatureValue(
                value=any(("补充质押" in t or "平仓" in t or "违约处置" in t) for t in titles),
                as_of=bundle.as_of_date,
                source="lixinger:announcement",
                quality="ok",
            )
            bundle.features["auditor_changed"] = FeatureValue(
                value=any(("变更会计师" in t or "改聘会计师" in t) for t in titles),
                as_of=bundle.as_of_date,
                source="lixinger:announcement",
                quality="ok",
            )
            bundle.features["impairment_test_disclosure_delay"] = FeatureValue(
                value=any(("商誉" in t and ("延期" in t or "问询" in t)) for t in titles),
                as_of=bundle.as_of_date,
                source="lixinger:announcement",
                quality="ok",
            )
            bundle.features["independent_director_resign"] = FeatureValue(
                value=any(("独立董事辞职" in t or "辞去独立董事" in t) for t in titles),
                as_of=bundle.as_of_date,
                source="lixinger:announcement",
                quality="ok",
            )
            bundle.features["audit_opinion_adverse"] = FeatureValue(
                value=any(("无法表示意见" in t or "否定意见" in t) for t in titles),
                as_of=bundle.as_of_date,
                source="lixinger:announcement",
                quality="ok",
            )
            bundle.features["major_violation_case"] = FeatureValue(
                value=bool(measures) or any(("立案调查" in t or "行政处罚" in t) for t in titles),
                as_of=bundle.as_of_date,
                source="lixinger:measures+announcement",
                quality="ok",
            )
            bundle.features["legal_dispute_count_12m"] = FeatureValue(
                value=sum(1 for t in titles if ("诉讼" in t or "仲裁" in t)),
                as_of=bundle.as_of_date,
                source="lixinger:announcement",
                quality="ok",
            )
            if inquiries:
                as_of_dt = datetime.strptime(bundle.as_of_date, "%Y-%m-%d")
                max_unresolved = 0
                for inq in inquiries:
                    if not inq.get("replyDate"):
                        idt = str(inq.get("date") or bundle.as_of_date)[:10]
                        try:
                            days = (as_of_dt - datetime.strptime(idt, "%Y-%m-%d")).days
                            max_unresolved = max(max_unresolved, 0, days)
                        except ValueError:
                            pass
                bundle.features["exchange_inquiry_unresolved_days"] = FeatureValue(
                    value=max_unresolved, as_of=bundle.as_of_date, source="lixinger:inquiry", quality="ok"
                )

    def _populate_lockup_and_depth_features(self, bundle: SecurityFeatureBundle) -> None:
        releases = self._safe_call(
            lambda: self.akshare.fetch_restricted_releases(bundle.security.code, bundle.as_of_date),
            [],
            bundle.errors,
            "restricted_release",
        )
        if getattr(self.akshare, "last_error", None):
            bundle.errors.append(str(self.akshare.last_error))
        if releases:
            as_of_dt = datetime.strptime(bundle.as_of_date, "%Y-%m-%d")
            min_days = 999
            total_val = 0.0
            total_ratio = 0.0
            has_ratio = False
            has_pe = False
            upcoming_count = 0
            for r in releases:
                udt = str(r.get("解禁时间", r.get("unlock_date", "")))[:10]
                try:
                    d = (datetime.strptime(udt, "%Y-%m-%d") - as_of_dt).days
                    if d < 0 or d > 90:
                        continue
                    min_days = min(min_days, d)
                except ValueError:
                    continue
                upcoming_count += 1
                val = r.get("实际解禁市值")
                if val is None or val == "":
                    val = r.get("解禁市值", r.get("unlock_value", 0))
                total_val += safe_float(val, 0)
                ratio_pct = r.get("占解禁前流通市值比例")
                rv_pct = finite_float(ratio_pct)
                if rv_pct is not None:
                    # EastMoney/AkShare percentage column is always in percent (e.g. 0.8 = 0.8%)
                    total_ratio += rv_pct / 100.0
                    has_ratio = True
                else:
                    rv_dec = finite_float(r.get("unlock_ratio_90d"))
                    if rv_dec is not None:
                        total_ratio += rv_dec / 100.0 if rv_dec > 1.0 else rv_dec
                        has_ratio = True
                utype = str(r.get("限售股类型", ""))
                if "首发原股东" in utype or "首发战略配售" in utype:
                    has_pe = True
            if min_days < 999:
                bundle.features["days_to_unlock"] = FeatureValue(
                    value=min_days, as_of=bundle.as_of_date, source="akshare:restricted_release", quality="ok"
                )
            if upcoming_count > 0:
                bundle.features["pre_ipo_pe_unlocking"] = FeatureValue(
                    value=has_pe, as_of=bundle.as_of_date, source="akshare:restricted_release", quality="ok"
                )
            if has_ratio:
                bundle.features["unlock_ratio_90d"] = FeatureValue(
                    value=round(total_ratio, 6),
                    as_of=bundle.as_of_date,
                    source="akshare:restricted_release",
                    quality="ok",
                )
            adv_fv = bundle.features.get("adv20")
            if total_val > 0 and adv_fv and adv_fv.value and adv_fv.value > 0:
                bundle.features["unlock_value_to_adv20"] = FeatureValue(
                    value=round(total_val / float(adv_fv.value), 2),
                    as_of=bundle.as_of_date,
                    source="derived:unlock+candlestick",
                    quality="ok",
                )

        top5 = self._safe_call(
            lambda: self.akshare.fetch_orderbook_top5_amount(bundle.security.code),
            None,
            bundle.errors,
            "orderbook",
        )
        if getattr(self.akshare, "last_error", None):
            bundle.errors.append(str(self.akshare.last_error))
        if top5 is not None:
            bundle.features["top5_depth_amount"] = FeatureValue(
                value=round(top5, 2), as_of=bundle.as_of_date, source="akshare:bid_ask", quality="ok"
            )
