"""
mark_hof_records.py — promote the current record book into the published baseline.

Runs AFTER a successful render, immediately before the cron commits. Keeping it
separate from build_hof.py is deliberate: the baseline must only advance when an
edition actually publishes, otherwise a mid-pipeline failure would swallow the
announcement and the record would change in silence.

Usage:
  python scripts/mark_hof_records.py [--hof hof.json] [--state state/hof_records.json]
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hof", default="hof.json")
    ap.add_argument("--state", default="state/hof_records.json")
    args = ap.parse_args()

    hof_path = Path(args.hof)
    if not hof_path.exists():
        print(f"[hof-mark] no {hof_path} — nothing to record")
        return 1

    try:
        hof = json.loads(hof_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        print(f"[hof-mark] {hof_path} is not valid JSON: {e}")
        return 1

    records = hof.get("records") or []
    if not records:
        print("[hof-mark] hof.json carries no records — refusing to write an empty baseline")
        return 1

    seasons = hof.get("seasons") or []
    live = seasons[-1] if seasons else {}
    snapshot = {
        "captured_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "season": str(live.get("season") or ""),
        "week": live.get("weeks_played"),
        "records": {
            r["label"]: {
                "value": r.get("value", ""),
                "holder": r.get("holder", ""),
                "detail": r.get("detail", ""),
            }
            for r in records
            if r.get("label")
        },
        # What this edition announced, kept for audit. Empty = quiet week.
        "changes_announced": hof.get("record_book_changes") or [],
    }

    out = Path(args.state)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(snapshot, indent=1), encoding="utf-8")
    print(f"[hof-mark] baseline written: {out} "
          f"({len(snapshot['records'])} records, season {snapshot['season']} "
          f"week {snapshot['week']}, {len(snapshot['changes_announced'])} change(s) announced)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
