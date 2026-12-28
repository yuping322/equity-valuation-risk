from __future__ import annotations

from equity_valuation_risk.common.numerics import parse_iso_date

import csv
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

from equity_valuation_risk.earnings.domain.models import EarningsEventSnapshot
from equity_valuation_risk.earnings.storage.providers import MarketDataProvider
from equity_valuation_risk.common.numerics import safe_int, safe_float


def _opt_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    from equity_valuation_risk.common.numerics import finite_float

    return finite_float(val)


def _opt_bool(val: Any, default: bool = False) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "y")


def parse_snapshot_record(row: dict[str, Any]) -> EarningsEventSnapshot:
    """将 JSON 字典或 CSV 行解析为标准 EarningsEventSnapshot，兼容字段别名。"""
    stock_code = str(row.get("stock_code") or row.get("symbol") or "").strip()
    if not stock_code:
        raise ValueError("事件记录缺少 stock_code / symbol")
    stock_name = str(row.get("stock_name") or stock_code).strip()

    raw_notice = row.get("notice_datetime") or row.get("announce_time")
    if isinstance(raw_notice, datetime):
        notice_dt = raw_notice
    elif raw_notice:
        try:
            notice_dt = datetime.fromisoformat(str(raw_notice).strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{stock_code} notice_datetime 格式非法: {raw_notice!r}") from exc
    else:
        notice_dt = datetime(2026, 1, 15, 18, 0)

    raw_t0 = row.get("t0_trade_date") or row.get("trade_date")
    if isinstance(raw_t0, date) and not isinstance(raw_t0, datetime):
        t0_d = raw_t0
    elif raw_t0:
        parsed_t0 = parse_iso_date(raw_t0)
        if parsed_t0 is None:
            raise ValueError(f"{stock_code} t0_trade_date 格式非法: {raw_t0!r}")
        t0_d = parsed_t0
    else:
        t0_d = notice_dt.date()

    forecast_mid = _opt_float(row.get("forecast_np_mid", row.get("guidance_mid")))
    if forecast_mid is None:
        raise ValueError(f"{stock_code} 缺少 forecast_np_mid / guidance_mid")

    forecast_yoy = _opt_float(row.get("forecast_np_yoy"))
    if forecast_yoy is None:
        forecast_yoy = 0.0

    consensus_np = _opt_float(row.get("consensus_np", row.get("cons_fy0")))

    return EarningsEventSnapshot(
        stock_code=stock_code,
        stock_name=stock_name,
        notice_datetime=notice_dt,
        t0_trade_date=t0_d,
        report_period=str(row.get("report_period") or "unknown"),
        forecast_np_mid=forecast_mid,
        forecast_np_yoy=forecast_yoy,
        forecast_deducted_np_yoy=_opt_float(row.get("forecast_deducted_np_yoy", row.get("deducted_np_yoy"))),
        forecast_deducted_np_mid=_opt_float(row.get("forecast_deducted_np_mid", row.get("deducted_np_mid"))),
        consensus_np=consensus_np,
        analyst_count=safe_int(row.get("analyst_count"), 0),
        days_since_consensus_update=int(days_val) if (days_val := _opt_float(row.get("days_since_consensus_update"))) is not None else 999,
        implied_anchor_np=_opt_float(row.get("implied_anchor_np")),
        revision_up_diffusion=_opt_float(row.get("revision_up_diffusion")),
        valuation_percentile=_opt_float(row.get("valuation_percentile")),
        pre_10d_return=safe_float(row.get("pre_10d_return"), 0.0),
        t0_open_gap=safe_float(row.get("t0_open_gap", row.get("gap_ret")), 0.0),
        t0_intraday_return=safe_float(row.get("t0_intraday_return"), 0.0),
        t0_close_return=safe_float(row.get("t0_close_return", row.get("open_day_ret")), 0.0),
        t0_upper_shadow_ratio=safe_float(row.get("t0_upper_shadow_ratio"), 0.0),
        t0_vol_ratio_20d=vol_val if (vol_val := _opt_float(row.get("t0_vol_ratio_20d"))) is not None else 1.0,
        t0_is_limit_up_one_word=_opt_bool(row.get("t0_is_limit_up_one_word"), False),
        on_lhb=_opt_bool(row.get("on_lhb"), False),
        lhb_inst_buy_exists=_opt_bool(row.get("lhb_inst_buy_exists"), False),
        lhb_inst_sell_exists=_opt_bool(row.get("lhb_inst_sell_exists"), False),
        lhb_net_buy_amount=safe_float(row.get("lhb_net_buy_amount"), 0.0),
        ttm_ocf_to_np=_opt_float(row.get("ttm_ocf_to_np")),
        ar_yoy_minus_rev_yoy=_opt_float(row.get("ar_yoy_minus_rev_yoy")),
        goodwill_to_equity=_opt_float(row.get("goodwill_to_equity")),
        inventory_days_yoy=_opt_float(row.get("inventory_days_yoy")),
    )


def load_snapshots_from_file(path: str | Path) -> list[EarningsEventSnapshot]:
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"输入文件不存在: {file_path}")

    suffix = file_path.suffix.lower()
    if suffix == ".json":
        raw = json.loads(file_path.read_text(encoding="utf-8"))
        records = raw["events"] if isinstance(raw, dict) and "events" in raw else raw
        if not isinstance(records, list):
            raise ValueError("JSON 输入必须为数组或包含 'events' 数组的对象")
        return [parse_snapshot_record(r) for r in records if isinstance(r, dict)]

    if suffix == ".csv":
        with file_path.open("r", encoding="utf-8", newline="") as fp:
            reader = csv.DictReader(fp)
            return [parse_snapshot_record(row) for row in reader]

    raise ValueError(f"不支持的文件格式: {suffix}（仅支持 .json / .csv）")


class LocalFileProvider(MarketDataProvider):
    """离线本地 JSON/CSV 数据源，无需 Tushare Token 即可跑通全量流水线。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._events = load_snapshots_from_file(self.path)

    def fetch_all_events(self) -> list[EarningsEventSnapshot]:
        return list(self._events)

    def fetch_daily_events(self, trade_date: date) -> list[EarningsEventSnapshot]:
        return [e for e in self._events if e.t0_trade_date == trade_date]

    def fetch_forward_returns(
        self, stock_code: str, t0_date: date, horizons: list[int] | None = None
    ) -> dict[int, float]:
        if horizons is None:
            horizons = [5, 10, 20]
        return {}
