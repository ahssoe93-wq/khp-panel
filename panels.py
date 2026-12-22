#!/usr/bin/env python3
"""Panel clients for KHP Panel v6.

Talks to the user's real servers exactly the way the proven scripts in
~/workspace/tools/telegram/ do — same endpoints, same payloads, same
lessons (see SPEC.md). No guessing: every call here mirrors a working
script (tg_xui_login.py, tg_xui_key.py, tg_xui_del.py, tg_marzban_login.py,
tg_marzban_key.py, tg_marzban_list.py, tg_marzban_del.py).

v6: inbounds are detected by PROTOCOL at runtime (never hardcode id 1);
VLESS (3X-UI only) is managed alongside Outline — one UUID on every
vless inbound, links built from streamSettings. Marzban VLESS is NOT
managed (reported only, by the seed probe).

Security: panel passwords are NEVER logged. Full ss:// / vless:// links
are built only in memory and returned to the logged-in user.
"""
import base64
import functools
import json
import secrets
import string
import threading
import time
import uuid
import urllib.parse
import urllib3
from datetime import datetime, timedelta, timezone

import requests

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

MM = timezone(timedelta(hours=6, minutes=30))


def native_ts(value):
    """v6.3.38: a backend native Created/Updated stamp -> unix
    seconds, or 0. 3X-UI's global client record carries
    createdAt/updatedAt in MILLISECONDS (its Client Information
    dialog shows both — user screenshot 2026-12-19, correcting
    the old '3X-UI gives no Created' claim); inbound-settings
    copies may carry created_at/updated_at; Marzban carries an
    ISO created_at and NO updated_at. Accept ms, seconds and
    ISO strings; anything unparseable is 0 = unknown, never
    guessed."""
    if value in (None, "", 0):
        return 0
    if isinstance(value, (int, float)):
        v = int(value)
        if v >= 10 ** 12:  # milliseconds
            v //= 1000
        return v if v > 0 else 0
    s = str(value).strip()
    if s.isdigit():
        return native_ts(int(s))
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _native_times(rec):
    """(created, updated) unix seconds from a raw backend client
    record, whichever field spelling it carries."""
    if not isinstance(rec, dict):
        return 0, 0
    created = 0
    for k in ("createdAt", "created_at", "createTime", "created"):
        created = native_ts(rec.get(k))
        if created:
            break
    updated = 0
    for k in ("updatedAt", "updated_at", "updateTime", "updated"):
        updated = native_ts(rec.get(k))
        if updated:
            break
    return created, updated

GB_BYTES = {
    400: 429496729600,
    500: 536870912000,
    # v6.2.96: every tier is exactly its GB in GiB (GB *
    # 1073741824) — display divides by 1073741824 everywhere.
    # 1000 was 1024 GiB and 1500 was 1536 GiB, so those keys
    # displayed 1024.0 / 1536.0 GB. Keys already issued at the
    # old values keep displaying that until edited; only
    # new/edited limits use these.
    1000: 1073741824000,
    1500: 1610612736000,
}
MONTHS_GB = {1: 400, 2: 1000, 3: 1500}

# connect timeout, read timeout (spec)
TIMEOUT = (5, 20)

# v6.1: how fresh a Marzban user's online_at must be to count as
# "currently online" (seconds). Marzban has no "currently connected"
# endpoint — online_at is the last time the node reported the user
# online, refreshed while they stay connected. 5 minutes matches the
# recency the Marzban admin UI itself uses.
ONLINE_WINDOW_SECS = 300

# ---------------------------------------------------------------- v6.2.7: cross-request panel caches
# make_client() used to build a fresh requests.Session and log in again
# on EVERY api call (GET / + csrf-token + POST login = 3 round trips
# before any real call), so a Sub-info tap cost 6 round trips and a
# search ~8 per server, every time — the ~10s Sub-info wait and the
# slow key loading / search the user reported (2026-11-29 19:38).
# Login artifacts now live in process memory, keyed by panel URL +
# username: the CSRF token + session cookies (3X-UI) or the JWT
# (Marzban), TTL 10 min; sub settings (subURI) 5 min; the inbounds
# list 60 s (panel writes invalidate it at once). A stale entry
# self-heals: _request re-logs in on 401/403 and refreshes the cache.
# Each client still owns its OWN Session object — only plain-data
# login artifacts are shared, so concurrent pool threads never share
# a live connection. Gunicorn runs 4 workers; each keeps its own
# cache, so a request may rarely hit a cold worker and pay one login.
_SESSION_CACHE = {}   # (url, username) -> {"ts", "csrf", "cookies"}
_TOKEN_CACHE = {}     # (url, username) -> {"ts", "token"}
_SUBURI_CACHE = {}    # (url, username) -> {"ts", "data"}
_INBOUNDS_CACHE = {}  # (url, username) -> {"ts", "data"}
# v6.2.22 (W3, U1): (url, username, client email) -> subId. The
# subId already arrives inside the cached inbounds list, but
# list_clients()/list_vless_clients() used to throw it away and
# subscription_link() then paid a fresh GET /panel/api/inbounds/get
# per tap just to read it back. Keeping it here makes a Sub-info tap
# after any list load cost 0 panel round trips. A subId is
# panel-assigned and stable for a client's lifetime; every write
# drops the inbounds cache, and _drop_inbounds_cache() drops these
# entries with it, so the miss path re-fetches instead of ever
# serving a stale link.
_SUBID_CACHE = {}
# v6.2.83: last successful Marzban health counts per backend
# (url, username) -> (clients, used, limit). Served when the full
# user list times out but the light probe proves the panel alive,
# so a slow route never paints a false DOWN with zeroed counts.
_MARZBAN_LAST_GOOD = {}
_CACHE_LOCK = threading.Lock()
# v6.2.94: per-backend write lock. _update_inbound_client does a
# whole-inbound read-modify-write; a client created between its GET
# and POST was overwritten out with no delete audit (KoKoLwin
# 2026-12-14). One write at a time per backend closes that race
# inside the panel. RLock: renew->update etc. nest on one thread.
_BACKEND_LOCKS = {}
_BACKEND_LOCKS_GUARD = threading.Lock()


def _backend_lock(key):
    with _BACKEND_LOCKS_GUARD:
        lock = _BACKEND_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _BACKEND_LOCKS[key] = lock
        return lock


def _locked_backend(fn):
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        key = getattr(self, "_cache_key", None) or (
            getattr(self, "url", ""), getattr(self, "username", ""))
        with _backend_lock(key):
            return fn(self, *args, **kwargs)
    return wrapper
SESSION_TTL = 600
SUBURI_TTL = 300
INBOUNDS_TTL = 60


def clear_panel_caches():
    """Drop every cross-request panel cache (tests + server edits)."""
    with _CACHE_LOCK:
        _SESSION_CACHE.clear()
        _TOKEN_CACHE.clear()
        _SUBURI_CACHE.clear()
        _INBOUNDS_CACHE.clear()
        _SUBID_CACHE.clear()


def _remember_subid(cache_key, email, sub_id):
    """v6.2.22 (W3, U1): remember one client's subId, seen inside a
    list fetch, so subscription_link() can answer without a fetch."""
    if cache_key is not None and email and sub_id:
        with _CACHE_LOCK:
            _SUBID_CACHE[(cache_key, email)] = sub_id


# ---------------------------------------------------------------- helpers
def add_months(date, months):
    """Calendar months, e.g. 2026-11-27 + 1 -> 2026-12-27."""
    month = date.month - 1 + months
    year = date.year + month // 12
    month = month % 12 + 1
    day = min(date.day, [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
                         31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
    return date.replace(year=year, month=month, day=day)


import re as _re

_NAME_DATE_RE = _re.compile(r"^(.*?)__(\d{1,2})[_-](\d{1,2})[_-](\d{4})$")

RENEW_DAYS = {1: 30, 2: 60, 3: 90, 4: 120, 5: 150, 6: 180}


def verify_with_retry(get_fn, expect_present=True, tries=3, delay=1):
    """Read a client/user back after a write. The panels can answer a
    read a beat behind a write (the 2026-11-27 v2 test saw renew report
    502 even though the rename had persisted), so retry briefly before
    concluding the record is missing / still there. Returns the record
    (or None) from the last attempt."""
    got = None
    for _ in range(tries):
        got = get_fn()
        if bool(got) == expect_present:
            return got
        time.sleep(delay)
    return got


def parse_name_date(name):
    """Split a client name into (base, expiry_date).

    The name convention is Name__D_M_YYYY (double underscore, no
    zero-padding); older names sometimes use dashes in the date part.
    Returns (base, date) or (name, None) when no date suffix parses.
    """
    m = _NAME_DATE_RE.match(name or "")
    if not m:
        return name, None
    try:
        d = datetime(int(m.group(4)), int(m.group(3)), int(m.group(2))).date()
    except ValueError:
        return name, None
    return m.group(1), d


def renew_name_and_date(name, old_date, months):
    """Renew maths: new date = old date + 30/60/90 days; the new name
    encodes the new date in the same Name__D_M_YYYY form. GB is unchanged
    on renew — only the name and the expiry move."""
    if months not in RENEW_DAYS:
        raise PanelError("months must be 1..6")
    new_date = old_date + timedelta(days=RENEW_DAYS[months])
    base, _ = parse_name_date(name)
    new_name = "%s__%d_%d_%d" % (base, new_date.day, new_date.month,
                                 new_date.year)
    return new_name, new_date


def rename_to_date(name, new_date):
    """New name encoding new_date in the Name__D_M_YYYY convention."""
    base, _ = parse_name_date(name)
    return "%s__%d_%d_%d" % (base, new_date.day, new_date.month,
                             new_date.year)


def rename_to_new_base(name, new_base, new_date=None):
    """Target name when the CUSTOMER name changes (v6.2.4 Edit): the
    new base + the date suffix — the new date when one is given, else
    the date the old name already carried. A dateless name stays
    dateless (no date is invented for it). The old name's separator
    is kept (triple ___ is the house convention — a double-underscore
    name stays double); a dateless name renamed with a new date gets
    the triple separator."""
    _b, old_date = parse_name_date(name)
    d = new_date if new_date is not None else old_date
    if d is None:
        return new_base
    if old_date is not None:
        sep = "___" if _b.endswith("_") else "__"
    else:
        sep = "___"
    return "%s%s%d_%d_%d" % (new_base, sep, d.day, d.month, d.year)


def _old_date_for_renew(cur, email, marzban=False):
    """The date a renew/edit starts from: the name's date, else the
    stored expiry (minus a day on 3X-UI, where expiryTime is named
    date + 1 day 00:00; as-is on Marzban, where expire is named date
    23:59), else TODAY. A key with a dateless name AND expiryTime=0
    has no old date — renewing it used to 502 ('renew: no expiry
    date'); it now renews from today (v6.2.4, H2 of the 502
    diagnosis)."""
    _base, old_date = parse_name_date(email)
    if old_date is None:
        if cur.get("expiry"):
            d = datetime.fromtimestamp(cur["expiry"], MM).date()
            old_date = d if marzban else d - timedelta(days=1)
        else:
            old_date = datetime.now(MM).date()
    return old_date


def xui_expiry_ms(new_date, at_time=None):
    """3X-UI expiryTime for a named date: +1 day 00:00 Myanmar, ms —
    unless at_time (a datetime.time) is given, when the expiry is that
    exact hour on the named date itself (v6.2.5 manual create / edit)."""
    if at_time is not None:
        return int(datetime(new_date.year, new_date.month, new_date.day,
                           at_time.hour, at_time.minute,
                           tzinfo=MM).timestamp() * 1000)
    return int((datetime(new_date.year, new_date.month, new_date.day,
                         tzinfo=MM) + timedelta(days=1)).timestamp() * 1000)


def marzban_expiry_s(new_date, at_time=None):
    """Marzban expire for a named date: 23:59 Myanmar, unix seconds —
    unless at_time (a datetime.time) is given, when the expiry is that
    exact hour on the named date itself (v6.2.5 manual create / edit)."""
    if at_time is not None:
        return int(datetime(new_date.year, new_date.month, new_date.day,
                           at_time.hour, at_time.minute,
                           tzinfo=MM).timestamp())
    return int(datetime(new_date.year, new_date.month, new_date.day,
                       23, 59, tzinfo=MM).timestamp())


def _edit_target_and_expiry(cur, email, new_date=None, new_name=None,
                            new_time=None, new_full_name=None,
                            marzban=False):
    """v6.2.5: work out (target_name, new_expiry, expiry_changed) for an
    edit. new_expiry is in the panel's native unit (ms for 3X-UI, unix
    seconds for Marzban) and is None when the edit carries no date/time
    at all; expiry_changed is True only when it actually moves.

    Rules: the typed full name (new_full_name, the Edit box) wins
    verbatim — its own date suffix, if any, is the new date. A new
    base name keeps the old date unless a new date is given. A date
    change renames to that date; a time-only change moves the expiry
    without renaming. A preset/manual key with no time keeps the
    panel default (xui: named date +1 day 00:00; marzban: 23:59)."""
    exp_fn = marzban_expiry_s if marzban else xui_expiry_ms
    cur_exp = cur.get("expiry") or 0  # seconds, everywhere
    cur_native = cur_exp if marzban else int(cur_exp * 1000)
    target = email
    new_expiry = None
    if new_full_name is not None:
        target = new_full_name
        if new_date is not None:
            new_expiry = exp_fn(new_date, new_time)
        elif new_time is not None:
            new_expiry = exp_fn(_old_date_for_renew(cur, email, marzban),
                                new_time)
    elif new_name is not None:
        target = rename_to_new_base(email, new_name, new_date)
        if new_date is not None:
            new_expiry = exp_fn(new_date, new_time)
        elif new_time is not None:
            new_expiry = exp_fn(_old_date_for_renew(cur, email, marzban),
                                new_time)
    elif new_date is not None:
        old_date = _old_date_for_renew(cur, email, marzban)
        if new_date != old_date:
            target = rename_to_date(email, new_date)
            new_expiry = exp_fn(new_date, new_time)
        elif new_time is not None:
            new_expiry = exp_fn(new_date, new_time)
    elif new_time is not None:
        new_expiry = exp_fn(_old_date_for_renew(cur, email, marzban),
                            new_time)
    changed = new_expiry is not None and new_expiry != cur_native
    return target, new_expiry, changed


def _edit_carried_plan(cur, gb_bytes, renamed,
                       carried_before_bytes=0,
                       intended_limit_bytes=None):
    """v6.2.97 (item 3): (preserved_used, intended_limit,
    backend_limit) for a 3X-UI Edit.

    3X-UI clientStats are keyed by email, so a rename orphans the
    used counter and the renamed key reads used=0. Like the
    Marzban Edit, the lifetime used is carried panel-side
    (key_carried) and the backend totalGB becomes the REMAINING
    bytes, so enforcement and the lifetime display both stay
    correct:
      rename:      preserved = carried_before + live used;
                   backend = intended - preserved.
      GB-only:     stats survive (no rename), preserved stays
                   carried_before; backend = intended -
                   carried_before (the live counter still counts
                   against it).
      neither:     backend is the live limit, untouched.
    intended defaults to the new GB, else the previous intended
    limit (backend limit + carried_before). An intended limit at
    or below the preserved used floors the backend at 1 byte —
    never 0, which would read as UNLIMITED. An unlimited key
    (intended 0) stays unlimited. Display stays lifetime
    used / intended via the caller's key_carried record."""
    carried_before = max(int(carried_before_bytes or 0), 0)
    live_used = max(int((cur or {}).get("used") or 0), 0)
    live_limit = int((cur or {}).get("limit") or 0)
    if intended_limit_bytes is not None:
        intended = int(intended_limit_bytes)
    elif gb_bytes is not None:
        intended = int(gb_bytes)
    elif live_limit:
        intended = live_limit + carried_before
    else:
        intended = 0
    if renamed:
        preserved = carried_before + live_used
        backend = max(intended - preserved, 1) if intended else 0
    elif gb_bytes is not None:
        preserved = carried_before
        backend = max(intended - preserved, 1) if intended else 0
    else:
        preserved = carried_before
        backend = live_limit
    return preserved, intended, backend


def _annotate_edit(rec, preserved, intended, backend, renamed):
    """Stamp the carried-usage outcome on an Edit result record
    (a copy — shared scan dicts are never mutated) so the caller
    can record key_carried exactly like the Marzban Edit."""
    rec = dict(rec or {})
    rec["_edit_used_preserved"] = int(preserved or 0)
    rec["_edit_intended_limit"] = int(intended or 0)
    rec["_edit_backend_limit"] = int(backend or 0)
    rec["_edit_renamed"] = bool(renamed)
    return rec


def expiry_for(months, today=None):
    """Return (expiry_date, name_suffix) for a key bought today.

    Name suffix is the expiry date, no zero-padding: D_M_YYYY.
    """
    today = today or datetime.now(MM).date()
    exp = add_months(today, months)
    return exp, "%d_%d_%d" % (exp.day, exp.month, exp.year)


def gb_to_bytes(gb):
    return GB_BYTES[gb]


def fmt_gb(nbytes):
    """Bytes -> short string, e.g. 12.4 GB / 856 MB / 0 B."""
    if nbytes is None:
        return "—"
    if nbytes >= 1073741824:
        return "%.1f GB" % (nbytes / 1073741824)
    if nbytes >= 1048576:
        return "%.0f MB" % (nbytes / 1048576)
    if nbytes >= 1024:
        return "%.0f KB" % (nbytes / 1024)
    return "%d B" % nbytes


def link_fragment(name, limit_bytes=None, expiry=None, marzban=False):
    """v6.2.97 (item 10): copy-link fragment ``Name_200GB_D_M_YYYY``.

    Name is the key name's base (its date suffix stripped); GB is
    the key's intended limit in whole GiB (the panel's GB unit);
    the date is the expiry date encoded in the key name when it
    parses, else the stored expiry's date (3X-UI expiryTime is
    named-date + 1 day 00:00 Myanmar, so an exact-midnight expiry
    names the day before; Marzban expire is named-date 23:59).
    An unlimited key (limit 0/None) omits the GB segment and a key
    with no date anywhere omits the date segment — neither is
    invented. The REAL key name is never changed by this."""
    base, named_date = parse_name_date(name or "")
    base = (base or name or "").rstrip("_")
    parts = [base] if base else []
    try:
        limit = int(limit_bytes or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit > 0:
        parts.append("%dGB" % int(round(limit / 1073741824)))
    d = named_date
    if d is None and expiry:
        try:
            exp_dt = datetime.fromtimestamp(int(expiry), MM)
        except (TypeError, ValueError, OSError, OverflowError):
            exp_dt = None
        if exp_dt is not None:
            d = exp_dt.date()
            if not marzban and (exp_dt.hour, exp_dt.minute,
                                exp_dt.second) == (0, 0, 0):
                d = d - timedelta(days=1)
    if d is not None:
        parts.append("%d_%d_%d" % (d.day, d.month, d.year))
    return "_".join(parts)


def _intended_limit_of(client):
    """The limit a link fragment should name: an Edit/move
    annotation of the INTENDED limit wins over the backend limit
    (which may be only the remaining GB after a carried-usage
    rename/move)."""
    for key in ("_intended_limit", "_edit_intended_limit"):
        v = (client or {}).get(key)
        if v:
            return int(v)
    return int((client or {}).get("limit") or 0)


def ss_b64(method, password):
    """base64(method:password) with NO '=' padding — the panel convention."""
    raw = base64.b64encode(("%s:%s" % (method, password)).encode()).decode()
    return raw.rstrip("=")


def _as_dict(v):
    """A JSON field that may arrive as a dict or a JSON string."""
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return {}
    return v or {}


def client_status(enable, expiry_unix, used, limit):
    """Shared status: active / expired / disabled / over-limit."""
    now = time.time()
    if expiry_unix and expiry_unix < now:
        return "expired"
    if not enable:
        return "disabled"
    if limit and limit > 0 and used is not None and used >= limit:
        return "over-limit"
    return "active"


def merge_xui_clients(outline, vless):
    """v6.1.5: one record per customer (email) across Outline + VLESS.

    A customer who holds BOTH an Outline key and a VLESS key on the
    same server used to count as TWO keys everywhere (dashboard totals,
    server rows, expiring/expired/low lists, online count) — e.g.
    STH-PREMIUM10 showed 200 for 100 real customers. Merge rule (same
    as the existing VLESS dedup across vless inbounds): expiry = max,
    limit = max, used = max, enable = AND, status from the merged
    values. The merged record keeps both sub-records ("outline" /
    "vless") plus both identities (Outline "id", VLESS "uuid") so key
    actions can reach both sides, and "protocol" is "both", "outline"
    or "vless" (with "protocols" listing the sides present). Order:
    Outline order first, then VLESS-only names in VLESS order."""
    by_name = {}
    order = []
    for c in outline or []:
        name = c.get("name") or ""
        if not name:
            continue
        if name not in by_name:
            by_name[name] = {"outline": None, "vless": None}
            order.append(name)
        by_name[name]["outline"] = c
    for c in vless or []:
        name = c.get("name") or ""
        if not name:
            continue
        if name not in by_name:
            by_name[name] = {"outline": None, "vless": None}
            order.append(name)
        by_name[name]["vless"] = c
    merged = []
    for name in order:
        ol = by_name[name]["outline"]
        vl = by_name[name]["vless"]
        sides = [s for s in (ol, vl) if s is not None]
        enable = all(bool(s.get("enable", True)) for s in sides)
        used = max((s.get("used") or 0) for s in sides)
        limit = max((s.get("limit") or 0) for s in sides)
        expiry = max((s.get("expiry") or 0) for s in sides)
        online = None
        if any(s.get("online") is True for s in sides):
            online = True
        elif any(s.get("online") is False for s in sides):
            online = False
        rec = {
            "name": name,
            "enable": enable,
            "used": used,
            "limit": limit,
            "expiry": expiry,
            "status": client_status(enable, expiry, used, limit),
            "protocol": ("both" if (ol and vl) else
                         "outline" if ol else "vless"),
            "protocols": (["outline"] if ol else []) +
                         (["vless"] if vl else []),
            "outline": ol,
            "vless": vl,
            "id": (ol or {}).get("id"),
            "uuid": (vl or {}).get("uuid"),
            # v6.2.22 (W3, U1): carry the subId through the merge so
            # a merged record still knows it (Outline side wins; a
            # VLESS-only client carries its VLESS subId).
            "subId": (ol or {}).get("subId") or (vl or {}).get("subId"),
            "method": (ol or {}).get("method",
                                     "chacha20-ietf-poly1305"),
            "password": (ol or {}).get("password", ""),
            # v6.3.38: native Created (earliest side) / Updated
            # (latest side) ride through the merge.
            "created_at": min(
                [s["created_at"] for s in sides
                 if s.get("created_at")], default=0),
            "native_updated_at": max(
                [s.get("native_updated_at") or 0 for s in sides],
                default=0),
        }
        if online is not None:
            rec["online"] = online
        merged.append(rec)
    return merged


class PanelError(Exception):
    pass


# ---------------------------------------------------------------- 3X-UI
class XuiClient:
    """3X-UI panel 3.3.1. Mirrors tg_xui_login.py / tg_xui_key.py / tg_xui_del.py."""

    def __init__(self, base_url, panel_path, username, password,
                 share_host, share_port):
        self.url = base_url.rstrip("/") + "/" + panel_path.strip("/")
        self.username = username
        self.password = password
        self.share_host = share_host
        self.share_port = int(share_port)
        self.session = requests.Session()
        self.csrf = None
        self._inbounds_cache = None  # raw /panel/api/inbounds/list result
        self._sub_settings_cache = None  # /panel/api/setting/defaultSettings
        # v6.2.7: cross-request session cache key + seed (skips the
        # 3-round-trip login on a warm worker).
        self._cache_key = (self.url, self.username)
        self._seed_session()

    def _seed_session(self):
        """Load a fresh cached login (CSRF token + session cookies) into
        this client's own Session. A miss or stale entry just means the
        next _request logs in normally and re-seeds the cache."""
        with _CACHE_LOCK:
            ent = _SESSION_CACHE.get(self._cache_key)
        if not ent or time.time() - ent["ts"] > SESSION_TTL:
            return
        self.csrf = ent["csrf"]
        host = urllib.parse.urlparse(self.url).hostname or ""
        for name, value in (ent.get("cookies") or {}).items():
            try:
                self.session.cookies.set(name, value, domain=host, path="/")
            except Exception:
                pass

    def login(self):
        s = self.session
        # v6.2.7: no initial GET / any more — the csrf-token endpoint
        # sets the session cookie itself (verified live on SG-Gift
        # 2026-11-29: csrf-token -> login -> inbounds/list all 200).
        # Login is now 2 round trips instead of 3.
        r = s.get(self.url + "/csrf-token", timeout=TIMEOUT, verify=False)
        try:
            self.csrf = r.json().get("obj", "")
        except Exception:
            self.csrf = ""
        if not self.csrf:
            raise PanelError("no CSRF token from panel")
        r = s.post(self.url + "/login",
                   headers={"X-CSRF-Token": self.csrf},
                   data={"username": self.username,
                         "password": self.password},
                   timeout=TIMEOUT, verify=False)
        try:
            ok = r.json().get("success", False)
        except Exception:
            ok = False
        if not ok:
            raise PanelError("panel login failed (bad username/password?)")
        # v6.2.7: remember the login for the next client on this panel.
        with _CACHE_LOCK:
            _SESSION_CACHE[self._cache_key] = {
                "ts": time.time(), "csrf": self.csrf,
                "cookies": self.session.cookies.get_dict()}

    def _headers(self):
        return {"X-CSRF-Token": self.csrf or ""}

    def _request(self, method, path, retry=True, **kwargs):
        """One API call; re-login once if the session expired."""
        if not self.csrf:
            self.login()
        kwargs.setdefault("timeout", TIMEOUT)
        kwargs.setdefault("verify", False)
        headers = dict(self._headers())
        extra = kwargs.pop("headers", None)
        if extra:
            headers.update(extra)
        r = self.session.request(method, self.url + path,
                                 headers=headers, **kwargs)
        if retry and r.status_code in (401, 403):
            self.login()
            headers = dict(self._headers())
            if extra:
                headers.update(extra)
            r = self.session.request(method, self.url + path,
                                     headers=headers, **kwargs)
        return r

    def _drop_inbounds_cache(self):
        """Clear the inbounds list everywhere it is cached (this
        instance + the cross-request cache) — called by every write."""
        self._inbounds_cache = None
        key = getattr(self, "_cache_key", None)
        if key is not None:
            with _CACHE_LOCK:
                _INBOUNDS_CACHE.pop(key, None)
                # v6.2.22 (W3, U1): a write may recreate the client
                # with a new subId — drop this backend's remembered
                # subIds with the list; the next tap re-fetches.
                for k in [k for k in _SUBID_CACHE if k[0] == key]:
                    _SUBID_CACHE.pop(k, None)

    def list_inbounds_raw(self, refresh=False):
        """Raw inbounds list from the panel (cached per instance; a write
        invalidates it). v6.2.7: also cached cross-request for 60s, so a
        dashboard scan / search / Sub-info tap on a warm worker skips
        this round trip too."""
        key = getattr(self, "_cache_key", None)
        if not refresh and key is not None:
            with _CACHE_LOCK:
                ent = _INBOUNDS_CACHE.get(key)
            if ent and time.time() - ent["ts"] < INBOUNDS_TTL:
                self._inbounds_cache = ent["data"]
                return self._inbounds_cache
        if self._inbounds_cache is None or refresh:
            r = self._request("GET", "/panel/api/inbounds/list")
            data = r.json()
            self._inbounds_cache = data.get("obj", []) or []
            if key is not None:
                with _CACHE_LOCK:
                    _INBOUNDS_CACHE[key] = {
                        "ts": time.time(), "data": self._inbounds_cache}
        return self._inbounds_cache

    def _usage_map(self, inbounds):
        """email/id -> max(up+down). The same global counter is copied
        into every inbound, so MAX across inbounds — NEVER sum."""
        usage = {}
        for inb in inbounds:
            for st in inb.get("clientStats", []) or []:
                total = (st.get("up") or 0) + (st.get("down") or 0)
                for key in (st.get("email"), st.get("id")):
                    if key:
                        usage[key] = max(usage.get(key, 0), total)
        return usage

    def detect_inbounds(self, refresh=False):
        """Detect inbounds by PROTOCOL at runtime — NEVER assume id 1.
        (v6 lesson: MK-2's Outline is id 3, STH-th45's is id 4, and MK-1
        has NO Outline inbound at all.)
        Returns {"outline": {"id", "port"} | None,
                 "vless": [{"id", "port", "network", "security", "host",
                            "path", "server_name", "mode", "fingerprint",
                            "address"}]}.
        Outline = the first shadowsocks inbound. VLESS = every vless
        inbound (WS on 443 + XHTTP on 2087 in the studied panels).
        "host" = the WS/XHTTP Host header, "server_name" = the TLS SNI
        (both from streamSettings, never rewritten). "address" = the
        connection address for the link's @host part: the inbound's
        Custom share address when shareAddrStrategy is "custom" with a
        non-empty shareAddr, else the streamSettings host.
        v6.1.8 (corrects v6.1.7, which wrongly put the share address in
        host AND server_name — SNI/host must stay the panel domain or
        the link cannot connect): only "address" ever carries the
        share address."""
        inbounds = self.list_inbounds_raw(refresh=refresh)
        outline = None
        vless = []
        for inb in inbounds:
            proto = (inb.get("protocol") or "").lower()
            if proto == "shadowsocks" and outline is None:
                outline = {"id": inb.get("id"), "port": inb.get("port")}
            elif proto == "vless":
                ss = _as_dict(inb.get("streamSettings"))
                network = (ss.get("network") or "").lower()
                security = (ss.get("security") or "").lower()
                tls = _as_dict(ss.get("tlsSettings"))
                server_name = tls.get("serverName") or ""
                fingerprint = _as_dict(tls.get("settings")).get("fingerprint") or ""
                host, path, mode = "", "", None
                if network == "ws":
                    ws = _as_dict(ss.get("wsSettings"))
                    host = ws.get("host") or server_name
                    path = ws.get("path") or ""
                elif network == "xhttp":
                    xh = _as_dict(ss.get("xhttpSettings"))
                    host = xh.get("host") or server_name
                    path = xh.get("path") or ""
                    mode = xh.get("mode") or "auto"
                # v6.1.8 (corrects v6.1.7): a VLESS inbound with a
                # Custom share address (3X-UI "Share address strategy"
                # = Custom) uses that address ONLY as the connection
                # address (@host in the link). host (WS/XHTTP Host
                # header) and server_name (TLS SNI) STAY the
                # streamSettings values — the TLS cert is for the panel
                # domain, so putting the share address in sni=/&host=
                # breaks the connection (verified live: MK-T157-186
                # links with sni=myproxy.giize.com failed to connect).
                # Applies to ANY server with a custom share address
                # (today only MK-T157-186: myproxy.giize.com). Any
                # other strategy, or an empty address, leaves the
                # address = the streamSettings host.
                share_strategy = str(
                    inb.get("shareAddrStrategy") or "").strip().lower()
                share_addr = str(inb.get("shareAddr") or "").strip()
                address = (share_addr
                           if share_strategy == "custom" and share_addr
                           else host)
                vless.append({
                    "id": inb.get("id"), "port": inb.get("port"),
                    "network": network, "security": security,
                    "host": host, "path": path,
                    "server_name": server_name, "mode": mode,
                    "fingerprint": fingerprint, "address": address,
                })
        return {"outline": outline, "vless": vless}

    def list_clients(self, refresh=False):
        """Outline clients, normalised. The Outline inbound is detected
        by protocol (first shadowsocks inbound) — a server with no
        Outline inbound (VLESS-only) returns [] instead of raising.
        Usage = MAX(up+down) across inbounds per client.
        v6.2.64: refresh=True forces a LIVE inbounds fetch, bypassing
        the 60s cross-request cache — the server page (api_clients)
        passes it so a Refresh right after a create shows the new
        key; every other caller keeps the cached path."""
        inbounds = self.list_inbounds_raw(refresh=refresh)
        usage = self._usage_map(inbounds)
        ol = self.detect_inbounds()["outline"]
        if ol is None:
            return []
        outline = None
        for inb in inbounds:
            if inb.get("id") == ol["id"]:
                outline = inb
                break
        if outline is None:
            return []
        settings = _as_dict(outline.get("settings"))
        clients = []
        for c in settings.get("clients", []) or []:
            email = c.get("email", "")
            used = usage.get(email)
            if used is None:
                used = usage.get(c.get("id"), 0)
            total_gb = c.get("totalGB") or 0
            expiry_ms = c.get("expiryTime") or 0
            expiry = expiry_ms / 1000 if expiry_ms else 0
            _nc, _nu = _native_times(c)
            clients.append({
                "name": email,
                "id": c.get("id"),
                "enable": bool(c.get("enable", True)),
                "used": used or 0,
                "limit": total_gb,
                "expiry": expiry,
                "status": client_status(bool(c.get("enable", True)),
                                        expiry, used or 0, total_gb),
                "method": c.get("method", "chacha20-ietf-poly1305"),
                "password": c.get("password", ""),
                # v6.2.22 (W3, U1): keep the subId the panel already
                # sent in this list — subscription_link() reads it
                # from here instead of re-fetching the inbound.
                # public_client() never copies it to the browser.
                "subId": c.get("subId"),
                # v6.3.38: native Created/Updated when the
                # settings copy carries them (the global record
                # read by get_client is the fuller source).
                "created_at": _nc,
                "native_updated_at": _nu,
            })
            _remember_subid(getattr(self, "_cache_key", None), email,
                            c.get("subId"))
        return clients

    def online_emails(self):
        """Emails currently connected, from POST /panel/api/clients/onlines
        (verified live on SG-Gift: {"success": true, "obj": ["email", ...]}).
        Returns None when the endpoint cannot be read — callers must then
        OMIT the online pill (unknown), never mark everyone Offline."""
        try:
            r = self._request("POST", "/panel/api/clients/onlines")
            data = r.json()
            obj = data.get("obj") if isinstance(data, dict) else None
            if isinstance(obj, list):
                return {e for e in obj if isinstance(e, str)}
        except Exception:
            pass
        return None

    def last_online_map(self):
        """v6.2.29 (W1, item 6): email -> last-online unix ms, from
        POST /panel/api/clients/lastOnline (same call shape as
        online_emails; the panel answers {"success": true, "obj":
        {email: ms, ...}}). Returns None when the endpoint cannot be
        read — the caller reports 'unknown', never an error. Values
        arrive as ms; a seconds value is normalised to ms."""
        try:
            r = self._request("POST", "/panel/api/clients/lastOnline")
            data = r.json()
            obj = data.get("obj") if isinstance(data, dict) else None
            if not isinstance(obj, dict):
                return None
            out = {}
            for email, v in obj.items():
                try:
                    ms = int(v)
                except (TypeError, ValueError):
                    continue
                if ms <= 0:
                    continue
                if ms < 10 ** 12:  # seconds -> ms
                    ms *= 1000
                out[str(email)] = ms
            return out
        except Exception:
            return None

    def list_vless_clients(self, refresh=False):
        """VLESS clients, deduped by UUID across all vless inbounds.
        One customer key = the SAME UUID client on every vless inbound
        (identical email/expiry/totalGB) — so the list merges them into
        one record per UUID. Usage = MAX(up+down) across inbounds, the
        same rule as Outline (the counter is copied, never summed).
        v6.2.64: refresh=True forces a LIVE inbounds fetch (see
        list_clients)."""
        inbounds = self.list_inbounds_raw(refresh=refresh)
        usage = self._usage_map(inbounds)
        vl = self.detect_inbounds()["vless"]
        if not vl:
            return []
        by_id = {inb.get("id"): inb for inb in inbounds}
        merged = {}
        order = []
        for v in vl:
            inb = by_id.get(v["id"])
            if not inb:
                continue
            settings = _as_dict(inb.get("settings"))
            for c in settings.get("clients", []) or []:
                uid = c.get("id") or ""
                email = c.get("email", "")
                if not uid:
                    continue
                used = usage.get(email)
                if used is None:
                    used = usage.get(uid, 0)
                total_gb = c.get("totalGB") or 0
                expiry_ms = c.get("expiryTime") or 0
                expiry = expiry_ms / 1000 if expiry_ms else 0
                enable = bool(c.get("enable", True))
                rec = merged.get(uid)
                if rec is None:
                    rec = {
                        "name": email, "uuid": uid, "protocol": "vless",
                        "enable": enable, "used": used or 0,
                        "limit": total_gb, "expiry": expiry,
                        "status": client_status(enable, expiry,
                                                used or 0, total_gb),
                        "inbounds": [v["id"]],
                        # v6.2.22 (W3, U1): see list_clients() — the
                        # subId rides along so a VLESS-only client's
                        # Sub-info tap needs no re-fetch either.
                        "subId": c.get("subId"),
                        "created_at": _native_times(c)[0],
                        "native_updated_at": _native_times(c)[1],
                    }
                    merged[uid] = rec
                    order.append(uid)
                    _remember_subid(getattr(self, "_cache_key", None),
                                    email, c.get("subId"))
                else:
                    rec["used"] = max(rec["used"], used or 0)
                    rec["limit"] = max(rec["limit"], total_gb)
                    if expiry and (not rec["expiry"]
                                   or expiry > rec["expiry"]):
                        rec["expiry"] = expiry
                    rec["enable"] = rec["enable"] and enable
                    _nc, _nu = _native_times(c)
                    if _nc and (not rec.get("created_at")
                                or _nc < rec["created_at"]):
                        rec["created_at"] = _nc
                    rec["native_updated_at"] = max(
                        rec.get("native_updated_at") or 0, _nu)
                    if not rec.get("subId") and c.get("subId"):
                        rec["subId"] = c.get("subId")
                    if v["id"] not in rec["inbounds"]:
                        rec["inbounds"].append(v["id"])
                    rec["status"] = client_status(rec["enable"],
                                                  rec["expiry"],
                                                  rec["used"], rec["limit"])
        return [merged[u] for u in order]

    def list_merged_clients(self, refresh=False):
        """v6.1.5: one record per customer (email) across Outline +
        VLESS — the list the dashboard, server page, search and export
        all render. A dual-protocol customer appears ONCE (protocol
        "both"); Outline-only / VLESS-only customers appear as before
        (protocol "outline" / "vless").
        v6.2.64: refresh=True is threaded to list_clients only — that
        first call already refreshes the shared 60s cache, so the
        VLESS half reuses the fresh list instead of fetching twice."""
        return merge_xui_clients(self.list_clients(refresh=refresh),
                                 self.list_vless_clients())

    def get_merged_client(self, email, refresh=False):
        """Merged record by email, or None. v6.2.86: refresh=True
        forces a LIVE inbounds fetch, bypassing the 60s cache — the
        move flow re-checks a cached "already exists" hit live, so
        a same-name key deleted moments ago cannot false-positive."""
        for c in self.list_merged_clients(refresh=refresh):
            if c["name"] == email:
                return c
        return None

    def _merged_sides(self, email):
        """(has_outline, has_vless) for one email — which underlying
        records a dual action must touch.
        v6.3.52: a cache miss re-checks LIVE (refresh=True) before
        declaring not-found. The 60s inbounds cache is per worker
        process, so a rename done by another worker leaves this
        worker holding the OLD name — the bot's GB-restore edit
        right after a renew rename then failed 'client not found'
        under the new name (live 2026-12-22 ZayYam)."""
        cur = self.get_merged_client(email)
        if not cur:
            cur = self.get_merged_client(email, refresh=True)
        if not cur:
            raise PanelError("client not found: %s" % email)
        return cur, bool(cur.get("outline")), bool(cur.get("vless"))

    @_locked_backend
    def _update_inbound_client(self, inbound_id, email, changes):
        """Edit ONE inbound's copy of a client via the inbound-update
        endpoint: GET the inbound, change just that settings entry,
        POST the whole inbound back. Returns the changed raw record,
        or None when this inbound holds no such client. This is the
        ONLY safe way to touch a dual customer — the
        /panel/api/clients/update endpoint replaces the client on
        EVERY inbound holding that email with the ONE posted object,
        so a dual's Outline update overwrote its VLESS side with an
        Outline-shaped record (UUID gone, id became the Outline
        numeric id) and vice versa — verified live 2026-11-29 (the
        v6.2.3 renew 502: the second update then failed with
        'client not found' because the first had already renamed
        both sides). The inbound's other clients are untouched
        (read-modify-write of the exact object)."""
        r = self._request("GET", "/panel/api/inbounds/get/%s" % inbound_id)
        try:
            obj = r.json().get("obj", {})
        except Exception:
            raise PanelError("inbound update: bad response from panel")
        settings = _as_dict(obj.get("settings"))
        target = None
        for c in settings.get("clients", []) or []:
            if c.get("email") == email:
                target = c
                break
        if target is None:
            return None
        target.update(changes)
        # v6.2.94: re-GET fresh before POST and merge — clients that
        # appeared since the first GET must never be dropped, and
        # clients deleted since then must not resurrect. Fresh list
        # is the base; only the target entry is replaced.
        r_fresh = self._request(
            "GET", "/panel/api/inbounds/get/%s" % inbound_id)
        try:
            fresh_obj = r_fresh.json().get("obj", {})
        except Exception:
            raise PanelError("inbound update: bad response from panel")
        fresh_settings = _as_dict(fresh_obj.get("settings"))
        fresh_clients = fresh_settings.get("clients", []) or []
        if not any(c.get("email") == email for c in fresh_clients):
            return None
        fresh_settings["clients"] = [
            dict(target) if c.get("email") == email else c
            for c in fresh_clients]
        obj = fresh_obj
        obj["settings"] = json.dumps(fresh_settings)
        r2 = self._request("POST", "/panel/api/inbounds/update/%s" % inbound_id,
                           json=obj,
                           headers={"Content-Type": "application/json"})
        try:
            res = r2.json()
        except Exception:
            raise PanelError("inbound update: bad response from panel")
        if not res.get("success"):
            raise PanelError("inbound update failed: %s"
                             % res.get("msg", r2.text[:200]))
        self._drop_inbounds_cache()
        return dict(target)

    @_locked_backend
    def update_merged_client(self, old_email, **changes):
        """Update a merged customer (one or both sides) by editing
        EACH inbound's copy in place — never via
        /panel/api/clients/update (see _update_inbound_client: that
        endpoint replaces the client on every inbound with one object
        and corrupts the other side of a dual). The Outline side is
        edited on its inbound, the VLESS side on every VLESS inbound
        holding the email; a rename renames each copy to the same new
        name. Verifies the merged record under the new name (when
        renamed). The first parameter is `old_email` (not `email`) so
        a rename change (email=new_name) lands in **changes instead
        of colliding with it — the same convention as update_client."""
        cur, has_ol, has_vl = self._merged_sides(old_email)
        new_email = changes.get("email", old_email)
        if has_ol:
            ol = self.detect_inbounds()["outline"]
            if ol is not None and self._update_inbound_client(
                    ol["id"], old_email, changes) is None:
                raise PanelError("update merged: outline side not found: %s"
                                 % old_email)
        if has_vl:
            for inb_id in (cur.get("vless") or {}).get("inbounds", []):
                if self._update_inbound_client(inb_id, old_email,
                                               changes) is None:
                    raise PanelError("update merged: vless side not found "
                                     "on inbound %s" % inb_id)
        got = verify_with_retry(lambda: self.get_merged_client(new_email))
        if not got:
            raise PanelError("update merged: client not found on panel "
                             "after update")
        if new_email != old_email:
            self._clear_rename_phantom(old_email, new_email)
            got = self.get_merged_client(new_email) or got
        return got

    def _clear_rename_phantom(self, old_email, new_email):
        """v6.3.32: a settings-path rename leaves a PHANTOM global
        client row under the OLD email — native 3X-UI Clients page
        then shows TWO keys (MOEAUNG 18_2 + 19_2) while Family
        Panel (inbound truth) shows one. Clear it: only when the
        old name is in NO inbound (merged list) but /clients/get
        still returns it, delete THAT old email, then verify the
        new key is still present and the old phantom is gone.
        Never deletes a real old key still in an inbound."""
        if self.get_merged_client(old_email) is not None:
            return False
        if self.get_client(old_email) is None:
            return False
        r = self._request("POST", "/panel/api/clients/del/" +
                          urllib.parse.quote(old_email))
        try:
            res = r.json()
            if not res.get("success"):
                raise PanelError(
                    "rename phantom clear failed: %s"
                    % res.get("msg", r.text[:200]))
        except PanelError:
            raise
        except Exception:
            pass
        self._drop_inbounds_cache()
        if verify_with_retry(lambda: self.get_merged_client(new_email)) is None:
            raise PanelError(
                "rename phantom clear: new key %s vanished" % new_email)
        if verify_with_retry(lambda: self.get_client(old_email),
                             expect_present=False) is not None:
            raise PanelError(
                "rename phantom still present: %s" % old_email)
        return True

    @_locked_backend
    def renew_merged_client(self, email, months):
        """v6.1.5: renew BOTH sides (same new name + expiry, computed
        once so the two records can never diverge). GB unchanged.
        v6.2.4: ONE safe per-inbound update — the old two-call path
        502'd on every dual customer (the Outline update renamed and
        corrupted the VLESS side, so the VLESS update then failed with
        'client not found'; the key was left correctly renamed but
        with a destroyed VLESS UUID). A no-expiry key renews from
        today. Returns (merged_record, new_name)."""
        cur, has_ol, has_vl = self._merged_sides(email)
        old_date = _old_date_for_renew(cur, email)
        new_name, new_date = renew_name_and_date(email, old_date, months)
        new_exp_ms = xui_expiry_ms(new_date)
        got = self.update_merged_client(email, email=new_name,
                                        expiryTime=new_exp_ms)
        return got, new_name

    @_locked_backend
    def swap_merged_client(self, email):
        """v6.1.5: swap BOTH sides — fresh Outline password + fresh
        VLESS UUID, same name / expiry / GB. v6.2.4: in place via the
        safe per-inbound update — the old delete+create path destroyed
        the VLESS side of a dual (delete removes the email from every
        inbound, then the VLESS create failed 'email already in use').
        Used traffic is KEPT (the record is never deleted), unlike the
        single-side swap, which recreates the client and resets it.
        Returns the merged record."""
        cur, has_ol, has_vl = self._merged_sides(email)
        if has_ol:
            ol = self.detect_inbounds()["outline"]
            if ol is not None:
                self._update_inbound_client(
                    ol["id"], email,
                    {"password": secrets.token_hex(16)})
        if has_vl:
            new_uuid = str(uuid.uuid4())
            for inb_id in (cur.get("vless") or {}).get("inbounds", []):
                if self._update_inbound_client(inb_id, email,
                                               {"id": new_uuid}) is None:
                    raise PanelError("swap: vless side not found on "
                                     "inbound %s" % inb_id)
        got = self.get_merged_client(email)
        if not got:
            raise PanelError("swap: client not found on panel after swap")
        return got

    @_locked_backend
    def toggle_merged_client(self, email, enable):
        """v6.1.5: enable/disable BOTH sides. v6.2.4: via the safe
        per-inbound update — the old update_client/update_vless_client
        calls replaced the other side's record (UUID/password lost)."""
        return self.update_merged_client(email, enable=bool(enable))

    @_locked_backend
    def set_gb_merged_client(self, email, total_gb_bytes):
        """v6.1.5: set the GB limit on BOTH sides (v6.2.4: safe update)."""
        return self.update_merged_client(email, totalGB=int(total_gb_bytes))

    @_locked_backend
    def edit_merged_client(self, email, gb_bytes=None, new_date=None,
                           new_name=None, new_time=None, new_full_name=None,
                           carried_before_bytes=0,
                           intended_limit_bytes=None):
        """v6.1.5: edit GB and/or expiry on BOTH sides (a date change
        RENAMES both records to the same new date). v6.2.4: a customer
        NAME change renames both sides too (same UUID/password kept — the
        link keeps working); an unchanged name behaves exactly as before.
        v6.2.5: new_time sets the exact expiry hour (a time-only change
        moves the expiry without renaming); new_full_name — the Edit
        box's typed full name — wins verbatim. Returns
        (merged_record, new_name)."""
        cur, has_ol, has_vl = self._merged_sides(email)
        target, new_expiry, changed = _edit_target_and_expiry(
            cur, email, new_date, new_name, new_time, new_full_name)
        # v6.2.97 (item 3): a rename orphans the email-keyed
        # clientStats — carry the lifetime used panel-side and set
        # totalGB to the remaining bytes (see _edit_carried_plan).
        _preserved, _intended, _backend = _edit_carried_plan(
            cur, gb_bytes, target != email, carried_before_bytes,
            intended_limit_bytes)
        changes = {}
        if target != email:
            changes["email"] = target
            changes["totalGB"] = _backend
        if changed:
            changes["expiryTime"] = new_expiry
        if gb_bytes is not None:
            changes["totalGB"] = _backend
        if not changes:
            return _annotate_edit(cur, _preserved, _intended,
                                  _backend, False), email
        got = self.update_merged_client(email, **changes)
        # v6.2.96: Edit NEVER changes the password / UUID and
        # never resets used traffic. The in-place per-inbound
        # update above only touches email/expiryTime/totalGB, so
        # both credentials ride along in the raw record; verify
        # that here and repair in place if a panel rewrote one,
        # instead of silently handing back a changed key.
        _pw = cur.get("password") or ""
        _uuid = cur.get("uuid") or ""
        if has_ol and _pw and (got.get("password") or "") != _pw:
            ol = self.detect_inbounds()["outline"]
            if ol is not None:
                self._update_inbound_client(
                    ol["id"], target, {"password": _pw})
            got = self.get_merged_client(target) or got
            if (got.get("password") or "") != _pw:
                raise PanelError(
                    "edit: password changed on panel and could "
                    "not be restored")
        if has_vl and _uuid and (got.get("uuid") or "") != _uuid:
            for inb_id in (got.get("vless") or {}).get(
                    "inbounds", []):
                self._update_inbound_client(
                    inb_id, target, {"id": _uuid})
            got = self.get_merged_client(target) or got
            if (got.get("uuid") or "") != _uuid:
                raise PanelError(
                    "edit: VLESS UUID changed on panel and could "
                    "not be restored")
        return _annotate_edit(got, _preserved, _intended, _backend,
                              target != email), target

    @_locked_backend
    def delete_merged_client(self, email):
        """v6.1.5: delete BOTH sides. The panel's /clients/del/{email}
        removes the email from every inbound, so the second delete may
        find its side already gone — that counts as done, not a
        failure. Verifies the merged record is gone."""
        cur, has_ol, has_vl = self._merged_sides(email)
        errors = []
        if has_ol:
            try:
                self.delete_client(email)
            except Exception as exc:  # noqa: BLE001
                if self.get_client(email) is not None:
                    errors.append("outline: %s" % exc)
        if has_vl:
            try:
                self.delete_vless_client(email)
            except Exception as exc:  # noqa: BLE001
                if self.get_vless_client(email) is not None:
                    errors.append("vless: %s" % exc)
        if errors:
            raise PanelError("delete partially failed for %s — %s"
                             % (email, "; ".join(errors)))
        if self.get_merged_client(email) is not None:
            raise PanelError("delete: client still on panel after delete")
        return True

    @_locked_backend
    def create_merged_client(self, name, total_gb_bytes, expiry_ms,
                             want_outline=True, want_vless=True,
                             password=None, uuid_value=None,
                             method=None):
        """v6.2.86: create the wanted side(s) in ONE clients/add
        call with every inboundId at once. The old move flow added
        the Outline side first and the VLESS side second under the
        same email — 3X-UI email uniqueness rejected the second
        add ("Email Already Exist", DevisDevis WWW-PREMIUM5 -> JP
        2026-12-11), so a dual key could never Change Server.
        There is no normal dual Add Key to copy (api_add_key is
        Outline-only, add-vless is VLESS-only; duals are native
        3X-UI clients attached to both inbounds) — one add with
        the union client dict is how such a client is born: id =
        fresh UUID for the VLESS side, no password (the panel
        generates the Outline password, exactly as create_client
        relies on). A wanted side whose inbound this server does
        not have is SKIPPED, never an error (user 2026-12-12:
        target has only Outline -> carry only Outline); only
        "no wanted side can land" raises. Returns (merged_record,
        created_sides). Verifies every created side is really on
        the panel; a missing side raises so the caller rolls back
        instead of reporting a half-moved key."""
        inbounds = self.detect_inbounds()
        ol = inbounds.get("outline") if want_outline else None
        vl = inbounds.get("vless") or [] if want_vless else []
        sides = (["outline"] if ol else []) + (["vless"] if vl else [])
        if not sides:
            raise PanelError("no Outline/VLESS inbound on this "
                             "server for this key")
        inbound_ids = ([ol["id"]] if ol else []) + \
            [v["id"] for v in vl]
        client = {"email": name, "totalGB": total_gb_bytes,
                  "expiryTime": expiry_ms, "enable": True,
                  "limitIp": 0}
        # v6.2.96: a Change Server carries the SAME password /
        # UUID to the target — only the domain differs. When the
        # caller passes the source credentials they go in the add
        # payload explicitly; the verify below repairs in place
        # if the panel generated its own anyway, and raises (the
        # caller rolls the target back) if they still differ.
        if password:
            client["password"] = password
        if method:
            client["method"] = method
        if vl:
            client["id"] = str(uuid_value or uuid.uuid4())
            client["security"] = "auto"
        r = self._request(
            "POST", "/panel/api/clients/add",
            json={"client": client, "inboundIds": inbound_ids},
            headers={"Content-Type": "application/json"})
        try:
            res = r.json()
        except Exception:
            raise PanelError("create merged: bad response from panel")
        if not res.get("success"):
            raise PanelError("create merged failed: %s"
                             % res.get("msg", r.text[:200]))
        self._drop_inbounds_cache()
        rec = verify_with_retry(lambda: self.get_merged_client(name))
        if not rec:
            raise PanelError("create merged: client not found on "
                             "panel after add")
        missing = [s for s in sides if s not in
                   (rec.get("protocols") or [])]
        if missing:
            raise PanelError("create merged: %s side missing on "
                             "panel after add" % "/".join(missing))
        if password and ol and \
                (rec.get("password") or "") != password:
            self._update_inbound_client(
                ol["id"], name, {"password": password})
            rec = self.get_merged_client(name, refresh=True) or rec
            if (rec.get("password") or "") != password:
                raise PanelError(
                    "create merged: target password does not match "
                    "the source password")
        if uuid_value and vl and \
                (rec.get("uuid") or "") != str(uuid_value):
            for v in vl:
                self._update_inbound_client(
                    v["id"], name, {"id": str(uuid_value)})
            rec = self.get_merged_client(name, refresh=True) or rec
            if (rec.get("uuid") or "") != str(uuid_value):
                raise PanelError(
                    "create merged: target UUID does not match "
                    "the source UUID")
        return rec, sides

    def get_vless_client(self, email):
        """Merged VLESS record by email, or None."""
        for c in self.list_vless_clients():
            if c["name"] == email:
                return c
        return None

    def _raw_vless_client(self, email, inbound_id):
        """The raw VLESS client dict from ONE inbound's settings."""
        r = self._request("GET", "/panel/api/inbounds/get/%s" % inbound_id)
        try:
            obj = r.json().get("obj", {})
        except Exception:
            return None
        settings = _as_dict(obj.get("settings"))
        for c in settings.get("clients", []) or []:
            if c.get("email") == email:
                return dict(c)
        return None

    def _vless_payload(self, name, new_uuid, total_gb_bytes, expiry_ms):
        """Client dict for a VLESS add — same UUID everywhere, security
        auto, limitIp 0 (the shape the studied panels carry)."""
        return {"email": name, "id": new_uuid, "totalGB": total_gb_bytes,
                "expiryTime": expiry_ms, "enable": True,
                "limitIp": 0, "security": "auto"}

    @_locked_backend
    def create_vless_client(self, name, total_gb_bytes, expiry_ms,
                            uuid_value=None):
        """Create one UUID on EVERY vless inbound (one add call with all
        ids, then verify per inbound and add individually to any that
        missed it). Returns the merged record. v6.2.96: uuid_value
        carries the source key's UUID on a Change Server (same key,
        only the domain differs); the read-back verify below already
        raises when the stored UUID is not the one sent."""
        vl = self.detect_inbounds()["vless"]
        if not vl:
            raise PanelError("no VLESS inbound on this server")
        new_uuid = str(uuid_value or uuid.uuid4())
        payload = {"client": self._vless_payload(name, new_uuid,
                                                 total_gb_bytes, expiry_ms),
                   "inboundIds": [v["id"] for v in vl]}
        r = self._request("POST", "/panel/api/clients/add",
                          json=payload,
                          headers={"Content-Type": "application/json"})
        try:
            res = r.json()
        except Exception:
            raise PanelError("create vless: bad response from panel")
        if not res.get("success"):
            raise PanelError("create vless failed: %s"
                             % res.get("msg", r.text[:200]))
        self._drop_inbounds_cache()
        for v in vl:
            if self._raw_vless_client(name, v["id"]) is None:
                r2 = self._request(
                    "POST", "/panel/api/clients/add",
                    json={"client": self._vless_payload(
                        name, new_uuid, total_gb_bytes, expiry_ms),
                        "inboundIds": [v["id"]]},
                    headers={"Content-Type": "application/json"})
                try:
                    res2 = r2.json()
                except Exception:
                    res2 = {}
                if not res2.get("success"):
                    raise PanelError("create vless: inbound %s failed: %s"
                                     % (v["id"], res2.get("msg", "")))
                self._drop_inbounds_cache()
        rec = self.get_vless_client(name)
        if not rec or rec.get("uuid") != new_uuid:
            raise PanelError("create vless: client not found on panel "
                             "after add")
        return rec

    @_locked_backend
    def update_vless_client(self, old_email, **changes):
        """Update the client on EVERY vless inbound that has it. Same
        pattern as update_client: the FULL raw record is sent back, only
        the changed fields differ — plus the `id` (the UUID) as a STRING.
        The first parameter is `old_email` (not `email`) so a rename
        change (email=new_name) lands in **changes instead of colliding
        with it — the same convention as update_client."""
        cur = self.get_vless_client(old_email)
        if not cur:
            raise PanelError("update vless: client not found: %s" % old_email)
        for inb_id in cur["inbounds"]:
            raw = self._raw_vless_client(old_email, inb_id)
            if not raw:
                continue
            if raw.get("id"):
                raw["id"] = str(raw["id"])
            raw.update(changes)
            r = self._request(
                "POST", "/panel/api/clients/update/" +
                urllib.parse.quote(old_email),
                json=raw, headers={"Content-Type": "application/json"})
            try:
                res = r.json()
            except Exception:
                raise PanelError("update vless: bad response from panel")
            if not res.get("success"):
                raise PanelError("update vless failed: %s"
                                 % res.get("msg", r.text[:200]))
        self._drop_inbounds_cache()
        new_email = changes.get("email", old_email)
        got = verify_with_retry(lambda: self.get_vless_client(new_email))
        if not got:
            raise PanelError("update vless: client not found on panel "
                             "after update")
        return got

    @_locked_backend
    def renew_vless_client(self, email, months):
        """Renew: new expiry = old expiry + 30/60/90 days; the client is
        RENAMED to the new date (same name convention as Outline) on
        every vless inbound. GB is unchanged. v6.2.4: a no-expiry key
        renews from today instead of 502ing. Returns
        (new_record, new_name)."""
        cur = self.get_vless_client(email)
        if not cur:
            raise PanelError("renew vless: client not found: %s" % email)
        old_date = _old_date_for_renew(cur, email)
        new_name, new_date = renew_name_and_date(email, old_date, months)
        new_exp_ms = xui_expiry_ms(new_date)
        rec = self.update_vless_client(email, email=new_name,
                                       expiryTime=new_exp_ms)
        return rec, new_name

    @_locked_backend
    def swap_vless_client(self, email):
        """Swap: DELETE the old client first, then create a fresh one
        with the SAME name / expiry / GB but a NEW UUID (the UUID is the
        VLESS credential — a new UUID is the fresh password)."""
        cur = self.get_vless_client(email)
        if not cur:
            raise PanelError("swap vless: client not found: %s" % email)
        was_enabled = bool(cur.get("enable", True))
        self.delete_vless_client(email)
        try:
            rec = self.create_vless_client(
                email, cur["limit"] or 0,
                int(cur["expiry"] * 1000) if cur.get("expiry") else 0)
        except Exception:
            raise PanelError("swap vless: old key deleted but recreate "
                             "failed — recreate %s manually on the panel"
                             % email)
        if not was_enabled:
            rec = self.update_vless_client(email, enable=False)
        return rec

    @_locked_backend
    def toggle_vless_client(self, email, enable):
        return self.update_vless_client(email, enable=bool(enable))

    @_locked_backend
    def set_gb_vless_client(self, email, total_gb_bytes):
        return self.update_vless_client(email, totalGB=int(total_gb_bytes))

    @_locked_backend
    def edit_vless_client(self, email, gb_bytes=None, new_date=None,
                          new_name=None, new_time=None, new_full_name=None,
                          carried_before_bytes=0,
                          intended_limit_bytes=None):
        """Edit GB limit and/or expiry date (v3 pattern). A date change
        RENAMES the key to the new date on every vless inbound.
        v6.2.4: a customer NAME change renames too (same UUID kept).
        Returns (new_record, new_name)."""
        cur = self.get_vless_client(email)
        if not cur:
            raise PanelError("edit vless: client not found: %s" % email)
        target, new_expiry, changed = _edit_target_and_expiry(
            cur, email, new_date, new_name, new_time, new_full_name)
        # v6.2.97 (item 3): same carried-usage plan as the merged
        # Outline edit — a VLESS rename orphans clientStats too.
        _preserved, _intended, _backend = _edit_carried_plan(
            cur, gb_bytes, target != email, carried_before_bytes,
            intended_limit_bytes)
        changes = {}
        if target != email:
            changes["email"] = target
            changes["totalGB"] = _backend
        if changed:
            changes["expiryTime"] = new_expiry
        if gb_bytes is not None:
            changes["totalGB"] = _backend
        if not changes:
            return _annotate_edit(cur, _preserved, _intended,
                                  _backend, False), email
        rec = self.update_vless_client(email, **changes)
        # v6.2.96: Edit never changes the UUID (see
        # edit_merged_client) — verify, repair in place, else raise.
        _uuid = cur.get("uuid") or ""
        if _uuid and (rec.get("uuid") or "") != _uuid:
            rec = self.update_vless_client(target, id=_uuid)
            if (rec.get("uuid") or "") != _uuid:
                raise PanelError(
                    "edit vless: UUID changed on panel and could "
                    "not be restored")
        return _annotate_edit(rec, _preserved, _intended, _backend,
                              target != email), target

    @_locked_backend
    def delete_vless_client(self, email):
        """Delete by email (the panel removes it from every inbound),
        then verify it is GONE from the merged VLESS list."""
        r = self._request("POST", "/panel/api/clients/del/" +
                          urllib.parse.quote(email))
        try:
            res = r.json()
            if not res.get("success"):
                raise PanelError("delete vless failed: %s"
                                 % res.get("msg", r.text[:200]))
        except PanelError:
            raise
        except Exception:
            pass  # some panels return non-JSON; verify below instead
        self._drop_inbounds_cache()
        if verify_with_retry(lambda: self.get_vless_client(email),
                             expect_present=False) is not None:
            raise PanelError("delete vless: client still on panel after "
                             "delete")
        return True

    def build_vless_links(self, client):
        """WS link (primary, port 443) + XHTTP link (secondary, port 2087)
        from the vless inbounds' streamSettings. HOST/SERVERNAME = the
        panel domain (per the study) — a Custom share address (v6.1.8)
        changes ONLY the @host connection address; sni= stays the
        server_name and &host= stays the host, both the panel domain.
        Returns {"ws", "xhttp", "primary"}.
        Other networks get a best-effort generic link under their network
        name."""
        vl = self.detect_inbounds()["vless"]
        if not vl:
            raise PanelError("no VLESS inbound on this server")
        uid = client.get("uuid") or ""
        if not uid:
            raise PanelError("no UUID on record for this VLESS client")
        # v6.2.97 (item 10): fragment Name_200GB_D_M_YYYY.
        name = urllib.parse.quote(
            link_fragment(client["name"], _intended_limit_of(client),
                          client.get("expiry")), safe="")
        out = {"ws": None, "xhttp": None, "primary": None}
        for v in vl:
            net = (v.get("network") or "").lower()
            host = v.get("host") or v.get("server_name") or ""
            sni = v.get("server_name") or host
            # v6.1.8: the @host connection address only — the share
            # address when the inbound has a Custom one, else the host.
            address = v.get("address") or host
            path = urllib.parse.quote(v.get("path") or "", safe="/")
            port = v.get("port") or 443
            fp = v.get("fingerprint") or "chrome"
            sec = v.get("security") or "tls"
            if net == "ws":
                out["ws"] = (
                    "vless://%s@%s:%d?encryption=none&security=%s&sni=%s"
                    "&type=ws&host=%s&path=%s&fp=%s#%s"
                    % (uid, address, port, sec, sni, host, path, fp, name))
            elif net == "xhttp":
                mode = v.get("mode") or "auto"
                out["xhttp"] = (
                    "vless://%s@%s:%d?encryption=none&security=%s&sni=%s"
                    "&type=xhttp&mode=%s&host=%s&path=%s&fp=%s#%s"
                    % (uid, address, port, sec, sni, mode, host, path, fp,
                       name))
            else:
                out[net] = (
                    "vless://%s@%s:%d?encryption=none&security=%s&sni=%s"
                    "&type=%s&host=%s&fp=%s#%s"
                    % (uid, address, port, sec, sni, net, host, fp, name))
        out["primary"] = out.get("ws") or out.get("xhttp") or next(
            (l for k, l in out.items() if k != "primary" and l), None)
        return out

    def get_client(self, email):
        """True record incl. usedTraffic, or None if not found.
        QUIRK (verified live 2026-11-29): after a settings-path rename
        (_update_inbound_client), /panel/api/clients/get keeps
        returning a stale phantom record for the OLD email even though
        the inbound settings and the merged list hold only the new
        name. The list view (get_merged_client) is the source of truth
        for "does this name exist"; delete_client clears the phantom.
        Do not use get_client to assert an old name is gone after a
        rename — use get_merged_client."""
        r = self._request("GET", "/panel/api/clients/get/" +
                          urllib.parse.quote(email))
        try:
            data = r.json()
        except Exception:
            return None
        if "record not found" in r.text:
            return None
        obj = data.get("obj") or {}
        client = obj.get("client") or obj
        if not client or not client.get("email"):
            return None
        expiry_ms = client.get("expiryTime") or 0
        expiry = expiry_ms / 1000 if expiry_ms else 0
        # usedTraffic lives on obj (sibling of client), not inside client
        used = obj.get("usedTraffic")
        if used is None:
            used = client.get("usedTraffic") or 0
        # v6.3.38: the global client record is where 3X-UI keeps
        # Created/Updated (createdAt/updatedAt ms — its Client
        # Information dialog); read them from client or obj.
        _nc, _nu = _native_times(client)
        if not _nc or not _nu:
            _oc, _ou = _native_times(obj)
            _nc = _nc or _oc
            _nu = _nu or _ou
        return {
            "name": client.get("email", email),
            "enable": bool(client.get("enable", True)),
            "used": used,
            "limit": client.get("totalGB") or 0,
            "expiry": expiry,
            "status": client_status(bool(client.get("enable", True)),
                                    expiry, used, client.get("totalGB") or 0),
            "method": client.get("method", "chacha20-ietf-poly1305"),
            "password": client.get("password", ""),
            "created_at": _nc,
            "native_updated_at": _nu,
        }

    @_locked_backend
    def create_client(self, name, total_gb_bytes, expiry_ms,
                      password=None, method=None):
        """Create on the detected Outline inbound, then GET it back to
        read the password. v6.2.96: an explicit password (a Change
        Server carrying the source key's password — only the domain
        differs) is sent in the add payload and verified on the
        read-back; a panel-generated substitute is repaired in
        place, and a still-mismatched password raises so the caller
        rolls back instead of handing out a different key."""
        ol = self.detect_inbounds()["outline"]
        if ol is None:
            raise PanelError("no Outline/shadowsocks inbound on this server")
        _client = {"email": name, "totalGB": total_gb_bytes,
                   "expiryTime": expiry_ms, "enable": True}
        if password:
            _client["password"] = password
        if method:
            _client["method"] = method
        payload = {"client": _client,
                   "inboundIds": [ol["id"]]}
        r = self._request("POST", "/panel/api/clients/add",
                          json=payload,
                          headers={"Content-Type": "application/json"})
        try:
            res = r.json()
        except Exception:
            raise PanelError("create: bad response from panel")
        if not res.get("success"):
            raise PanelError("create failed: %s" % res.get("msg", r.text[:200]))
        self._drop_inbounds_cache()
        # verify: read the client back from the Outline inbound
        # (password is generated by the panel)
        r = self._request("GET", "/panel/api/inbounds/get/%s" % ol["id"])
        obj = r.json().get("obj", {})
        settings = _as_dict(obj.get("settings"))
        for c in settings.get("clients", []) or []:
            if c.get("email") == name:
                if password and (c.get("password") or "") != password:
                    # The panel generated its own — put the source
                    # password back in place and re-read.
                    self._update_inbound_client(
                        ol["id"], name, {"password": password})
                    got = self.get_client(name)
                    if not got or \
                            (got.get("password") or "") != password:
                        raise PanelError(
                            "create: target password does not match "
                            "the source password")
                    return got
                expiry_ms2 = c.get("expiryTime") or 0
                return {
                    "name": name,
                    "enable": bool(c.get("enable", True)),
                    "used": 0,
                    "limit": c.get("totalGB") or 0,
                    "expiry": expiry_ms2 / 1000 if expiry_ms2 else 0,
                    "status": "active",
                    "method": c.get("method", "chacha20-ietf-poly1305"),
                    "password": c.get("password", ""),
                }
        raise PanelError("create: client not found on panel after add")

    def _sub_settings(self):
        """3X-UI subscription settings, cached per instance: the panel's
        own subURI base + subEnable flag. v6.2.6: POST
        /panel/api/setting/defaultSettings — the /panel/api/setting/all
        route does not exist on panel 3.3.1 (verified live: 404).
        v6.2.7: also cached cross-request for 5 min, so a Sub-info tap
        on a warm worker skips this round trip too."""
        with _CACHE_LOCK:
            ent = _SUBURI_CACHE.get(getattr(self, "_cache_key", None))
        if ent and time.time() - ent["ts"] < SUBURI_TTL:
            self._sub_settings_cache = ent["data"]
            return self._sub_settings_cache
        if self._sub_settings_cache is None:
            r = self._request("POST", "/panel/api/setting/defaultSettings",
                              json={})
            try:
                obj = r.json().get("obj") or {}
            except Exception:
                obj = {}
            if isinstance(obj, str):
                try:
                    obj = json.loads(obj)
                except Exception:
                    obj = {}
            self._sub_settings_cache = obj
            key = getattr(self, "_cache_key", None)
            if key is not None:
                with _CACHE_LOCK:
                    _SUBURI_CACHE[key] = {"ts": time.time(),
                                          "data": self._sub_settings_cache}
        return self._sub_settings_cache

    def _client_sub_id(self, email):
        """The client's subId from the Outline inbound settings; falls
        back to the VLESS inbound settings (a VLESS-only client has no
        Outline record, but its VLESS entry carries a subId too)."""
        raw = self._raw_client(email)
        if raw and raw.get("subId"):
            return raw.get("subId")
        for ib in (self.detect_inbounds().get("vless") or []):
            c = self._raw_vless_client(email, ib["id"])
            if c and c.get("subId"):
                return c.get("subId")
        return None

    def subscription_link(self, email):
        """The client's SUBSCRIPTION URL (subURI + subId), or None when
        subscriptions are off, the panel has no subURI, or the client
        has no subId. subURI is authoritative — it carries the panel's
        own subscription port and path (e.g. :2096/sub/), so nothing
        here is guessed or hardcoded. Verified live 2026-11-29: GETting
        the built URL returns that client's subscription (base64 body
        carrying the client's ss:// link)."""
        st = self._sub_settings()
        if not st.get("subEnable"):
            return None
        sub_uri = (st.get("subURI") or "").strip()
        if not sub_uri:
            return None
        # v6.2.22 (W3, U1): the subId usually already arrived inside
        # a list fetch (list_clients / list_vless_clients remember
        # it) — read it from the cache first and pay 0 round trips.
        # Only on a miss fall back to _client_sub_id() (the old
        # fresh-GET path) and remember the answer for next time.
        sub_id = None
        with _CACHE_LOCK:
            sub_id = _SUBID_CACHE.get((self._cache_key, email))
        if not sub_id:
            sub_id = self._client_sub_id(email)
            if sub_id:
                _remember_subid(self._cache_key, email, sub_id)
        if not sub_id:
            return None
        return sub_uri.rstrip("/") + "/" + sub_id

    def _raw_client(self, email):
        """The raw client dict straight from the Outline inbound settings
        (keeps id, flow, limitIp, tgId, subId, comment, reset — everything
        the update endpoint expects back), or None."""
        ol = self.detect_inbounds()["outline"]
        if ol is None:
            return None
        r = self._request("GET", "/panel/api/inbounds/get/%s" % ol["id"])
        try:
            obj = r.json().get("obj", {})
        except Exception:
            return None
        settings = _as_dict(obj.get("settings"))
        for c in settings.get("clients", []) or []:
            if c.get("email") == email:
                return dict(c)
        return None

    def _client_id(self, email):
        """The client's numeric id, from /panel/api/clients/get (the
        inbound settings records carry NO id). Returns str(id) or None."""
        r = self._request("GET", "/panel/api/clients/get/" +
                          urllib.parse.quote(email))
        try:
            obj = r.json().get("obj") or {}
            cid = (obj.get("client") or {}).get("id")
        except Exception:
            cid = None
        return str(cid) if cid is not None else None

    @_locked_backend
    def update_client(self, old_email, **changes):
        """Update one client with the bare client object. Mirrors
        tg_xui_rename.py: the FULL raw record from inbound settings is
        sent back, only the changed fields differ — plus the `id`, which
        the settings record does NOT carry, so it is read from
        /panel/api/clients/get and sent as a STRING (a number fails)."""
        raw = self._raw_client(old_email)
        if not raw:
            raise PanelError("update: client not found: %s" % old_email)
        cid = self._client_id(old_email)
        if cid is not None:
            raw["id"] = cid
        raw.update(changes)
        r = self._request("POST", "/panel/api/clients/update/" +
                          urllib.parse.quote(old_email),
                          json=raw,
                          headers={"Content-Type": "application/json"})
        try:
            res = r.json()
        except Exception:
            raise PanelError("update: bad response from panel")
        if not res.get("success"):
            raise PanelError("update failed: %s" % res.get("msg", r.text[:200]))
        self._drop_inbounds_cache()
        new_email = changes.get("email", old_email)
        got = verify_with_retry(lambda: self.get_client(new_email))
        if not got:
            raise PanelError("update: client not found on panel after update")
        return got

    @_locked_backend
    def renew_client(self, email, months):
        """Renew: new expiry = old expiry + 30/60/90 days; the client is
        RENAMED to the new date (the name encodes the expiry) and the
        expiryTime moves in the same update call. GB is unchanged.
        v6.2.4: a no-expiry key renews from today instead of 502ing.
        Returns (new_record, new_name)."""
        cur = self.get_client(email)
        if not cur:
            raise PanelError("renew: client not found: %s" % email)
        old_date = _old_date_for_renew(cur, email)
        new_name, new_date = renew_name_and_date(email, old_date, months)
        new_exp_ms = xui_expiry_ms(new_date)
        rec = self.update_client(email, email=new_name, expiryTime=new_exp_ms)
        return rec, new_name

    @_locked_backend
    def swap_client(self, email):
        """Swap: DELETE the old client first, then create a fresh one with
        the SAME name / expiry / GB but a fresh panel-generated password.
        Used when a key does not connect. Returns the new record."""
        cur = self.get_client(email)
        if not cur:
            raise PanelError("swap: client not found: %s" % email)
        was_enabled = bool(cur.get("enable", True))
        self.delete_client(email)
        try:
            rec = self.create_client(email, cur["limit"] or 0,
                                     int(cur["expiry"] * 1000) if cur.get("expiry") else 0)
        except Exception:
            raise PanelError("swap: old key deleted but recreate failed — "
                             "recreate %s manually on the panel" % email)
        if not was_enabled:
            rec = self.update_client(email, enable=False)
        return rec

    @_locked_backend
    def toggle_client(self, email, enable):
        return self.update_client(email, enable=bool(enable))

    @_locked_backend
    def set_gb_client(self, email, total_gb_bytes):
        return self.update_client(email, totalGB=int(total_gb_bytes))

    @_locked_backend
    def edit_client(self, email, gb_bytes=None, new_date=None,
                    new_name=None, new_time=None, new_full_name=None,
                    carried_before_bytes=0,
                    intended_limit_bytes=None):
        """Edit GB limit and/or expiry date (v3). A date change RENAMES
        the key to the new date (the name encodes the expiry) in the SAME
        update call as the expiry move; a GB-only change does not rename.
        v6.2.4: a customer NAME change renames too (same password kept —
        the link keeps working). Returns (new_record, new_name)."""
        cur = self.get_client(email)
        if not cur:
            raise PanelError("edit: client not found: %s" % email)
        target, new_expiry, changed = _edit_target_and_expiry(
            cur, email, new_date, new_name, new_time, new_full_name)
        _preserved, _intended, _backend = _edit_carried_plan(
            cur, gb_bytes, target != email, carried_before_bytes,
            intended_limit_bytes)
        changes = {}
        if target != email:
            changes["email"] = target
            changes["totalGB"] = _backend
        if changed:
            changes["expiryTime"] = new_expiry
        if gb_bytes is not None:
            changes["totalGB"] = _backend
        if not changes:
            return _annotate_edit(cur, _preserved, _intended,
                                  _backend, False), email
        rec = self.update_client(email, **changes)
        # v6.2.96: Edit never changes the password (see
        # edit_merged_client) — verify, repair in place, else raise.
        _pw = cur.get("password") or ""
        if _pw and (rec.get("password") or "") != _pw:
            rec = self.update_client(target, password=_pw)
            if (rec.get("password") or "") != _pw:
                raise PanelError(
                    "edit: password changed on panel and could "
                    "not be restored")
        return _annotate_edit(rec, _preserved, _intended, _backend,
                              target != email), target

    @_locked_backend
    def delete_client(self, email):
        r = self._request("POST", "/panel/api/clients/del/" +
                          urllib.parse.quote(email))
        try:
            res = r.json()
            if not res.get("success"):
                raise PanelError("delete failed: %s" % res.get("msg", r.text[:200]))
        except PanelError:
            raise
        except Exception:
            pass  # some panels return non-JSON; verify below instead
        self._drop_inbounds_cache()
        if verify_with_retry(lambda: self.get_client(email),
                             expect_present=False) is not None:
            raise PanelError("delete: client still on panel after delete")
        return True

    @_locked_backend
    def reset_traffic_client(self, email):
        """v6.2.96: GB Reset — zero the used-traffic counter only.
        Limit / expiry / password / name are untouched. The
        clients-API reset (POST /panel/api/clients/resetTraffic/
        {email}) zeroes the shared counter across every attached
        inbound; older panels expose only the per-inbound form
        (POST /panel/api/inbounds/{id}/resetClientTraffic/{email}),
        tried as the fallback for every inbound holding the key.
        The reset can re-enable a depleted client, so a key that
        was disabled beforehand is disabled again afterwards —
        Reset changes the counter, nothing else. Verifies used
        reads back 0; raises otherwise. Returns the merged record."""
        cur, has_ol, has_vl = self._merged_sides(email)
        was_enabled = bool(cur.get("enable", True))
        ok = False
        r = self._request(
            "POST", "/panel/api/clients/resetTraffic/" +
            urllib.parse.quote(email))
        try:
            ok = bool(r.json().get("success"))
        except Exception:
            ok = False
        if not ok:
            inbounds = self.detect_inbounds()
            ids = []
            if has_ol and inbounds.get("outline"):
                ids.append(inbounds["outline"]["id"])
            if has_vl:
                ids.extend((cur.get("vless") or {}).get(
                    "inbounds", []))
            if not ids:
                raise PanelError(
                    "gb reset: no inbound holds %s" % email)
            for inb_id in ids:
                r2 = self._request(
                    "POST",
                    "/panel/api/inbounds/%s/resetClientTraffic/%s"
                    % (inb_id, urllib.parse.quote(email)))
                try:
                    res2 = r2.json()
                except Exception:
                    res2 = {}
                if not res2.get("success"):
                    raise PanelError(
                        "gb reset failed: %s"
                        % res2.get("msg", r2.text[:200]))
        self._drop_inbounds_cache()
        got = verify_with_retry(
            lambda: self.get_merged_client(email, refresh=True))
        if not got:
            raise PanelError(
                "gb reset: client not found on panel after reset")
        if (got.get("used") or 0) != 0:
            raise PanelError(
                "gb reset: used traffic did not read back 0")
        if not was_enabled and got.get("enable", True):
            got = self.toggle_merged_client(email, False)
        return got

    @_locked_backend
    def reset_traffic_vless_client(self, email):
        """v6.2.96: GB Reset for a VLESS key — the traffic counter
        is shared per email, so this is the same reset as the
        Outline one; it only refuses when the key has no VLESS
        side. Returns the VLESS record."""
        cur = self.get_vless_client(email)
        if not cur:
            raise PanelError(
                "gb reset vless: client not found: %s" % email)
        self.reset_traffic_client(email)
        got = self.get_vless_client(email)
        if not got or (got.get("used") or 0) != 0:
            raise PanelError(
                "gb reset vless: used traffic did not read back 0")
        return got

    def build_link(self, client):
        method = client.get("method") or "chacha20-ietf-poly1305"
        password = client.get("password") or ""
        if not password:
            raise PanelError("no password on record for this client")
        frag = urllib.parse.quote(
            link_fragment(client["name"], _intended_limit_of(client),
                          client.get("expiry")), safe="")
        return "ss://%s@%s:%d?type=tcp#%s" % (
            ss_b64(method, password), self.share_host, self.share_port, frag)

    def health(self):
        """Login + list. Returns (online, client_count, used_total_bytes,
        limit_total_bytes) — the limit total feeds the dashboard usage bar.
        v6.1.5: counts MERGED customers (one per email), not Outline +
        VLESS records — a dual-protocol customer used to count twice
        here too (and its used/limit twice in the bar totals)."""
        clients = self.list_merged_clients()
        used = sum(c["used"] for c in clients)
        limit = sum(c["limit"] or 0 for c in clients)
        return True, len(clients), used, limit


# ---------------------------------------------------------------- Marzban
class MarzbanClient:
    """Marzban 0.8.4. Mirrors tg_marzban_login.py / tg_marzban_key.py /
    tg_marzban_list.py / tg_marzban_del.py."""

    def __init__(self, base_url, username, password, share_host, share_port):
        self.url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.share_host = share_host
        self.share_port = int(share_port)
        self.token = None
        # v6.2.7: seed the JWT from the cross-request cache when fresh.
        self._cache_key = (self.url, self.username)
        with _CACHE_LOCK:
            ent = _TOKEN_CACHE.get(self._cache_key)
        if ent and time.time() - ent["ts"] < SESSION_TTL:
            self.token = ent["token"]

    def login(self):
        r = requests.post(self.url + "/api/admin/token",
                          data={"username": self.username,
                                "password": self.password},
                          timeout=TIMEOUT)
        try:
            self.token = r.json()["access_token"]
        except Exception:
            raise PanelError("marzban login failed (bad username/password?)")
        # v6.2.7: remember the token for the next client on this panel.
        with _CACHE_LOCK:
            _TOKEN_CACHE[self._cache_key] = {"ts": time.time(),
                                             "token": self.token}

    def _headers(self):
        return {"Authorization": "Bearer " + (self.token or "")}

    def _request(self, method, path, retry=True, **kwargs):
        if not self.token:
            self.login()
        kwargs.setdefault("timeout", TIMEOUT)
        headers = dict(self._headers())
        extra = kwargs.pop("headers", None)
        if extra:
            headers.update(extra)
        r = requests.request(method, self.url + path,
                             headers=headers, **kwargs)
        if retry and r.status_code == 401:
            self.login()
            headers = dict(self._headers())
            if extra:
                headers.update(extra)
            r = requests.request(method, self.url + path,
                                 headers=headers, **kwargs)
        return r

    def list_users(self):
        r = self._request("GET", "/api/users")
        data = r.json()
        users = data.get("users", [])
        out = []
        for u in users:
            expire = u.get("expire") or 0
            used = u.get("used_traffic") or 0
            limit = u.get("data_limit") or 0
            status = u.get("status") or "active"
            enable = status not in ("disabled", "expired")
            st = status
            if expire and expire < time.time():
                st = "expired"
            elif status == "disabled":
                st = "disabled"
            elif limit and used >= limit:
                st = "over-limit"
            elif status == "limited":
                st = "over-limit"
            else:
                st = "active"
            pw = ""
            meth = "chacha20-ietf-poly1305"
            try:
                pw = u["proxies"]["shadowsocks"].get("password", "")
                meth = u["proxies"]["shadowsocks"].get("method", meth)
            except Exception:
                pass
            # v6.1: online = seen within ONLINE_WINDOW_SECS. Marzban's
            # online_at is a naive ISO string; treated as UTC (to be
            # confirmed by the live connect test in TEST-REPORT.md).
            # v6.2.29 (W1, item 6): keep the raw last-seen time too —
            # the on-tap last-online lookup reads it. Seconds since
            # epoch, or None when Marzban never saw the user online.
            # public_client() whitelists its fields, so this never
            # leaks to the browser through the key lists.
            online = False
            last_online = None
            oa = u.get("online_at")
            if oa:
                try:
                    dt = datetime.fromisoformat(str(oa).replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    last_online = int(dt.timestamp())
                    online = (time.time() - last_online) <= ONLINE_WINDOW_SECS
                except (ValueError, TypeError):
                    online = False
                    last_online = None
            # v6.2.8 (item 4): Marzban users carry their own created_at
            # (ISO) — map it to unix so the "Newest" sort has a real
            # creation time for keys this panel did not create.
            # Marzban records NO updated_at (verified 2026-12-19).
            created = native_ts(u.get("created_at"))
            out.append({
                "name": u.get("username", ""),
                "enable": enable,
                "used": used,
                "limit": limit,
                "expiry": expire,
                "status": st,
                "method": meth,
                "password": pw,
                "online": online,
                "last_online": last_online,
                "created_at": created,
            })
        return out

    def last_online_map(self):
        """v6.2.29 (W1, item 6): username -> last-online unix ms,
        from /api/users online_at (the same fetch list_users does).
        A user Marzban never saw online maps to nothing — the caller
        reports 'unknown'. Never raises: a failed fetch returns None."""
        try:
            out = {}
            for u in self.list_users():
                lo = u.get("last_online")
                if lo:
                    out[u["name"]] = int(lo) * 1000
            return out
        except Exception:
            return None

    def get_user(self, username):
        r = self._request("GET", "/api/user/" + urllib.parse.quote(username))
        if r.status_code == 404:
            return None
        u = r.json()
        if not u or not u.get("username"):
            return None
        expire = u.get("expire") or 0
        used = u.get("used_traffic") or 0
        limit = u.get("data_limit") or 0
        pw, meth = "", "chacha20-ietf-poly1305"
        try:
            pw = u["proxies"]["shadowsocks"].get("password", "")
            meth = u["proxies"]["shadowsocks"].get("method", meth)
        except Exception:
            pass
        return {
            "name": u.get("username", username),
            "enable": u.get("status") not in ("disabled", "expired"),
            "used": used,
            "limit": limit,
            "expiry": expire,
            "status": client_status(u.get("status") not in ("disabled", "expired"),
                                    expire, used, limit),
            "method": meth,
            "password": pw,
            # v6.3.38 (ShweShwe): get_user dropped created_at, so a
            # Move stamped the move day as Created and KEYS TO
            # CHECK false-flagged the term. Carry it like
            # list_users does. No native updated_at exists.
            "created_at": native_ts(u.get("created_at")),
            "native_updated_at": 0,
        }

    def subscription_link(self, username):
        """The user's SUBSCRIPTION URL (server origin + the user's
        subscription_url path, e.g. /sub/<token>), or None when the
        user has none. Verified live 2026-11-29: GETting the built URL
        returns that user's subscription (base64 body carrying the
        user's ss:// link)."""
        r = self._request("GET", "/api/user/" + urllib.parse.quote(username))
        if r.status_code == 404:
            return None
        try:
            u = r.json()
        except Exception:
            return None
        path = (u or {}).get("subscription_url") or ""
        if not path:
            return None
        return self.url.rstrip("/") + path

    def _put_password(self, name, user_pw):
        """PUT the explicit Shadowsocks password so the running Xray
        core applies it (auto-generated passwords are NOT applied)."""
        put = {"proxies": {"shadowsocks": {"password": user_pw}},
               "status": "active"}
        r = self._request("PUT", "/api/user/" + urllib.parse.quote(name),
                          json=put)
        if r.status_code >= 400:
            raise PanelError("password PUT failed: %s" % r.text[:200])

    def _probe_password(self, user_pw):
        """v6.2.95: test-connect this server's share address with the
        given password (ssprobe, same probe Key Doctor uses).
        Returns True (core accepts), False (auth failed — DB/core
        password desync), or None (inconclusive: probe unavailable,
        timeout, connect error — never block a create on that)."""
        try:
            import ssprobe
        except Exception:
            return None
        try:
            res = ssprobe.probe("chacha20-ietf-poly1305", user_pw,
                                self.share_host, self.share_port,
                                timeout=10)
        except Exception:
            return None
        if res.get("ok"):
            return True
        if res.get("error") == "auth failed":
            return False
        return None

    @_locked_backend
    def create_user(self, name, total_gb_bytes, expire_unix, password=None):
        """Create + PUT explicit password (auto-generated passwords are NOT
        applied to the running Xray core) + GET back for the stored password.
        v6.2.4: an explicit password may be passed (an Edit rename keeps
        the old password so the old link still connects); otherwise a
        fresh 16-char password is generated.
        v6.2.95 (KaungHtetKhant, 2026-12-15): the stored password is
        verified against the one sent, and the key is probe-connected
        before success is reported. On auth failure the explicit
        password is re-PUT once and re-probed; still failing raises
        instead of silently handing out a dead key."""
        alphabet = string.ascii_lowercase + string.digits
        user_pw = password or "".join(secrets.choice(alphabet) for _ in range(16))
        payload = {"username": name,
                   "proxies": {"shadowsocks": {"password": user_pw}},
                   "inbounds": {"shadowsocks": ["Shadowsocks TCP"]},
                   "expire": expire_unix, "data_limit": total_gb_bytes,
                   "status": "active"}
        r = self._request("POST", "/api/user", json=payload)
        if r.status_code >= 400:
            raise PanelError("create failed: %s" % r.text[:200])
        # hard-won lesson: PUT the explicit password so the core applies it
        self._put_password(name, user_pw)
        got = self.get_user(name)
        if not got:
            raise PanelError("create: user not found on panel after add")
        if got.get("password") != user_pw:
            # DB stored something else — re-apply once, then verify.
            self._put_password(name, user_pw)
            got = self.get_user(name)
            if not got or got.get("password") != user_pw:
                raise PanelError(
                    "create: stored password does not match sent password")
        if getattr(self, 'probe_on_create', True) and self._probe_password(user_pw) is False:
            # Core does not accept the DB password (desync). Re-apply
            # the explicit password once and re-probe before failing.
            self._put_password(name, user_pw)
            time.sleep(1)
            if self._probe_password(user_pw) is False:
                raise PanelError(
                    "create: key does not connect after password re-apply "
                    "(core password desync) — key NOT handed out")
            got = self.get_user(name) or got
        return got

    @_locked_backend
    def update_user(self, old_username, **fields):
        """Partial update via PUT /api/user/{old_username} (mirrors the
        password-PUT in create_user). Accepts username (rename), expire,
        data_limit, status, proxies. Returns the verified record.
        NOTE: the first parameter is named old_username (not username)
        because renew passes username=<new name> as a field — passing
        both positionally and as a keyword raises TypeError."""
        # v6.2.95: a partial PUT without proxies can leave the core
        # holding a stale/auto password while the DB shows active.
        # Always carry the current explicit password in the PUT and
        # verify it is unchanged afterwards.
        keep_pw = None
        if "proxies" not in fields:
            cur = self.get_user(old_username)
            if cur and cur.get("password"):
                keep_pw = cur["password"]
                fields = dict(fields)
                fields["proxies"] = {
                    "shadowsocks": {"password": keep_pw}}
        r = self._request("PUT", "/api/user/" + urllib.parse.quote(old_username),
                          json=fields)
        if r.status_code >= 400:
            raise PanelError("update failed: %s" % r.text[:200])
        new_name = fields.get("username", old_username)
        got = verify_with_retry(lambda: self.get_user(new_name))
        if not got:
            raise PanelError("update: user not found on panel after update")
        if keep_pw and got.get("password") != keep_pw:
            self._put_password(new_name, keep_pw)
            got = self.get_user(new_name)
            if not got or got.get("password") != keep_pw:
                raise PanelError(
                    "update: stored password changed unexpectedly")
        return got

    @_locked_backend
    def renew_user(self, username, months):
        """Renew: new expiry = old expiry + 30/60/90 days; the user is
        RENAMED to the new date (the name encodes the expiry) and the
        expiry moves with it. GB limit is unchanged.
        Marzban 0.8.4 IGNORES a username field in PUT /api/user (verified
        live 2026-11-27: PUT returns 200 echoing the OLD name), so a
        rename is done as DELETE + RECREATE with the new name — same
        pattern as swap_user / tg_marzban_recreate.py. The fresh user
        starts with used=0 (a renewal = a fresh allowance period).
        Returns (new_record, new_name)."""
        cur = self.get_user(username)
        if not cur:
            raise PanelError("renew: user not found: %s" % username)
        old_date = _old_date_for_renew(cur, username, marzban=True)
        new_name, new_date = renew_name_and_date(username, old_date, months)
        new_exp = int(datetime(new_date.year, new_date.month, new_date.day,
                               23, 59, tzinfo=MM).timestamp())
        was_enabled = bool(cur.get("enable", True))
        self.delete_user(username)
        try:
            rec = self.create_user(new_name, cur["limit"] or 0, new_exp)
        except Exception:
            raise PanelError("renew: old key deleted but recreate failed — "
                             "recreate %s manually on the panel" % new_name)
        if not was_enabled:
            rec = self.update_user(new_name, status="disabled")
        return rec, new_name

    @_locked_backend
    def swap_user(self, username):
        """Swap: DELETE the old user first, then create a fresh one with
        the SAME name / expiry / GB but a fresh random password (the
        create path PUTs the explicit password, per the hard-won lesson).
        Returns the new record."""
        cur = self.get_user(username)
        if not cur:
            raise PanelError("swap: user not found: %s" % username)
        was_enabled = bool(cur.get("enable", True))
        self.delete_user(username)
        try:
            rec = self.create_user(username, cur["limit"] or 0,
                                   cur["expiry"] or 0)
        except Exception:
            raise PanelError("swap: old key deleted but recreate failed — "
                             "recreate %s manually on the panel" % username)
        if not was_enabled:
            rec = self.update_user(username, status="disabled")
        return rec

    @_locked_backend
    def toggle_user(self, username, enable):
        return self.update_user(username,
                                status="active" if enable else "disabled")

    @_locked_backend
    def set_gb_user(self, username, total_gb_bytes):
        return self.update_user(username, data_limit=int(total_gb_bytes))

    @_locked_backend
    def edit_user(self, username, gb_bytes=None, new_date=None,
                  new_name=None, new_time=None, new_full_name=None,
                  preserve_used_bytes=None, intended_limit_bytes=None):
        """Edit GB limit and/or expiry date (v3). A date change RENAMES
        the user — Marzban PUT ignores username, so rename = DELETE +
        RECREATE with the new name. A GB-only / time-only change is a
        plain PUT and keeps the name, password and used traffic.

        v6.2.96 (user rule): Edit NEVER changes the password and
        NEVER resets used GB — preset or custom, name change or
        date-only. Every rename recreates with the SAME password
        explicitly (create_user verifies it). Marzban's modify API
        has no used_traffic field, so a recreated user would start
        at used=0; instead the backend limit is set to the
        REMAINING bytes (intended limit - lifetime used) and the
        caller records the carried used / intended limit panel-side
        (key_carried, the same lifetime-display pattern a move
        uses), so the card still shows used / intended and the
        backend enforces exactly the remainder. preserve_used_bytes
        is the key's LIFETIME used (previous carried + live used);
        intended_limit_bytes is the final intended limit (the new
        GB, or the original limit when GB is untouched). Both
        default from the live record. The returned record carries
        _edit_used_preserved / _edit_intended_limit /
        _edit_backend_limit so the caller can record the carry;
        its "limit" is the BACKEND limit and "used" the live used.
        Returns (new_record, new_name)."""
        cur = self.get_user(username)
        if not cur:
            raise PanelError("edit: user not found: %s" % username)
        target, new_expiry, changed = _edit_target_and_expiry(
            cur, username, new_date, new_name, new_time, new_full_name,
            marzban=True)
        if target != username:
            new_exp = (new_expiry if new_expiry is not None
                       else (cur["expiry"] or 0))
            used_total = (int(preserve_used_bytes)
                          if preserve_used_bytes is not None
                          else int(cur.get("used") or 0))
            # Default intended: backend limit + carried-before
            # (the backend limit alone is only the remainder when
            # a previous carry exists).
            _carried_before = max(
                used_total - int(cur.get("used") or 0), 0)
            intended = (int(intended_limit_bytes)
                        if intended_limit_bytes is not None
                        else int(gb_bytes) if gb_bytes is not None
                        else (cur["limit"] or 0) + _carried_before
                        if cur.get("limit") else 0)
            if intended:
                # Remaining bytes; floor at 1 so an over-limit key
                # never recreates as UNLIMITED (0 = no cap).
                backend_limit = max(intended - used_total, 1)
            else:
                backend_limit = 0  # unlimited stays unlimited
            was_enabled = bool(cur.get("enable", True))
            keep_pw = cur.get("password") or None
            self.delete_user(username)
            try:
                rec = self.create_user(target, backend_limit, new_exp,
                                       password=keep_pw)
            except Exception:
                raise PanelError("edit: old key deleted but recreate failed — "
                                 "recreate %s manually on the panel" % target)
            if keep_pw and (rec.get("password") or "") != keep_pw:
                raise PanelError(
                    "edit: password changed on panel and could "
                    "not be restored")
            if not was_enabled:
                rec = self.update_user(target, status="disabled")
            rec = _annotate_edit(rec, used_total, intended,
                                 backend_limit, True)
            return rec, target
        # v6.2.97 (item 3): GB-only (no rename) — the live counter
        # survives, so the backend limit is the new intended limit
        # minus the carried-before part only; setting the full
        # intended limit would hand the carried GB back twice.
        _carried_before = 0
        if preserve_used_bytes is not None:
            _carried_before = max(
                int(preserve_used_bytes)
                - int(cur.get("used") or 0), 0)
        _intended = (int(intended_limit_bytes)
                     if intended_limit_bytes is not None
                     else int(gb_bytes) if gb_bytes is not None
                     else int(cur.get("limit") or 0) + _carried_before)
        _backend = (max(_intended - _carried_before, 1)
                    if _intended else 0)
        put = {}
        if gb_bytes is not None:
            put["data_limit"] = _backend
        if changed:
            put["expire"] = new_expiry
        if put:
            # Plain PUT: used traffic and password stay exactly as
            # they are (update_user carries the password, v6.2.95).
            rec = self.update_user(username, **put)
            return _annotate_edit(rec, _carried_before, _intended,
                                  _backend, False), username
        return _annotate_edit(cur, _carried_before, _intended,
                              int(cur.get("limit") or 0),
                              False), username

    @_locked_backend
    def reset_user_traffic(self, username):
        """v6.2.96: GB Reset — POST /api/user/{username}/reset zeroes
        used_traffic only; limit / expiry / password / name are
        untouched. A disabled user is disabled again afterwards if
        the reset re-activated it. Verifies used reads back 0."""
        cur = self.get_user(username)
        if not cur:
            raise PanelError("gb reset: user not found: %s" % username)
        was_enabled = bool(cur.get("enable", True))
        r = self._request(
            "POST", "/api/user/" + urllib.parse.quote(username) +
            "/reset")
        if r.status_code >= 400:
            raise PanelError("gb reset failed: %s" % r.text[:200])
        got = verify_with_retry(lambda: self.get_user(username))
        if not got:
            raise PanelError(
                "gb reset: user not found on panel after reset")
        if (got.get("used") or 0) != 0:
            raise PanelError(
                "gb reset: used traffic did not read back 0")
        if not was_enabled and got.get("enable", True):
            got = self.update_user(username, status="disabled")
        return got

    @_locked_backend
    def delete_user(self, username):
        r = self._request("DELETE", "/api/user/" + urllib.parse.quote(username))
        if r.status_code == 404:
            return True  # already gone
        if r.status_code >= 400:
            raise PanelError("delete failed: %s" % r.text[:200])
        if verify_with_retry(lambda: self.get_user(username),
                             expect_present=False) is not None:
            raise PanelError("delete: user still on panel after delete")
        return True

    def build_link(self, user):
        method = user.get("method") or "chacha20-ietf-poly1305"
        password = user.get("password") or ""
        if not password:
            raise PanelError("no password on record for this user")
        # Marzban links have NO ?type= query
        frag = urllib.parse.quote(
            link_fragment(user["name"], _intended_limit_of(user),
                          user.get("expiry"), marzban=True), safe="")
        return "ss://%s@%s:%d#%s" % (
            ss_b64(method, password), self.share_host, self.share_port, frag)

    def list_inbounds(self):
        """Raw inbounds (for the seed probe: REPORT any VLESS inbound
        found — Marzban VLESS is out of scope, never managed). Returns
        the parsed JSON (list or dict, depending on the Marzban version)
        or None."""
        r = self._request("GET", "/api/inbounds")
        try:
            return r.json()
        except Exception:
            return None

    def health(self):
        # v6.2.83: the full user list is the heavy way to ask "are
        # you alive?" — on a slow panel-VPS->TH route it times out
        # while the server (and its keys) are fine, and the
        # dashboard painted a false DOWN (TH-XI, 2026-12-12 06:56,
        # server answering in ~2s from elsewhere). If the list
        # fails, fall back to a LIGHT probe (GET /api/admin, short
        # timeout): probe OK = online with the last-known counts;
        # probe fails too = genuinely unreachable, raise.
        try:
            users = self.list_users()
        except Exception:
            if self._light_probe():
                with _CACHE_LOCK:
                    last = _MARZBAN_LAST_GOOD.get(self._cache_key)
                if last:
                    return True, last[0], last[1], last[2]
                return True, 0, 0, 0
            raise
        used = sum(u["used"] for u in users)
        limit = sum(u["limit"] or 0 for u in users)
        with _CACHE_LOCK:
            _MARZBAN_LAST_GOOD[self._cache_key] = (len(users), used,
                                                   limit)
        return True, len(users), used, limit

    def _light_probe(self):
        """v6.2.83: cheap Marzban liveness — GET /api/admin with the
        JWT (re-login on 401 via _request), short timeout. True
        only on HTTP 200; any error = not proven alive."""
        try:
            r = self._request("GET", "/api/admin", timeout=(3, 5))
            return r.status_code == 200
        except Exception:
            return False


def make_client(server):
    """Build a panel client from a server DB row (dict).
    v6.3.13 item 5: create-time test-connect ONLY on admin's own
    servers (owner == admin) — reseller keys are never probe-
    connected, so a fresh reseller key shows no KB / no Online."""
    if server["type"] == "xui":
        c = XuiClient(server["base_url"], server.get("panel_path") or "",
                         server["admin_user"], server["admin_pw"],
                         server["share_host"], server["share_port"])
    elif server["type"] == "marzban":
        c = MarzbanClient(server["base_url"], server["admin_user"],
                             server["admin_pw"], server["share_host"],
                             server["share_port"])
    else:
        raise PanelError("unknown server type: %s" % server["type"])
    c.probe_on_create = (server.get("owner") == "admin")
    return c
