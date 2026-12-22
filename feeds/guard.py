"""Decide whether a workflow run should build the page. Standard library only: runs before pip install.

GitHub starts scheduled runs anywhere from 1 to 20 hours late, so the workflow asks every hour
and this decides what to do whenever a run actually starts (all times IST):

- 00:00-03:00  too early for fresh news: wait until 03:00, then build.
- 03:00 on     build if today's page (built after 03:00) doesn't exist yet, otherwise skip.
- Manual runs  build, unless the last build was under refresh.min_minutes ago (or force is set).

    python3 feeds/guard.py check   # may sleep; runs outside the build lock
    python3 feeds/guard.py build   # re-checks inside the lock, on a fresh checkout
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

IST = timezone(timedelta(hours=5, minutes=30))
ROOT = Path(__file__).resolve().parent.parent


def decide(event: str, force: bool, now: datetime, last: Optional[datetime],
           min_minutes: int = 60) -> tuple[bool, float, str]:
    """→ (build?, seconds to wait first, reason)."""
    if event != "schedule":
        if not force and last is not None and now - last < timedelta(minutes=min_minutes):
            return False, 0, f"last build was at {last:%H:%M} IST; refreshes are limited to one per {min_minutes} min"
        return True, 0, "manual run"
    start = now.replace(hour=3, minute=0, second=0, microsecond=0)
    if now < start:
        return True, (start - now).total_seconds(), "waiting until 03:00 IST"
    if last is not None and last >= start:
        return False, 0, "this morning's page is already built"
    return True, 0, "today's page isn't built yet"


def last_build() -> Optional[datetime]:
    snaps = sorted((ROOT / "data" / "days").glob("*.json"))
    if not snaps:
        return None
    return datetime.fromisoformat(json.loads(snaps[-1].read_text())["generated_at"]).astimezone(IST)


def main(stage: str) -> None:
    m = re.search(r"refresh:.*min_minutes:\s*(\d+)", (ROOT / "feeds.yaml").read_text())
    run, wait, why = decide(os.environ.get("EVENT", ""), os.environ.get("FORCE") == "true",
                            datetime.now(IST), last_build(), int(m.group(1)) if m else 60)
    print(f"::notice::{'Building' if run else 'Skipping build'}: {why}", flush=True)
    if stage == "check" and run and wait:
        time.sleep(wait + 5)
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        out.write(f"run={'true' if run else 'false'}\n")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "check")
