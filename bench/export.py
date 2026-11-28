"""Aggregate scored runs by mode -> bench/results/{summary,lead_time_by_day,runs}.csv (spec §11).

CLI: python -m bench.export
"""

from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path
from statistics import mean, stdev

RESULTS = Path(__file__).resolve().parent / "results"
MODES = ("baseline", "meko")
REPRODUCE = (
    "make load && (per seed, per mode: POST /runs or the bench runner) && "
    "uv run python -m bench.score --run-id <run_id> && uv run python -m bench.export"
)

RunMetric = tuple[str, str, int, str, int | None, float]  # run_id, mode, seed, name, day, value


def _stats(vals: list[float]) -> tuple[float | None, float | None]:
    if not vals:
        return None, None
    return mean(vals), stdev(vals) if len(vals) > 1 else 0.0


def aggregate(rows: list[RunMetric]) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """-> (summary rows: metric x mode mean/std/n, lead-time-by-day rows: day x mode mean)."""
    totals: dict[tuple[str, str], list[float]] = defaultdict(list)
    daily: dict[tuple[int, str], list[float]] = defaultdict(list)
    for _, mode, _, name, day, value in rows:
        if day is None:
            totals[(name, mode)].append(value)
        elif name == "lead_time":
            daily[(day, mode)].append(value)
    summary: list[dict[str, object]] = []
    for metric in sorted({n for n, _ in totals}):
        row: dict[str, object] = {"metric": metric}
        for m in MODES:
            row[f"{m}_mean"], row[f"{m}_std"] = _stats(totals[(metric, m)])
        row.update({f"n_{m}": len(totals[(metric, m)]) for m in MODES})
        summary.append(row)
    by_day: list[dict[str, object]] = [
        {"day": d, **{m: _stats(daily[(d, m)])[0] for m in MODES}} for d in sorted({d for d, _ in daily})
    ]
    return summary, by_day


def _write(path: Path, rows: list[dict[str, object]], fields: list[str]) -> None:
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def main() -> None:
    from sqlalchemy import select

    from api.db import Metric, Run, SessionLocal

    with SessionLocal() as s:
        rows: list[RunMetric] = [
            (r, mo, se, n, d, v)
            for r, mo, se, n, d, v in s.execute(
                select(Run.run_id, Run.mode, Run.seed, Metric.name, Metric.day, Metric.value)
                .join(Metric, Metric.run_id == Run.run_id)
                .order_by(Run.run_id, Metric.name, Metric.day)
            )
        ]
    RESULTS.mkdir(parents=True, exist_ok=True)
    summary, by_day = aggregate(rows)
    fields = ["metric"] + [f"{m}_{k}" for m in MODES for k in ("mean", "std")] + [f"n_{m}" for m in MODES]
    _write(RESULTS / "summary.csv", summary, fields)
    _write(RESULTS / "lead_time_by_day.csv", by_day, ["day", *MODES])
    keys = ["run_id", "mode", "seed", "name", "day", "value"]
    _write(RESULTS / "runs.csv", [dict(zip(keys, r, strict=True)) for r in rows], keys)
    print(f"wrote {RESULTS}/summary.csv ({len(summary)} metrics, {len({r[0] for r in rows})} runs)")
    print(f"reproduce: {REPRODUCE}")


if __name__ == "__main__":
    main()
