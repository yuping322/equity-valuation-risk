import runpy
from datetime import datetime
from pathlib import Path
import pytest

helpers = runpy.run_path(str(Path(__file__).parents[2] / "scripts/evr_schedule.py"))
resolve = helpers["resolve"]


def test_overnight_reports_and_retries():
    assert resolve("watch", datetime(2026, 12, 26, 4), "3,43 14 * * 1-5") == (
        "2026-12-25",
        "fast",
        2,
        "2026-12-25-fast-22",
    )
    assert (
        resolve("weekly", datetime(2026, 12, 27, 4), "7,47 12 * * 6")[0] == "2026-12-26"
    )
    assert resolve("watch", datetime(2026, 12, 28, 9), "3,43 0 * * 1-5")[1:3] == (
        "full",
        4,
    )
    assert resolve("watch", datetime(2026, 12, 28), "", "2026-12-20", "fast", "3") == (
        "2026-12-20",
        "fast",
        3,
        "",
    )
    with pytest.raises(ValueError):
        resolve("watch", datetime(2026, 12, 27, 4), "3,43 14 * * 1-5")


def test_reject_old_or_incomplete_output(tmp_path):
    p = tmp_path / "flash.json"
    p.write_text('{"as_of":"2026-12-25","stage":"fast","warnings":["tushare: error"]}')
    for start in [0, p.stat().st_mtime_ns + 1]:
        with pytest.raises(ValueError):
            helpers["validate"](p, "2026-12-25", "fast", start)
