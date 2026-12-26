"""Resolve scheduled report dates in Shanghai and validate newly produced outputs."""

import json
import os
import sys
from datetime import datetime, timedelta, date
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")


def resolve(kind, now, cron, requested="", stage="both", days="2"):
    if not cron:
        target = date.fromisoformat(requested or now.date().isoformat())
        if target > now.date() or int(days) < 1:
            raise ValueError("Invalid as-of or lookback")
        return (
            target.isoformat(),
            "weekly" if kind == "weekly" else stage,
            int(days),
            "",
        )
    hour = int(cron.split()[1]) + 8
    scheduled = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if scheduled > now:
        scheduled -= timedelta(days=1)
    if now - scheduled >= timedelta(hours=18) or (
        scheduled.weekday() != 5 if kind == "weekly" else scheduled.weekday() >= 5
    ):
        raise ValueError("Stale calendar slot. Check Actions and backfill explicitly.")
    stage = "weekly" if kind == "weekly" else ("full" if hour == 8 else "fast")
    target = scheduled.date().isoformat()
    return (
        target,
        stage,
        4 if scheduled.weekday() == 0 else 2,
        f"{target}-{stage}-{hour:02d}",
    )


def validate(path, target, stage, started):
    if not path.is_file() or path.stat().st_mtime_ns < started:
        raise ValueError(f"Missing fresh report: {path}")
    data = json.loads(path.read_text())
    if data["as_of"] != target:
        raise ValueError("Unexpected report date")
    if stage == "weekly":
        stats = data["summary"]
        if stats["evaluated_candidates"] < 4000 or stats["unique_matched_count"] != len(
            data["all_matched"]
        ):
            raise ValueError("Incomplete weekly A-share report")
    elif data["stage"] != stage or any(
        str(w).startswith(("tushare:", "TUSHARE_TOKEN"))
        for w in data.get("warnings", [])
    ):
        raise ValueError("Incomplete earnings watch. Check stage and Tushare coverage.")


def main(kind):
    import time

    env = os.environ
    now = datetime.now(TZ)
    marker = Path(env["RUNNER_TEMP"]) / "report-start"
    if env.get("VERIFY"):
        started, day, stage, slot = json.loads(marker.read_text())
    else:
        day, stage, days, slot = resolve(
            kind,
            now,
            env.get("CRON"),
            env.get("AS_OF"),
            env.get("STAGE") or "both",
            env.get("DAYS") or "2",
        )
    root = Path("evr_state")
    receipt = root / "schedules" / f"{slot}.json"
    if env.get("VERIFY"):
        report = (
            root / "weekly" / f"snapshot_{day}.json"
            if kind == "weekly"
            else root / "earnings/reports" / f"earnings_flash_{day}.json"
        )
        validate(report, day, stage, started)
        if slot:
            receipt.parent.mkdir(exist_ok=True)
            receipt.write_text(
                json.dumps({"completed": now.isoformat(), "run": env["GITHUB_RUN_ID"]})
                + "\n"
            )
        return
    marker.write_text(json.dumps([time.time_ns(), day, stage, slot]))
    skip = bool(slot and receipt.exists())
    with open(env["GITHUB_OUTPUT"], "a") as stream:
        print(
            f"target_date={day}\nstage={stage}\ndays={days}\nskip={str(skip).lower()}",
            file=stream,
        )
    msg = f"EVR {slot or day} · {stage} · {now.isoformat()} · {'already completed' if skip else 'run'}"
    print(msg)
    with open(env["GITHUB_STEP_SUMMARY"], "a") as stream:
        print(msg + "\n", file=stream)


if __name__ == "__main__":
    main(sys.argv[1])
