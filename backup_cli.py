#!/usr/bin/env python3
"""KHP Panel nightly backup + cleanup (v6.2.0).

Run from cron on the VPS (install.sh adds it):
    30 20 * * * /opt/khp-panel/.venv/bin/python /opt/khp-panel/backup_cli.py >> /opt/khp-panel/backups/cron.log 2>&1
(20:30 UTC = 03:00 Myanmar time.)

Order is the safety rule: create the backup FIRST, and run the
cleanup ONLY if the backup succeeded — never delete keys without a
good backup in hand. Exit 0 when both steps are ok, 1 otherwise.
Logs go to stdout (cron appends them to backups/cron.log).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import app, create_backup, run_cleanup  # noqa: E402


def main():
    with app.app_context():
        b = create_backup()
        if b.get("ok"):
            print("backup ok: %(file)s (%(size)s bytes, %(servers)s "
                  "servers, %(users)s users)" % b)
        else:
            print("backup FAILED: %s" % b.get("error"))
            return 1
        c = run_cleanup(dry_run=False)
        if c.get("ok"):
            print("cleanup ok: servers=%(servers)s checked=%(checked)s "
                  "deleted=%(deleted)s failed=%(failed)s" % c)
            return 0
        print("cleanup FAILED: %s" % c.get("error"))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
