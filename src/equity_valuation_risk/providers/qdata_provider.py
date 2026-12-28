"""Real ``quant-data-platform`` (qdata) PIT snapshot provider and composite fallback provider."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import infer_period_slot, require_iso_date

import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from equity_valuation_risk.core.ledger import is_pit_available

from .protocol import (
    DataProvider,
    format_report_period,
    infer_archetype,
    normalize_cn_symbol,
)


def _qdata_root(directory: str | Path) -> Path:
    """Accept the lake root or its manifests folder. open_client adds snapshots/ itself."""
    path = Path(directory).expanduser()
    if path.name == "snapshots" and not (path / "snapshots").is_dir():
        return path.parent
    return path


def _sf(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _f0(val: float | None) -> float:
    return float(val) if val is not None else 0.0


def _date_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s in ("", "NaT", "None", "nan"):
        return ""
    return s[:10]


def _statutory_filing_deadline(period_end: str) -> str:
    if len(period_end) < 10:
        return ""
    year_s, md = period_end[:4], period_end[5:10]
    if not year_s.isdigit():
        return ""
    year = int(year_s)
    if md == "03-31":
        return f"{year}-04-30"
    if md == "06-30":
        return f"{year}-08-31"
    if md == "09-30":
        return f"{year}-10-31"
    if md == "12-31":
        return f"{year + 1}-04-30"
    return ""


class QDataProvider:
    """Point-in-time read-only provider backed by ``quant-data-platform`` snapshots.

    Uses lazy ``qdata`` imports so EVR remains zero-hard-dependency when ``qdata``
    is not installed. When instantiated without ``snapshot_dir`` or ``client``,
    ``is_available`` is ``False`` and ``fetch_ledger`` raises ``NotImplementedError``.
    """

    def __init__(
        self,
        snapshot_dir: str | Path | None = None,
        dsn: str | None = None,
        *,
        snapshot_id: str = "latest",
        strict_next_day_pit: bool = False,
        client: Any | None = None,
    ) -> None:
        self.snapshot_dir = _qdata_root(snapshot_dir) if snapshot_dir is not None else None
        self.dsn = dsn
        self.snapshot_id = snapshot_id
        self.strict_next_day_pit = strict_next_day_pit
        self._client = client
        self._injected_client = client is not None

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        if self.snapshot_dir is None:
            raise NotImplementedError(
                "QDataProvider requires snapshot_dir (or a qdata DataClient instance)."
            )
        try:
            from qdata.api import open_client
        except ImportError as exc:
            raise RuntimeError(
                "quant-data-platform (qdata) is not installed in this environment."
            ) from exc
        self._client = open_client(self.snapshot_dir, snapshot=self.snapshot_id)
        return self._client

    @property
    def is_available(self) -> bool:
        if self._injected_client:
            return True
        if self.snapshot_dir is None or not self.snapshot_dir.is_dir():
            return False
        try:
            client = self._get_client()
            # A cached client can lack CURRENT. A pinned ID can also be absent.
            sid = client.resolved_snapshot_id
            return bool(sid and client.catalog.snapshot_exists(sid))
        except (OSError, RuntimeError, ValueError, ImportError, KeyError):
            return False

    def _fetch_table(
        self,
        client: Any,
        dataset: str,
        *,
        symbol: str,
        alt_symbol: str = "",
        as_of_dt: date,
        start_dt: date | None = None,
        end_dt: date | None = None,
        pit: bool = True,
        warnings: list[str],
    ) -> list[dict[str, Any]]:
        from qdata.api import DataQuery

        candidates = (symbol, alt_symbol) if alt_symbol and alt_symbol != symbol else (symbol,)
        for cand in candidates:
            kwargs: dict[str, Any] = {
                "dataset": dataset,
                "instruments": (cand,),
                "snapshot_id": self.snapshot_id,
            }
            if start_dt is not None:
                kwargs["start"] = start_dt
            if end_dt is not None:
                kwargs["end"] = end_dt
            if pit:
                kwargs["knowledge_time"] = as_of_dt

            try:
                res = client.query(DataQuery(**kwargs))
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                warnings.append(f"qdata:{dataset} query failed for {cand}: {exc}")
                continue

            df = getattr(res, "data", None)
            if df is not None and not getattr(df, "empty", True):
                return list(df.to_dict(orient="records"))
        return []

    def _keep_pit(self, pub_date: str, period_end: str, as_of: str) -> bool:
        pit_dt = pub_date or _statutory_filing_deadline(period_end)
        if not pit_dt:
            return False
        if self.strict_next_day_pit:
            from .lixinger_provider import next_trading_day_open

            try:
                avail = next_trading_day_open(pit_dt)
            except ValueError:
                return False
            return is_pit_available(avail, as_of)
        return is_pit_available(pit_dt, as_of)

    def _build_period(self, period_end: str, row: dict[str, Any]) -> dict[str, Any]:
        pub_date = (
            _date_str(row.get("pub_date"))
            or _statutory_filing_deadline(period_end)
            or period_end
        )
        from .lixinger_provider import next_trading_day_open

        try:
            known_at = next_trading_day_open(pub_date) if len(pub_date) == 10 else ""
        except ValueError:
            known_at = ""

        def _g(*keys: str) -> float | None:
            for k in keys:
                v = _sf(row.get(k))
                if v is not None:
                    return v
            return None

        revenue = _g("total_revenue", "operating_revenue", "total_operating_revenue")
        cost_of_rev = _g("operating_cost", "total_operating_cost")
        gross_profit = (
            round(revenue - cost_of_rev, 4)
            if (revenue is not None and cost_of_rev is not None)
            else None
        )
        sale_exp = _g("sale_expense")
        admin_exp = _g("admin_expense")
        sga = (
            round((sale_exp or 0.0) + (admin_exp or 0.0), 4)
            if (sale_exp is not None or admin_exp is not None)
            else None
        )
        rd_exp = _g("research_expense")
        monetary_funds = _g("cash_equivalents")
        cce_end = _g("cash_and_equivalents_end")
        interest_inc = _g("interest_income")

        return {
            "report_period": period_end,
            "period_type": (
                _pt if (_pt := infer_period_slot("", period_end)) != "UNKNOWN" else "FY"
            ),
            "published_date": pub_date,
            "known_at": known_at,
            "revenue": _f0(revenue),
            "operating_profit": _f0(_g("operating_profit")),
            "net_profit_parent": _f0(_g("net_profit_parent", "net_profit")),
            "deducted_net_profit": _f0(_g("net_profit_cut", "adjusted_net_profit")),
            "ocf": _f0(_g("operating_cf")),
            "capex": abs(_f0(_g("capex"))),
            "da": _f0(_g("depreciation_amortization")),
            "monetary_funds": _f0(monetary_funds),
            "cash_and_equivalents_end": _f0(cce_end),
            "interest_income": abs(_f0(interest_inc)),
            "interest_expense": abs(_f0(_g("interest_expense"))),
            "short_term_debt": _f0(_g("short_term_loan")),
            "noncurrent_liab_1y": _f0(_g("noncurrent_liab_1y")),
            "long_term_debt": _f0(_g("long_term_debt")),
            "bonds_payable": _f0(_g("bonds_payable")),
            "lease_liabilities": _f0(_g("operating_lease_liabilities")),
            "perpetual_bonds": _f0(_g("other_equity_instruments")),
            "accounts_receivable": _f0(_g("accounts_receivable")),
            "contract_assets": _f0(_g("contract_assets")),
            "other_receivables": _f0(_g("other_receivables")),
            "prepayments": _f0(_g("prepayments")),
            "inventory": _f0(_g("inventory")),
            "goodwill": _f0(_g("goodwill")),
            "total_assets": _f0(_g("total_assets")),
            "total_liabilities": _f0(_g("total_liabilities")),
            "parent_equity": _f0(_g("equity_parent", "total_equity")),
            "minority_equity": _f0(_g("minority_interest")),
            "notes_payable": _f0(_g("notes_payable")),
            "accounts_payable": _f0(_g("accounts_payable")),
            "fixed_assets": _f0(_g("fixed_assets")),
            "cip": _f0(_g("construction_in_progress")),
            "contract_liabilities": _f0(_g("contract_liabilities")),
            "total_rd": _f0(rd_exp),
            "fair_value_change_gain": _f0(_g("fair_value_change_income")),
            "credit_impairment_loss": _f0(_g("credit_impairment_loss")),
            "asset_impairment_loss": _f0(_g("asset_impairment_loss")),
            "cash_dividend_paid": _f0(_g("cash_dividend_paid", "dividend_interest_cash")),
            "gross_profit": gross_profit,
            "cost_of_revenue": cost_of_rev,
            "sga_expense": sga,
            "period_end": period_end,
            "report_period_label": format_report_period(period_end),
        }

    def fetch_ledger(
        self,
        symbol: str,
        as_of: str,
        lookback_years: int = 5,
    ) -> dict[str, Any]:
        if self.snapshot_dir is None and self._client is None:
            raise NotImplementedError(
                f"QDataProvider is not configured with a snapshot_dir or client "
                f"(requested symbol={symbol!r}, as_of={as_of!r}, lookback_years={lookback_years})."
            )

        client = self._get_client()
        code, secucode, _ = normalize_cn_symbol(symbol)
        as_of_date = str(as_of).strip()[:10]
        as_of_dt = require_iso_date(as_of_date, field_name='as_of')
        start_dt = date(as_of_dt.year - max(1, lookback_years) - 1, 1, 1)
        warnings: list[str] = []

        inc_rows = self._fetch_table(
            client, "financial_income", symbol=secucode, alt_symbol=code, as_of_dt=as_of_dt,
            start_dt=start_dt, end_dt=as_of_dt, pit=True, warnings=warnings,
        )
        bal_rows = self._fetch_table(
            client, "financial_balance", symbol=secucode, alt_symbol=code, as_of_dt=as_of_dt,
            start_dt=start_dt, end_dt=as_of_dt, pit=True, warnings=warnings,
        )
        cf_rows = self._fetch_table(
            client, "financial_cashflow", symbol=secucode, alt_symbol=code, as_of_dt=as_of_dt,
            start_dt=start_dt, end_dt=as_of_dt, pit=True, warnings=warnings,
        )

        # Merge three statements by report_date, sorted by pub_date ascending so restatements win
        by_dt: dict[str, dict[str, Any]] = {}
        key_pub: dict[str, dict[str, str]] = {}
        for rows in (inc_rows, bal_rows, cf_rows):
            sorted_rows = sorted(rows, key=lambda r: _date_str(r.get("pub_date")))
            for row in sorted_rows:
                rd = _date_str(row.get("report_date"))
                if len(rd) != 10:
                    continue
                row_pub = _date_str(row.get("pub_date"))
                if not self._keep_pit(row_pub, rd, as_of_date):
                    continue
                merged = by_dt.setdefault(rd, {"report_date": rd})
                pubs = key_pub.setdefault(rd, {})
                for k, v in row.items():
                    if k == "pub_date":
                        cur = _date_str(merged.get("pub_date"))
                        if row_pub and (not cur or row_pub > cur):
                            merged["pub_date"] = row_pub
                        continue
                    if v is None:
                        continue
                    if isinstance(v, float) and not math.isfinite(v):
                        continue
                    prev_pub = pubs.get(k, "")
                    if (
                        k not in merged
                        or merged[k] is None
                        or (row_pub and (not prev_pub or row_pub >= prev_pub))
                    ):
                        merged[k] = v
                        pubs[k] = row_pub

        periods: list[dict[str, Any]] = []
        for rd in sorted(by_dt.keys()):
            merged = by_dt[rd]
            pub_date = _date_str(merged.get("pub_date"))
            if not self._keep_pit(pub_date, rd, as_of_date):
                continue
            periods.append(self._build_period(rd, merged))

        # Market snapshot from stock_daily + stock_valuation (within 30d window ending at as_of)
        mkt_start = as_of_dt - timedelta(days=30)
        daily_rows = self._fetch_table(
            client, "stock_daily", symbol=secucode, alt_symbol=code, as_of_dt=as_of_dt,
            start_dt=mkt_start, end_dt=as_of_dt, pit=False, warnings=warnings,
        )
        val_rows = self._fetch_table(
            client, "stock_valuation", symbol=secucode, alt_symbol=code, as_of_dt=as_of_dt,
            start_dt=mkt_start, end_dt=as_of_dt, pit=True, warnings=warnings,
        )

        daily_rows = [
            r for r in daily_rows if _date_str(r.get("date")) and _date_str(r.get("date")) <= as_of_date
        ]
        val_rows = [
            r for r in val_rows if _date_str(r.get("date")) and _date_str(r.get("date")) <= as_of_date
        ]
        daily_rows.sort(key=lambda r: _date_str(r.get("date")))
        val_rows.sort(key=lambda r: _date_str(r.get("date")))
        latest_daily = daily_rows[-1] if daily_rows else {}
        latest_val = val_rows[-1] if val_rows else {}

        price = _f0(_sf(latest_daily.get("close")))
        market_cap = _f0(_sf(latest_val.get("market_cap")))
        float_market_cap = _f0(_sf(latest_val.get("circulating_market_cap")))
        shares = _f0(_sf(latest_val.get("total_shares")))
        if shares <= 0.0 and price > 0.0 and market_cap > 0.0:
            shares = round(market_cap / price, 2)
        if price <= 0.0 and shares > 0.0 and market_cap > 0.0:
            price = round(market_cap / shares, 4)

        market_data = {
            "as_of": _date_str(latest_daily.get("date")) or _date_str(latest_val.get("date")) or as_of_date,
            "price": price,
            "shares_outstanding": shares,
            "market_cap": market_cap,
            "float_market_cap": float_market_cap,
            "pe_ttm": (
                pe_v
                if (pe_v := _sf(latest_val.get("pe_ttm"))) is not None
                else _sf(latest_val.get("pe_ratio"))
            ),
            "pb": _sf(latest_val.get("pb_ratio")),
        }

        snapshot_resolved = getattr(client, "resolved_snapshot_id", None) or self.snapshot_id
        return {
            "instrument_id": f"CN:{code}",
            "symbol": secucode,
            "name": code,
            "market": "CN",
            "as_of": as_of_date,
            "archetype": infer_archetype("non_financial", "", ""),
            "periods": periods,
            "governance": {},
            "market_data": market_data,
            "data_sources": ["qdata"],
            "code": code,
            "provider": "qdata",
            "provenance": {
                "provider": "qdata",
                "snapshot_id": snapshot_resolved,
                "as_of": as_of_date,
                "pit_enforced": True,
                "strict_next_day_pit": self.strict_next_day_pit,
                "warnings": warnings,
            },
        }


class CompositeProvider:
    """Primary-with-fallback provider (e.g. ``QDataProvider`` primary + ``EastMoneyProvider`` fallback).

    Reads from ``primary`` first. If ``primary`` is unavailable, raises, or returns
    no periods, delegates to ``fallback``. When ``primary`` succeeds with missing
    market price or governance metadata, selectively enriches those fields from
    ``fallback`` while preserving primary's PIT financial statements.
    """

    def __init__(
        self,
        primary: DataProvider,
        fallback: DataProvider | None = None,
        *,
        enrich_market_data: bool = True,
        enrich_governance: bool = False,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.enrich_market_data = enrich_market_data
        self.enrich_governance = enrich_governance

    @property
    def is_available(self) -> bool:
        return bool(getattr(self.primary, "is_available", True) or (self.fallback is not None and getattr(self.fallback, "is_available", True)))

    def fetch_ledger(
        self,
        symbol: str,
        as_of: str,
        lookback_years: int = 5,
    ) -> dict[str, Any]:
        primary_ledger: dict[str, Any] | None = None
        primary_err: Exception | None = None

        if getattr(self.primary, "is_available", True):
            try:
                cand = self.primary.fetch_ledger(symbol, as_of, lookback_years=lookback_years)
                if cand.get("periods"):
                    primary_ledger = cand
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                primary_err = exc

        if primary_ledger is None:
            if self.fallback is not None and getattr(self.fallback, "is_available", True):
                fb = self.fallback.fetch_ledger(symbol, as_of, lookback_years=lookback_years)
                if primary_err is not None:
                    prov = dict(fb.get("provenance") or {})
                    warns = list(prov.get("warnings") or [])
                    warns.append(f"composite:primary failed ({primary_err}); fell back to {fb.get('provider')}")
                    prov["warnings"] = warns
                    fb["provenance"] = prov
                return fb
            if primary_err is not None:
                raise primary_err
            raise RuntimeError(f"No available provider returned periods for {symbol!r} as_of={as_of!r}")

        as_of_date = str(as_of).strip()[:10]
        need_mkt = self.enrich_market_data and _f0(_sf((primary_ledger.get("market_data") or {}).get("price"))) <= 0.0
        need_gov = self.enrich_governance and not primary_ledger.get("governance")
        if (need_mkt or need_gov) and self.fallback is not None and getattr(self.fallback, "is_available", True):
            try:
                fb = self.fallback.fetch_ledger(symbol, as_of, lookback_years=lookback_years)
                fb_mkt = fb.get("market_data") or {}
                fb_mkt_as_of = _date_str(fb_mkt.get("as_of"))
                fb_warns = [str(w) for w in ((fb.get("provenance") or {}).get("warnings") or [])]
                fb_is_live_leak = any(
                    "latest market snapshot rather than historical as_of" in w for w in fb_warns
                ) or bool(fb_mkt_as_of and as_of_date and fb_mkt_as_of > as_of_date)
                if need_mkt and _f0(_sf(fb_mkt.get("price"))) > 0.0:
                    if fb_is_live_leak:
                        prov = dict(primary_ledger.get("provenance") or {})
                        warns = list(prov.get("warnings") or [])
                        warns.append(
                            f"composite:rejected live/future fallback market_data for historical as_of={as_of_date}"
                        )
                        prov["warnings"] = warns
                        primary_ledger["provenance"] = prov
                    else:
                        primary_ledger["market_data"] = fb_mkt
                if need_gov and fb.get("governance"):
                    primary_ledger["governance"] = fb["governance"]
                if primary_ledger.get("name") == primary_ledger.get("code") and fb.get("name"):
                    primary_ledger["name"] = fb["name"]
                if fb.get("archetype") and str(primary_ledger.get("archetype") or "").upper() in (
                    "",
                    "INDUSTRIAL",
                    "ACCOUNTINGARCHETYPE.INDUSTRIAL",
                ):
                    primary_ledger["archetype"] = fb["archetype"]
                sources = list(primary_ledger.get("data_sources") or [])
                for s in fb.get("data_sources") or []:
                    if s not in sources:
                        sources.append(s)
                primary_ledger["data_sources"] = sources
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                prov = dict(primary_ledger.get("provenance") or {})
                warns = list(prov.get("warnings") or [])
                warns.append(f"composite:fallback enrichment failed: {exc}")
                prov["warnings"] = warns
                primary_ledger["provenance"] = prov

        return primary_ledger


__all__ = ["CompositeProvider", "QDataProvider"]
