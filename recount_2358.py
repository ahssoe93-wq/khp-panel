#!/usr/bin/env python3
"""KHP Panel 23:58 confirmation recount (v6.2.23, item 2).

Run from cron on the VPS (install.sh adds it):
    28 17 * * * /opt/khp-panel/.venv/bin/python /opt/khp-panel/recount_2358.py >> /opt/khp-panel/backups/cron.log 2>&1
(17:28 UTC = 23:58 Myanmar time.)

Why: the closing-total ledger freezes each day at midnight as it
stands in the staged rows (stage_and_freeze_sold, lazy freeze on the
first scan of the new day) — so a day's frozen total is only as exact
as the LAST scan before midnight. If nobody opens the dashboard late
in the evening, sales made after that last scan are missed. This
recount runs one fresh /api/key-overview scan per user with servers
(admin + every reseller) at 23:58, so the staged rows are the final
scan of the day and the midnight freeze is exact. The freeze time
itself is unchanged (midnight).

How: the panel's own Flask test client, one GET /api/key-overview
per user with a session set for that user — the endpoint runs the
full live scan and stages that user's today rows, exactly like a
dashboard load. OVERVIEW_CACHE is cleared before each call: a cached
call returns early WITHOUT staging, so the recount must force a
fresh scan. A failed/partial scan stages nothing (the endpoint
skips staging then), and the script logs it and exits 1 — the
previous staged rows stay, so the freeze still has something.
Logs go to stdout (cron appends them to backups/cron.log).
Exit 0 when every user's recount is ok, 1 otherwise.
"""
import os
import sys
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import app, OVERVIEW_CACHE, get_db  # noqa: E402

MM = timezone(timedelta(hours=6, minutes=30))


def _now():
    return datetime.now(MM).strftime("%Y-%m-%d %H:%M:%S")


def main():
    with app.app_context():
        db = get_db()
        users = {r["username"]: dict(r) for r in db.execute(
            "SELECT username, role, display_name FROM users").fetchall()}
        owners = [r["owner"] for r in db.execute(
            "SELECT DISTINCT owner FROM servers ORDER BY owner").fetchall()]
        # Every owner is a username; admin owns servers too. Unknown
        # owners (deleted user) are skipped, never guessed.
        todo = [(o, users[o]) for o in owners if o in users]
        if not todo:
            print("%s recount: no users with servers, nothing to do"
                  % _now())
            return 0
        failed = []
        with app.test_client() as client:
            for username, u in todo:
                OVERVIEW_CACHE.clear()
                with client.session_transaction() as sess:
                    sess["logged_in"] = True
                    sess["username"] = username
                    sess["role"] = u["role"]
                    sess["display_name"] = (
                        u["display_name"] or username)
                try:
                    resp = client.get("/api/key-overview")
                    j = resp.get_json(silent=True) or {}
                except Exception as exc:  # noqa: BLE001
                    print("%s recount %s: request FAILED: %s"
                          % (_now(), username, exc))
                    failed.append(username)
                    continue
                if resp.status_code != 200 or not j.get("ok"):
                    print("%s recount %s: FAILED (HTTP %s, ok=%s)"
                          % (_now(), username, resp.status_code,
                             j.get("ok")))
                    failed.append(username)
                    continue
                # v6.2.49 (item 12): a partial scan stages only the
                # servers that answered — the rest of the day stays
                # unstaged. A stale-cache "ok" used to mask that, so
                # partial counts as FAILED here (exit 1) even though
                # the good servers did stage. The failed servers are
                # the ones with a null online count in the payload.
                if j.get("partial"):
                    _names = {str(r["id"]): r["name"] for r in
                              db.execute("SELECT id, name FROM servers")}
                    _down = [_names.get(sid, sid) for sid, v in
                             (j.get("per_server_online") or {}).items()
                             if v is None]
                    print("%s recount %s: PARTIAL (down: %s)"
                          % (_now(), username,
                             ", ".join(_down) if _down else "?"))
                    failed.append(username)
                    continue
                stats = j.get("stats") or {}
                print("%s recount %s: ok (total=%s active=%s)"
                      % (_now(), username, stats.get("total"),
                         stats.get("active")))
        OVERVIEW_CACHE.clear()
        if failed:
            print("%s recount: FAILED for: %s"
                  % (_now(), ", ".join(failed)))
            return 1
        print("%s recount: all %d user(s) ok" % (_now(), len(todo)))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
