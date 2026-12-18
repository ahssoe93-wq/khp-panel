#!/usr/bin/env python3
"""KHP Panel v6 — one login, all his servers in one place.

Flask + SQLite. Plain HTML/CSS/JS, no build step, mobile-first.
Panel passwords are stored encrypted at rest (Fernet, secret.key chmod 600)
and never logged. Full ss:// / vless:// links are built only in memory
and shown to the logged-in user.

v6: MULTI-USER — the Super Admin (admin) sees/manages ALL servers;
resellers log in with username + password and see/manage ONLY their own
servers (servers.owner). Ownership is enforced server-side in every
route. VLESS (3X-UI only) is managed alongside Outline. The legacy
single-admin hash in meta is migrated into the users table on startup
(the admin password is NEVER reset by the migration).

Run for testing:  python3 app.py   (port 5000)
Production:       gunicorn (see khp-panel.service + Caddyfile).

First run: open the page, set the admin password on the setup screen.
For automated testing only, KHP_PANEL_ADMIN_PASSWORD env var sets the
admin password on first run — do NOT use it in production.
"""
import base64
import csv
import functools
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from flask import (Flask, Response, abort, g, jsonify, redirect,
                   render_template, render_template_string, request,
                   send_file, session, url_for)

from panels import (GB_BYTES, MM, MONTHS_GB, PanelError, add_months,
                    client_status, expiry_for, fmt_gb, make_client,
                    marzban_expiry_s, parse_name_date, xui_expiry_ms)

# v6.2.66: panel-side Shadowsocks probe (ssprobe.py) for Key Doctor
# step 3. Guarded: if the module is missing the app still boots and
# the probe check degrades to "probe unavailable" instead of failing
# the whole diagnose.
try:
    import ssprobe
except ImportError:  # noqa: BLE001 — probe is optional
    ssprobe = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "khp_panel.db")
SECRET_KEY_PATH = os.path.join(BASE_DIR, "secret.key")

# v6.1.13: the panel version — SINGLE SOURCE OF TRUTH. It feeds the
# footer on every page (via the context processor below) and the
# service-worker's cache name (the /sw.js route renders sw.js as a
# Jinja template with this value). Bump it here on every version;
# never hardcode a version string anywhere else.
APP_VERSION = "6.3.38"

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False
# v6.2.16 (item 6): hard cap on request bodies — the message upload
# is the only file upload in the app (video max 50MB); anything
# bigger is rejected with 413 before the view runs.
app.config["MAX_CONTENT_LENGTH"] = 55 * 1024 * 1024

# v6.2.29 (W1, item 2): gzip — static assets + API JSON were served
# UNCOMPRESSED (app.js 398,314 B + style.css 120,136 B = ~506 KB per
# fresh load, no Content-Encoding; gzip cuts that to ~141 KB, -73%).
# Caddy also gets `encode gzip` (Caddyfile), so production compresses
# at the edge; this after_request covers direct-gunicorn serving too.
# Stdlib gzip only — no new dependency. Binary downloads (backup zips,
# images, fonts), streamed responses and small bodies are never touched.
_GZIP_TYPES = ("application/json", "text/css", "text/javascript",
               "application/javascript", "text/html", "text/plain")


@app.after_request
def _gzip_response(resp):
    try:
        if resp.status_code != 200:
            return resp
        # send_file() responses (static assets) are streamed file
        # wrappers — they are finite files, not open-ended streams,
        # so they go through the direct_passthrough branch below.
        # A genuinely streamed (generator) response is skipped.
        if getattr(resp, "is_streamed", False) \
                and not resp.direct_passthrough:
            return resp
        if resp.headers.get("Content-Encoding"):
            return resp
        if resp.headers.get("Content-Range"):
            return resp
        ctype = (resp.headers.get("Content-Type") or ""
                 ).split(";")[0].strip()
        if ctype not in _GZIP_TYPES:
            return resp
        if "gzip" not in (request.headers.get("Accept-Encoding") or ""):
            return resp
        # send_file() responses (static assets) ride direct_passthrough
        # — read the file bytes in so they gzip like any other body.
        # Binary downloads never reach here: their mimetype is not in
        # _GZIP_TYPES, so this branch only ever reads text assets.
        if resp.direct_passthrough:
            try:
                body = b"".join(resp.response)
            except Exception:  # noqa: BLE001 — leave it uncompressed
                return resp
        else:
            body = resp.get_data()
        if len(body) < 1024:
            return resp
        gz = gzip.compress(body, compresslevel=6)
        if len(gz) >= len(body):
            return resp
        resp.direct_passthrough = False
        resp.set_data(gz)
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Content-Length"] = str(len(gz))
        resp.headers["Vary"] = "Accept-Encoding"
        return resp
    except Exception:  # noqa: BLE001 — gzip must never break a response
        return resp


# v6.2.84: static asset caching. Templates reference assets with
# ?v=<APP_VERSION>; a versioned URL is immutable for a year (the
# phone reuses app.js/style.css/logo across loads — repeat loads
# download 0 asset bytes), and a new release changes the URL so
# the new files are fetched at once, never a stale app.js. An
# unversioned /static/ URL (fonts from CSS, old bookmarks) stays
# no-cache = revalidate with ETag, so it can never go stale.
@app.after_request
def _static_cache_headers(resp):
    try:
        if request.path.startswith("/static/"):
            if request.args.get("v") == APP_VERSION:
                resp.headers["Cache-Control"] = (
                    "public, max-age=31536000, immutable")
            else:
                resp.headers["Cache-Control"] = "no-cache"
    except Exception:  # noqa: BLE001 — headers must never break a response
        pass
    return resp


# ---------------------------------------------------------------- secrets
from cryptography.fernet import Fernet  # noqa: E402

if os.path.exists(SECRET_KEY_PATH):
    with open(SECRET_KEY_PATH, "rb") as f:
        secret_key = f.read().strip()
else:
    secret_key = Fernet.generate_key()
    with open(SECRET_KEY_PATH, "wb") as f:
        f.write(secret_key)
    os.chmod(SECRET_KEY_PATH, 0o600)

app.secret_key = secret_key
FERNET = Fernet(secret_key)


@app.context_processor
def inject_app_version():
    # v6.1.13: every template gets {{ app_version }} — the footer in
    # base.html renders it, so the version on screen always matches
    # APP_VERSION with no per-template edits.
    return {"app_version": APP_VERSION}


def encrypt_pw(plain):
    return FERNET.encrypt(plain.encode()).decode()


def decrypt_pw(enc):
    return FERNET.decrypt(enc.encode()).decode()


# ---------------------------------------------------------------- v6.2.15: server identity + orphan adoption
def server_identity_for(type_, admin_user, plain_pw):
    """A backend's identity — sha256(type|admin_user|plaintext pw).
    It survives IP/domain/name changes (none of those are in it) and
    delete+re-add (the same login re-added carries the same identity),
    so sold history can follow the entry. It is a hash, never the
    password itself."""
    return hashlib.sha256(
        ("%s|%s|%s" % (type_, admin_user, plain_pw or "")
         ).encode()).hexdigest()


def server_identity(server):
    """Identity of a server row (dict-like) — decrypts its stored pw."""
    try:
        pw = decrypt_pw(server["admin_pw_enc"]) \
            if server.get("admin_pw_enc") else ""
    except Exception:  # noqa: BLE001
        pw = ""
    return server_identity_for(server.get("type", ""),
                               server.get("admin_user", ""), pw)


# v6.2.46: the user's Dec 4 tag rule, re-checked against the live backup
# (2026-12-05). ONE canonical place that decides which seller a key name
# proves — the sold scan, the stage cleanup and the first-seen filter all
# read it, so the three paths can never disagree again.
#   SBH anywhere in the name -> sbh04
#   "WWW" anywhere (any case) or a "ထိW" suffix -> www93
#   "X-" prefix, or an "end" suffix ON TH-XI ONLY -> xxx09
#   anything else -> None (untagged; the panel genuinely can't tell)
# Two traps the live data proved (see SPEC-v6246):
#   * a bare trailing "w" is NOT a WWW tag — "MaMaSaw", "ZawZaw", "Saw",
#     "KhineZaw", "PSW" are STH/MK keys. Only "www" (three w's, any case)
#     or "ထိW" counts. ("PinGoSlayWithww" has "ww", not "www" — untagged.)
#   * an "end" suffix is a Marzban date marker ("Name-D.M.YYYYend") that
#     STH/MT use on their OWN servers too — it only marks X on TH-XI.
#     ("X__5_1_2027" is the admin's customer named X — the hyphen matters.)
# Precedence when a name matches two tags: SBH, then WWW, then X.
def tag_owner_for_name(name, th_xi=False):
    n = name or ""
    if "SBH" in n:
        return "sbh04"
    u = n.upper()
    if "WWW" in u or n.endswith("ထိW") or n.endswith("ထိw"):
        return "www93"
    if n.startswith("X-"):
        return "xxx09"
    if th_xi and u.endswith("END"):
        return "xxx09"
    return None


def _is_th_xi_entry(server):
    """True when this server entry is on the TH-XI shared backend
    (http://th-xi.giize.com:8001, Marzban) — the only backend where a
    bare 'end' date suffix marks an X key (v6.2.46)."""
    return ((server or {}).get("type") == "marzban"
            and "th-xi.giize.com" in ((server or {}).get("base_url") or ""))


# v6.2.15 (item 1): key-name prefixes that prove which seller a key
# belongs to — from the live naming on the shared servers. Other
# resellers have no reliable prefix, so their orphaned rows stay put
# until an admin entry re-adds the backend (admin takes everything).
def name_matches_owner(name, owner, th_xi=False):
    if owner == "admin":
        return True
    return tag_owner_for_name(name, th_xi=th_xi) == owner


def owner_name_filter_sql(owner, th_xi=False):
    """(fragment, params) for a WHERE clause matching this owner's
    keys, or (None, ()) for admin (everything)."""
    if owner == "admin":
        return None, ()
    if owner == "xxx09":
        if th_xi:
            return ("(name LIKE 'X-%' OR name LIKE '%end')", ())
        return "name LIKE 'X-%'", ()
    if owner == "sbh04":
        return "name LIKE '%SBH%'", ()
    if owner == "www93":
        return ("(name LIKE '%WWW%' OR name LIKE '%ထိW')", ())
    return "1=0", ()


def adopt_orphaned_rows(db, new_server_id, owner, identity):
    """v6.2.15 (item 1): move panel_keys + key_first_seen rows left
    orphaned under deleted servers with this identity onto the new
    entry — filtered by the owner's key-name prefix (admin takes
    everything). Names the new entry already has are left alone
    (INSERT OR IGNORE); the DELETE only removes rows that now exist
    under the new entry, so other owners' rows stay orphaned for
    their own adoption. Returns (keys_moved, seen_moved)."""
    try:
        _th_xi = _is_th_xi_entry(get_server(new_server_id) or {})
    except Exception:  # noqa: BLE001
        _th_xi = False
    filt, params = owner_name_filter_sql(owner, th_xi=_th_xi)
    moved_keys = moved_seen = 0
    tombstones = [r[0] for r in db.execute(
        "SELECT server_id FROM deleted_servers WHERE identity=?",
        (identity,)).fetchall()]
    for old_id in tombstones:
        if old_id == new_server_id:
            continue
        for table in ("panel_keys", "key_first_seen"):
            where = "server_id=?" + ((" AND " + filt) if filt else "")
            qparams = [old_id] + list(params)
            if table == "panel_keys":
                db.execute(
                    "INSERT OR IGNORE INTO panel_keys"
                    "(server_id, name, created_at, source, renewed_at) "
                    "SELECT ?, name, created_at, source, "
                    "COALESCE(renewed_at, 0) FROM panel_keys "
                    "WHERE " + where, [new_server_id] + qparams)
            else:
                db.execute(
                    "INSERT OR IGNORE INTO key_first_seen"
                    "(server_id, name, first_seen) "
                    "SELECT ?, name, first_seen FROM key_first_seen "
                    "WHERE " + where, [new_server_id] + qparams)
            cur = db.execute(
                "DELETE FROM %s WHERE %s AND EXISTS (SELECT 1 FROM %s n "
                "WHERE n.server_id=? AND n.name=%s.name)"
                % (table, where, table, table),
                qparams + [new_server_id])
            if table == "panel_keys":
                moved_keys += cur.rowcount
            else:
                moved_seen += cur.rowcount
    return moved_keys, moved_seen


def record_server_tombstone(db, server_id, identity):
    """Remember a deleted entry's identity so a later re-add of the
    same backend can adopt its orphaned history rows."""
    db.execute("INSERT OR IGNORE INTO deleted_servers"
               "(server_id, identity, deleted_at) VALUES(?, ?, ?)",
               (server_id, identity, int(time.time())))


def _migrate_v6215_entries(db):
    """v6.2.15 (item 3): one-time creation of the shared-JP entries —
    ALL-JP2 for xxx09/sbh04/www93 + SBH-JP-PREMIUM for xxx09/www93 —
    and adoption of the orphaned rows under the deleted ALL-JP2 admin
    entry (server_id 12: 95 panel_keys + 96 key_first_seen, live
    2026-11-30 14:29 backup). Returns True when done (so
    ensure_schema can set the meta flag); False when the panel
    password cannot be recovered yet (retried on the next start).
    Field values: the deleted admin entry's own row when it still
    exists (id 12, or ALL-JP2 owned by admin); otherwise the values
    read from the 2026-11-30 14:22 backup (taken before the 14:29
    deletion) — base_url https://all-jp2.abcdxyz1.cyou:2053,
    panel_path /MnNw14Em75UQ1x29KA/, share all-jp2.th-xi.giize.com
    :1080, xui/JP, is_free 0, is_sales 0, sort_order 0. The password
    is NEVER stored here — it is decrypted from SBH-JP-PREMIUM,
    which shares the same login (kohein), or from any other xui
    entry with the same admin_user. Adoption matches key-name owner
    prefixes (X- -> X, SBH* -> SBH, WWW/ထိW -> WWW); a row no
    prefix matches (e.g. 'SaiLin-28-1-2027ထိ') stays orphaned under
    server_id 12 — preserved by the tombstone below, never deleted,
    and adoptable by any later re-add of the same backend."""
    # NOTE: this runs on ensure_schema's RAW sqlite3 connection (no
    # row_factory) as well as on get_db's Row connection — fetch
    # explicit columns and use INDEX access, never dict(row).
    old = db.execute(
        "SELECT base_url, panel_path, share_host, share_port, "
        "is_free, is_sales, sort_order, admin_pw_enc FROM servers "
        "WHERE id=12 OR (name='ALL-JP2' AND owner='admin')").fetchone()
    if old:
        ajp2 = (old[0], old[1], old[2], old[3], old[4], old[5], old[6])
        pw_enc = old[7]
        try:
            pw = FERNET.decrypt(pw_enc.encode()).decode()
        except Exception:  # noqa: BLE001
            pw = None
    else:
        ajp2 = ("https://all-jp2.abcdxyz1.cyou:2053",
                "/MnNw14Em75UQ1x29KA/", "all-jp2.th-xi.giize.com",
                1080, 0, 0, 0)
        pw = None
    if not pw:
        for row in db.execute(
                "SELECT admin_pw_enc FROM servers "
                "WHERE name='SBH-JP-PREMIUM'"):
            try:
                pw = FERNET.decrypt(row[0].encode()).decode()
            except Exception:  # noqa: BLE001
                pw = None
            if pw:
                break
    if not pw:
        for row in db.execute(
                "SELECT admin_pw_enc FROM servers WHERE type='xui' "
                "AND admin_user='kohein' AND admin_pw_enc<>''"):
            try:
                pw = FERNET.decrypt(row[0].encode()).decode()
            except Exception:  # noqa: BLE001
                pw = None
            if pw:
                break
    if not pw:
        return False
    now = int(time.time())
    ident = server_identity_for("xui", "kohein", pw)
    enc = FERNET.encrypt(pw.encode()).decode()
    base_url, panel_path, share_host, share_port, is_free, is_sales, \
        sort_order = ajp2
    # SBH-JP-PREMIUM's own row (when present) supplies its entries'
    # fields; the recorded values from the 14:22 backup are the
    # fallback (share all-jp1.th-xi.giize.com:1080, flags 0/0/0).
    sbh = db.execute(
        "SELECT base_url, panel_path, share_host, share_port, "
        "is_free, is_sales, sort_order FROM servers "
        "WHERE name='SBH-JP-PREMIUM' AND owner='sbh04'").fetchone()
    if sbh:
        sbh_fields = (sbh[0], sbh[1], sbh[2], sbh[3], sbh[4], sbh[5],
                      sbh[6])
    else:
        sbh_fields = ("https://jp-premium.abcdxyz1.cyou:2053",
                      "/8Yc7lkngaooKjQykCJ/", "all-jp1.th-xi.giize.com",
                      1080, 0, 0, 0)
    entries = [
        ("ALL-JP2", "xxx09", base_url, panel_path, share_host,
         share_port, is_free, is_sales, sort_order),
        ("ALL-JP2", "sbh04", base_url, panel_path, share_host,
         share_port, is_free, is_sales, sort_order),
        ("ALL-JP2", "www93", base_url, panel_path, share_host,
         share_port, is_free, is_sales, sort_order),
        ("SBH-JP-PREMIUM", "xxx09") + sbh_fields,
        ("SBH-JP-PREMIUM", "www93") + sbh_fields,
    ]
    new_ids = {}
    for (name, owner, burl, ppath, shost, sport, ifree, isales,
         sorder) in entries:
        row = db.execute(
            "SELECT id FROM servers WHERE name=? AND owner=?",
            (name, owner)).fetchone()
        if row:
            new_ids[(name, owner)] = row[0]
            continue
        cur = db.execute(
            """INSERT INTO servers (name, country, type, base_url,
               panel_path, admin_user, admin_pw_enc, share_host,
               share_port, is_free, is_sales, sort_order, created_at,
               owner, identity)
               VALUES (?, 'JP', 'xui', ?, ?, 'kohein', ?, ?, ?, ?, ?, ?,
               ?, ?, ?)""",
            (name, burl, ppath, enc, shost, sport, ifree,
             isales, sorder, now, owner, ident))
        new_ids[(name, owner)] = cur.lastrowid
    # v6.2.15 (item 1): an adopted entry's first_seen rows are REAL
    # history (copied from the deleted entry), not unknowns — so the
    # entry is marked seeded (soldkey_seeded_<id>). Otherwise
    # ensure_first_seen's first-scan seed path returns all zeros and
    # every adopted key is invisible in sold counts until the SECOND
    # scan (found live 2026-11-30: the 3 X- keys on the new ALL-JP2
    # entry missed xxx09's first overview). Entries with no adopted
    # rows keep the flag too — ensure_first_seen's empty-rows guard
    # re-seeds them with 0 on first scan, exactly as for a genuinely
    # new server.
    for _id in new_ids.values():
        db.execute("INSERT OR IGNORE INTO meta(key, value) "
                   "VALUES(?, '1')", ("soldkey_seeded_%d" % _id,))
    # Tombstone the deleted ALL-JP2 admin entry so future re-adds can
    # adopt any leftovers; then adopt the orphaned rows with the
    # prefix split (X- -> X, SBH -> SBH, W/WWW -> WWW). Rows no prefix
    # matches stay under server_id 12 — never deleted, never moved to
    # the wrong seller.
    record_server_tombstone(db, 12, ident)
    has_orphans = db.execute(
        "SELECT COUNT(*) FROM panel_keys WHERE server_id=12"
        ).fetchone()[0] or db.execute(
        "SELECT COUNT(*) FROM key_first_seen WHERE server_id=12"
        ).fetchone()[0]
    if has_orphans:
        for owner in ("xxx09", "sbh04", "www93"):
            adopt_orphaned_rows(
                db, new_ids[("ALL-JP2", owner)], owner, ident)
    return True


def auto_add_peer_entries(server_id):
    """v6.2.15 (item 5): after a server entry is added, auto-create
    entries for the other sellers on the same backend — matched by
    user/pass identity (same login) and by live-key owner prefixes
    (X-/SBH-/WWW-). Best-effort: a fetch failure or an owner with no
    prefix leaves the entry uncreated (the admin can add it by hand);
    it never fails the add itself. Never duplicates an entry an
    owner already has on this backend."""
    try:
        server = get_server(server_id)
        if not server:
            return
        ident = server_identity(server)
        db = get_db()
        covered = {r[0] for r in db.execute(
            "SELECT owner FROM servers WHERE identity=?", (ident,))}
        try:
            client = make_client(server)
            if server["type"] == "xui":
                names = [c["name"] for c in client.list_merged_clients()]
            else:
                names = [c["name"] for c in client.list_users()]
        except Exception:  # noqa: BLE001
            return
        detected = set()
        for n in names:
            for owner in ("xxx09", "sbh04", "www93"):
                if name_matches_owner(n, owner,
                                      th_xi=_is_th_xi_entry(server)):
                    detected.add(owner)
        for owner in sorted(detected):
            if owner == server["owner"] or owner in covered:
                continue
            if not get_user(owner):
                continue
            cur = db.execute(
                """INSERT INTO servers (name, country, type, base_url,
                   panel_path, admin_user, admin_pw_enc, share_host,
                   share_port, is_free, is_sales, sort_order,
                   created_at, owner, identity)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (server["name"], server["country"], server["type"],
                 server["base_url"], server["panel_path"],
                 server["admin_user"], server["admin_pw_enc"],
                 server["share_host"], server["share_port"],
                 server["is_free"], server["is_sales"],
                 server["sort_order"], int(time.time()), owner, ident))
            db.commit()
            try:
                adopt_orphaned_rows(db, cur.lastrowid, owner, ident)
                db.commit()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- database
_SCHEMA_HEALED = set()
_SCHEMA_LOCK = threading.Lock()


def _ensure_message_attach_cols(db):
    """v6.2.16 (item 6): photo/video attachments on messages. Adds the
    attach columns to panel_messages on old DBs (fresh DBs get them
    from the CREATE TABLE below — same shape, no duplicate). Guarded
    by PRAGMA table_info so it is a no-op on the second call."""
    cols = {r[1] for r in db.execute(
        "PRAGMA table_info(panel_messages)").fetchall()}
    for col, ddl in (("attach_kind", "TEXT"),
                     ("attach_path", "TEXT"),
                     ("attach_name", "TEXT")):
        if col not in cols:
            db.execute("ALTER TABLE panel_messages ADD COLUMN %s %s"
                       % (col, ddl))


# v6.2.24 (W3, items 10-11): message replies / reactions / pins /
# per-user hides + the missed-call kind. Same self-heal shape as
# _ensure_message_attach_cols above: CREATE TABLE IF NOT EXISTS for
# the new tables, ALTER TABLE ... ADD COLUMN when the column is
# missing on panel_messages. Called from ensure_schema() and
# init_db() right after _ensure_message_attach_cols.
MSG_REACT_EMOJIS = ("❤️", "😂", "👍", "😮", "😢", "🙏")


def _ensure_message_v6224(db):
    cols = {r[1] for r in db.execute(
        "PRAGMA table_info(panel_messages)").fetchall()}
    for col, ddl in (("reply_to_id", "INTEGER"),
                     ("msg_kind", "TEXT DEFAULT 'text'")):
        if col not in cols:
            db.execute("ALTER TABLE panel_messages ADD COLUMN %s %s"
                       % (col, ddl))
    # One reaction per user per message (same emoji toggles off,
    # a different emoji replaces — see api_messages_react).
    db.execute("""CREATE TABLE IF NOT EXISTS message_reactions (
                      message_id INTEGER NOT NULL,
                      username TEXT NOT NULL,
                      emoji TEXT NOT NULL,
                      PRIMARY KEY (message_id, username))""")
    # ONE pin per thread — pinning replaces the thread's old pin.
    db.execute("""CREATE TABLE IF NOT EXISTS message_pins (
                      thread_key TEXT NOT NULL,
                      message_id INTEGER NOT NULL,
                      pinned_by TEXT NOT NULL,
                      pinned_at INTEGER NOT NULL,
                      PRIMARY KEY (thread_key, message_id))""")
    # Delete-for-me: the message stays for the other side.
    db.execute("""CREATE TABLE IF NOT EXISTS message_hidden (
                      thread_key TEXT NOT NULL,
                      message_id INTEGER NOT NULL,
                      username TEXT NOT NULL,
                      PRIMARY KEY (thread_key, message_id, username))""")
    # v6.2.25 (item g): per-user thread pins + per-user thread
    # hides (chat-list long-press). A thread pin is NOT the
    # message pin above — it pins the whole CONVERSATION to the
    # top of the caller's chat list. A hide is delete-for-me at
    # thread level: the thread leaves the caller's list, the
    # other side keeps it. Sending in the thread again clears
    # the hide for both sides (see api_messages_send).
    db.execute("""CREATE TABLE IF NOT EXISTS thread_pins (
                      thread_key TEXT NOT NULL,
                      username TEXT NOT NULL,
                      pinned_at INTEGER NOT NULL,
                      PRIMARY KEY (thread_key, username))""")
    db.execute("""CREATE TABLE IF NOT EXISTS thread_hidden (
                      thread_key TEXT NOT NULL,
                      username TEXT NOT NULL,
                      PRIMARY KEY (thread_key, username))""")


# v6.2.25 (W3, items t/v/aa): TFA + login history + sessions +
# audit log. Same self-heal shape as _ensure_message_v6224 above:
# CREATE TABLE IF NOT EXISTS, called from ensure_schema() and
# init_db(). Audit + login history are kept forever (like
# panel_moves) — the 2026-11-30 deleted-key question ("who did
# it?") is exactly what the audit log answers.
def _ensure_v6225_w3(db):
    db.execute("""CREATE TABLE IF NOT EXISTS user_tfa (
                      username TEXT PRIMARY KEY,
                      secret_enc TEXT NOT NULL,
                      enabled INTEGER NOT NULL DEFAULT 0,
                      last_counter INTEGER NOT NULL DEFAULT 0,
                      created_at INTEGER NOT NULL,
                      updated_at INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS tfa_recovery_codes (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      username TEXT NOT NULL,
                      code_hash TEXT NOT NULL,
                      used INTEGER NOT NULL DEFAULT 0,
                      created_at INTEGER NOT NULL,
                      used_at INTEGER NOT NULL DEFAULT 0)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_tfa_codes_user "
               "ON tfa_recovery_codes(username, used)")
    db.execute("""CREATE TABLE IF NOT EXISTS login_history (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      username TEXT NOT NULL,
                      created_at INTEGER NOT NULL,
                      ip TEXT NOT NULL DEFAULT '',
                      user_agent TEXT NOT NULL DEFAULT '',
                      success INTEGER NOT NULL DEFAULT 0,
                      method TEXT NOT NULL DEFAULT 'password',
                      detail TEXT NOT NULL DEFAULT '')""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_login_hist_user "
               "ON login_history(username, created_at)")
    # Server-side session registry: the Flask cookie stays the auth
    # token, but every login also registers a row here, so a session
    # can be kicked (revoked) from the Sessions view. A revoked or
    # unknown token is rejected in login_required.
    db.execute("""CREATE TABLE IF NOT EXISTS panel_sessions (
                      token TEXT PRIMARY KEY,
                      username TEXT NOT NULL,
                      created_at INTEGER NOT NULL,
                      last_seen INTEGER NOT NULL,
                      ip TEXT NOT NULL DEFAULT '',
                      user_agent TEXT NOT NULL DEFAULT '',
                      revoked INTEGER NOT NULL DEFAULT 0,
                      revoked_at INTEGER NOT NULL DEFAULT 0)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user "
               "ON panel_sessions(username, last_seen)")
    db.execute("""CREATE TABLE IF NOT EXISTS audit_log (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      username TEXT NOT NULL,
                      action TEXT NOT NULL,
                      detail TEXT NOT NULL DEFAULT '',
                      target TEXT NOT NULL DEFAULT '',
                      server_id INTEGER,
                      created_at INTEGER NOT NULL,
                      ip TEXT NOT NULL DEFAULT '')""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_audit_created "
               "ON audit_log(created_at)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_audit_user "
               "ON audit_log(username, created_at)")


# v6.2.25 (W4): per-user labels (k) + per-user server notes (w).
# Same self-heal shape as _ensure_message_v6224 above: CREATE TABLE
# IF NOT EXISTS, called from ensure_schema() and init_db().
# user_labels: ONE store for both per-user renames — kind 'channel'
# (ref_id '' — the reseller's own channel name, visible to them
# only) and kind 'server' (ref_id = str(server_id) — their own
# server name, visible to them only). The canonical names in
# users.display_name / servers.name are NEVER touched by these.
# user_server_notes: (server_id, username) -> note, visible to that
# user only. An empty label/note is stored as NO row (cleared).
def _ensure_v6225_w4_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS user_labels (
                      username TEXT NOT NULL,
                      kind TEXT NOT NULL,
                      ref_id TEXT NOT NULL,
                      label TEXT NOT NULL,
                      updated_at INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (username, kind, ref_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS user_server_notes (
                      server_id INTEGER NOT NULL,
                      username TEXT NOT NULL,
                      note TEXT NOT NULL,
                      updated_at INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (server_id, username))""")
    # v6.2.51 (item 7): MANUAL per-user server pins for the SERVERS
    # one-card. A pinned server moves to the TOP of the expanded list
    # AND shows on the collapsed dashboard card, with a gold Sales
    # Badge (December sales). Pins are per login user, never
    # automatic (no auto-pin). pinned_at keeps the order the user
    # pinned them in.
    db.execute("""CREATE TABLE IF NOT EXISTS user_server_pins (
                      username TEXT NOT NULL,
                      server_id INTEGER NOT NULL,
                      pinned_at INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (username, server_id))""")


def _ensure_ledger_protocol_cols(db):
    """v6.2.40 (item 4): sold_ledger / sold_stage carry the sale's
    protocol + VLESS GB, so past-day money is priced from the
    reseller's OWN per-protocol preset. Self-heal ALTER (same pattern
    as panel_keys.source): fresh DBs get the columns from the CREATE
    TABLEs; existing DBs gain them here. Rows frozen before v6.2.40
    keep protocol '' / gb NULL and price by the old months-only rule
    until the one-time backfill fills them (see
    _backfill_ledger_protocol). v6.2.49 (item 9): price_ks carries
    the ACTUAL price paid — a sale whose customer paid a different
    amount than the preset keeps that amount in every later money
    read (0 = preset price, same as before). v6.2.70: paid_date
    carries the PAYMENT date for the missed-payment note rule —
    when a customer paid on an earlier day than the key was issued,
    the issue day's row shows "Dec 10 ငွေလွှဲ — Dec 11 ကီးထုတ်"
    under it (NULL = paid same day, no note). Added here (not in
    the CREATE TABLEs) exactly like protocol/gb/price_ks, so fresh
    and existing DBs gain it the same way."""
    for _tbl in ("sold_ledger", "sold_stage"):
        _cols = [r[1] for r in db.execute(
            "PRAGMA table_info(%s)" % _tbl)]
        if "protocol" not in _cols:
            db.execute("ALTER TABLE %s ADD COLUMN protocol "
                       "TEXT NOT NULL DEFAULT ''" % _tbl)
        if "gb" not in _cols:
            db.execute("ALTER TABLE %s ADD COLUMN gb REAL" % _tbl)
        if "price_ks" not in _cols:
            db.execute("ALTER TABLE %s ADD COLUMN price_ks "
                       "INTEGER NOT NULL DEFAULT 0" % _tbl)
        if "paid_date" not in _cols:
            # v6.2.70: payment date for the missed-payment note
            # rule — NULL = paid same day, no note.
            db.execute("ALTER TABLE %s ADD COLUMN paid_date TEXT"
                       % _tbl)


def _ensure_unassigned_sales(db):
    """v6.2.75: unassigned_sales — sale candidates whose owner is
    genuinely uncertain (sale_bucket_owner -> None). They count in
    NOBODY's totals until the admin assigns them one-tap in the
    panel ("if unsure whose list, ask me" — user 2026-12-11
    14:50). One row per (backend, key name) so sibling entries of
    a shared backend can never double-list a key. The meta cutoff
    unassigned_since_v6275 is stamped the first time this runs
    (install): only keys first seen from then on enter the list,
    so pre-existing keys — the Khin trio above all — are never
    resurrected into it. Same CREATE TABLE IF NOT EXISTS
    self-heal pattern as sale_notes; old-SQLite (3.31) safe."""
    db.execute("""CREATE TABLE IF NOT EXISTS unassigned_sales (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      backend_key TEXT NOT NULL,
                      name TEXT NOT NULL,
                      server_id INTEGER NOT NULL,
                      sale_date TEXT NOT NULL,
                      months INTEGER NOT NULL,
                      country TEXT NOT NULL DEFAULT '',
                      server_name TEXT NOT NULL DEFAULT '',
                      created_at INTEGER NOT NULL,
                      protocol TEXT NOT NULL DEFAULT '',
                      gb REAL,
                      price_ks INTEGER NOT NULL DEFAULT 0,
                      reason TEXT NOT NULL DEFAULT '',
                      status TEXT NOT NULL DEFAULT 'pending',
                      assigned_owner TEXT NOT NULL DEFAULT '',
                      first_seen_at INTEGER NOT NULL,
                      last_seen_at INTEGER NOT NULL,
                      assigned_at INTEGER NOT NULL DEFAULT 0,
                      UNIQUE (backend_key, name))""")
    db.execute("INSERT OR IGNORE INTO meta(key, value) "
               "VALUES('unassigned_since_v6275', ?)",
               (str(int(time.time())),))





def _ensure_v6296_tables(db):
    """v6.2.96 tables (CREATE TABLE IF NOT EXISTS, SQLite 3.31-safe):
      moved_grace — a Change Server keeps the OLD key alive exactly
        24h (delete_at = moved_at + 86400); grace_done flips when
        the opportunistic cleanup deleted it (or proved it gone /
        no longer the same key). key_fingerprint = sha256 of the
        source password+UUID, so cleanup never deletes a different
        key that reused the name.
      extension_sales — one row per Edit extension sale (preset or
        custom added days), dated the edit day. The overview scan
        merges these into the sold rows; stage/freeze then books
        them like any sale. The original sale is untouched.
      key_carried — lifetime used / intended limit for a key whose
        backend counter cannot hold the lifetime figure (a Marzban
        Edit rename recreates the user: backend limit = remaining,
        this row carries used + intended for the card display —
        the same pattern panel_moves carried columns use)."""
    db.execute("""CREATE TABLE IF NOT EXISTS moved_grace (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      key_name TEXT NOT NULL,
                      from_server_id INTEGER NOT NULL,
                      to_server_id INTEGER NOT NULL,
                      from_country TEXT NOT NULL DEFAULT '',
                      to_country TEXT NOT NULL DEFAULT '',
                      from_server_name TEXT NOT NULL DEFAULT '',
                      to_server_name TEXT NOT NULL DEFAULT '',
                      moved_at INTEGER NOT NULL,
                      delete_at INTEGER NOT NULL,
                      grace_done INTEGER NOT NULL DEFAULT 0,
                      deleted_at INTEGER NOT NULL DEFAULT 0,
                      key_fingerprint TEXT NOT NULL DEFAULT '')""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_grace_due "
               "ON moved_grace(grace_done, delete_at)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_grace_from "
               "ON moved_grace(from_server_id, key_name)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_grace_to "
               "ON moved_grace(to_server_id, key_name)")
    db.execute("""CREATE TABLE IF NOT EXISTS extension_sales (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      sale_date TEXT NOT NULL,
                      owner TEXT NOT NULL,
                      server_id INTEGER NOT NULL,
                      name TEXT NOT NULL,
                      months INTEGER NOT NULL,
                      price_ks INTEGER NOT NULL DEFAULT 0,
                      protocol TEXT NOT NULL DEFAULT '',
                      gb REAL,
                      created_at INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_ext_sale_date "
               "ON extension_sales(sale_date, owner)")
    db.execute("""CREATE TABLE IF NOT EXISTS key_carried (
                      server_id INTEGER NOT NULL,
                      name TEXT NOT NULL,
                      carried_used_bytes INTEGER NOT NULL DEFAULT 0,
                      orig_limit_bytes INTEGER NOT NULL DEFAULT 0,
                      updated_at INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (server_id, name))""")


def _ensure_v6297_columns(db):
    """v6.2.97 columns (migration-safe, SQLite 3.31): panel_moves
    gains proto (the moved key's protocol, for /api/moved-keys)
    and moved_grace gains the exact origin/target server display
    names (item 4's from-badge on the grace card). Existing rows
    keep '' — old moves report best-available, new moves record
    the exact values. No-op when a table does not exist yet (a
    fresh DB gets the columns from its CREATE TABLE)."""
    for table, col in (("panel_moves", "proto"),
                       ("moved_grace", "from_server_name"),
                       ("moved_grace", "to_server_name")):
        cols = [r[1] for r in
                db.execute("PRAGMA table_info(%s)" % table)]
        if cols and col not in cols:
            db.execute("ALTER TABLE %s ADD COLUMN %s TEXT NOT NULL "
                       "DEFAULT ''" % (table, col))


def _ensure_v6298_columns(db):
    """v6.2.98 columns (migration-safe, SQLite 3.31): moved_grace
    gains deleted_at (epoch when the moved OLD key was actually
    deleted / proved gone; 0 = not deleted or unknown — pre-v6.2.98
    rows) and panel_moves gains old_deleted_at (the same stamp on
    the move record, so the From badge can show it after the grace
    row is done). Idempotent; no-op when a table does not exist yet
    (a fresh DB gets the columns from its CREATE TABLE)."""
    for table, col in (("moved_grace", "deleted_at"),
                       ("panel_moves", "old_deleted_at")):
        cols = [r[1] for r in
                db.execute("PRAGMA table_info(%s)" % table)]
        if cols and col not in cols:
            db.execute("ALTER TABLE %s ADD COLUMN %s INTEGER NOT NULL "
                       "DEFAULT 0" % (table, col))
    # The client payload looks grace rows up by destination.
    if [r[1] for r in db.execute("PRAGMA table_info(moved_grace)")]:
        db.execute("CREATE INDEX IF NOT EXISTS idx_grace_to "
                   "ON moved_grace(to_server_id, key_name)")


def _ensure_v6312_columns(db):
    """v6.3.12 columns (migration-safe, SQLite 3.31): panel_keys
    gains display_name (the key-card name WITHOUT the GB segment
    for a 3X-UI -> Marzban Change whose Marzban username carries
    Name_<GB>GB_D_M_YYYY; '' = show the backend name as before)
    and panel_moves gains target_name (the name the key actually
    landed under on the target when it differs from key_name, so
    the From badge / carried usage still find the arrived key).
    Idempotent; no-op when a table does not exist yet."""
    for table, col in (("panel_keys", "display_name"),
                       ("panel_moves", "target_name")):
        cols = [r[1] for r in
                db.execute("PRAGMA table_info(%s)" % table)]
        if cols and col not in cols:
            db.execute("ALTER TABLE %s ADD COLUMN %s TEXT NOT NULL "
                       "DEFAULT ''" % (table, col))


def _ensure_v6333_tables(db):
    """v6.3.33 bulk Change job state (CREATE TABLE IF NOT EXISTS,
    SQLite 3.31-safe). One row per bulk-move job so progress
    survives across gunicorn workers; names/moved names are JSON
    lists. Move plans (passwords/UUIDs) are NEVER stored here."""
    db.execute("""CREATE TABLE IF NOT EXISTS bulk_move_jobs (
                      id TEXT PRIMARY KEY,
                      username TEXT NOT NULL,
                      source_server_id INTEGER NOT NULL,
                      target_server_id INTEGER NOT NULL,
                      names_json TEXT NOT NULL DEFAULT '[]',
                      total INTEGER NOT NULL DEFAULT 0,
                      done INTEGER NOT NULL DEFAULT 0,
                      moved INTEGER NOT NULL DEFAULT 0,
                      status TEXT NOT NULL DEFAULT 'queued',
                      phase TEXT NOT NULL DEFAULT 'queued',
                      error TEXT NOT NULL DEFAULT '',
                      moved_names_json TEXT NOT NULL DEFAULT '[]',
                      created_at INTEGER NOT NULL,
                      updated_at INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_bulk_move_active "
               "ON bulk_move_jobs(status, source_server_id, "
               "target_server_id)")


def ensure_schema():
    """v6.2.9: the app self-heals its schema on first use of a DB file.
    A restored/older backup DB gets the new tables/columns instead of
    500ing on add-key (note_key_created needs panel_keys.source, the
    sold-key box needs key_first_seen). Runs once per DB_PATH per
    process; init_db() at startup does the same for the live DB."""
    if DB_PATH in _SCHEMA_HEALED:
        return
    with _SCHEMA_LOCK:
        if DB_PATH in _SCHEMA_HEALED:
            return
        db = _connect_db()
        try:
            _ensure_v6296_tables(db)
            _ensure_v6297_columns(db)
            _ensure_v6298_columns(db)
            _ensure_v6312_columns(db)
            _ensure_v6333_tables(db)
            db.execute("""CREATE TABLE IF NOT EXISTS key_first_seen (
                              server_id INTEGER NOT NULL,
                              name TEXT NOT NULL,
                              first_seen INTEGER NOT NULL,
                              PRIMARY KEY (server_id, name))""")
            # v6.2.15 (items 1, 4, 13/14): server identity (survives
            # IP/domain changes + delete/re-add), the closing-total
            # ledger (frozen sold days) + its staging table, deleted-
            # server tombstones (for orphan adoption), and the
            # reseller/admin message threads.
            db.execute("""CREATE TABLE IF NOT EXISTS panel_messages (
                              id INTEGER PRIMARY KEY AUTOINCREMENT,
                              thread_key TEXT NOT NULL,
                              sender TEXT NOT NULL,
                              recipient TEXT NOT NULL,
                              body TEXT NOT NULL,
                              created_at INTEGER NOT NULL,
                              is_read INTEGER NOT NULL DEFAULT 0,
                              attach_kind TEXT,
                              attach_path TEXT,
                              attach_name TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_messages_thread "
                       "ON panel_messages(thread_key, id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_messages_recip "
                       "ON panel_messages(recipient, is_read)")
            _ensure_message_attach_cols(db)
            _ensure_message_v6224(db)
            _ensure_v6225_w3(db)
            _ensure_v6225_w4_tables(db)
            db.execute("""CREATE TABLE IF NOT EXISTS message_reads (
                              thread_key TEXT NOT NULL,
                              username TEXT NOT NULL,
                              last_read_id INTEGER NOT NULL DEFAULT 0,
                              PRIMARY KEY (thread_key, username))""")
            # v6.2.21 (items 8): delivery watermark — the same shape
            # as message_reads: the newest message id the server has
            # actually SERVED to this user in a thread fetch. A
            # message counts as Delivered to the peer iff its id is
            # at or below the peer's watermark here; Seen (the
            # thread_reads clock) replaces it once they open it.
            db.execute("""CREATE TABLE IF NOT EXISTS message_delivered (
                              thread_key TEXT NOT NULL,
                              username TEXT NOT NULL,
                              last_delivered_id INTEGER NOT NULL DEFAULT 0,
                              PRIMARY KEY (thread_key, username))""")
            # v6.2.22 (W1, voice calls): call records + signalling
            # queue. Same CREATE TABLE IF NOT EXISTS pattern as
            # message_delivered above. States: ringing (waiting for
            # the callee), accepted (in call), ended, declined.
            # No phone numbers anywhere — calls are by panel
            # username only (users holds no numbers).
            db.execute("""CREATE TABLE IF NOT EXISTS panel_calls (
                              id INTEGER PRIMARY KEY AUTOINCREMENT,
                              caller TEXT NOT NULL,
                              callee TEXT NOT NULL,
                              state TEXT NOT NULL DEFAULT 'ringing',
                              created_at INTEGER NOT NULL,
                              updated_at INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS call_signals (
                              id INTEGER PRIMARY KEY AUTOINCREMENT,
                              call_id INTEGER NOT NULL,
                              sender TEXT NOT NULL,
                              kind TEXT NOT NULL,
                              payload TEXT NOT NULL DEFAULT '{}',
                              created_at INTEGER NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_call_signals_call "
                       "ON call_signals(call_id, id)")
            # v6.2.22 (W2, items 2+4): panel_moves — one row per key
            # move, kept forever (history is never pruned). A move
            # is NOT a sale: the target key is recorded with
            # source='move' in panel_keys, and the sold scan skips
            # it (see move_names). orig_created_at / months keep
            # the ORIGINAL sale counting on the source server/day
            # after the key is gone from there (see
            # _move_sale_attribution); both are NULL when the moved
            # key was not a sale (swap / test key / unknown origin).
            db.execute("""CREATE TABLE IF NOT EXISTS panel_moves (
                              id INTEGER PRIMARY KEY AUTOINCREMENT,
                              key_name TEXT NOT NULL,
                              from_server_id INTEGER NOT NULL,
                              to_server_id INTEGER NOT NULL,
                              from_country TEXT NOT NULL DEFAULT '',
                              to_country TEXT NOT NULL DEFAULT '',
                              from_server_name TEXT NOT NULL DEFAULT '',
                              to_server_name TEXT NOT NULL DEFAULT '',
                              moved_by TEXT NOT NULL DEFAULT '',
                              moved_at INTEGER NOT NULL,
                              orig_created_at INTEGER,
                              months INTEGER,
                              carried_used_bytes INTEGER NOT NULL DEFAULT 0,
                              orig_limit_bytes INTEGER NOT NULL DEFAULT 0,
                              proto TEXT NOT NULL DEFAULT '',
                              old_deleted_at INTEGER NOT NULL DEFAULT 0)""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_moves_to "
                       "ON panel_moves(to_server_id, key_name, moved_at)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_moves_from "
                       "ON panel_moves(from_server_id, moved_at)")
            # v6.2.57 (item 4): carried-usage columns on panel_moves
            # (see the CREATE TABLE above) — same self-heal pattern
            # as panel_keys: an existing DB keeps its table, so the
            # columns land here. 0 = moved before v6.2.57 (usage
            # unrecoverable — the source key is already deleted).
            # carried_used_bytes = the key's TOTAL used at move time;
            # orig_limit_bytes = its ORIGINAL limit (the backend
            # enforces the remainder; the card shows the lifetime
            # usage).
            _pm_cols = [r[1] for r in
                        db.execute("PRAGMA table_info(panel_moves)")]
            if _pm_cols and "carried_used_bytes" not in _pm_cols:
                db.execute("ALTER TABLE panel_moves ADD COLUMN "
                           "carried_used_bytes INTEGER NOT NULL "
                           "DEFAULT 0")
            if _pm_cols and "orig_limit_bytes" not in _pm_cols:
                db.execute("ALTER TABLE panel_moves ADD COLUMN "
                           "orig_limit_bytes INTEGER NOT NULL "
                           "DEFAULT 0")
            # v6.2.17 (items 2-3): thread_reads is the Seen clock —
            # WHEN the user last opened a thread (not just how far
            # they read); user_presence is the last-seen clock for
            # the Online/Offline status. Both are CREATE TABLE IF
            # NOT EXISTS, same pattern as message_reads above.
            db.execute("""CREATE TABLE IF NOT EXISTS thread_reads (
                              thread_key TEXT NOT NULL,
                              username TEXT NOT NULL,
                              last_read_at INTEGER NOT NULL DEFAULT 0,
                              PRIMARY KEY (thread_key, username))""")
            db.execute("""CREATE TABLE IF NOT EXISTS user_presence (
                              username TEXT NOT NULL PRIMARY KEY,
                              last_seen INTEGER NOT NULL DEFAULT 0)""")
            # v6.2.18 (item 7): thread_typing is the typing clock —
            # WHEN a user last typed in a thread. A peer counts as
            # typing iff their stamp is <5s old (TYPING_EXPIRY_SECS);
            # no row cleanup is needed, stale stamps just read as
            # not-typing. Same CREATE TABLE IF NOT EXISTS pattern.
            db.execute("""CREATE TABLE IF NOT EXISTS thread_typing (
                              thread_key TEXT NOT NULL,
                              username TEXT NOT NULL,
                              updated_at INTEGER NOT NULL DEFAULT 0,
                              PRIMARY KEY (thread_key, username))""")
            db.execute("""CREATE TABLE IF NOT EXISTS reminder_marks (
                              username TEXT NOT NULL,
                              owner_scope TEXT NOT NULL,
                              name TEXT NOT NULL,
                              expiry_date TEXT NOT NULL,
                              marked_at INTEGER NOT NULL DEFAULT 0,
                              PRIMARY KEY (username, owner_scope, name,
                                           expiry_date))""")
            db.execute("""CREATE TABLE IF NOT EXISTS panel_credits (
                              server_id INTEGER NOT NULL,
                              name TEXT NOT NULL,
                              owner TEXT NOT NULL,
                              months INTEGER NOT NULL,
                              gb REAL,
                              price_ks INTEGER NOT NULL,
                              protocol TEXT NOT NULL DEFAULT 'outline',
                              created_at INTEGER NOT NULL,
                              created_by TEXT NOT NULL DEFAULT '',
                              PRIMARY KEY (server_id, name))""")
            db.execute("""CREATE TABLE IF NOT EXISTS sold_ledger (
                              sale_date TEXT NOT NULL,
                              owner TEXT NOT NULL,
                              server_id INTEGER NOT NULL,
                              name TEXT NOT NULL,
                              months INTEGER NOT NULL,
                              country TEXT NOT NULL,
                              server_name TEXT NOT NULL DEFAULT '',
                              created_at INTEGER NOT NULL,
                              protocol TEXT NOT NULL DEFAULT '',
                              gb REAL,
                              PRIMARY KEY (sale_date, server_id, name))""")
            db.execute("""CREATE TABLE IF NOT EXISTS sold_stage (
                              sale_date TEXT NOT NULL,
                              owner TEXT NOT NULL,
                              server_id INTEGER NOT NULL,
                              name TEXT NOT NULL,
                              months INTEGER NOT NULL,
                              country TEXT NOT NULL,
                              server_name TEXT NOT NULL DEFAULT '',
                              created_at INTEGER NOT NULL,
                              protocol TEXT NOT NULL DEFAULT '',
                              gb REAL,
                              PRIMARY KEY (sale_date, server_id, name))""")
            db.execute("""CREATE TABLE IF NOT EXISTS sale_notes (
                              server_id INTEGER NOT NULL,
                              name TEXT NOT NULL,
                              paid_date TEXT NOT NULL,
                              created_at INTEGER NOT NULL,
                              PRIMARY KEY (server_id, name))""")
            _ensure_unassigned_sales(db)
            _ensure_ledger_protocol_cols(db)
            db.execute("""CREATE TABLE IF NOT EXISTS deleted_servers (
                              server_id INTEGER NOT NULL,
                              identity TEXT NOT NULL,
                              deleted_at INTEGER NOT NULL,
                              PRIMARY KEY (server_id, identity))""")
            srv_cols = [r[1] for r in
                        db.execute("PRAGMA table_info(servers)")]
            if "identity" not in srv_cols:
                db.execute("ALTER TABLE servers ADD COLUMN identity "
                           "TEXT NOT NULL DEFAULT ''")
            # v6.2.15 (item 1): backfill identities for existing
            # servers — sha256(type|admin_user|plaintext pw). A
            # server re-added later with the same login carries the
            # same identity even when its IP/domain/name changed.
            for _r in db.execute(
                    "SELECT id, type, admin_user, admin_pw_enc "
                    "FROM servers WHERE identity='' OR identity IS NULL"):
                try:
                    _pw = FERNET.decrypt(_r[3].encode()).decode()
                except Exception:  # noqa: BLE001
                    _pw = ""
                _ident = hashlib.sha256(
                    ("%s|%s|%s" % (_r[1], _r[2], _pw)).encode()).hexdigest()
                db.execute("UPDATE servers SET identity=? WHERE id=?",
                           (_ident, _r[0]))
            # v6.2.18 (item 1): renewed_at + source columns FIRST —
            # the v6.2.15 migration below (adopt_orphaned_rows) INSERTs
            # both columns into panel_keys, so on a pre-6.2.18 DB
            # (restored backup, or the live DB at first v6.2.18 start)
            # the ALTERs must land BEFORE the migration runs, or the
            # migration fails with "no column named renewed_at" and
            # ensure_schema aborts the whole request.
            cols = [r[1] for r in
                    db.execute("PRAGMA table_info(panel_keys)")]
            if cols and "source" not in cols:
                db.execute("ALTER TABLE panel_keys ADD COLUMN source TEXT "
                           "NOT NULL DEFAULT 'add'")
            if cols and "renewed_at" not in cols:
                db.execute("ALTER TABLE panel_keys ADD COLUMN "
                           "renewed_at INTEGER NOT NULL DEFAULT 0")
            # v6.2.49 (item 9): actual_price_ks — same self-heal
            # pattern (see init_db).
            if cols and "actual_price_ks" not in cols:
                db.execute("ALTER TABLE panel_keys ADD COLUMN "
                           "actual_price_ks INTEGER NOT NULL DEFAULT 0")
            # v6.2.53 (item 3): issuer — the panel username that
            # ISSUED the key (Add) or last EDITED it (Edit). The
            # scan buckets a panel-recorded key's sale to its issuer
            # ONLY — never admin's, never another reseller's. ''
            # = recorded before v6.2.53 (tag/untagged rules apply).
            if cols and "issuer" not in cols:
                db.execute("ALTER TABLE panel_keys ADD COLUMN issuer "
                           "TEXT NOT NULL DEFAULT ''")
            # v6.2.57 (item 2): channel — where the customer came
            # from: '' (Facebook, the default/majority), 'tg',
            # 'viber'. The TG/VB pill on the key card reads this,
            # never the key name; the scan never reads it for
            # attribution or sales counting.
            if cols and "channel" not in cols:
                db.execute("ALTER TABLE panel_keys ADD COLUMN channel "
                           "TEXT NOT NULL DEFAULT ''")
            # v6.2.58 (item 4): dont_count — "Don't count this key
            # as a sale" (0/1, default 0). A ticked key never
            # appears in any sales list (today, history, totals) —
            # not even after Paid, and it rides along on
            # Move/Rename/Swap like channel. Same self-heal
            # pattern as channel above.
            if cols and "dont_count" not in cols:
                db.execute("ALTER TABLE panel_keys ADD COLUMN "
                           "dont_count INTEGER NOT NULL DEFAULT 0")
            # v6.2.15 (item 3): one-time entries for the shared JP
            # servers — ALL-JP2 for xxx09/sbh04/www93 + SBH-JP-PREMIUM
            # for xxx09/www93 — and adoption of the orphaned rows
            # left under the deleted ALL-JP2 admin entry (server_id
            # 12: 95 panel_keys + 96 key_first_seen). The old entry's
            # fields come from the 2026-11-30 14:22 backup (taken
            # before the 14:29 deletion); the panel password is NOT
            # stored here — it is decrypted from SBH-JP-PREMIUM,
            # which shares the same login (kohein), or from any
            # other xui entry with the same admin_user.
            if not db.execute(
                    "SELECT value FROM meta WHERE key="
                    "'soldkey_entries_v6215'").fetchone():
                try:
                    _migrated = _migrate_v6215_entries(db)
                except Exception as exc:  # noqa: BLE001
                    # Never swallow silently: a failed migration
                    # leaves the shared-JP entries missing and the
                    # orphaned rows unadopted, and the flag below
                    # stays unset so the next start retries — but the
                    # failure must be visible in the service log.
                    print("v6.2.15 migration failed: %r" % (exc,),
                          file=sys.stderr, flush=True)
                    _migrated = False
                if _migrated:
                    db.execute("INSERT OR IGNORE INTO meta(key, value) "
                               "VALUES('soldkey_entries_v6215', '1')")
            # v6.2.10: one-time Nov 29 backfill (user order 2026-11-30
            # 01:48 "အကုန်ထည့်") — the two JP keys sold on PRE7J on
            # 2026-11-29 (KiKiKaung + HTOOAUNGLWIN) have no creation
            # record on the server (3X-UI stores none), so the
            # sold-history box would show Nov 29 as 3 keys instead
            # of 5. Stamp them with Nov 29 midday Yangon (1795930200)
            # in BOTH tables, so every date source agrees. Runs here
            # (ensure_schema runs first on get_db) BEFORE any
            # ensure_created_stamps call, and INSERT OR IGNORE +
            # first_seen=0 guard mean it never overwrites a real
            # stamp. PRE7J is looked up by name — never hardcode its
            # panel id.
            if not db.execute(
                    "SELECT value FROM meta WHERE key="
                    "'soldkey_backfill_nov29'").fetchone():
                pre7j = db.execute(
                    "SELECT id FROM servers WHERE name='PRE7J'"
                    ).fetchone()
                if pre7j:
                    for _n in ("KiKiKaung__29_12_2026",
                               "HTOOAUNGLWIN__29_12_2026"):
                        db.execute(
                            "INSERT OR IGNORE INTO panel_keys"
                            "(server_id, name, created_at, source) "
                            "VALUES(?, ?, 1795930200, 'add')",
                            (pre7j[0], _n))
                        db.execute(
                            "INSERT OR IGNORE INTO key_first_seen"
                            "(server_id, name, first_seen) "
                            "VALUES(?, ?, 1795930200)",
                            (pre7j[0], _n))
                        db.execute(
                            "UPDATE key_first_seen SET first_seen="
                            "1795930200 WHERE server_id=? AND name=? "
                            "AND first_seen=0", (pre7j[0], _n))
                db.execute("INSERT OR IGNORE INTO meta(key, value) "
                           "VALUES('soldkey_backfill_nov29', '1')")
            # v6.2.13: one-time stamp repair — v6.2.10's
            # ensure_created_stamps wrote every live 3X-UI key into
            # panel_keys with source='add' and created_at=now (770 rows
            # in 8 clusters on Nov 30 morning), so sold_created_map
            # counted them all as today's sales (admin 138 / SBH 298 /
            # WWW 121 at 05:35 with zero real sales). A stamp cluster
            # is 2+ rows on one server sharing one created_at second
            # at/after the v6.2.10 install (Nov 30 03:05 MM =
            # 1795980300): opening a server page stamps ALL its live
            # keys at once, while a real panel creation is 1 row in
            # its own second. Verified live before shipping (05:46
            # backup): 8 clusters of 36-134 rows, zero groups of
            # 2-35 in the window — no real creation can be caught by
            # this. Lone single rows stay 'add' (a real single
            # creation, or at most 1 phantom from a 1-key server).
            # Real 'add' rows (incl. the Nov 29 backfill) are
            # untouched.
            if not db.execute(
                    "SELECT value FROM meta WHERE key="
                    "'soldkey_stamp_repair_v6213'").fetchone():
                db.execute(
                    "UPDATE panel_keys SET source='stamp' "
                    "WHERE source='add' AND created_at>=1795980300 "
                    "AND (server_id, created_at) IN ("
                    "SELECT server_id, created_at FROM panel_keys "
                    "WHERE created_at>=1795980300 "
                    "GROUP BY server_id, created_at "
                    "HAVING COUNT(*)>=2)")
                db.execute("INSERT OR IGNORE INTO meta(key, value) "
                           "VALUES('soldkey_stamp_repair_v6213', '1')")
            # v6.2.49 (item 1): one-time tag correction of the frozen
            # Nov 30–Dec 4 ledger days (see _fix_ledger_tag_v6249).
            # Never aborts the request: on failure the flag stays
            # unset and the next start retries — but the failure
            # must be visible in the service log.
            if not db.execute(
                    "SELECT value FROM meta WHERE key="
                    "'ledger_tag_fix_v6249'").fetchone():
                try:
                    _fix_ledger_tag_v6249(db)
                except Exception as exc:  # noqa: BLE001
                    print("v6.2.49 ledger tag fix failed: %r" % (exc,),
                          file=sys.stderr, flush=True)
            # v6.2.50 (item 5): one-time completion of the shared-
            # server tag attribution across ALL frozen dates (see
            # _fix_ledger_tag_v6250). Same never-abort rule.
            if not db.execute(
                    "SELECT value FROM meta WHERE key="
                    "'ledger_tag_fix_v6250'").fetchone():
                try:
                    _fix_ledger_tag_v6250(db)
                except Exception as exc:  # noqa: BLE001
                    print("v6.2.50 ledger tag fix failed: %r" % (exc,),
                          file=sys.stderr, flush=True)
            # v6.2.53 (item 4): one-time correction of the Aung case
            # (see _fix_aung_v6253). Same never-abort rule.
            if not db.execute(
                    "SELECT value FROM meta WHERE key="
                    "'aung_fix_v6253'").fetchone():
                try:
                    _fix_aung_v6253(db)
                except Exception as exc:  # noqa: BLE001
                    print("v6.2.53 Aung fix failed: %r" % (exc,),
                          file=sys.stderr, flush=True)
            # v6.2.54 (item 1): one-time correction of the Aung/Aungw
            # case (see _fix_aung_v6254) — the v6.2.53 fix matched
            # only "Aung__7_6_2027", but WWW renamed the key to
            # "Aungw" before it ran. Gated by its OWN flag, so it
            # runs even though aung_fix_v6253 is already set.
            # Same never-abort rule.
            if not db.execute(
                    "SELECT value FROM meta WHERE key="
                    "'aung_fix_v6254'").fetchone():
                try:
                    _fix_aung_v6254(db)
                except Exception as exc:  # noqa: BLE001
                    print("v6.2.54 Aung/Aungw fix failed: %r" % (exc,),
                          file=sys.stderr, flush=True)
            # v6.2.55 (item 1): one-time correction of the Aung/Aungw
            # case (see _fix_aung_v6255) — SUPERSEDES the v6.2.53
            # and v6.2.54 fixes, which both missed: the scan
            # re-derives the owner from the panel record on every
            # scan, and the old fixes never repaired the record in
            # every state it can be in (old name, entry 34, still
            # credit, no panel row at all). Gated by its OWN flag,
            # so it runs even though the old flags are already set.
            # Same never-abort rule.
            if not db.execute(
                    "SELECT value FROM meta WHERE key="
                    "'aung_fix_v6255'").fetchone():
                try:
                    _fix_aung_v6255(db)
                except Exception as exc:  # noqa: BLE001
                    print("v6.2.55 Aung/Aungw fix failed: %r" % (exc,),
                          file=sys.stderr, flush=True)
            # v6.2.56 (item 1): one-time correction of the Aung/Aungw
            # case (see _fix_aung_v6256) — SUPERSEDES the v6.2.53,
            # v6.2.54 and v6.2.55 fixes, which ALL missed for the
            # same reason: they matched the DISPLAY name 'Aungw'
            # (the sales list strips the __DD_MM_YYYY suffix) while
            # the LIVE key name is 'Aungw__7_6_2027' (user's
            # screenshot, khp25.com/server/65, 12:41 Dec 7). Gated
            # by its OWN flag, so it runs even though the old flags
            # are already set. Same never-abort rule.
            if not db.execute(
                    "SELECT value FROM meta WHERE key="
                    "'aung_fix_v6256'").fetchone():
                try:
                    _fix_aung_v6256(db)
                except Exception as exc:  # noqa: BLE001
                    print("v6.2.56 Aung/Aungw fix failed: %r" % (exc,),
                          file=sys.stderr, flush=True)
            # v6.2.65 HOTFIX (was v6.2.64 item 4): repair orphaned
            # panel_keys rows (see repair_orphan_issuers) — bare
            # 'stamp' rows whose 'add'/'move' row was pruned on a
            # stale fetch. v6.2.64's UPDATE...FROM repair silently
            # failed on the live VPS (SQLite 3.31.1); this version
            # uses pre-3.33 correlated-subquery syntax only. Runs
            # once per process (this function's _SCHEMA_HEALED
            # guard), NOT on every request; idempotent and
            # best-effort, same never-abort rule as the fixes above.
            try:
                repair_orphan_issuers(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.65 orphan-issuer repair failed: %r" % (exc,),
                      file=sys.stderr, flush=True)
            # v6.2.76: KOHEIN_KOHEIN personal-key stamp — runs
            # here (first DB use per process) so it lands BEFORE
            # the first overview scan builds its issuer maps and
            # the backfill could record it as uncertain.
            try:
                _fix_kohein_kohein_v6276(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.76 KOHEIN_KOHEIN fix failed: %r"
                      % (exc,), file=sys.stderr, flush=True)
            # v6.2.77: legacy-backend visibility rule — stamp the
            # legacy backend set and clear the pending unassigned
            # rows on those backends BEFORE the first scan, so
            # the ask card never shows the old shared keys again.
            try:
                _fix_unassigned_legacy_clear_v6277(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.77 legacy unassigned clear failed: %r"
                      % (exc,), file=sys.stderr, flush=True)
            # v6.2.78: @KHP77777 becomes a full reseller (user
            # 2026-12-11 18:12) — seed the khp77777 panel user,
            # repoint its telegram mapping away from admin, copy
            # admin presets, clone a TH157-OUTLINE entry. Runs
            # before the first request is served so the bot actor
            # resolves as the reseller from the first call.
            try:
                _seed_khp77777_v6278(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.78 khp77777 seed failed: %r"
                      % (exc,), file=sys.stderr, flush=True)
            # v6.2.81: @KHP77777 gets ALL of admin's servers (user
            # 2026-12-11 20:42, temporary for his testing) — clone
            # a khp77777-owned entry for every admin entry he does
            # not already have. Admin keeps his own entries.
            try:
                _seed_khp77777_all_servers_v6281(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.81 khp77777 all-servers seed failed: %r"
                      % (exc,), file=sys.stderr, flush=True)
            # v6.2.86: TEST-reseller sales exclusion cleanup —
            # any khp77777 rows staged before this version are
            # dropped (frozen ledger untouched; verified zero
            # rows live 2026-12-12, this is belt and braces) and
            # his issued keys are stamped dont_count so no scan
            # can stage them. One-time, meta-flagged.
            try:
                if not db.execute(
                        "SELECT value FROM meta WHERE key="
                        "'khp77777_nosale_v6286'").fetchone():
                    db.execute("DELETE FROM sold_stage "
                               "WHERE owner='khp77777'")
                    db.execute("UPDATE panel_keys SET "
                               "dont_count=1 "
                               "WHERE issuer='khp77777'")
                    db.execute(
                        "INSERT OR REPLACE INTO meta(key, value) "
                        "VALUES('khp77777_nosale_v6286', '1')")
            except Exception as exc:  # noqa: BLE001
                print("v6.2.86 khp77777 nosale cleanup failed: %r"
                      % (exc,), file=sys.stderr, flush=True)
            # v6.3.38: repair moved keys whose Created was stamped
            # with the MOVE day (Marzban get_user dropped
            # created_at — ShweShwe__6_3_2027: issued Dec 6,
            # moved Dec 18, orig_created_at=Dec 18, false 78d
            # flag). Evidence only: a sold_ledger/sold_stage
            # created_at EARLIER than the move by >1 day is the
            # true issue time; panel_moves.orig_created_at and
            # the move/moved_grace panel_keys rows are corrected
            # to it. Idempotent — once corrected, the evidence
            # is no longer earlier than the stamp by >1 day in a
            # way this touches (orig == sold). Sales lists,
            # GB and expiry are never touched.
            try:
                for _mv in db.execute(
                        "SELECT id, key_name, target_name, "
                        "from_server_id, to_server_id, moved_at, "
                        "orig_created_at FROM panel_moves").fetchall():
                    _names = {_mv[1], _mv[2]} - {None, ""}
                    _sold = 0
                    for _tbl in ("sold_ledger", "sold_stage"):
                        for _n in _names:
                            _r = db.execute(
                                "SELECT MIN(created_at) FROM "
                                + _tbl + " WHERE name=? "
                                "AND created_at > 0",
                                (_n,)).fetchone()
                            if _r and _r[0] and (
                                    not _sold or _r[0] < _sold):
                                _sold = int(_r[0])
                    _orig = int(_mv[6] or 0)
                    if not _sold or _sold >= int(_mv[5] or 0) - 86400:
                        continue
                    if _orig and _orig <= _sold + 86400:
                        continue
                    db.execute(
                        "UPDATE panel_moves SET "
                        "orig_created_at=? WHERE id=?",
                        (_sold, _mv[0]))
                    for _n in _names:
                        db.execute(
                            "UPDATE panel_keys SET created_at=? "
                            "WHERE name=? AND source IN "
                            "('move', 'moved_grace') AND "
                            "created_at > ?",
                            (_sold, _n, _sold + 86400))
            except Exception as exc:  # noqa: BLE001
                print("v6.3.38 moved-created repair failed: %r"
                      % (exc,), file=sys.stderr, flush=True)
            try:
                _fix_th45_country_v6293(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.93 th45/country fix failed: %r"
                      % (exc,), file=sys.stderr, flush=True)
            db.commit()
        finally:
            db.close()
        _SCHEMA_HEALED.add(DB_PATH)


# ---------------------------------------------------------------- telegram bot seed (v6.2.74)
# Idempotent seed for telegram_mapping: (telegram_username, panel
# username). telegram_id stays NULL until the bot's first call
# backfills it (see _resolve_bot_actor). Admin accounts: @KHP25,
# @KHP_CUS_GIFT (the user's own accounts, confirmed 2026-12-11).
# @KHP77777 was admin until v6.2.77; user order 2026-12-11 18:12
# makes it a full RESELLER (own panel user khp77777, seeded by
# _seed_khp77777_v6278, which also repoints the live mapping row).
# MK / DOLLY is @Happdolly -> mk10. Defined here —
# before init_db() runs at import — because init_db() (not
# ensure_schema) is where the api_token / bot_token generation
# lives, and the seed runs beside it.
_TELEGRAM_MAPPING_SEED = (
    ("sth381", "sth28"),
    ("sbh4206", "sbh04"),
    ("www461", "www93"),
    ("x2974x", "xxx09"),
    ("maythulay6789", "mt95"),
    ("happdolly", "mk10"),
    ("khp25", "admin"),
    ("khp_cus_gift", "admin"),
    ("khp77777", "khp77777"),
)


def _seed_telegram_mapping(db):
    """v6.2.74: idempotent seed of telegram_mapping from
    _TELEGRAM_MAPPING_SEED. Runs in init_db on the raw connection.
    A seed row is inserted only when its panel user already exists
    in users; the meta flag is set only once EVERY seed row is in,
    so a fresh DB (admin not created yet) retries on the next
    process start instead of silently skipping. Rows already
    present (e.g. a pending proposal the bot created) are left
    alone — INSERT OR IGNORE never overwrites."""
    if db.execute("SELECT value FROM meta WHERE key="
                  "'telegram_mapping_seeded_v6274'").fetchone():
        return
    users = {r[0] for r in
             db.execute("SELECT username FROM users").fetchall()}
    now = int(time.time())
    done = True
    for uname, panel_user in _TELEGRAM_MAPPING_SEED:
        if panel_user not in users:
            done = False
            continue
        db.execute(
            "INSERT OR IGNORE INTO telegram_mapping(telegram_id, "
            "telegram_username, panel_username, status, created_at, "
            "updated_at) VALUES(NULL, ?, ?, 'active', ?, ?)",
            (uname, panel_user, now, now))
    if done:
        db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES("
                   "'telegram_mapping_seeded_v6274', '1')")


def _connect_db(path=None):
    """v6.3.30 speed fix: WAL + 30s busy timeout on every connection.
    Before: rollback journal, no busy_timeout (5s default) — with 4
    gunicorn workers writing on read paths (calls poll every 3s,
    clients list), writers collided: 'database is locked' 202x on
    2026-12-18, login/edit hanging ~5s then 500."""
    db = sqlite3.connect(path or DB_PATH, timeout=30)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        pass
    return db


def get_db():
    ensure_schema()
    if "db" not in g:
        g.db = _connect_db()
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = _connect_db()
    db.execute("""CREATE TABLE IF NOT EXISTS meta (
                      key TEXT PRIMARY KEY, value TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS servers (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      name TEXT NOT NULL,
                      country TEXT NOT NULL DEFAULT '',
                      type TEXT NOT NULL,
                      base_url TEXT NOT NULL,
                      panel_path TEXT NOT NULL DEFAULT '',
                      admin_user TEXT NOT NULL DEFAULT 'kohein',
                      admin_pw_enc TEXT NOT NULL DEFAULT '',
                      share_host TEXT NOT NULL,
                      share_port INTEGER NOT NULL DEFAULT 1080,
                      is_free INTEGER NOT NULL DEFAULT 0,
                      is_sales INTEGER NOT NULL DEFAULT 0,
                      sort_order INTEGER NOT NULL DEFAULT 0,
                      created_at INTEGER NOT NULL)""")
    # v6: servers.owner — 'admin' (his own) or a reseller username.
    cols = [r[1] for r in db.execute("PRAGMA table_info(servers)")]
    if "owner" not in cols:
        db.execute("ALTER TABLE servers ADD COLUMN owner TEXT "
                   "NOT NULL DEFAULT 'admin'")
    # v6: users — username PK, pw_hash/pw_salt (same scheme as the legacy
    # admin hash), role admin/reseller, display_name (header branding).
    db.execute("""CREATE TABLE IF NOT EXISTS users (
                      username TEXT PRIMARY KEY,
                      pw_hash TEXT NOT NULL,
                      pw_salt TEXT NOT NULL,
                      role TEXT NOT NULL DEFAULT 'reseller',
                      display_name TEXT NOT NULL DEFAULT '',
                      created_at INTEGER NOT NULL)""")
    # v6.1.6: per-user, per-protocol price/GB presets — one row per
    # tier. (username, protocol, months, gb) is the key on purpose:
    # MK's VLESS line has THREE 1M tiers (100/150/200 GB), so months
    # alone cannot be the key. price_ks is display-only.
    db.execute("""CREATE TABLE IF NOT EXISTS user_presets (
                      username TEXT NOT NULL,
                      protocol TEXT NOT NULL,
                      months INTEGER NOT NULL,
                      gb INTEGER NOT NULL,
                      price_ks INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (username, protocol, months, gb))""")
    # v6.1.6: SBH's channel name was misspelled SHILED — fix the
    # stored display name (user decision 2026-11-28).
    db.execute("UPDATE users SET display_name='SBH - NET SHIELD' "
               "WHERE display_name='SBH - NET SHILED'")
    # v4: keys created through THIS panel, so the server page can sort
    # "Newest" first and show a NEW badge. Keys created elsewhere (or
    # before v4) have no row here and sort after, by expiry.
    # v6.2.18 (item 1): renewed_at — WHEN a key was last renewed /
    # term-extended. The New badge reads it (see is_new_key): a
    # renewal is a fresh issue for 24h, whatever the original
    # created_at says. 0 = never renewed through this panel.
    db.execute("""CREATE TABLE IF NOT EXISTS panel_keys (
                      server_id INTEGER NOT NULL,
                      name TEXT NOT NULL,
                      created_at INTEGER NOT NULL,
                      renewed_at INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (server_id, name))""")
    # v6.2.9: panel_keys.source — 'add' (a sale) vs 'swap' (a replacement
    # key for an existing customer, NOT a sale). The sold-key box
    # ignores swaps, so a swapped key never counts as a sale.
    pk_cols = [r[1] for r in db.execute("PRAGMA table_info(panel_keys)")]
    if "source" not in pk_cols:
        db.execute("ALTER TABLE panel_keys ADD COLUMN source TEXT "
                   "NOT NULL DEFAULT 'add'")
    # v6.2.18 (item 1): renewed_at — same self-heal pattern.
    if "renewed_at" not in pk_cols:
        db.execute("ALTER TABLE panel_keys ADD COLUMN renewed_at INTEGER "
                   "NOT NULL DEFAULT 0")
    # v6.2.49 (item 9): actual_price_ks — the ACTUAL price paid for
    # a panel-created key (0 = preset price, same as before). The
    # scan prices the sale from this instead of the preset.
    if "actual_price_ks" not in pk_cols:
        db.execute("ALTER TABLE panel_keys ADD COLUMN actual_price_ks "
                   "INTEGER NOT NULL DEFAULT 0")
    # v6.2.53 (item 3): issuer — who issued/edited the key (see the
    # self-heal above for the meaning; '' = pre-v6.2.53 record).
    if "issuer" not in pk_cols:
        db.execute("ALTER TABLE panel_keys ADD COLUMN issuer TEXT "
                   "NOT NULL DEFAULT ''")
    # v6.2.57 (item 2): channel — where the customer came from
    # ('' = Facebook, 'tg', 'viber'). See ensure_schema.
    if "channel" not in pk_cols:
        db.execute("ALTER TABLE panel_keys ADD COLUMN channel TEXT "
                   "NOT NULL DEFAULT ''")
    # v6.2.58 (item 4): dont_count — "Don't count this key as a
    # sale" (0/1, default 0). See ensure_schema.
    if "dont_count" not in pk_cols:
        db.execute("ALTER TABLE panel_keys ADD COLUMN dont_count "
                   "INTEGER NOT NULL DEFAULT 0")
    # v6.2.9: first-sight stamps for keys this panel did NOT create
    # (TG loop / direct panel) — the sold-key box needs a creation date
    # for every live key, but these must NOT live in panel_keys: the
    # v6.2.8 "Newest" comparator reads panel_keys, and the order fix is
    # parked — a stamp there would silently re-sort the list.
    db.execute("""CREATE TABLE IF NOT EXISTS key_first_seen (
                      server_id INTEGER NOT NULL,
                      name TEXT NOT NULL,
                      first_seen INTEGER NOT NULL,
                      PRIMARY KEY (server_id, name))""")
    # v6.2.15 (items 1, 4, 13/14): same tables as ensure_schema
    # creates for older DBs — messages, sold ledger + stage,
    # deleted-server tombstones, servers.identity.
    db.execute("""CREATE TABLE IF NOT EXISTS panel_messages (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      thread_key TEXT NOT NULL,
                      sender TEXT NOT NULL,
                      recipient TEXT NOT NULL,
                      body TEXT NOT NULL,
                      created_at INTEGER NOT NULL,
                      is_read INTEGER NOT NULL DEFAULT 0,
                      attach_kind TEXT,
                      attach_path TEXT,
                      attach_name TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_messages_thread "
               "ON panel_messages(thread_key, id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_messages_recip "
               "ON panel_messages(recipient, is_read)")
    _ensure_message_attach_cols(db)
    _ensure_message_v6224(db)
    _ensure_v6225_w3(db)
    _ensure_v6225_w4_tables(db)
    db.execute("""CREATE TABLE IF NOT EXISTS message_reads (
                      thread_key TEXT NOT NULL,
                      username TEXT NOT NULL,
                      last_read_id INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (thread_key, username))""")
    # v6.2.21 (item 8): delivery watermark (same shape as
    # message_reads above, for fresh DBs — see init_db).
    db.execute("""CREATE TABLE IF NOT EXISTS message_delivered (
                      thread_key TEXT NOT NULL,
                      username TEXT NOT NULL,
                      last_delivered_id INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (thread_key, username))""")
    # v6.2.22 (W1, voice calls): call records + signalling queue
    # (same shape as ensure_schema() above, for fresh DBs).
    db.execute("""CREATE TABLE IF NOT EXISTS panel_calls (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      caller TEXT NOT NULL,
                      callee TEXT NOT NULL,
                      state TEXT NOT NULL DEFAULT 'ringing',
                      created_at INTEGER NOT NULL,
                      updated_at INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS call_signals (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      call_id INTEGER NOT NULL,
                      sender TEXT NOT NULL,
                      kind TEXT NOT NULL,
                      payload TEXT NOT NULL DEFAULT '{}',
                      created_at INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_call_signals_call "
               "ON call_signals(call_id, id)")
    # v6.2.22 (W2, items 2+4): panel_moves — same table as
    # ensure_schema() creates for older DBs (see there for the
    # column notes). History is kept forever; a move is never a
    # sale.
    # v6.2.57 (item 4): carried-usage columns on panel_moves —
    # carried_used_bytes = the key's TOTAL used at move time;
    # orig_limit_bytes = its ORIGINAL limit (the backend enforces
    # the remainder; the card shows the lifetime usage). 0 = never
    # moved (or moved before v6.2.57 — unrecoverable).
    db.execute("""CREATE TABLE IF NOT EXISTS panel_moves (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      key_name TEXT NOT NULL,
                      from_server_id INTEGER NOT NULL,
                      to_server_id INTEGER NOT NULL,
                      from_country TEXT NOT NULL DEFAULT '',
                      to_country TEXT NOT NULL DEFAULT '',
                      from_server_name TEXT NOT NULL DEFAULT '',
                      to_server_name TEXT NOT NULL DEFAULT '',
                      moved_by TEXT NOT NULL DEFAULT '',
                      moved_at INTEGER NOT NULL,
                      orig_created_at INTEGER,
                      months INTEGER,
                      carried_used_bytes INTEGER NOT NULL DEFAULT 0,
                      orig_limit_bytes INTEGER NOT NULL DEFAULT 0,
                      proto TEXT NOT NULL DEFAULT '',
                      old_deleted_at INTEGER NOT NULL DEFAULT 0)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_moves_to "
               "ON panel_moves(to_server_id, key_name, moved_at)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_moves_from "
               "ON panel_moves(from_server_id, moved_at)")
    # v6.2.17 (items 2-3): Seen clock + last-seen clock (same
    # shape as ensure_schema() above, for fresh DBs).
    db.execute("""CREATE TABLE IF NOT EXISTS thread_reads (
                      thread_key TEXT NOT NULL,
                      username TEXT NOT NULL,
                      last_read_at INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (thread_key, username))""")
    db.execute("""CREATE TABLE IF NOT EXISTS user_presence (
                      username TEXT NOT NULL PRIMARY KEY,
                      last_seen INTEGER NOT NULL DEFAULT 0)""")
    # v6.2.18 (item 7): typing clock (same shape as ensure_schema()
    # above, for fresh DBs — init_db must create the full schema,
    # or the v6.2.17 migration test sees a table appear only on the
    # second ensure_schema run).
    db.execute("""CREATE TABLE IF NOT EXISTS thread_typing (
                      thread_key TEXT NOT NULL,
                      username TEXT NOT NULL,
                      updated_at INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (thread_key, username))""")
    db.execute("""CREATE TABLE IF NOT EXISTS reminder_marks (
                      username TEXT NOT NULL,
                      owner_scope TEXT NOT NULL,
                      name TEXT NOT NULL,
                      expiry_date TEXT NOT NULL,
                      marked_at INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (username, owner_scope, name,
                                   expiry_date))""")
    db.execute("""CREATE TABLE IF NOT EXISTS panel_credits (
                      server_id INTEGER NOT NULL,
                      name TEXT NOT NULL,
                      owner TEXT NOT NULL,
                      months INTEGER NOT NULL,
                      gb REAL,
                      price_ks INTEGER NOT NULL,
                      protocol TEXT NOT NULL DEFAULT 'outline',
                      created_at INTEGER NOT NULL,
                      created_by TEXT NOT NULL DEFAULT '',
                      PRIMARY KEY (server_id, name))""")
    db.execute("""CREATE TABLE IF NOT EXISTS sold_ledger (
                      sale_date TEXT NOT NULL,
                      owner TEXT NOT NULL,
                      server_id INTEGER NOT NULL,
                      name TEXT NOT NULL,
                      months INTEGER NOT NULL,
                      country TEXT NOT NULL,
                      server_name TEXT NOT NULL DEFAULT '',
                      created_at INTEGER NOT NULL,
                      protocol TEXT NOT NULL DEFAULT '',
                      gb REAL,
                      PRIMARY KEY (sale_date, server_id, name))""")
    db.execute("""CREATE TABLE IF NOT EXISTS sold_stage (
                      sale_date TEXT NOT NULL,
                      owner TEXT NOT NULL,
                      server_id INTEGER NOT NULL,
                      name TEXT NOT NULL,
                      months INTEGER NOT NULL,
                      country TEXT NOT NULL,
                      server_name TEXT NOT NULL DEFAULT '',
                      created_at INTEGER NOT NULL,
                      protocol TEXT NOT NULL DEFAULT '',
                      gb REAL,
                      PRIMARY KEY (sale_date, server_id, name))""")
    db.execute("""CREATE TABLE IF NOT EXISTS sale_notes (
                      server_id INTEGER NOT NULL,
                      name TEXT NOT NULL,
                      paid_date TEXT NOT NULL,
                      created_at INTEGER NOT NULL,
                      PRIMARY KEY (server_id, name))""")
    _ensure_unassigned_sales(db)
    _ensure_ledger_protocol_cols(db)
    db.execute("""CREATE TABLE IF NOT EXISTS deleted_servers (
                      server_id INTEGER NOT NULL,
                      identity TEXT NOT NULL,
                      deleted_at INTEGER NOT NULL,
                      PRIMARY KEY (server_id, identity))""")
    _srv_cols = [r[1] for r in db.execute("PRAGMA table_info(servers)")]
    if "identity" not in _srv_cols:
        db.execute("ALTER TABLE servers ADD COLUMN identity "
                   "TEXT NOT NULL DEFAULT ''")
    # v6.2.0: one row per key the nightly cleanup touches (deleted or
    # failed), so the Settings page can show what happened each night.
    db.execute("""CREATE TABLE IF NOT EXISTS cleanup_log (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      run_at INTEGER NOT NULL,
                      server_id INTEGER NOT NULL,
                      server_name TEXT NOT NULL,
                      key_name TEXT NOT NULL,
                      expiry INTEGER NOT NULL,
                      status TEXT NOT NULL,
                      detail TEXT NOT NULL DEFAULT '')""")
    # v6.2.2: TODAY'S SALES VPS — one row per server a reseller picks
    # for sale on a given day (Asia/Yangon date). Rows are NEVER
    # deleted: the dashboard filters sale_date = today, so each new
    # day starts empty until the reseller picks again. PK on
    # (owner, server_id, sale_date) so re-adding is a no-op.
    db.execute("""CREATE TABLE IF NOT EXISTS today_sales (
                      owner TEXT NOT NULL,
                      server_id INTEGER NOT NULL,
                      sale_date TEXT NOT NULL,
                      PRIMARY KEY (owner, server_id, sale_date))""")
    # v6.2.0: the backup token authenticates the nightly Drive-upload
    # job (no browser session). Generated once, stored in meta, shown
    # in Settings (admin only) — a restore brings the same token back
    # because it lives in the backed-up DB.
    row = db.execute("SELECT value FROM meta WHERE key='backup_token'"
                     ).fetchone()
    if not row:
        db.execute("INSERT INTO meta(key, value) VALUES('backup_token', ?)",
                   (secrets.token_hex(24),))
    # v6.2.62 (item 4): the panel API token authenticates headless
    # key work (Bearer auth on the key APIs — no browser session,
    # no password in any script). Generated once, stored in meta,
    # shown in Settings (admin only) — a restore brings the same
    # token back because it lives in the backed-up DB. Same pattern
    # as the backup token above; token_urlsafe(32) = 32 bytes of
    # entropy (the backup token's token_hex(24) is 24 bytes).
    row = db.execute("SELECT value FROM meta WHERE key='api_token'"
                     ).fetchone()
    if not row:
        db.execute("INSERT INTO meta(key, value) VALUES('api_token', ?)",
                   (secrets.token_urlsafe(32),))
    # v6.2.74: the Telegram Admin Bot token — a DEDICATED token for
    # the bot, separate from the panel API token. Same pattern as the
    # API token above (generated once, stored in meta, shown in
    # Settings to the admin only, rotatable from Settings). The bot
    # token is accepted ONLY on the key APIs (via key_api_auth) and
    # the /api/bot/* endpoints — NEVER on admin routes (servers,
    # users, settings, backup); login_required answers a valid bot
    # token on those with 403, exactly like a valid API token.
    row = db.execute("SELECT value FROM meta WHERE key='bot_token'"
                     ).fetchone()
    if not row:
        db.execute("INSERT INTO meta(key, value) VALUES('bot_token', ?)",
                   (secrets.token_urlsafe(32),))
    # v6.2.74: Telegram -> panel-user mapping. telegram_id is NULL
    # until the bot's first call backfills it (see
    # _resolve_bot_actor); telegram_username is stored lowercase;
    # panel_username NULL = pending (not yet assigned by the admin);
    # status 'active'/'pending'. Old-SQLite-3.31-safe SQL only.
    db.execute("""CREATE TABLE IF NOT EXISTS telegram_mapping (
                      id INTEGER PRIMARY KEY,
                      telegram_id INTEGER NULL UNIQUE,
                      telegram_username TEXT NULL UNIQUE,
                      panel_username TEXT NULL,
                      status TEXT NOT NULL DEFAULT 'pending',
                      created_at INTEGER NOT NULL,
                      updated_at INTEGER NOT NULL)""")
    _ensure_v6296_tables(db)
    _ensure_v6297_columns(db)
    _ensure_v6298_columns(db)
    _ensure_v6312_columns(db)
    _ensure_v6333_tables(db)
    _seed_telegram_mapping(db)
    db.commit()
    migrate_legacy_admin(db)
    db.close()


def migrate_legacy_admin(db):
    """v6 startup migration: the old single-admin hash lived in meta
    (admin_hash/admin_salt). If the users table has NO admin yet and the
    legacy hash exists, move it into users as the admin row — the
    password is NEVER reset and the legacy rows are left in place.
    Runs at import (init_db) and is safe to call again."""
    row = db.execute("SELECT COUNT(*) FROM users WHERE role='admin'"
                     ).fetchone()
    if row and row[0]:
        return
    legacy = db.execute(
        "SELECT key, value FROM meta WHERE key IN ('admin_hash', "
        "'admin_salt')").fetchall()
    vals = {r[0]: r[1] for r in legacy}
    if vals.get("admin_hash") and vals.get("admin_salt"):
        db.execute(
            "INSERT OR IGNORE INTO users (username, pw_hash, pw_salt, "
            "role, display_name, created_at) VALUES (?, ?, ?, 'admin', "
            "'KHP PANEL', ?)",
            ("admin", vals["admin_hash"], vals["admin_salt"],
             int(time.time())))
        db.commit()


init_db()
# v6.3.31: warm schema heal at worker startup, not on first request
# (first hit per worker took ~2.9s — logout/login hang after update)
try:
    ensure_schema()
except Exception:
    pass


def _parse_telegram_id(value):
    """A Telegram numeric id from a request value, or None when
    absent / unparseable / not positive."""
    try:
        tid = int(value)
    except (TypeError, ValueError):
        return None
    return tid if tid > 0 else None


def _telegram_mapping_out(row):
    """One telegram_mapping row as the Settings API returns it."""
    if not row:
        return None
    return {"id": row["id"], "telegram_id": row["telegram_id"],
            "telegram_username": row["telegram_username"],
            "panel_username": row["panel_username"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"]}


def _resolve_bot_actor(telegram_id, telegram_username):
    """v6.2.74: resolve a Telegram caller to a panel actor via the
    mapping table. Lookup order: telegram_id first when present,
    else telegram_username (case-insensitive — stored lowercase).
    When a row matched by username still has a NULL telegram_id and
    the request carried one, backfill it; when a row matched by
    telegram_id carries a different stored username, update the
    stored username to the current one. A uniqueness race on either
    backfill is swallowed — the old value stays and the call still
    resolves. Returns the actor dict {username, role,
    display_name} or None when the caller is unmapped, pending, or
    stale (panel_username unset, or the panel user no longer
    exists) — a stale mapping must never act."""
    db = get_db()
    uname = (telegram_username or "").strip().lstrip("@").lower() or None
    row = None
    matched_by = None
    if telegram_id:
        row = db.execute("SELECT * FROM telegram_mapping WHERE "
                         "telegram_id=?", (telegram_id,)).fetchone()
        if row:
            matched_by = "id"
    if row is None and uname:
        row = db.execute("SELECT * FROM telegram_mapping WHERE "
                         "telegram_username=?", (uname,)).fetchone()
        if row:
            matched_by = "username"
    if row is None:
        return None
    now = int(time.time())
    if matched_by == "username" and telegram_id \
            and not row["telegram_id"]:
        try:
            db.execute("UPDATE telegram_mapping SET telegram_id=?, "
                       "updated_at=? WHERE id=?",
                       (telegram_id, now, row["id"]))
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
    elif matched_by == "id" and uname \
            and row["telegram_username"] != uname:
        try:
            db.execute("UPDATE telegram_mapping SET "
                       "telegram_username=?, updated_at=? WHERE id=?",
                       (uname, now, row["id"]))
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
    if row["status"] != "active" or not row["panel_username"]:
        return None
    user = get_user(row["panel_username"])
    if not user:
        return None
    return {"username": user["username"], "role": user["role"],
            "display_name": user["display_name"] or user["username"]}


def meta_get(key):
    row = get_db().execute("SELECT value FROM meta WHERE key=?",
                           (key,)).fetchone()
    return row["value"] if row else None


def meta_set(key, value):
    db = get_db()
    db.execute("INSERT INTO meta(key, value) VALUES(?, ?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, value))
    db.commit()


# ---------------------------------------------------------------- panel_keys (v4)
def note_key_created(server_id, name, created_at=None, source="add",
                     issuer=None, channel=None, dont_count=None,
                     actual_price_ks=None, renewed_at=None,
                     display_name=None):
    """v6.2.53 (item 3): issuer = the panel username that ISSUED the
    key (Add) or moved it (Move, passed through). Recorded on the
    panel row so the scan can bucket the sale to its issuer ONLY.
    None = leave the recorded issuer alone (Paid flip, swap).
    v6.2.57 (item 2): channel = where the customer came from
    ('' = Facebook, 'tg', 'viber') — recorded on the panel row so
    the key card can show the TG/VB pill. None = leave the recorded
    channel alone (Paid flip, swap); a fresh row defaults to ''.
    v6.2.58 (item 4): dont_count = "Don't count this key as a sale"
    (True/False) — recorded the same way. None = leave the recorded
    flag alone (Paid flip, swap); a fresh row defaults to 0. A swap
    therefore KEEPS the flag (the upsert below only sets the listed
    columns); a move must pass it explicitly, because the source row
    is deleted first (see api_move_key).
    v6.2.86: a key issued by the TEST reseller (khp77777) is
    forced dont_count=1 here — web UI, API and bot adds all funnel
    through this function, so his test keys can never stage as a
    sale in any list, whatever the caller passed."""
    if issuer == TEST_RESELLER:
        dont_count = True
    db = get_db()
    _extra_cols = ""
    _extra_vals = ()
    _extra_upd = ""
    if channel is not None:
        _extra_cols += ", channel"
        _extra_vals += (channel,)
        _extra_upd += ", channel=excluded.channel"
    if dont_count is not None:
        _extra_cols += ", dont_count"
        _extra_vals += (1 if dont_count else 0,)
        _extra_upd += ", dont_count=excluded.dont_count"
    # v6.2.96: a move carries the recorded price + renewed stamp
    # to the destination row too (everything rides along).
    if actual_price_ks is not None:
        _extra_cols += ", actual_price_ks"
        _extra_vals += (int(actual_price_ks or 0),)
        _extra_upd += ", actual_price_ks=excluded.actual_price_ks"
    if renewed_at is not None:
        _extra_cols += ", renewed_at"
        _extra_vals += (int(renewed_at or 0),)
        _extra_upd += ", renewed_at=excluded.renewed_at"
    # v6.3.12: a 3X-UI -> Marzban Change records the card display
    # name (no GB segment) beside the Marzban username.
    if display_name is not None:
        _extra_cols += ", display_name"
        _extra_vals += (display_name or "",)
        _extra_upd += ", display_name=excluded.display_name"
    if issuer is None:
        db.execute("INSERT INTO panel_keys(server_id, name, created_at, "
                   "source" + _extra_cols +
                   ") VALUES(?, ?, ?, ?" + (", ?" * (len(_extra_vals))) +
                   ") ON CONFLICT(server_id, "
                   "name) DO UPDATE SET created_at=excluded.created_at, "
                   "source=excluded.source" + _extra_upd,
                   (server_id, name, int(created_at or time.time()),
                    source) + _extra_vals)
    else:
        db.execute("INSERT INTO panel_keys(server_id, name, created_at, "
                   "source, issuer" + _extra_cols +
                   ") VALUES(?, ?, ?, ?, ?" +
                   (", ?" * (len(_extra_vals))) +
                   ") "
                   "ON CONFLICT(server_id, name) DO UPDATE SET "
                   "created_at=excluded.created_at, "
                   "source=excluded.source, issuer=excluded.issuer" +
                   _extra_upd,
                   (server_id, name, int(created_at or time.time()),
                    source, issuer) + _extra_vals)
    db.commit()


def _issuer_or_actor(server_id, name, actor):
    """v6.2.76: the recorded issuer when one exists, else the
    acting user — swap/move paths must never leave a blank
    issuer (a blank-issuer non-stamp row on a shared backend
    buckets uncertain and vanishes from every entry list:
    KoKyawHtet, moved natively-issued TH-XI -> TH157 by the API
    token 2026-12-11, issuer='' on the destination row)."""
    row = get_db().execute(
        "SELECT COALESCE(issuer, '') FROM panel_keys "
        "WHERE server_id=? AND name=?",
        (server_id, name)).fetchone()
    return (row[0] if row else "") or actor


def note_key_edited(server_id, name, issuer, actual_price_ks):
    """v6.2.53 (item 2): record an Edit's editor + final price on the
    panel record WITHOUT fabricating a sale. An existing row keeps its
    source and created_at (a sale stays a sale on its own day, a
    credit stays a credit); a key with no row gets a 'renew' row with
    created_at=0, exactly like note_key_renewed — never a sale."""
    db = get_db()
    db.execute("INSERT INTO panel_keys(server_id, name, created_at, source, "
               "issuer, actual_price_ks) VALUES(?, ?, 0, 'renew', ?, ?) "
               "ON CONFLICT(server_id, name) DO UPDATE SET "
               "issuer=excluded.issuer, "
               "actual_price_ks=excluded.actual_price_ks",
               (server_id, name, issuer, int(actual_price_ks or 0)))
    db.commit()


def _record_grace_old_deleted(db, grace, now=None):
    """v6.2.98: the moved OLD key is gone (cleanup deleted it,
    manual delete, already gone, or replaced by a different key) —
    stamp WHEN on the grace row (grace_done=1 + deleted_at=now;
    the row is KEPT, every grace reader filters grace_done=0) and
    on the matching panel_moves row (old_deleted_at), so the
    destination card's From badge can show the old key's deletion
    time. Match: from_server_id + key_name (+ to_server_id when
    known), the move closest in time to the grace row's moved_at
    (note_move stamps its own now, a second or so after the grace
    row, so an exact moved_at match is not guaranteed); a renamed
    grace key no longer matches by name, so fall back to
    from+to within 5 minutes. A stamp already recorded is never
    overwritten. Caller commits. Returns the stamp used."""
    now = int(now or time.time())
    grace = dict(grace)
    try:
        db.execute(
            "UPDATE moved_grace SET grace_done=1, "
            "deleted_at=CASE WHEN COALESCE(deleted_at, 0)=0 "
            "THEN ? ELSE deleted_at END WHERE id=?",
            (now, grace.get("id")))
    except sqlite3.Error:
        try:
            db.execute("UPDATE moved_grace SET grace_done=1 "
                       "WHERE id=?", (grace.get("id"),))
        except sqlite3.Error:
            pass
    try:
        gmoved = int(grace.get("moved_at") or 0)
        tiers = [
            ("SELECT id, moved_at, COALESCE(old_deleted_at, 0) "
             "AS old_deleted_at FROM panel_moves "
             "WHERE from_server_id=? AND key_name=? "
             "AND to_server_id=?",
             (grace.get("from_server_id"), grace.get("key_name"),
              grace.get("to_server_id"))),
            ("SELECT id, moved_at, COALESCE(old_deleted_at, 0) "
             "AS old_deleted_at FROM panel_moves "
             "WHERE from_server_id=? AND key_name=?",
             (grace.get("from_server_id"), grace.get("key_name"))),
        ]
        picked = None
        for sql, args in tiers:
            rows = [dict(r) for r in db.execute(sql, args)]
            if not rows:
                continue
            if gmoved:
                rows.sort(key=lambda r: (
                    1 if r["old_deleted_at"] else 0,
                    abs(int(r["moved_at"] or 0) - gmoved),
                    -int(r["moved_at"] or 0)))
            else:
                rows.sort(key=lambda r: (
                    1 if r["old_deleted_at"] else 0,
                    -int(r["moved_at"] or 0), -r["id"]))
            picked = rows[0]
            break
        if picked is None and gmoved:
            # Renamed grace key: name no longer matches the move
            # record — from+to+time is the only link left.
            rows = [dict(r) for r in db.execute(
                "SELECT id, moved_at, "
                "COALESCE(old_deleted_at, 0) AS old_deleted_at "
                "FROM panel_moves WHERE from_server_id=? "
                "AND to_server_id=? "
                "AND COALESCE(old_deleted_at, 0)=0",
                (grace.get("from_server_id"),
                 grace.get("to_server_id")))]
            rows = [r for r in rows
                    if abs(int(r["moved_at"] or 0) - gmoved) <= 300]
            if rows:
                rows.sort(key=lambda r: abs(
                    int(r["moved_at"] or 0) - gmoved))
                picked = rows[0]
        if picked is not None and not picked["old_deleted_at"]:
            db.execute(
                "UPDATE panel_moves SET old_deleted_at=? "
                "WHERE id=? AND COALESCE(old_deleted_at, 0)=0",
                (now, picked["id"]))
    except sqlite3.Error:
        pass
    return now


def note_key_deleted(server_id, name, remove_sale=False):
    try:
        _add_deleted_tombstone(server_id, name)
    except Exception:
        pass
    db = get_db()
    db.execute("DELETE FROM panel_keys WHERE server_id=? AND name=?",
               (server_id, name))
    if remove_sale:
        # v6.2.92 (user order 2026-12-14): deleting a key removes
        # its sales-list entry too — a deleted test key must never
        # stay in the sales list. Only this key's own rows, on this
        # server entry. Move/swap and expired-cleanup callers pass
        # False: a moved key keeps its sale, an old expired key's
        # past sale was real.
        for _tbl in ("sold_stage", "sold_ledger"):
            db.execute("DELETE FROM %s WHERE server_id=? AND name=?"
                       % _tbl, (server_id, name))
        _ensure_unassigned_sales(db)
        db.execute("DELETE FROM unassigned_sales WHERE name=?",
                   (name,))
    # v6.2.49 (item 4): a credit key deleted before it is paid drops
    # its pending entry too — it was never a sale, so nothing is ever
    # counted for it.
    db.execute("DELETE FROM panel_credits WHERE server_id=? AND name=?",
               (server_id, name))
    # v6.2.96: deleting a key cancels any pending moved-grace for
    # it (the cleanup must never chase a name that was deleted by
    # hand), drops its carried-usage record, and — only when the
    # sale itself is being removed — its extension-sale rows.
    # v6.2.98: a pending grace row whose OLD key this delete just
    # removed is stamped grace_done=1 + deleted_at=now (and the
    # move record's old_deleted_at) instead of being deleted, so
    # the From badge can show when the old key died. The delete
    # may come through a sibling entry of the same shared backend
    # as from_server_id (the grace card shows on every entry), so
    # match by backend too — but never when this server is the
    # move's DESTINATION (deleting the arrived key must not mark
    # the still-live old key deleted).
    try:
        _pending = [dict(r) for r in db.execute(
            "SELECT * FROM moved_grace WHERE key_name=? "
            "AND grace_done=0", (name,))]
        if _pending:
            _entries = {}
            for _r in db.execute(
                    "SELECT id, type, base_url, panel_path "
                    "FROM servers"):
                _entries[_r["id"]] = backend_key(dict(_r))
            _bk = _entries.get(server_id)
            _now = int(time.time())
            for _gr in _pending:
                if (_gr.get("to_server_id") == server_id
                        and _gr.get("from_server_id") != server_id):
                    continue
                if (_gr.get("from_server_id") == server_id
                        or (_bk is not None
                            and _entries.get(
                                _gr.get("from_server_id")) == _bk)):
                    _record_grace_old_deleted(db, _gr, _now)
                    db.execute(
                        "DELETE FROM panel_keys WHERE server_id=? "
                        "AND name=? AND source='moved_grace'",
                        (_gr.get("from_server_id"), name))
    except sqlite3.Error:
        pass
    try:
        db.execute("DELETE FROM key_carried "
                   "WHERE server_id=? AND name=?",
                   (server_id, name))
        if remove_sale:
            db.execute("DELETE FROM extension_sales "
                       "WHERE server_id=? AND name=?",
                       (server_id, name))
    except sqlite3.Error:
        pass
    db.commit()


def note_key_renamed(server_id, old_name, new_name,
                     carry_first_seen=False):
    """Keep the original created_at when a key is renamed (renew / edit).
    v6.2.58 (item 3, rule 5): carry_first_seen — a rename-only edit
    (no term/GB/price change) must NOT re-date the key: the new name
    would otherwise get a fresh first-sight stamp on the next scan
    and count as a sale dated the edit day (the RayM bug: a native
    key renamed Dec 7 counted as a Dec 7 sale). Carrying the old
    name's key_first_seen row (even a 0 = unknown) keeps the original
    date. A REAL-change edit and a renewal pass False (the default):
    the new name is stamped fresh, exactly as before — a changed key
    is a new sale on the edit day, a renewed key on the renewal day."""
    db = get_db()
    row = db.execute("SELECT created_at, source, "
                     "COALESCE(renewed_at, 0), "
                     "COALESCE(actual_price_ks, 0), "
                     "COALESCE(issuer, ''), "
                     "COALESCE(channel, ''), "
                     "COALESCE(dont_count, 0) FROM panel_keys "
                     "WHERE server_id=? AND name=?",
                     (server_id, old_name)).fetchone()
    if row:
        db.execute("DELETE FROM panel_keys WHERE server_id=? AND name=?",
                   (server_id, old_name))
        # v4: upsert — the target name may already have a row (a previous
        # key with the same name, or a direct panel delete that bypassed
        # note_key_deleted); a plain INSERT would 500 the request even
        # though the panel rename already succeeded.
        # v6.2.18 (item 1): renewed_at rides along — a key renewed
        # today and renamed again tomorrow keeps its New badge.
        # v6.2.53 (item 2): actual_price_ks + issuer ride along too —
        # a rename must never drop the recorded price or the issuer
        # (the v6.2.52 bug: price was dropped on rename).
        # v6.2.57 (item 2): channel rides along too — a renamed
        # TG/VB key keeps its pill.
        # v6.2.58 (item 4): dont_count rides along too — a renamed
        # Don't-count key stays excluded from every sales list.
        db.execute("INSERT INTO panel_keys(server_id, name, created_at, "
                   "source, renewed_at, actual_price_ks, issuer, "
                   "channel, dont_count) "
                   "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?) "
                   "ON CONFLICT(server_id, name) "
                   "DO UPDATE SET created_at=excluded.created_at, "
                   "source=excluded.source, "
                   "renewed_at=MAX(renewed_at, excluded.renewed_at), "
                   "actual_price_ks=excluded.actual_price_ks, "
                   "issuer=excluded.issuer, "
                   "channel=excluded.channel, "
                   "dont_count=excluded.dont_count",
                   (server_id, new_name, row[0], row[1] or "add",
                    row[2] or 0, row[3] or 0, row[4] or "",
                    row[5] or "", row[6] or 0))
        # v6.2.49 (item 4): a credit key keeps its pending entry
        # under the new name.
        db.execute("UPDATE panel_credits SET name=? "
                   "WHERE server_id=? AND name=?",
                   (new_name, server_id, old_name))
        # v6.2.96: extension sales, carried usage and a pending
        # moved-grace follow the rename, so none of them points
        # at a name that no longer exists.
        try:
            db.execute("UPDATE extension_sales SET name=? "
                       "WHERE server_id=? AND name=?",
                       (new_name, server_id, old_name))
            db.execute("INSERT OR REPLACE INTO key_carried"
                       "(server_id, name, carried_used_bytes, "
                       "orig_limit_bytes, updated_at) "
                       "SELECT server_id, ?, carried_used_bytes, "
                       "orig_limit_bytes, updated_at FROM key_carried "
                       "WHERE server_id=? AND name=?",
                       (new_name, server_id, old_name))
            db.execute("DELETE FROM key_carried "
                       "WHERE server_id=? AND name=?",
                       (server_id, old_name))
            db.execute("UPDATE moved_grace SET key_name=? "
                       "WHERE from_server_id=? AND key_name=? "
                       "AND grace_done=0",
                       (new_name, server_id, old_name))
        except sqlite3.Error:
            pass
    if carry_first_seen:
        # v6.2.58 (item 3, rule 5): see the docstring — the old
        # name's first-sight stamp moves to the new name (INSERT OR
        # IGNORE: a stamp already sitting on the new name — a
        # previous key with that name — is never overwritten).
        _fs = db.execute(
            "SELECT first_seen FROM key_first_seen "
            "WHERE server_id=? AND name=?",
            (server_id, old_name)).fetchone()
        if _fs is not None:
            db.execute("INSERT OR IGNORE INTO key_first_seen"
                       "(server_id, name, first_seen) VALUES(?, ?, ?)",
                       (server_id, new_name, _fs[0]))
            db.execute("DELETE FROM key_first_seen "
                       "WHERE server_id=? AND name=?",
                       (server_id, old_name))
    # v6.3.34: a Checked dismissal follows the key across a rename
    # (permanent per key — rule must never re-add it under new name).
    try:
        for _mk, _mv in db.execute(
                "SELECT key, value FROM meta "
                "WHERE key LIKE 'check_checked_%'").fetchall():
            try:
                _done = set(json.loads(_mv or "[]"))
            except (TypeError, ValueError):
                continue
            if ("%s|%s" % (server_id, old_name) in _done
                    or "*|%s" % old_name in _done):
                _done.add("%s|%s" % (server_id, new_name))
                _done.add("*|%s" % new_name)
                db.execute(
                    "INSERT INTO meta(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (_mk, json.dumps(sorted(_done))))
    except sqlite3.Error:
        pass
    db.commit()


def note_key_renewed(server_id, name, now=None):
    """v6.2.18 (item 1): stamp renewed_at=now on a key that was just
    renewed / term-extended. The row is created if the key has none
    (renewed outside this panel before) — created_at stays 0 so the
    Newest sort and the sold-key box never mistake it for a sale;
    only the renewal itself is recorded. Called AFTER
    note_key_renamed, so the stamp lands on the NEW name."""
    now = int(now if now is not None else time.time())
    db = get_db()
    db.execute(
        "INSERT INTO panel_keys(server_id, name, created_at, source, "
        "renewed_at) VALUES(?, ?, 0, 'renew', ?) "
        "ON CONFLICT(server_id, name) DO UPDATE SET "
        "renewed_at=excluded.renewed_at",
        (server_id, name, now))
    db.commit()


NEW_BADGE_SECS = 86400  # a New badge lives 24h after issue / renewal


def _within_24h(ts, now):
    """A real timestamp within the last 24h (never the future, never 0)."""
    return bool(ts) and 0 <= now - ts < NEW_BADGE_SECS


def key_meta_map(server_id):
    """name -> (created_at, source, renewed_at) for panel_keys rows.
    The New rule needs source + renewed_at, not just created_at:
    a first-sight stamp (source='stamp') is an observation, not an
    issue, and must never light the badge (the v6.2.12 lesson)."""
    rows = get_db().execute(
        "SELECT name, created_at, source, "
        "COALESCE(renewed_at, 0) AS renewed_at FROM panel_keys "
        "WHERE server_id=?",
        (server_id,)).fetchall()
    return {r["name"]: (r["created_at"], r["source"],
                        r["renewed_at"]) for r in rows}


def channel_map(server_id):
    """v6.2.57 (item 2): name -> channel for panel_keys rows on one
    server ('' = Facebook/default, 'tg', 'viber'). Only rows with a
    recorded channel are in the map — a missing name means Facebook
    (no pill), exactly like a pre-v6.2.57 row. The scan never reads
    this for attribution or sales counting."""
    rows = get_db().execute(
        "SELECT name, COALESCE(channel, '') AS channel FROM "
        "panel_keys WHERE server_id=? AND COALESCE(channel, '') != ''",
        (server_id,)).fetchall()
    return {r["name"]: r["channel"] for r in rows}


def display_name_map(server_id):
    """v6.3.12: backend name -> key-card display name for rows
    that recorded one (3X-UI -> Marzban Change: the Marzban
    username carries the GB segment, the card shows the name
    without it). Only recorded rows are in the map — a missing
    name means show the backend name, exactly as before."""
    try:
        rows = get_db().execute(
            "SELECT name, COALESCE(display_name, '') AS dn FROM "
            "panel_keys WHERE server_id=? "
            "AND COALESCE(display_name, '') != ''",
            (server_id,)).fetchall()
    except sqlite3.Error:
        return {}
    return {r["name"]: r["dn"] for r in rows}


def dont_count_map(server_id):
    """v6.2.58 (item 4): name -> True for panel_keys rows on one
    server ticked "Don't count this key as a sale". A missing name
    means the key counts (default 0), exactly like a pre-v6.2.58
    row. The server page reads this for the Edit dialog's
    pre-fill; the sold scan reads the backend-wide map instead
    (see dont_count_owners)."""
    rows = get_db().execute(
        "SELECT name FROM panel_keys WHERE server_id=? "
        "AND COALESCE(dont_count, 0) != 0",
        (server_id,)).fetchall()
    return {r["name"]: True for r in rows}


def dont_count_owners(db=None):
    """v6.2.58 (item 4): name -> {server_ids} with a panel_keys
    dont_count=1 row — the mirror of panel_credit_owners, for the
    same reason: the flag may sit on ANOTHER entry of the same
    shared backend than the one being scanned, and the key must
    stay excluded there too. One query for the whole overview scan."""
    db = db or get_db()
    owners = {}
    for r in db.execute(
            "SELECT name, server_id FROM panel_keys "
            "WHERE COALESCE(dont_count, 0) != 0"):
        owners.setdefault(r["name"], set()).add(r["server_id"])
    return owners


def dont_count_sids_on_backend(name, backend_ids, dont_count_owners):
    """v6.2.58 (item 4): the server ids where `name` is ticked
    Don't-count, restricted to one shared backend — the mirror of
    credit_sids_on_backend. [] means the name is no Don't-count
    key on this backend (it may still be one on an UNRELATED
    backend, which must never block a sale here)."""
    if not backend_ids or not name:
        return []
    return [sid for sid in dont_count_owners.get(name, ())
            if sid in backend_ids]


def move_path_map(db=None):
    """v6.2.58 (item 8): key name -> move path ('SG->JP',
    'SG->JP->TH'). Every panel_moves row for the name, oldest
    first: the path starts at the FIRST move's source country and
    appends each move's destination country, in order — every step,
    no matter how many. Same-country moves show plainly ('SG->SG').
    Countries come from the server entries (the stored
    from/to_country is the fallback when the entry is gone — a
    deleted server). A name with no moves, or with fewer than two
    known countries, is absent — its sold row keeps the single
    country. One query per overview scan, shared by the live loop
    and the move-out re-add."""
    db = db or get_db()
    _countries = {r["id"]: (r["country"] or "") for r in db.execute(
        "SELECT id, country FROM servers").fetchall()}
    _parts = {}
    for r in db.execute(
            "SELECT key_name, from_server_id, to_server_id, "
            "from_country, to_country FROM panel_moves "
            "ORDER BY moved_at ASC, id ASC").fetchall():
        _p = _parts.setdefault(r["key_name"], [])
        if not _p:
            _p.append((_countries.get(r["from_server_id"])
                       or r["from_country"] or "").upper())
        _p.append((_countries.get(r["to_server_id"])
                   or r["to_country"] or "").upper())
    return {n: "->".join(p for p in parts if p)
            for n, parts in _parts.items()
            if len([p for p in parts if p]) > 1}


def latest_move_dest_map(db=None):
    """v6.2.58 (item 8): key name -> to_server_id of the LATEST
    move (moved_at, id order — last wins). The sold row's tap
    target jumps to the key's CURRENT server, which is the latest
    move's destination — not the source server the sale re-adds
    from (the key no longer lives there). One query per overview
    scan, shared by the re-add below."""
    db = db or get_db()
    out = {}
    for r in db.execute(
            "SELECT key_name, to_server_id FROM panel_moves "
            "ORDER BY moved_at ASC, id ASC").fetchall():
        out[r["key_name"]] = r["to_server_id"]
    return out


def _with_carried(c, move_row):
    """v6.2.57 (item 4): a moved key's LIFETIME usage — the carried
    usage from its latest move INTO this server plus the live usage
    on this server, against the ORIGINAL limit. The backend
    enforces the remaining GB (limit − used at move time) as the
    target's own limit, so the live record alone always reads 0
    used / remaining limit; the panel shows the lifetime picture
    instead (e.g. 300 GB / 400 GB, not 0 / 100 GB). No move record
    (or a 0 carried value) = the live record, unchanged — a COPY
    is returned when anything changes, so the shared scan dicts
    are never mutated. Classification (expired / low_gb / 90%)
    uses the same adjusted values, so a moved key expires by GB
    exactly when its live use reaches the remaining GB."""
    if not move_row:
        return c
    carried = move_row.get("carried_used_bytes") or 0
    orig = move_row.get("orig_limit_bytes") or 0
    if not carried and not orig:
        return c
    ca = dict(c)
    ca["used"] = (c.get("used") or 0) + carried
    if orig:
        ca["limit"] = orig
        # v6.2.97: lifetime used at/past the intended limit reads
        # over-limit even though the live counter (post-rename /
        # post-move) is still under the remaining backend limit.
        if ca["used"] >= orig and ca.get("status") == "active":
            ca["status"] = "over-limit"
    return ca


def _list_key_owner(name, entry, issuer_map, all_backend_ids,
                    backend_owners=None, unassigned_map=None,
                    proof_map=None, credit_map=None):
    """v6.2.57 (item 3): which owner a LIVE key belongs to in the
    key-overview lists (expired / expiring / low_gb) — the SAME
    rule as the sold rows. v6.2.75: that rule is now the hard
    rule (see sale_bucket_owner): issuer, then tag, then the
    untagged rule — a reseller's own server is that reseller's,
    never admin's; a genuinely uncertain shared-backend key
    buckets as 'unassigned' (in nobody's list, matching the
    unassigned sales list) instead of being dumped into admin.
    v6.2.76: sales-record proof sits between tag and the
    untagged rule — a key whose frozen/staged sale row on this
    backend names an owner buckets to that owner (the Dec 10
    native TH157 sales show in admin entry 70's list again);
    conflicting records bucket 'unassigned'. An admin-assigned
    unassigned key buckets to its chosen owner. backend_owners
    maps backend_key -> owner set (all entries, not just
    visible); when a caller cannot supply it, the visible
    entries' owners are unknown, so a shared backend reads as
    uncertain rather than admin."""
    if name in KHIN_TRIO:
        # Ordered out of EVERY list (see KHIN_TRIO) — buckets
        # nobody's, and record_unassigned_sale never records it.
        return "unassigned"
    _bk = backend_key(entry)
    _issuer = issuer_for_backend(
        name, all_backend_ids.get(_bk, ()), issuer_map)
    if _issuer is not None:
        return _issuer
    _credit_owner = (credit_map or {}).get(
        (_backend_key_str(_bk), name))
    if _credit_owner:
        return _credit_owner
    _tag = tag_owner_for_name(name, th_xi=_is_th_xi_entry(entry))
    if _tag is not None:
        return _tag
    _proof = proof_owner(
        (proof_map or {}).get((_backend_key_str(_bk), name)))
    if _proof is not None:
        return _proof or "unassigned"
    if unassigned_map:
        _st = unassigned_map.get((_backend_key_str(_bk), name))
        if _st and _st[0] in ("assigned", "resolved") and _st[1]:
            return _st[1]
    _owners = (backend_owners or {}).get(_bk)
    if _owners is None:
        if len(all_backend_ids.get(_bk, ())) > 1:
            return "unassigned"
        return entry["owner"]
    return sale_bucket_owner(None, None, entry["owner"],
                             _owners) or "unassigned"

def is_new_key(meta_row, native_created_at, now=None):
    """v6.2.18 (item 1): does this key get the green New badge?
    New = issued in the last 24h, or renewed / term-extended in the
    last 24h. Sources, in order:
      - renewed_at within 24h (any key, either backend);
      - panel-created sale ('add') or swap ('swap') within 24h;
      - Marzban's own created_at within 24h, when this panel has no
        real creation row for the key (created elsewhere / direct
        panel — Marzban stamps a REAL creation time, unlike 3X-UI).
    A first-sight stamp ('stamp') NEVER counts: v6.2.10 stamped
    every old 3X-UI key on first sight, and the v6.2.12 badge showed
    on keys that were not today's — that is exactly what killed it.
    3X-UI keys created elsewhere have no native time either, so they
    stay badge-less until this panel renews them (then renewed_at
    lights the badge for 24h)."""
    now = int(now if now is not None else time.time())
    if meta_row is not None:
        created_at, source, renewed_at = meta_row
        if _within_24h(renewed_at, now):
            return True
        if source in ("add", "swap") and _within_24h(created_at, now):
            return True
        if source == "stamp":
            return False
        return _within_24h(native_created_at, now)
    return _within_24h(native_created_at, now)


def _is_new_for(meta, c, now):
    """One-liner for the client-list endpoints: the panel row for
    this key (if any) + the server's own native created_at."""
    return is_new_key(meta.get(c["name"]),
                      c.get("created_at") or 0, now)


def created_map(server_id):
    """name -> created_at (unix) for keys this panel created."""
    rows = get_db().execute("SELECT name, created_at FROM panel_keys "
                            "WHERE server_id=?", (server_id,)).fetchall()
    return {r["name"]: r["created_at"] for r in rows}


def real_created_map(server_id):
    """name -> created_at (unix) for keys with a REAL creation time.
    v6.2.50 (item 3): batch first-sight stamps (source='stamp',
    written by ensure_created_stamps for the Newest sort) are NOT
    creation times — a key stamped Dec 1 and expiring Dec 7 looks
    6 days old, which the term-vs-tier check then reads as "1M".
    Only panel-created rows ('add'/'swap'/'move'/'credit', or a NULL
    source, which predates the source column and means 'add') carry
    a real creation time. The Newest sort still uses created_map()
    (a stamp is a real sort time); only the warnings path uses this."""
    rows = get_db().execute(
        "SELECT name, created_at FROM panel_keys WHERE server_id=? "
        "AND (source IS NULL OR source != 'stamp')",
        (server_id,)).fetchall()
    return {r["name"]: r["created_at"] for r in rows}


def original_created_candidates():
    """v6.3.00: name -> (audit_created, move_orig_created,
    panel_add_created) — the EVIDENCE for a key's TRUE creation
    time, bulk-loaded once per scan. A move/swap arrival row's
    created_at is the arrival/replacement time, NOT the creation
    (AungMyoMyint__7_1_2027: created Dec 7, moved Dec 12, expiry
    Jan 7 = 31d, but the move row dated it Dec 12 and KEYS TO
    CHECK read a 26d term and false-flagged it). The audit
    key_created stamp, panel_moves.orig_created_at and an
    'add'/'credit' panel row all record the real issue time."""
    db = get_db()
    out = {}
    for r in db.execute(
            "SELECT target AS name, MAX(created_at) AS ts "
            "FROM audit_log WHERE action='key_created' "
            "AND target IS NOT NULL AND target != '' "
            "GROUP BY target"):
        out.setdefault(r["name"], [0, 0, 0, 0])[0] = r["ts"] or 0
    for r in db.execute(
            "SELECT key_name AS name, MIN(orig_created_at) AS ts "
            "FROM panel_moves WHERE orig_created_at > 0 "
            "GROUP BY key_name"):
        out.setdefault(r["name"], [0, 0, 0, 0])[1] = r["ts"] or 0
    for r in db.execute(
            "SELECT name, MIN(created_at) AS ts FROM panel_keys "
            "WHERE created_at > 0 AND (source IS NULL "
            "OR source IN ('add', 'credit')) GROUP BY name"):
        out.setdefault(r["name"], [0, 0, 0, 0])[2] = r["ts"] or 0
    # v6.3.38 (ShweShwe__6_3_2027): sold_ledger / sold_stage
    # created_at is true-issue evidence too — her Dec 6 sale sat
    # in the ledger while the Dec 18 move stamped Dec 18 as
    # Created (Marzban get_user dropped created_at), and KEYS
    # TO CHECK read 78d against std 90d. The ledger wins now.
    for _tbl in ("sold_ledger", "sold_stage"):
        try:
            for r in db.execute(
                    "SELECT name, MIN(created_at) AS ts FROM "
                    + _tbl + " WHERE created_at > 0 "
                    "GROUP BY name"):
                _slot = out.setdefault(r["name"], [0, 0, 0, 0])
                if r["ts"] and (not _slot[3]
                                or r["ts"] < _slot[3]):
                    _slot[3] = r["ts"]
        except sqlite3.Error:
            pass
    return {k: tuple(v) for k, v in out.items()}


def resolve_original_created(name, current, candidates):
    """v6.3.00: the true creation time from the evidence, or 0
    when there is none. `current` is the date the caller would
    otherwise use (a move/swap row date, a native stamp); the
    evidence wins when it is earlier. Recreation guard: a
    key_created audit NEWER than the earliest move/panel evidence
    by over a day starts a new incarnation of the name (deleted
    and re-issued), so that audit date is the creation — the old
    incarnation's evidence must not stretch the term."""
    _cand = candidates.get(name, (0, 0, 0, 0))
    audit, orig, panel_add = _cand[0], _cand[1], _cand[2]
    sold = _cand[3] if len(_cand) > 3 else 0
    current = int(current or 0)
    earliest = min([v for v in (orig, panel_add, sold) if v],
                   default=0)
    if (audit and earliest and audit > earliest + 86400
            and (not current or audit <= current + 86400)):
        return audit
    best = min([v for v in (audit, orig, panel_add, sold) if v],
               default=0)
    if best and (not current or best <= current):
        return best
    return 0


def warnings_created(name, current, source, candidates, native=0):
    """v6.3.00: the creation time KEYS TO CHECK may judge a term
    from. Evidence of the true issue time first (see
    resolve_original_created); then a genuine 'add'/'credit' row
    date, or a native backend date for a key with no panel row
    (Marzban records its own creation). A move/swap arrival date
    and a first-sight stamp are NEVER a creation time — with no
    evidence the answer is 0 = unknown, and unknown is never
    flagged."""
    resolved = resolve_original_created(
        name, current or native, candidates)
    if resolved:
        return resolved
    if source in (None, "", "add", "credit"):
        return int(current or native or 0)
    return 0


def swap_names(server_id):
    """Names this panel recorded as swap replacements (source='swap').
    v6.2.9: the sold-key box must skip them BEFORE any fallback —
    a swapped key also carries a first-sight stamp (panel-created keys
    are stamped on first sight too) and a Marzban swap carries a fresh
    created_at, so excluding them only from sold_created_map is not
    enough; a swap is never a sale, by any of the three date sources."""
    rows = get_db().execute(
        "SELECT name FROM panel_keys WHERE server_id=? "
        "AND source='swap'", (server_id,)).fetchall()
    return {r["name"] for r in rows}


def credit_names(server_id):
    """Names this panel recorded as credit keys (source='credit').
    v6.2.49 (item 4): the sold-key scan must skip them BEFORE any
    fallback — exactly like swap_names / move_names. A credit key is
    created on the server but is NOT a sale until the customer pays;
    it also carries a first-sight stamp, so excluding it only from
    sold_created_map is not enough."""
    rows = get_db().execute(
        "SELECT name FROM panel_keys WHERE server_id=? "
        "AND source='credit'", (server_id,)).fetchall()
    return {r["name"] for r in rows}


def note_credit_created(server_id, name, owner, months, gb, price_ks,
                        protocol, created_by):
    """v6.2.49 (item 4): record a credit key's pending debt — the
    amount the customer still owes. Called right after a credit
    Add Key succeeds; the key itself is already recorded with
    source='credit' by note_key_created."""
    db = get_db()
    db.execute(
        "INSERT INTO panel_credits(server_id, name, owner, months, "
        "gb, price_ks, protocol, created_at, created_by) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(server_id, name) DO UPDATE SET owner=excluded.owner, "
        "months=excluded.months, gb=excluded.gb, "
        "price_ks=excluded.price_ks, protocol=excluded.protocol, "
        "created_at=excluded.created_at, "
        "created_by=excluded.created_by",
        (server_id, name, owner, months, gb, price_ks, protocol,
         int(time.time()), created_by))
    db.commit()


def sold_created_map(server_id):
    """name -> created_at (unix) for keys this panel created as SALES.
    Swap replacements (source='swap') are left out — a swap is a new
    key for an existing customer, not a sale. v6.2.13: first-sight
    stamps (source='stamp', written by ensure_created_stamps for the
    Newest sort) are left out too — a stamp is an observation, not a
    sale; counting them flooded TODAY'S SOLD KEY with 770 phantom
    sales on Nov 30 (admin 138 / SBH 298 / WWW 121, zero real)."""
    rows = get_db().execute(
        "SELECT name, created_at FROM panel_keys WHERE server_id=? "
        "AND source='add'", (server_id,)).fetchall()
    return {r["name"]: r["created_at"] for r in rows}


# ---------------------------------------------------------------- v6.2.22 (W2, items 2+4): moved keys
def note_move(key_name, from_server, to_server, moved_by,
              orig_created_at=None, months=None,
              carried_used_bytes=0, orig_limit_bytes=0, proto="",
              target_name=""):
    """One panel_moves row per move. from_server / to_server are
    server DB rows (dicts); the move time is now. History is kept
    forever — moving the same key again adds another row, and the
    card tag always shows the LATEST move.
    v6.2.57 (item 4): carried_used_bytes = the key's TOTAL used at
    move time (previous carried + live used on the source);
    orig_limit_bytes = the key's ORIGINAL limit. The card shows the
    lifetime usage from these; 0/0 = moved before v6.2.57 (usage
    unrecoverable — the source key is already deleted)."""
    db = get_db()
    db.execute(
        "INSERT INTO panel_moves(key_name, from_server_id, "
        "to_server_id, from_country, to_country, from_server_name, "
        "to_server_name, moved_by, moved_at, orig_created_at, months, "
        "carried_used_bytes, orig_limit_bytes, proto, target_name) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (key_name, from_server["id"], to_server["id"],
         from_server.get("country") or "",
         to_server.get("country") or "",
         from_server.get("name") or "",
         to_server.get("name") or "",
         moved_by, int(time.time()), orig_created_at, months,
         int(carried_used_bytes or 0), int(orig_limit_bytes or 0),
         proto or "", target_name or ""))
    db.commit()


def move_names(server_id):
    """Names this panel recorded as move arrivals (source='move').
    v6.2.22 (W2): the sold-key scan must skip them BEFORE any
    fallback — exactly like swap_names. A moved key also carries a
    first-sight stamp on the target (and a Marzban move carries a
    fresh native created_at), so excluding them only from
    sold_created_map is not enough; a move is never a sale, by any
    of the three date sources, on either server, on any day."""
    rows = get_db().execute(
        "SELECT name FROM panel_keys WHERE server_id=? "
        "AND source='move'", (server_id,)).fetchall()
    return {r["name"] for r in rows}


def latest_move_for_server(server_id):
    """name -> latest panel_moves row (as a dict) for keys whose
    CURRENT server is server_id. The card tag reads this: one row
    per key, the latest move wins (a key moved twice shows the
    second move's arrow)."""
    db = get_db()
    rows = db.execute(
        "SELECT * FROM panel_moves WHERE to_server_id=? "
        "ORDER BY moved_at DESC, id DESC", (server_id,)).fetchall()
    out = {}
    for r in rows:
        d = dict(r)
        # v6.3.12: the arrived key may live under a different
        # backend name (3X-UI -> Marzban sanitized + GB segment);
        # index by the name it landed under so the card finds it.
        _landed = d.get("target_name") or d["key_name"]
        if _landed not in out:
            out[_landed] = d
    # v6.2.98: attach the old key's grace state for the From badge
    # — from_old_server_id (origin entry), from_old_delete_at
    # (pending grace delete_at, else None), from_old_deleted_at
    # (when the old key was deleted: panel_moves.old_deleted_at,
    # falling back to the grace row's deleted_at; None when still
    # alive / unknown, e.g. a pre-v6.2.98 move). One grace query
    # for the whole server; matched by name + origin, closest
    # moved_at wins (a key moved twice keeps each move's own).
    if out:
        grace_by_name = {}
        try:
            for r in db.execute(
                    "SELECT * FROM moved_grace WHERE to_server_id=?",
                    (server_id,)):
                g = dict(r)
                grace_by_name.setdefault(g["key_name"], []).append(g)
        except sqlite3.Error:
            grace_by_name = {}
        for _landed_name, d in out.items():
            name = d["key_name"]
            d["from_old_server_id"] = d.get("from_server_id")
            d["from_old_delete_at"] = None
            d["from_old_deleted_at"] = (
                int(d["old_deleted_at"])
                if d.get("old_deleted_at") else None)
            cands = [g for g in grace_by_name.get(name, [])
                     if g.get("from_server_id")
                     == d.get("from_server_id")]
            if cands:
                gmoved = int(d.get("moved_at") or 0)
                cands.sort(key=lambda g: abs(
                    int(g.get("moved_at") or 0) - gmoved))
                g = cands[0]
                if not g.get("grace_done") and g.get("delete_at"):
                    d["from_old_delete_at"] = int(g["delete_at"])
                if (d["from_old_deleted_at"] is None
                        and g.get("deleted_at")):
                    d["from_old_deleted_at"] = int(g["deleted_at"])
    return out


def moves_from_server(server_id):
    """panel_moves rows OUT of one server, newest first — the
    sold-scan source for keeping the original sale counting after
    the key is gone from there (see _move_sale_attribution)."""
    rows = get_db().execute(
        "SELECT * FROM panel_moves WHERE from_server_id=? "
        "ORDER BY moved_at DESC, id DESC", (server_id,)).fetchall()
    return [dict(r) for r in rows]


def _move_sale_attribution(server_id, name, rec):
    """(orig_created_at, months) for a key ABOUT to be moved off
    server_id — the sale attribution the sold scan needs after the
    key is deleted from the source. (None, None) when the moved key
    was NOT a sale, so nothing is ever counted for it afterwards.
    A sale = this panel created it as 'add' (or, for a Marzban key
    created elsewhere, its native created_at / first-sight stamp —
    the same sources the sold scan itself counts), not a test key,
    duration >= 15 days, bucketable months. A swap ('swap' row) is
    never a sale, even when moved the same day it was swapped —
    and neither is a MOVE ARRIVAL ('move' row): its sale, if any,
    belongs to the server it came FROM, whose own move row already
    carries the attribution. Letting a move arrival fall through
    to a first-sight stamp would re-attribute the SAME sale to the
    intermediate server on a second move (SG→JP→TH counted twice:
    once on SG, once on JP) — so 'move' returns None up front,
    before any fallback."""
    db = get_db()
    row = db.execute(
        "SELECT created_at, source FROM panel_keys "
        "WHERE server_id=? AND name=?", (server_id, name)).fetchone()
    if row and (row["source"] or "add") in ("swap", "move", "credit"):
        return None, None
    orig = None
    if row and (row["source"] or "add") == "add":
        orig = row["created_at"] or None
    if not orig:
        orig = rec.get("created_at") or None
    if not orig:
        seen = db.execute(
            "SELECT first_seen FROM key_first_seen "
            "WHERE server_id=? AND name=?",
            (server_id, name)).fetchone()
        orig = seen["first_seen"] if seen else None
    if not orig:
        return None, None
    if is_test_key(name):
        return None, None
    # v6.2.50 (items 1+2): a change / credit-tagged name is never a
    # sale, so a later move must not resurrect it as one.
    if is_change_key(name) or is_credit_tagged(name):
        return None, None
    expiry = rec.get("expiry") or 0
    if not expiry or (expiry - orig) < 15 * 86400:
        return None, None
    months = months_for_duration(orig, expiry)
    if not months:
        return None, None
    return orig, months


# ---------------------------------------------------------------- v6.2.96 helpers
GRACE_SECS = 86400  # a moved old key lives exactly 24h on the source


def custom_added_days_months(days):
    """v6.2.96: custom Edit added-days -> sale months bucket.
    28-30 days = 1 month, 57-59 = 2, 88-90 = 3; anything else
    is NOT a sale (0) — a small date correction never books."""
    try:
        days = int(days)
    except (TypeError, ValueError):
        return 0
    if 28 <= days <= 30:
        return 1
    if 57 <= days <= 59:
        return 2
    if 88 <= days <= 90:
        return 3
    return 0


def grace_delete_at(moved_at):
    """The moved old key is deleted exactly 24h after the move."""
    return int(moved_at) + GRACE_SECS


def grace_fingerprint(password, uuid_value):
    """Identity of the grace key (never the credentials themselves):
    cleanup deletes only while the live key still matches."""
    raw = "%s|%s" % (password or "", uuid_value or "")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


GRACE_CAP_BYTES = 20 * 1073741824  # v6.2.97 item 8: 20.0 GB


def grace_cap_plan(lifetime_used_bytes, carried_before_bytes=0):
    """The OLD grace key's GB cap at move time (user rule,
    re-confirmed 2026-12-19): the old key stays usable for its
    24h grace with +20 GB MORE than it had already used in its
    lifetime: intended = lifetime used + 20 GiB — ALWAYS, even
    when lifetime used is already past 20 GB. (The v6.2.97
    max(20 GiB, lifetime) reading closed every >20 GB key the
    second it moved: limit == used, Used up, no grace traffic.)
    Returns (intended_limit, backend_limit): the backend limit
    subtracts the carried-before part (the live counter counts
    against it) and floors at 1 byte so it can never read as
    unlimited. The new target key keeps its full GB untouched."""
    lifetime = max(int(lifetime_used_bytes or 0), 0)
    carried_before = max(int(carried_before_bytes or 0), 0)
    intended = lifetime + GRACE_CAP_BYTES
    backend = max(intended - carried_before, 1)
    return intended, backend


def move_sale_server_id(orig_created_at, moved_at, from_server_id,
                        to_server_id):
    """v6.2.96 (item 7): which server a moved sale is shown under.
    Bought and changed the SAME Yangon day -> the TARGET server.
    Changed on a later day -> the sale stays on its original
    day/server; a Change is never a new sale."""
    if orig_created_at and moved_at:
        buy_day = datetime.fromtimestamp(
            orig_created_at, MM).date()
        move_day = datetime.fromtimestamp(moved_at, MM).date()
        if buy_day == move_day:
            return to_server_id
    return from_server_id


def active_grace_rows(db=None):
    """Pending moved-grace rows (not done, delete_at in future or
    past — due rows are still grace until cleanup runs)."""
    db = db or get_db()
    try:
        rows = db.execute(
            "SELECT * FROM moved_grace WHERE grace_done=0 "
            "ORDER BY moved_at DESC, id DESC").fetchall()
    except sqlite3.Error:
        return []
    return [dict(r) for r in rows]


def grace_map_for_server(server):
    """name -> grace row for keys in moved-grace on this server's
    BACKEND (sibling entries of a shared backend see the same old
    key, so they must all show the Moved state)."""
    db = get_db()
    rows = active_grace_rows(db)
    if not rows:
        return {}
    bk = backend_key(server)
    entries = {}
    for r in db.execute(
            "SELECT id, type, base_url, panel_path FROM servers"):
        entries[r["id"]] = backend_key(dict(r))
    out = {}
    for row in rows:
        if entries.get(row["from_server_id"]) == bk:
            out.setdefault(row["key_name"], row)
    return out


def grace_backend_names(db=None):
    """(backend_key, name) set of every pending grace key — the
    overview scan excludes these from totals, lists, check keys,
    reminders and sales (the customer counts once, on the target)."""
    db = db or get_db()
    rows = active_grace_rows(db)
    if not rows:
        return set()
    entries = {}
    for r in db.execute(
            "SELECT id, type, base_url, panel_path FROM servers"):
        entries[r["id"]] = backend_key(dict(r))
    out = set()
    for row in rows:
        bk = entries.get(row["from_server_id"])
        if bk is not None:
            out.add((bk, row["key_name"]))
    return out


def key_carried_map(server_id):
    """name -> carried row for one server entry."""
    try:
        rows = get_db().execute(
            "SELECT * FROM key_carried WHERE server_id=?",
            (server_id,)).fetchall()
    except sqlite3.Error:
        return {}
    return {r["name"]: dict(r) for r in rows}


def effective_carried(server_id, name, move_row, carried_map=None):
    """The carried-usage record that drives a key's lifetime
    display: a key_carried row (Marzban Edit rename) wins over
    the latest move's carried columns when it is newer; either
    may be absent. Returns a dict _with_carried understands."""
    crow = (carried_map or {}).get(name)
    if crow and (crow.get("carried_used_bytes")
                 or crow.get("orig_limit_bytes")):
        if not move_row or int(crow.get("updated_at") or 0) >= \
                int(move_row.get("moved_at") or 0):
            return crow
    return move_row


def record_key_carried(server_id, name, carried_used, orig_limit):
    db = get_db()
    db.execute(
        "INSERT INTO key_carried(server_id, name, "
        "carried_used_bytes, orig_limit_bytes, updated_at) "
        "VALUES(?, ?, ?, ?, ?) ON CONFLICT(server_id, name) "
        "DO UPDATE SET carried_used_bytes=excluded.carried_used_bytes, "
        "orig_limit_bytes=excluded.orig_limit_bytes, "
        "updated_at=excluded.updated_at",
        (server_id, name, int(carried_used or 0),
         int(orig_limit or 0), int(time.time())))
    db.commit()


def clear_carried(server_id, name):
    """GB Reset / GB edit: lifetime display starts fresh — clear
    both the move carried columns and any key_carried row."""
    db = get_db()
    try:
        db.execute("DELETE FROM key_carried "
                   "WHERE server_id=? AND name=?",
                   (server_id, name))
    except sqlite3.Error:
        pass
    db.execute(
        "UPDATE panel_moves SET carried_used_bytes=0, "
        "orig_limit_bytes=0 WHERE id=(SELECT id FROM panel_moves "
        "WHERE to_server_id=? AND key_name=? ORDER BY moved_at "
        "DESC, id DESC LIMIT 1)",
        (server_id, name))
    db.commit()


def record_edit_carried(server_id, new_name, rec, gb_changed):
    """v6.2.97 (item 3): persist an Edit's carried-usage outcome
    (the _edit_* annotations panels.py stamps on the result).
    A rename (3X-UI stats orphaned / Marzban recreated) or a GB
    change records lifetime used + intended limit — a GB-only
    edit must NEVER clear the carried record, its intended limit
    simply follows the new GB. Recording on every rename also
    supersedes a stale move-row orig limit when the GB changed
    with zero used. The one clear case: renamed to unlimited
    with zero used — nothing to carry, and a stale move record
    must not resurrect a limit. A time/price-only edit leaves
    the existing record exactly as it was."""
    if not rec or rec.get("_edit_used_preserved") is None:
        return
    if not (rec.get("_edit_renamed") or gb_changed):
        return
    preserved = int(rec.get("_edit_used_preserved") or 0)
    intended = int(rec.get("_edit_intended_limit") or 0)
    if preserved or intended:
        record_key_carried(server_id, new_name, preserved, intended)
    else:
        clear_carried(server_id, new_name)


def gb_change_backend(server_id, name, intended_bytes):
    """v6.2.97 (item 3): a GB-only limit change (the /gb
    endpoints) with a carried record: the backend limit is the
    new intended limit minus carried-before, and the record's
    intended limit follows — the carried used is never cleared
    or handed back twice. Returns (backend_bytes,
    carried_before, had_carried)."""
    prev = effective_carried(
        server_id, name, latest_move_for_server(server_id).get(name),
        key_carried_map(server_id)) or {}
    carried_before = int(prev.get("carried_used_bytes") or 0)
    had = bool(carried_before or prev.get("orig_limit_bytes"))
    backend = max(int(intended_bytes) - carried_before, 1) \
        if intended_bytes else 0
    return backend, carried_before, had


def move_credit_row(db, from_server_id, to_server_id, name,
                    new_name=None):
    """v6.2.96 (item 11): a credit key changed to another server —
    its panel_credits row MOVES to the target (same name, owner,
    months, price, dates), so the CREDIT tile shows the target
    and Paid books the sale on the target. Returns the moved row
    as a dict, or None when the key was not a pending credit."""
    row = db.execute(
        "SELECT * FROM panel_credits WHERE server_id=? AND name=?",
        (from_server_id, name)).fetchone()
    if not row:
        return None
    row = dict(row)
    db.execute("DELETE FROM panel_credits "
               "WHERE server_id=? AND name=?",
               (from_server_id, name))
    db.execute(
        "INSERT INTO panel_credits(server_id, name, owner, months, "
        "gb, price_ks, protocol, created_at, created_by) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(server_id, name) DO UPDATE SET "
        "owner=excluded.owner, months=excluded.months, "
        "gb=excluded.gb, price_ks=excluded.price_ks, "
        "protocol=excluded.protocol, "
        "created_at=excluded.created_at, "
        "created_by=excluded.created_by",
        (to_server_id, new_name or name, row["owner"], row["months"],
         row["gb"], row["price_ks"], row["protocol"],
         row["created_at"], row["created_by"]))
    db.commit()
    row["server_id"] = to_server_id
    if new_name:
        row["name"] = new_name
    return row


_GRACE_CLEANUP_LOCK = threading.Lock()
_GRACE_CLEANUP_LAST = [0]


def _cleanup_moved_grace(now=None, server_id=None, limit=5):
    """v6.2.96: delete moved old keys whose 24h grace has run out.
    Opportunistic (dashboard / overview / clients / move loads) —
    no cron dependency. Each due row: re-read the live key, verify
    it is still the SAME key (password/UUID fingerprint), delete
    it from the backend, drop its panel_keys grace row WITHOUT
    touching any sale (the sale lives under the target when bought
    + changed same day, else on its original day/server), audit.
    A down backend leaves the row pending for the next load; a
    key already gone, or a different key reusing the name, is
    never deleted. v6.2.98: every path that ends a grace row
    stamps grace_done=1 + deleted_at (and the move record's
    old_deleted_at) instead of deleting the row. Returns
    deleted names."""
    now = int(now or time.time())
    db = get_db()
    try:
        if server_id is not None:
            rows = db.execute(
                "SELECT * FROM moved_grace WHERE grace_done=0 "
                "AND delete_at<=? AND from_server_id=? "
                "ORDER BY delete_at ASC LIMIT ?",
                (now, server_id, int(limit))).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM moved_grace WHERE grace_done=0 "
                "AND delete_at<=? ORDER BY delete_at ASC LIMIT ?",
                (now, int(limit))).fetchall()
    except sqlite3.Error:
        return []
    deleted = []
    for r in rows:
        row = dict(r)
        srv = get_server(row["from_server_id"])
        if not srv:
            # Origin entry deleted — the old key is gone with it.
            _record_grace_old_deleted(db, row, now)
            db.commit()
            continue
        try:
            client = make_client(srv)
            if srv["type"] == "xui":
                cur = client.get_merged_client(row["key_name"])
            else:
                cur = client.get_user(row["key_name"])
        except Exception:  # noqa: BLE001 - backend down: retry later
            continue
        if not cur:
            # Already gone (deleted by hand / outside the panel):
            # stamp the discovery time as the deletion time.
            _record_grace_old_deleted(db, row, now)
            db.execute("DELETE FROM panel_keys WHERE server_id=? "
                       "AND name=? AND source='moved_grace'",
                       (row["from_server_id"], row["key_name"]))
            db.execute("DELETE FROM key_carried WHERE server_id=? "
                       "AND name=?",
                       (row["from_server_id"], row["key_name"]))
            db.commit()
            continue
        fp = grace_fingerprint(cur.get("password"),
                               cur.get("uuid"))
        if row.get("key_fingerprint") and \
                fp != row["key_fingerprint"]:
            # A different key reused the name (swap / recreate) —
            # it is not the moved old key; never delete it. The
            # old key itself is gone, so stamp its deletion.
            _record_grace_old_deleted(db, row, now)
            db.commit()
            _audit("key_moved_grace_skipped",
                   "Moved old key %s on %s is no longer the same "
                   "key — grace delete skipped"
                   % (row["key_name"], srv["name"]),
                   target=row["key_name"],
                   server_id=row["from_server_id"],
                   username="panel")
            continue
        try:
            if srv["type"] == "xui":
                client.delete_merged_client(row["key_name"])
            else:
                client.delete_user(row["key_name"])
        except Exception:  # noqa: BLE001 - retry on next load
            continue
        _record_grace_old_deleted(db, row, now)
        db.execute("DELETE FROM panel_keys WHERE server_id=? "
                   "AND name=? AND source='moved_grace'",
                   (row["from_server_id"], row["key_name"]))
        db.execute("DELETE FROM key_carried WHERE server_id=? "
                   "AND name=?",
                   (row["from_server_id"], row["key_name"]))
        db.commit()
        _audit("key_moved_grace_deleted",
               "Moved old key %s deleted from %s after 24h grace "
               "(now on %s)" % (row["key_name"], srv["name"],
                                row.get("to_country") or ""),
               target=row["key_name"],
               server_id=row["from_server_id"], username="panel")
        HEALTH_CACHE.pop(row["from_server_id"], None)
        deleted.append(row["key_name"])
    if deleted:
        invalidate_overview()
    return deleted


# v6.3.36: one-time repair of grace keys capped under the old
# max(20 GiB, lifetime used) rule (moved before the fix). Each
# still-active grace key gets its limit reopened by +20 GB
# (new intended = max(stored intended, lifetime used now)
# + 20 GiB) exactly once — grace_cap_repair marks the row, so
# retries after a down backend never grant +20 twice, and keys
# moved after the cutoff (already capped correctly) are never
# touched.
GRACE_CAP_FIX_CUTOFF = 1797617597  # 2026-12-19 00:53 Yangon


def repair_grace_caps(now=None):
    """Reopen pre-fix grace keys by +20 GB. Returns repaired
    names. Runs in the grace background round; a down backend
    leaves the row unmarked for the next round."""
    now = int(now or time.time())
    db = get_db()
    try:
        db.execute(
            "CREATE TABLE IF NOT EXISTS grace_cap_repair ("
            "grace_id INTEGER PRIMARY KEY, "
            "repaired_at INTEGER NOT NULL DEFAULT 0, "
            "new_limit_bytes INTEGER NOT NULL DEFAULT 0)")
        rows = db.execute(
            "SELECT g.* FROM moved_grace g WHERE g.grace_done=0 "
            "AND g.moved_at<? AND g.delete_at>? AND NOT EXISTS ("
            "SELECT 1 FROM grace_cap_repair r "
            "WHERE r.grace_id=g.id) ORDER BY g.id ASC",
            (GRACE_CAP_FIX_CUTOFF, now)).fetchall()
        db.commit()
    except sqlite3.Error:
        return []
    repaired = []
    for r in rows:
        row = dict(r)
        srv = get_server(row["from_server_id"])
        if not srv:
            db.execute(
                "INSERT OR IGNORE INTO grace_cap_repair"
                "(grace_id, repaired_at) VALUES(?, ?)",
                (row["id"], now))
            db.commit()
            continue
        try:
            client = make_client(srv)
            if srv["type"] == "xui":
                cur = client.get_merged_client(row["key_name"])
            else:
                cur = client.get_user(row["key_name"])
        except Exception:  # noqa: BLE001 - backend down: retry
            continue
        if not cur:
            db.execute(
                "INSERT OR IGNORE INTO grace_cap_repair"
                "(grace_id, repaired_at) VALUES(?, ?)",
                (row["id"], now))
            db.commit()
            continue
        fp = grace_fingerprint(cur.get("password"),
                               cur.get("uuid"))
        if row.get("key_fingerprint") and \
                fp != row["key_fingerprint"]:
            # A different key reused the name — never touch it.
            db.execute(
                "INSERT OR IGNORE INTO grace_cap_repair"
                "(grace_id, repaired_at) VALUES(?, ?)",
                (row["id"], now))
            db.commit()
            continue
        carried = key_carried_map(
            row["from_server_id"]).get(row["key_name"]) or {}
        carried_before = int(
            carried.get("carried_used_bytes") or 0)
        stored_intended = int(
            carried.get("orig_limit_bytes") or 0)
        lifetime_now = carried_before + int(cur.get("used") or 0)
        new_intended = max(stored_intended, lifetime_now) \
            + GRACE_CAP_BYTES
        backend = max(new_intended - carried_before, 1)
        try:
            if srv["type"] == "xui":
                client.set_gb_merged_client(
                    row["key_name"], backend)
                got = client.get_merged_client(row["key_name"])
                if got and not got.get("enable") and \
                        int(got.get("expiry") or 0) > now:
                    # 3X-UI disabled it when the old cap was hit;
                    # raising totalGB alone does not re-enable.
                    client.toggle_merged_client(
                        row["key_name"], True)
                    got = client.get_merged_client(
                        row["key_name"])
            else:
                client.set_gb_user(row["key_name"], backend)
                got = client.get_user(row["key_name"])
                if got and not got.get("enable") and \
                        int(got.get("expiry") or 0) > now:
                    # Marzban left it limited/disabled after the
                    # raise — reopen it for the rest of grace.
                    client.update_user(row["key_name"],
                                       status="active")
                    got = client.get_user(row["key_name"])
        except Exception:  # noqa: BLE001 - retry next round
            continue
        if not got or int(got.get("limit") or 0) < backend \
                or not got.get("enable"):
            continue  # not proven reopened — retry, no marker
        record_key_carried(row["from_server_id"],
                           row["key_name"], carried_before,
                           new_intended)
        db.execute(
            "INSERT OR IGNORE INTO grace_cap_repair"
            "(grace_id, repaired_at, new_limit_bytes) "
            "VALUES(?, ?, ?)",
            (row["id"], now, new_intended))
        db.commit()
        _audit("key_moved_grace_cap_repaired",
               "Grace key %s on %s reopened +20GB: limit now "
               "%.1f GB for its remaining grace"
               % (row["key_name"], srv["name"],
                  new_intended / 1073741824.0),
               target=row["key_name"],
               server_id=row["from_server_id"],
               username="panel")
        repaired.append(row["key_name"])
    if repaired:
        invalidate_overview()
    return repaired


def _maybe_cleanup_moved_grace_async():
    """Fire the grace cleanup in a daemon thread (dashboard /
    overview loads must not stall on a slow backend), throttled
    to one run a minute per worker and only when a row is due."""
    now = int(time.time())
    if now - _GRACE_CLEANUP_LAST[0] < 60:
        return
    try:
        due = get_db().execute(
            "SELECT 1 FROM moved_grace WHERE grace_done=0 "
            "AND delete_at<=? LIMIT 1", (now,)).fetchone()
    except Exception:  # noqa: BLE001
        return
    if not due:
        _GRACE_CLEANUP_LAST[0] = now
        return
    if not _GRACE_CLEANUP_LOCK.acquire(blocking=False):
        return
    _GRACE_CLEANUP_LAST[0] = now

    def _run():
        try:
            with app.app_context():
                _cleanup_moved_grace()
        except Exception:  # noqa: BLE001
            pass
        finally:
            _GRACE_CLEANUP_LOCK.release()

    threading.Thread(target=_run, daemon=True).start()


# ---------------------------------------------------------------- v6.2.97 (item 7): grace expiry thread
# The moved old key must die at 24h even if NOBODY opens the
# panel. One daemon thread per worker loops every ~60s; an flock
# on a lock file beside the DB elects ONE worker per round to run
# the cleanup (gunicorn runs 4 workers; the opportunistic cleanup
# above stays as the in-request fast path). If the lock holder
# dies, another worker wins the next round — the lock is taken
# per round, never held for the process lifetime. A down backend
# leaves its grace row pending (see _cleanup_moved_grace) and the
# next round retries; the thread itself never crashes the app.
GRACE_THREAD_INTERVAL = 60
_GRACE_THREAD_STARTED = [False]
_GRACE_THREAD_LOCK = threading.Lock()


def _grace_cleanup_round():
    """One background grace-cleanup round. Returns the deleted
    names, or None when another worker holds this round's flock.
    Drains in batches of 50 (cap 20 batches) so a backlog after
    downtime clears in one round; a round that deletes nothing
    (every due backend down) stops at once and retries next
    round. Runs inside an app context (get_db / audit)."""
    import fcntl
    lock_path = DB_PATH + ".grace.lock"
    try:
        fh = open(lock_path, "a+")
    except OSError:
        fh = None
    if fh is not None:
        try:
            fcntl.flock(fh.fileno(),
                        fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return None  # another worker owns this round
    try:
        deleted = []
        with app.app_context():
            try:
                repair_grace_caps()
            except Exception:  # noqa: BLE001 - retry next round
                pass
            for _ in range(20):
                batch = _cleanup_moved_grace(limit=50)
                deleted.extend(batch)
                if len(batch) < 50:
                    break
        return deleted
    finally:
        if fh is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()


def _grace_cleanup_loop():
    # First round after one interval: a just-started worker must
    # not race the opportunistic cleanup on the first page load,
    # and short-lived test processes exit before touching a
    # backend. Overdue rows still die within ~60s of startup.
    while True:
        time.sleep(GRACE_THREAD_INTERVAL)
        try:
            _grace_cleanup_round()
        except Exception:  # noqa: BLE001 - retry next round
            pass


def start_grace_cleanup_thread():
    """Start the grace-expiry daemon once per process (reloader /
    double-import safe). KHP_DISABLE_GRACE_THREAD=1 opts out
    (tests). Returns True when this call started it."""
    if os.environ.get("KHP_DISABLE_GRACE_THREAD") == "1":
        return False
    with _GRACE_THREAD_LOCK:
        if _GRACE_THREAD_STARTED[0]:
            return False
        _GRACE_THREAD_STARTED[0] = True
    threading.Thread(target=_grace_cleanup_loop, daemon=True,
                     name="moved-grace-cleanup").start()
    return True


def _move_row_public(r, display_names, server_names=None):
    """One panel_moves row as the /api/moves JSON row: the key name,
    the short arrow (country codes), the EXACT origin/target server
    display names (v6.2.98: from_server/to_server, recorded at move
    time, falling back to the current server row's name), who moved
    it, and where it lives now (server_id/to_server_id + full key
    name, so a tap jumps straight to the key). moved_at is epoch
    seconds; old_deleted_at is when the old key was deleted (epoch,
    null while it is still in grace / unknown)."""
    server_names = server_names or {}
    return {"name": r["key_name"],
            "key": r["key_name"],
            "server_id": r["to_server_id"],
            "to_server_id": r["to_server_id"],
            "from_server_id": r.get("from_server_id"),
            "from_country": (r["from_country"] or "").upper(),
            "to_country": (r["to_country"] or "").upper(),
            "from_server": (r.get("from_server_name")
                            or server_names.get(
                                r.get("from_server_id")) or ""),
            "to_server": (r.get("to_server_name")
                          or server_names.get(r["to_server_id"])
                          or ""),
            "moved_by": r["moved_by"] or "",
            "moved_by_display":
                display_names.get(r["moved_by"] or "",
                                  r["moved_by"] or ""),
            "moved_at": int(r["moved_at"]),
            "old_deleted_at": (int(r["old_deleted_at"])
                               if r.get("old_deleted_at") else None),
            "date": datetime.fromtimestamp(r["moved_at"], MM).date()
                    .isoformat()}


def _moves_day_payload(rows, day):
    """One day of moves: newest first, rows capped at 200 (the
    total stays true) — the same shape as sold_payload, so the
    frontend's day navigation works exactly like the sold boxes."""
    ordered = sorted(rows, key=lambda b: (-b["moved_at"], b["key"]))
    return {"date": day.isoformat(),
            "rows": ordered[:200],
            "total": len(ordered)}


def _moves_history_payload(all_rows, today):
    """Last-30-days buckets (Yangon dates, newest first) + the
    30-day total — the moved boxes' ‹ › navigation. Days with no
    moves are left out (the arrows clamp to the 30-day window, and
    a day with no moves renders its empty state)."""
    by_date = {}
    for r in all_rows:
        d = datetime.fromtimestamp(r["moved_at"], MM).date()
        if d > today or (today - d).days > 29:
            continue
        by_date.setdefault(d, []).append(r)
    days = []
    total30 = 0
    for d in sorted(by_date, reverse=True):
        p = _moves_day_payload(by_date[d], d)
        days.append(p)
        total30 += p["total"]
    return {"days": days, "total30": total30}


def panel_add_owners():
    """v6.2.14: name -> {server_ids} with a panel_keys 'add' row.

    One query for the whole overview scan. A name this panel created
    on one entry of a SHARED backend (TH-XI / SBH-TH / WWW-TH / X-TH
    are one Marzban instance) must count as a sale ONLY for that
    entry's owner — Hoddify rule, each seller's own record. Without
    this, SBH selling a TH key through the panel counted for
    admin/WWW/X too, because all four entries read the same Marzban
    user with the same created_at.
    """
    owners = {}
    for r in get_db().execute(
            "SELECT name, server_id FROM panel_keys WHERE source='add'"):
        owners.setdefault(r["name"], set()).add(r["server_id"])
    return owners


def panel_issuers(source="add"):
    """v6.2.53 (item 3): (server_id, name) -> the panel username that
    ISSUED the key (source='add': Add / Edit / Paid) or MOVED it
    (source='move': the issuer rode along to the destination row).
    Only rows with a recorded issuer — '' means recorded before
    v6.2.53, when there was no issuer column. A panel-recorded key's
    sale belongs ONLY to its issuer: the tag rule and the
    untagged-shared rule must never override it. Universal scope:
    admin issues = admin's, any reseller issues = theirs."""
    issuers = {}
    for r in get_db().execute(
            "SELECT server_id, name, issuer FROM panel_keys "
            "WHERE source=? AND issuer != ''", (source,)):
        issuers[(r["server_id"], r["name"])] = r["issuer"]
    return issuers


def issuer_for_backend(name, backend_ids, issuers):
    """v6.2.53 (item 3): the recorded issuer of `name` on ONE shared
    backend (the entry ids it was issued/edited on), or None. A name
    issued on two entries of the same backend keeps the FIRST
    recorded issuer — the scan's _sold_tagged_seen dedupe counts it
    once per backend either way."""
    if not backend_ids or not name:
        return None
    for sid in backend_ids:
        _iss = issuers.get((sid, name))
        if _iss:
            return _iss
    return None


def panel_credit_owners(db=None):
    """v6.2.51 (item 3): name -> {server_ids} with a PENDING panel
    credit — the mirror of panel_add_owners for credit keys. Source
    of truth is panel_credits (the pending-debt table), NOT
    panel_keys source='credit': the two are created together, but
    after a Key Change the panel_keys row becomes source='move'
    while the debt is RE-RECORDED on the target server — so a
    moved credit key is still a pending credit, and panel_credits
    is the only place that knows it. The panel_created credit leak
    on shared backends: panel_add_owners is source='add' ONLY, and
    credit_names() is per-entry only, so a credit key created on
    one TH-XI entry was counted as a sale on the OTHER entries
    (booked under admin by the untagged-shared rule) — in BOTH
    the credit card AND today's sales. This map closes it."""
    db = db or get_db()
    owners = {}
    for r in db.execute("SELECT name, server_id FROM panel_credits"):
        owners.setdefault(r["name"], set()).add(r["server_id"])
    return owners


def credit_sids_on_backend(name, backend_ids, credit_owners):
    """v6.2.51 (item 3): the server ids where `name` is a pending
    panel credit, restricted to one shared backend. [] means the
    name is no credit on this backend — it may still be a credit
    on an UNRELATED backend, which must never block a sale here."""
    if not backend_ids or not name:
        return []
    return [sid for sid in credit_owners.get(name, ())
            if sid in backend_ids]


def panel_nonsale_owners(db=None):
    """v6.2.67 (item 3): name -> {server_ids} with a NON-STAMP
    panel_keys row (source='move', 'credit' or 'swap') — the mirror
    of panel_add_owners for every panel record that is NOT a fresh
    panel sale. A name this panel moved / credited / swapped on one
    entry of a SHARED backend must never stage as a new native sale
    on a SIBLING entry's bare stamp (the Dec 10 move-phantom leak:
    WarWarKhaing moved onto server 65 by www93, then staged as an
    ADMIN 1M sale on server 64 from its bare stamp). One query for
    the whole overview scan."""
    db = db or get_db()
    owners = {}
    for r in db.execute(
            "SELECT name, server_id FROM panel_keys WHERE "
            "source IN ('move', 'credit', 'swap', 'moved_grace')"):
        owners.setdefault(r["name"], set()).add(r["server_id"])
    return owners


def nonsale_sids_on_backend(name, backend_ids, nonsale_owners):
    """v6.2.67 (item 3): the server ids where `name` has a non-stamp
    panel_keys row (move / credit / swap), restricted to one shared
    backend. [] means the panel holds no such record for this name
    on this backend — it may still hold one on an UNRELATED backend,
    which must never block a sale here. The mirror of
    credit_sids_on_backend."""
    if not backend_ids or not name:
        return []
    return [sid for sid in nonsale_owners.get(name, ())
            if sid in backend_ids]


def panel_row_owners(db=None):
    """v6.2.67 (item 4, refined): name -> {server_ids} with ANY
    panel_keys row (any source — 'add', 'move', 'credit', 'swap',
    'stamp'). The no-guess rule's test: on a shared backend, an
    untagged key with NO recorded issuer stages as admin ONLY when
    the panel holds NO row for it on ANY entry of the backend
    (pure native — the Dec 4 rule, untagged = KHP's). Any row at
    all means the panel touched it but cannot prove it is the
    admin's, so it stages NOTHING. One query for the whole
    overview scan."""
    db = db or get_db()
    owners = {}
    for r in db.execute("SELECT name, server_id FROM panel_keys"):
        owners.setdefault(r["name"], set()).add(r["server_id"])
    return owners


def row_sids_on_backend(name, backend_ids, row_owners):
    """v6.2.67 (item 4, refined): the server ids where `name` has
    ANY panel_keys row, restricted to one shared backend. [] means
    the panel holds no record for this name on this backend — a
    pure-native key. The mirror of credit_sids_on_backend."""
    if not backend_ids or not name:
        return []
    return [sid for sid in row_owners.get(name, ())
            if sid in backend_ids]


# v6.2.75: sellers who ALWAYS tag their native keys (SBH anywhere,
# WWW prefix / ထိW suffix, X- prefix / TH-XI end suffix). On a
# shared backend with no admin entry, an untagged native key can
# only belong to a NON-tagging owner — the user's 2026-12-11 rule
# for MK's server 51 (MK + WWW share the backend; WWW tags, so
# untagged = MK's). Admin is NOT in this set: admin's untagged
# native keys are clear only on admin's own single-owner servers.
TAGGING_OWNERS = frozenset(("sbh04", "www93", "xxx09"))

# v6.2.75: the Dec 10 Khin trio — ordered out of EVERY list
# (2026-12-10 23:27 + reaffirmed 2026-12-11). They must never be
# staged, and never resurrected into the unassigned list either.
KHIN_TRIO = frozenset(("10-1-2027-Khin", "10-1-2027-Khin1",
                       "10-1-2027-WaiPhyoNaung"))

# v6.2.86: @KHP77777 is the admin's own TEST reseller (user
# 2026-12-12 16:13: "သူ့ကီးတွေစမ်းရင် ဘယ်အရောင်းစာရင်းမှ
# မထည့်နဲ့" + "KHP ငါ့မူရင်းစာရင်းနဲ့ လာမရောနဲ့"). Keys he
# issues work normally and stay visible, but they are NEVER a
# sale in ANY list — not his own, never admin's. Enforced at
# every staging funnel: note_key_created forces dont_count,
# the scan skips his bucket, _stage_sale_today and
# stage_and_freeze_sold refuse his rows, the stage repair dooms
# them, and a one-time cleanup clears any pre-v6.2.86 rows.
TEST_RESELLER = "khp77777"


def sale_bucket_owner(issuer, tag_owner, entry_owner,
                      backend_owners, has_nonstamp_record=False,
                      sales_owner=None):
    """v6.2.75 HARD RULE (user 2026-12-11 14:41-14:50): whose sale
    is this — or None = genuinely uncertain, ask the admin (the
    unassigned list), never guess. Order: (1) recorded issuer
    wins unconditionally; (2) name tag wins; (3) v6.2.76 SALES-
    RECORD PROOF: a sold_ledger / sold_stage row for this name on
    an entry of the same backend proves that row's owner (the
    Dec 10 native Telegram sales on TH157-OUTLINE have no
    panel_keys row at all, but their frozen ledger rows prove
    admin — v6.2.75 hid them from every entry list as
    "uncertain"). sales_owner is that proven owner, '' when the
    records CONFLICT (rows under two owners — uncertain, ask,
    never guess), or None when there is no record. Tag stays
    above proof: a tagged key buckets to its tag owner even if
    an old record names someone else (no live case; the tag is
    on the key itself). (4) untagged native:
    a backend with ONE owner belongs to that owner (admin's own
    12 servers -> admin; a reseller's own server -> that
    reseller, NEVER admin); a shared backend WITH an admin entry
    is uncertain (admin is only one of several sellers there —
    "never dump everything into my list"); a shared backend with
    NO admin entry: exactly one non-tagging owner -> that owner
    (MK/WWW backend -> mk10, his explicit server-51 rule), zero
    or several -> uncertain. A non-stamp panel record (add / move
    / credit / swap) with no issuer on a SHARED backend is a
    conflicting signal — the panel touched it and lost the proof
    — so it is uncertain even where the untagged rule would be
    clear (v6.2.67 no-guess, preserved), UNLESS sales-record
    proof (3) decides it first. A bare stamp is only a
    first-sight observation, not a record, so stamp-only native
    keys follow the untagged rule. entry_owner is the scanned
    entry's owner (the single-owner fallback); backend_owners is
    every owner with an entry on the backend."""
    if issuer is not None:
        return issuer
    if tag_owner is not None:
        return tag_owner
    if sales_owner is not None:
        # '' = conflicting sales records -> uncertain (ask).
        return sales_owner or None
    owners = set(backend_owners or ())
    if len(owners) == 1:
        # The backend's ONE real owner (v6.2.82: the scanned
        # entry may be a khp77777 test clone of that owner's
        # entry — the key still belongs to the real owner,
        # never to the clone's owner).
        return next(iter(owners))
    if not owners:
        return entry_owner
    if has_nonstamp_record:
        return None
    if "admin" in owners:
        return None
    nontagging = owners - TAGGING_OWNERS
    if len(nontagging) == 1:
        return next(iter(nontagging))
    return None


def shared_backend_sale_owner(issuer, tag_owner, has_panel_record,
                              entry_owner="admin",
                              backend_owners=None):
    """Back-compat wrapper (v6.2.67 name). v6.2.75 semantics: see
    sale_bucket_owner. Callers that pass only the old three
    arguments get the uncertain answer (None) for an untagged
    shared-backend key instead of the old admin dump."""
    if backend_owners is None:
        # Old three-argument call: shared backend, owners
        # unknown — uncertain, never the old admin dump.
        if issuer is not None:
            return issuer
        return tag_owner
    return sale_bucket_owner(issuer, tag_owner, entry_owner,
                             backend_owners,
                             has_nonstamp_record=has_panel_record)


def _backend_key_str(bk):
    return "%s|%s|%s" % (bk[0], bk[1] or "", bk[2] or "")


def sales_record_proof_map(db=None):
    """v6.2.76: (backend_key_str, name) -> [(owner, sale_date)]
    from sold_ledger + sold_stage — the sales-record ownership
    proof (see sale_bucket_owner step 3). A row proves its owner
    only on entries of the SAME backend it was booked on: the
    same name on an unrelated backend is a different key and
    proves nothing there. Rows on a deleted server (backend
    unknown) prove nothing. The Khin trio never proves anything
    (ordered out of every list — a stray row must not resurrect
    them). One pass over both tables for the whole scan."""
    db = db or get_db()
    sid_backend = {}
    for r in db.execute(
            "SELECT id, type, base_url, panel_path FROM servers"):
        sid_backend[r[0]] = _backend_key_str(backend_key(dict(r)))
    proof = {}
    for tbl in ("sold_ledger", "sold_stage"):
        for r in db.execute(
                "SELECT owner, server_id, name, sale_date FROM "
                + tbl):
            if r[2] in KHIN_TRIO:
                continue
            bk = sid_backend.get(r[1])
            if bk is None:
                continue
            proof.setdefault((bk, r[2]), []).append((r[0], r[3]))
    return proof


def credit_owner_map(db=None):
    """v6.2.76: (backend_key_str, name) -> pending-credit owner.
    A panel credit KNOWS its owner (panel_credits.owner) even
    when the panel_keys issuer was lost — that is recorded-
    issuer-grade proof for list bucketing, so a pending credit
    on a shared backend shows in its owner's list instead of
    vanishing as uncertain."""
    db = db or get_db()
    sid_backend = {}
    for r in db.execute(
            "SELECT id, type, base_url, panel_path FROM servers"):
        sid_backend[r[0]] = _backend_key_str(backend_key(dict(r)))
    out = {}
    for r in db.execute(
            "SELECT server_id, name, owner FROM panel_credits"):
        bk = sid_backend.get(r[0])
        if bk is not None and r[2]:
            out.setdefault((bk, r[1]), r[2])
    return out


def proof_owner(entries, exclude_date=None):
    """Resolve sales-record proof entries [(owner, sale_date)] to
    the proven owner, '' when records under two owners conflict
    (uncertain — ask), or None when there is no proof.
    exclude_date drops rows of that sale_date — clean_misattri-
    buted_stage_rows passes the staged row's own date so a row
    can never prove ITSELF (today's stage row is the thing being
    judged; an older ledger/stage row is real proof)."""
    owners = {o for o, d in (entries or ())
              if exclude_date is None or d != exclude_date}
    if not owners:
        return None
    if len(owners) > 1:
        return ""
    return next(iter(owners))


def proof_latest_date(entries):
    """Latest sale_date among proof entries (ISO string), or ''
    when there are none. The scan compares it with the key's
    creation date: proof OLDER than the sighting means the sale
    is already booked — the sighting must not stage a second
    sale for the same old key."""
    dates = [d for _o, d in (entries or ()) if d]
    return max(dates) if dates else ""



def _unassigned_cutoff(db):
    row = db.execute(
        "SELECT value FROM meta WHERE "
        "key='unassigned_since_v6275'").fetchone()
    try:
        return int(row[0]) if row else 0
    except (TypeError, ValueError):
        return 0


_UNASSIGNED_ENSURED = set()


def unassigned_state_map(db=None):
    """{(backend_key_str, name): (status, assigned_owner)} for
    every unassigned_sales row — the scan reads it once so an
    assigned key buckets to its chosen owner and a pending key
    is never staged for anybody."""
    db = db or get_db()
    if DB_PATH not in _UNASSIGNED_ENSURED:
        _ensure_unassigned_sales(db)
        _UNASSIGNED_ENSURED.add(DB_PATH)
    return {(r[0], r[1]): (r[2], r[3]) for r in db.execute(
        "SELECT backend_key, name, status, assigned_owner "
        "FROM unassigned_sales")}


def record_unassigned_sale(db, bk, row, reason, first_seen_ts=0,
                           backfill=False):
    """Persist one uncertain sale candidate for the admin to
    assign. row carries server_id / key / months / country /
    server / created_at / protocol / gb / price_ks (the sold-row
    shape). Eligibility (first-seen cutoff): the key's creation
    time or its first-sight stamp must be at/after the v6.2.75
    install cutoff — older keys never enter, and the Khin trio
    never enters at any date. Re-scans refresh a PENDING row's
    facts; an assigned/resolved row is never reopened. Does NOT
    commit — the caller owns the transaction. Returns True when
    a pending row stands after the call."""
    name = row.get("key") or row.get("name") or ""
    if not name or name in KHIN_TRIO:
        return False
    # v6.2.77: a LEGACY backend never asks — its keys are
    # all-visible in every entry's list again (user 2026-12-11
    # 16:53), so an uncertain legacy key records nowhere. Only
    # TH157-OUTLINE onward / future servers surface here.
    if is_legacy_backend(bk, db):
        return False
    _ensure_unassigned_sales(db)
    # v6.2.76: a key with sales-record proof on this backend is
    # NOT uncertain — it never enters the unassigned list (the
    # scan buckets it to the proven owner; this guard keeps any
    # other caller honest too). Conflicting records ('' proof)
    # ARE uncertain and still enter, for the admin to decide.
    if proof_owner(sales_record_proof_map(db).get(
            (_backend_key_str(bk), name))):
        return False
    # v6.2.76: a recorded issuer (add/move row) on any entry of
    # this backend is proof too — never unassigned. (KOHEIN_
    # KOHEIN, stamped admin by the one-time correction, is the
    # named case; the guard is general.)
    _bk_sids = [r[0] for r in db.execute(
        "SELECT id, type, base_url, panel_path FROM servers")
        if _backend_key_str(backend_key(dict(r)))
        == _backend_key_str(bk)]
    if _bk_sids:
        _ph = ",".join("?" for _ in _bk_sids)
        if db.execute(
                "SELECT 1 FROM panel_keys WHERE name=? AND "
                "source IN ('add', 'move') AND "
                "COALESCE(issuer, '') != '' AND "
                "server_id IN (%s) LIMIT 1" % _ph,
                (name, *_bk_sids)).fetchone():
            return False
    created = int(row.get("created_at") or 0)
    # v6.2.76 backfill: the one-time pre-existing-uncertain pass
    # bypasses the v6.2.75 first-seen cutoff — old uncertain keys
    # live on a shared backend right now must surface in the ask
    # list instead of staying invisible in every entry list.
    if not backfill and \
            max(created, int(first_seen_ts or 0)) \
            < _unassigned_cutoff(db):
        return False
    now = int(time.time())
    sale_date = datetime.fromtimestamp(created, MM).date() \
        if created else today_mm_date()
    db.execute(
        "INSERT INTO unassigned_sales(backend_key, name, "
        "server_id, sale_date, months, country, server_name, "
        "created_at, protocol, gb, price_ks, reason, status, "
        "first_seen_at, last_seen_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', "
        "?, ?) ON CONFLICT(backend_key, name) DO UPDATE SET "
        "server_id=excluded.server_id, "
        "sale_date=excluded.sale_date, months=excluded.months, "
        "country=excluded.country, "
        "server_name=excluded.server_name, "
        "created_at=excluded.created_at, "
        "protocol=excluded.protocol, gb=excluded.gb, "
        "price_ks=excluded.price_ks, reason=excluded.reason, "
        "last_seen_at=excluded.last_seen_at "
        "WHERE unassigned_sales.status='pending'",
        (_backend_key_str(bk), name, int(row.get("server_id") or 0),
         sale_date.isoformat(), int(row.get("months") or 0),
         row.get("country") or "", row.get("server") or "",
         created, row.get("protocol") or "", row.get("gb"),
         int(row.get("price_ks") or 0), reason or "", now, now))
    got = db.execute(
        "SELECT status FROM unassigned_sales WHERE "
        "backend_key=? AND name=?",
        (_backend_key_str(bk), name)).fetchone()
    return bool(got and got[0] == "pending")


def _book_assigned_sale(db, urow, owner):
    """Book an unassigned row as `owner`'s sale on its first-seen
    date, exactly once (the caller flips the status in the same
    transaction). Today -> sold_stage (the scan re-stages it
    under the assigned owner from then on); a past date ->
    sold_ledger, like the one-time corrections, replacing any
    staged/wrong-owner row for that date+name so it can never
    double-count. The row points at the chosen owner's own entry
    on the backend when one exists (a tap target they can open),
    else the representative entry it was recorded from. Price
    stays as recorded (0 = the UI fills the owner's preset).
    Does NOT commit. Returns 'stage' or 'ledger'."""
    if not (urow["months"] or 0):
        # v6.2.76: a months=0 row is an ownership question, not a
        # sale (personal key with no expiry, Don't-count, swap /
        # move arrival, change/credit-tagged) — assigning it
        # decides the list it shows in, books nothing.
        return "none"
    server_id = urow["server_id"]
    server_name = urow["server_name"]
    country = urow["country"]
    for r in db.execute(
            "SELECT id, type, base_url, panel_path, owner, name, "
            "country FROM servers"):
        if r["owner"] == owner and _backend_key_str(
                backend_key(dict(r))) == urow["backend_key"]:
            server_id = r["id"]
            server_name = r["name"]
            country = r["country"] or country
            break
    vals = (urow["sale_date"], owner, server_id, urow["name"],
            urow["months"], country, server_name,
            urow["created_at"], urow["protocol"], urow["gb"],
            urow["price_ks"])
    if urow["sale_date"] >= today_mm_date().isoformat():
        db.execute(
            "INSERT INTO sold_stage(sale_date, owner, server_id, "
            "name, months, country, server_name, created_at, "
            "protocol, gb, price_ks) VALUES (?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?) ON CONFLICT(sale_date, server_id, "
            "name) DO UPDATE SET owner=excluded.owner, "
            "months=excluded.months, country=excluded.country, "
            "server_name=excluded.server_name, "
            "created_at=excluded.created_at, "
            "protocol=excluded.protocol, gb=excluded.gb, "
            "price_ks=excluded.price_ks", vals)
        return "stage"
    db.execute(
        "DELETE FROM sold_stage WHERE sale_date=? AND name=?",
        (urow["sale_date"], urow["name"]))
    db.execute(
        "DELETE FROM sold_ledger WHERE sale_date=? AND name=? "
        "AND owner != ?", (urow["sale_date"], urow["name"], owner))
    db.execute(
        "INSERT OR IGNORE INTO sold_ledger(sale_date, owner, "
        "server_id, name, months, country, server_name, "
        "created_at, protocol, gb, price_ks) VALUES (?, ?, ?, "
        "?, ?, ?, ?, ?, ?, ?, ?)", vals)
    return "ledger"


def resolve_unassigned_sale(db, bk, name, owner):
    """Auto-resolve: a pending unassigned key gained proof
    (issuer / tag / clear owner / v6.2.76 sales record) — book
    it under the proven owner and close the row. v6.2.76: when
    the sale is ALREADY booked (a sold_stage / sold_ledger row
    for this name on the unassigned row's sale_date exists —
    the sales-record proof itself), close WITHOUT booking a
    second sale. No-op when nothing is pending.
    Does NOT commit."""
    _ensure_unassigned_sales(db)
    urow = db.execute(
        "SELECT * FROM unassigned_sales WHERE backend_key=? "
        "AND name=? AND status='pending'",
        (_backend_key_str(bk), name)).fetchone()
    if not urow:
        return False
    _bk_sids = [r[0] for r in db.execute(
        "SELECT id, type, base_url, panel_path FROM servers")
        if _backend_key_str(backend_key(dict(r)))
        == urow["backend_key"]]
    _booked = None
    if _bk_sids:
        _ph = ",".join("?" for _ in _bk_sids)
        _booked = db.execute(
            "SELECT 1 FROM sold_stage WHERE sale_date=? AND "
            "name=? AND server_id IN (%s) UNION ALL SELECT 1 "
            "FROM sold_ledger WHERE sale_date=? AND name=? AND "
            "server_id IN (%s) LIMIT 1" % (_ph, _ph),
            (urow["sale_date"], name, *_bk_sids,
             urow["sale_date"], name, *_bk_sids)).fetchone()
    if not _booked:
        _book_assigned_sale(db, urow, owner)
    db.execute(
        "UPDATE unassigned_sales SET status='resolved', "
        "assigned_owner=?, assigned_at=? WHERE id=?",
        (owner, int(time.time()), urow["id"]))
    return True


def pending_unassigned_sales(db=None):
    """The admin's unassigned list (oldest first) with the
    one-tap owner choices: every owner with an entry on the
    key's backend, admin first, plus admin when he has no entry
    there. Display names from users; usernames are the values
    the assign endpoint takes."""
    db = db or get_db()
    if DB_PATH not in _UNASSIGNED_ENSURED:
        _ensure_unassigned_sales(db)
        _UNASSIGNED_ENSURED.add(DB_PATH)
    displays = {r[0]: (r[1] or r[0]) for r in db.execute(
        "SELECT username, display_name FROM users")}
    backend_owners = {}
    for r in db.execute(
            "SELECT type, base_url, panel_path, owner "
            "FROM servers"):
        backend_owners.setdefault(
            _backend_key_str(backend_key(dict(r))),
            set()).add(r["owner"])
    rows = []
    for r in db.execute(
            "SELECT * FROM unassigned_sales "
            "WHERE status='pending' ORDER BY created_at, id"):
        owners = set(backend_owners.get(r["backend_key"], ()))
        owners.add("admin")
        ordered = sorted(owners,
                         key=lambda o: (o != "admin", o))
        rows.append({
            "id": r["id"], "name": strip_key_date(r["name"]),
            "key": r["name"], "server_id": r["server_id"],
            "server": r["server_name"], "country": r["country"],
            "months": r["months"], "protocol": r["protocol"],
            "gb": r["gb"], "sale_date": r["sale_date"],
            "created_at": r["created_at"], "reason": r["reason"],
            "owners": [{"username": o,
                        "display": displays.get(o, o)}
                       for o in ordered]})
    return rows

def proven_owner_for_stage(db, server_id, name, sale_date):
    """v6.2.67 (item 5): the username behind the LATEST audit_log
    event (key_created / key_moved / credit_paid) for
    (server_id, name) whose Yangon date IS sale_date — or None.
    The audit log is the proof of who did it when the panel_keys
    issuer was lost (YawYing: credit_paid by www93 on 2026-12-10
    proves her sale is WWW's, never admin's). Day bounds are
    computed in the module-level Yangon tz (MM) and applied in
    the SQL WHERE, so no Python-side date filtering is needed."""
    day_start = int(datetime(sale_date.year, sale_date.month,
                             sale_date.day, tzinfo=MM).timestamp())
    row = db.execute(
        "SELECT username FROM audit_log WHERE server_id=? "
        "AND target=? "
        "AND action IN ('key_created', 'key_moved', 'credit_paid') "
        "AND created_at >= ? AND created_at < ? "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (server_id, name, day_start, day_start + 86400)).fetchone()
    return row["username"] if row else None


def moved_sale_country(move_row, source_country):
    """v6.2.51 (item 5): the country a moved sale is shown under.
    Same-day buy + change: the LAST-changed country (the move's
    destination). Any other day: the ORIGINAL country — past
    frozen days stay final, and a change days later is not a
    new sale in the new country."""
    if move_row.get("to_country") and move_row.get("moved_at") \
            and move_row.get("orig_created_at"):
        buy_day = datetime.fromtimestamp(
            move_row["orig_created_at"], MM).date()
        move_day = datetime.fromtimestamp(
            move_row["moved_at"], MM).date()
        if buy_day == move_day:
            return move_row["to_country"]
    return source_country


def backend_entry_ids():
    """v6.2.14: backend_key -> {server ids} across ALL servers in the
    DB, not just the ones the caller may see. A reseller's overview
    only loads their own servers (list_servers enforces ownership),
    so a visible-only grouping made a shared backend look like a
    single entry — SBH's scan could not see that TH-XI (admin) is
    the same backend, and a key admin sold through the panel counted
    for SBH too. Only ids are exposed here, never passwords.
    """
    groups = {}
    for r in get_db().execute(
            "SELECT id, type, base_url, panel_path FROM servers"):
        groups.setdefault(backend_key(dict(r)), set()).add(r["id"])
    return groups


def khp77777_clone_entry_ids(db=None):
    """v6.2.82: server ids of the khp77777 TEST-CLONE entries
    created by _seed_khp77777_all_servers_v6281 (recorded in
    meta 'khp77777_all_servers_v6281_entries'). Those parallel
    entries exist so @KHP77777 can test as a reseller on every
    admin backend — they must NOT turn admin's own backends
    into shared backends for attribution: v6.2.81 did exactly
    that, and the v6.2.75 hard rule then read untagged native
    keys on admin's own 12 servers (KYan on PRE5S, SawMoeYan
    on PRE2J, Dec 11) as genuinely uncertain and dropped them
    from his sales list. Keys with recorded issuer=khp77777
    are unaffected (issuer wins before backend owners are
    consulted). His v6.2.78 TH157-OUTLINE entry is NOT a
    v6.2.81 clone and is not in the list; TH157 stays shared
    either way. Absent/bad meta -> empty set (no clones known,
    behavior exactly as before). Index-based row access so
    both tuple and sqlite3.Row connections work."""
    db = db or get_db()
    try:
        row = db.execute(
            "SELECT value FROM meta WHERE "
            "key='khp77777_all_servers_v6281_entries'"
        ).fetchone()
    except Exception:  # noqa: BLE001 - no meta table yet
        return set()
    if not row:
        return set()
    try:
        return {int(i) for i in json.loads(row[0] or "[]")}
    except (TypeError, ValueError):
        return set()


def backend_owners_map(db=None):
    """v6.2.75: backend_key -> {owners with an entry on it},
    across ALL servers (same all-entries scope as
    backend_entry_ids — a reseller caller must still see that a
    backend is shared, or the hard rule would read their entry
    as single-owner). v6.2.82: khp77777 test-clone entries do
    not count as a backend owner here (see
    khp77777_clone_entry_ids) — admin's own backends stay
    single-owner admin for attribution, while a key he issues
    still books under khp77777 via its recorded issuer."""
    db = db or get_db()
    clones = khp77777_clone_entry_ids(db)
    groups = {}
    for r in db.execute(
            "SELECT id, type, base_url, panel_path, owner "
            "FROM servers"):
        if r["id"] in clones:
            continue
        groups.setdefault(backend_key(dict(r)), set()).add(r["owner"])
    return groups


# v6.2.77: TH157-OUTLINE's entries are ids 67-70 — the first
# shared backend added under the issuer-sees-own-keys rule
# (2026-12-10). Every backend whose earliest entry predates it
# is a LEGACY backend: it was shared-sold for months with no
# recorded issuers, and re-splitting those old keys by owner
# hid them from every list and flooded the unassigned ask card
# (89 keys, user overwhelmed 2026-12-11 16:53). His rule:
# legacy backends show ALL keys in every entry's server list
# again and never enter the unassigned ask list; issuer-own
# visibility + ask-assign apply ONLY from TH157-OUTLINE onward
# and to servers added in future. Sales attribution is NOT
# changed by this — the v6.2.75/76 hard rules stage exactly as
# before on both classes; only LIST VISIBILITY and the ask
# list differ.
LEGACY_BACKEND_FIRST_NEW_ID = 67


def legacy_backend_key_strs(db=None):
    """v6.2.77: {backend_key_str} of the legacy backends (see
    above). Computed ONCE and stamped in meta
    ('legacy_backends_v6277', JSON list) so the class can never
    flip later: a legacy backend gaining a new entry, or being
    deleted and re-added, stays legacy; a backend first added
    after the stamp (TH157-OUTLINE itself, min entry id 67, and
    every future add, ids > 70) is never in the set, so future
    servers default to the NEW behavior with no code change.
    At stamp time a backend is legacy when its earliest entry
    id is < 67 (predates TH157-OUTLINE). Index-based row access
    so both the raw ensure_schema connection (tuples) and
    get_db() (sqlite3.Row) work. Does NOT commit — the caller's
    transaction does; an unstamped crash simply recomputes the
    same set next time."""
    db = db or get_db()
    row = db.execute(
        "SELECT value FROM meta WHERE "
        "key='legacy_backends_v6277'").fetchone()
    if row:
        try:
            return set(json.loads(row[0] or "[]"))
        except (TypeError, ValueError):
            pass
    earliest = {}
    for r in db.execute(
            "SELECT id, type, base_url, panel_path FROM servers"):
        bk = _backend_key_str(backend_key(
            {"type": r[1], "base_url": r[2],
             "panel_path": r[3] or ""}))
        if bk not in earliest or r[0] < earliest[bk]:
            earliest[bk] = r[0]
    legacy = sorted(bk for bk, first_id in earliest.items()
                    if first_id < LEGACY_BACKEND_FIRST_NEW_ID)
    db.execute(
        "INSERT OR IGNORE INTO meta(key, value) "
        "VALUES('legacy_backends_v6277', ?)",
        (json.dumps(legacy),))
    return set(legacy)


def is_legacy_backend(bk, db=None, legacy_set=None):
    """v6.2.77: is this backend (backend_key tuple) legacy?"""
    if legacy_set is None:
        legacy_set = legacy_backend_key_strs(db)
    return _backend_key_str(bk) in legacy_set


# v6.2.9: buyer-list names strip the date customers see in the
# Customer Name field — AungAung_1_12_2026 -> AungAung,
# 14-12-2026end-EP2m -> EP2m. Names without a date pass through
# untouched; the result is never empty.
_DATE_SUFFIX_RE = re.compile(r"[_\-]+\d{1,2}[_\-]\d{1,2}[_\-]\d{4}(end)?$")
_DATE_PREFIX_RE = re.compile(r"^\d{1,2}[_\-]\d{1,2}[_\-]\d{4}(end)?[_\-]*")


def strip_key_date(name):
    s = _DATE_SUFFIX_RE.sub("", name or "")
    s = _DATE_PREFIX_RE.sub("", s)
    return s or name


_NAME_DATE_RE = re.compile(
    r"(\d{1,2})[_\-.](\d{1,2})[_\-.](\d{4})(?:end)?[)ထိ]*$")
_NAME_DATE_PREFIX_RE = re.compile(
    r"^(\d{1,2})[_\-](\d{1,2})[_\-](\d{4})(?:end)?")


def key_name_date(name):
    """The expiry date written in the key's name (Yangon date), or
    None when the name carries no date. The panel names keys
    <customer>__D_M_YYYY (the expiry date, see expiry_for); older /
    reseller names use -D-M-YYYY, (D.M.YYYY)ထိ or a date-prefix form
    — all of them parse here. A name with no date (a plain customer
    name) returns None, never a guess."""
    s = (name or "").strip()
    m = _NAME_DATE_RE.search(s)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)),
                        int(m.group(1)))
        except ValueError:
            return None
    m = _NAME_DATE_PREFIX_RE.match(s)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)),
                        int(m.group(1)))
        except ValueError:
            return None
    return None


def key_warnings(name, created, expiry, used, limit, protocol, gb,
                 owner, presets=None):
    """v6.2.99: KEYS TO CHECK — catch CUSTOM keys whose GB and
    term do not match the OWNER's own presets (preset keys do
    not err). Standard days: 1M=30, 2M=60, 3M=90, 4M=120,
    5M=150, 6M=180 (months*30). The GB is matched to the
    NEAREST preset tier of the owner+protocol (tie: larger
    tier, so 450GB judges as admin's 400GB tier and 900GB as
    SBH's 1100GB tier); flag when the term is BELOW the
    standard (minus = flag) or ABOVE standard+5 days
    (v6.3.02: plus tolerance widened +3 -> +5, so a 1M key
    at 35d is fine and 36d flags). An exact-tier GB is
    preset-like, so calendar-month lengths (28-31d) never
    flag it: exact tier allows standard-3..standard+5.
    No expiry and no GB limit always flag.
    Term = Yangon calendar-date difference expiry-created;
    unknown creation cannot be judged (no false flag)."""
    issues = []
    if not expiry:
        issues.append("No expiry \u2014 never expires")
    if not limit and not gb:
        issues.append("No GB limit \u2014 unlimited")
    if created and expiry:
        _gb = gb
        if _gb is None and limit:
            _gb = limit / 1073741824.0
        if _gb:
            _proto = protocol if protocol == "vless" else "outline"
            tiers = (presets or get_user_presets(owner)).get(
                _proto, [])
            if tiers:
                _tier = min(
                    tiers,
                    key=lambda t: (abs(t["gb"] - _gb), -t["gb"]))
                _std = int(_tier["months"]) * 30
                _cd = datetime.fromtimestamp(created, MM).date()
                _ed = datetime.fromtimestamp(expiry, MM).date()
                _days = (_ed - _cd).days
                _exact = abs(_tier["gb"] - _gb) < 0.5
                _low = _std - 3 if _exact else _std
                if _days < _low or _days > _std + 5:
                    issues.append(
                        "GB %s / %dd \u2014 std %dd (%dM tier)"
                        % (int(_gb) if float(_gb).is_integer()
                           else round(_gb, 1),
                           _days, _std, int(_tier["months"])))
    return issues


def check_key_issues(name, created, expiry, used, limit, protocol, gb,
                     owner, presets=None):
    """v6.2.99: test/free keys never flag; change keys keep the
    old key's remaining days by design, so GB/term judging
    would misfire — excluded. Every other key is judged by
    key_warnings (custom GB vs term, owner's presets)."""
    if is_test_key(name) or is_free_key(name):
        return []
    if is_change_key(name):
        return []
    return key_warnings(name, created, expiry, used, limit, protocol,
                        gb, owner, presets)


def warnings_owner_for_key(name, entry, issuer=None,
                           backend_owners=None, credit_owner=None):
    """v6.3.01: TRUE owner for KEYS TO CHECK judging + bucketing.

    The entry owner is NOT the key owner on a shared/legacy
    backend (AungKhantKyaw__8_2_2027 on WWW's TH45-OUTLINE
    entry 58: untagged 1500GB/93d = admin's 3M preset exact,
    but judged with WWW presets it read as a 6M tier and
    false-flagged). Order: recorded issuer wins; pending-credit
    owner next (recorded proof); then the TAG RULE — SBH
    anywhere -> sbh04, WWW prefix / W/www suffix -> www93
    (bare trailing w is not a tag), X- prefix -> xxx09;
    untagged on a single-owner backend -> that owner;
    untagged on MK/WWW's shared backend (server 51/66, where
    WWW tags www/ww) -> mk10; untagged on any other shared
    backend -> admin (KHP)."""
    if issuer:
        return issuer
    if credit_owner:
        return credit_owner
    owners = set(backend_owners or ())
    _mk_www = owners == {"mk10", "www93"}
    _tag = tag_owner_for_name(name, th_xi=_is_th_xi_entry(entry))
    if _tag is not None:
        return _tag
    if _mk_www and re.search(r"ww$", name or "", re.IGNORECASE):
        return "www93"
    if len(owners) <= 1:
        if owners:
            return next(iter(owners))
        return (entry or {}).get("owner") or "admin"
    if _mk_www:
        return "mk10"
    return "admin"

def dashboard_list_owner(name, entry, list_owner, issuer=None,
                         backend_owners=None, credit_owner=None):
    """v6.3.03: TRUE owner for the dashboard lists (REMINDER /
    EXPIRING / UNDER 10GB / EXPIRED) — ONE bucket only, no
    legacy all-visible copies (SBH-tag keys were showing in
    WWW's REMINDER on shared SBH-JP-PREMIUM / TH45-OUTLINE).
    _list_key_owner already resolves issuer -> credit -> tag ->
    sales proof -> assigned; only its 'unassigned' (genuinely
    uncertain shared key) falls back to the tag-rule owner
    (untagged shared = admin, MK/WWW backend untagged = mk10).
    The Khin trio stays out of every list. Server-page legacy
    visibility is untouched — this is dashboard lists only."""
    if name in KHIN_TRIO:
        return None
    if list_owner and list_owner != "unassigned":
        return list_owner
    return warnings_owner_for_key(
        name, entry, issuer=issuer,
        backend_owners=backend_owners, credit_owner=credit_owner)


def months_for_duration(created, expiry):
    """Whole months between creation and expiry, rounded half-up on
    days/30 — the panel's custom durations map the way the user counts
    them: 35d -> 1M, 70d -> 2M, 100d -> 3M. 0 = cannot be bucketed."""
    if not created or not expiry or expiry <= created:
        return 0
    days = (expiry - created) / 86400.0
    return max(1, int(days / 30.0 + 0.5))


_TEST_TOKEN_RE = re.compile(r"[^A-Za-z0-9]+")


def is_test_key(name):
    """v6.2.15 (item 2): a test/trial key — excluded from TODAY'S
    SOLD KEY (today box + 30-day history). A TEST/TRIAL segment:
    split the name on non-alphanumerics; a token counts when it
    STARTS with TEST or TRIAL (Nov29-TEST-KEY, NOV28-TEST-SG,
    Test29wwwAMN, TRIAL_KhinHninPhyu). Plain 'test' inside another
    word (Latest) does not count."""
    for tok in _TEST_TOKEN_RE.split(name or ""):
        u = tok.upper()
        if u.startswith("TEST") or u.startswith("TRIAL"):
            return True
    return False


def is_free_key(name):
    """v6.2.51 (item 1): a FREE / group-free / KHP-VPN2 app key —
    a giveaway, never something to fix. Token 'FREE' covers
    FREE-PAGE2-* and FREE-GROUP-*; 'KHP-VPN2' covers the
    KHP-VPN2-* app keys (KHP-VPN2-SG/JP/TH)."""
    if not name:
        return False
    if "KHP-VPN2" in name:
        return True
    for tok in _TEST_TOKEN_RE.split(name):
        if tok.upper() == "FREE":
            return True
    return False


def check_keys_in_scope(name, created, expiry, limit, gb=None):
    """LEGACY (v6.2.99: no longer the KEYS TO CHECK scope —
    see key_warnings). v6.2.51 as corrected 2026-12-08
    ("GB 2000 or exp more than 6 month", reaffirmed 03:09 "or"):
    CHECK KEYS counts manually-issued keys with GB 2000+ OR term
    over 6 months — EITHER side alone is enough. It is NOT a
    both-conditions rule. A key with NEITHER side is a normal key
    and is NOT counted, however broken it looks.
    * Test/free keys are never in scope.
    * GB = totalGB in bytes (>= 2000 x 2^30). `limit` is the
      caller-supplied totalGB in BYTES (from the client record);
      `gb` is the same value as a plain GB NUMBER (from
      _sold_proto_gb: limit // 1 GiB — VLESS rows only, None
      for Outline/Marzban). Either source must reach 2000.
    * Term = expiry minus the key's REAL start: `created` first
      (panel created_at / Marzban native created_at — the true
      issue time). The name date is only a fallback when no real
      creation exists (batch stamps with no creation). NOTE the
      spec's parenthetical "(name date if present, else
      created_at)" is NOT followed literally: panel names carry
      the EXPIRY date (Name__DD_MM_YYYY), so name-date-minus-
      expiry is always ~0 and would empty CHECK KEYS entirely.
      created-first is the only order that keeps a 7M key
      (created Dec, expiring Jul) in scope. Term over 6 months
      is months_for_duration(start, expiry) > 6. If start is
      UNKNOWN the TERM side cannot be judged — the GB side
      alone still decides.
    Returns True when the key is in scope."""
    if is_test_key(name) or is_free_key(name):
        return False
    if limit:
        gb_val = limit / (1024.0 ** 3)
    elif gb:
        gb_val = float(gb)
    else:
        gb_val = None
    gb_big = gb_val is not None and gb_val >= 2000
    term_long = False
    if expiry:
        start = created or 0
        if not start:
            _base, nd = parse_name_date(name)
            if nd:
                start = int(datetime(nd.year, nd.month, nd.day, tzinfo=MM).timestamp())
        if start:
            term_long = months_for_duration(start, expiry) > 6
    return gb_big or term_long


def is_change_key(name):
    """v6.2.50 (item 1): a key CHANGE, never a sale (user ruling
    2026-12-06 ~04:41). The name carries the change tag: *change /
    ကီးချိန်း / "လဲ" — a token (split on non-alphanumerics, like
    is_test_key) ending in "change" covers *change and *viberchange
    alike; ကီးချိန်း and လဲ are matched as substrings (MhenMzt*change,
    KoKoAung*change, NayTun*viberchange, PhuuTharaPhiOo-လဲ-17.1.2027ထိ).
    A plain customer name never matches (no token ends in "change")."""
    n = name or ""
    if "ကီးချိန်း" in n or "လဲ" in n:
        return True
    for tok in _TEST_TOKEN_RE.split(n):
        if tok.lower().endswith("change"):
            return True
    return False


def is_credit_tagged(name):
    """v6.2.50 (item 2): a CREDIT-tagged key name — the money has not
    arrived yet, so it is not a sale until paid (user 2026-12-06
    ~12:07: "Credit တို့ No Paid တို့ np တို့ ဒါအကြွေးကီးပါ"). Tag
    tokens, matched as whole tokens (split on non-alphanumerics,
    case-insensitive), never as substrings: token "credit" (*credit,
    Credit), token "np" (a token exactly "np" — "Nap", "NPS", "snap"
    do not match), token "nopaid", or the adjacent tokens "no" +
    "paid". Panel-created credit keys are excluded separately via
    credit_names() (source='credit'); this covers reseller-created
    keys named in their native 3X-UI/Marzban."""
    toks = [t.lower() for t in _TEST_TOKEN_RE.split(name or "") if t]
    if "credit" in toks or "np" in toks or "nopaid" in toks:
        return True
    for a, b in zip(toks, toks[1:]):
        if a == "no" and b == "paid":
            return True
    return False


def first_seen_map(server_id):
    rows = get_db().execute(
        "SELECT name, first_seen FROM key_first_seen WHERE server_id=?",
        (server_id,)).fetchall()
    return {r["name"]: r["first_seen"] for r in rows}


def ensure_first_seen(server_id, live_names):
    """First-sight stamping for 3X-UI keys this panel did NOT create
    (TG loop / direct panel). The FIRST scan after v6.2.9 seeds every
    live name with first_seen=0 (unknown — never counts as sold today),
    so the migration batch can never flood today's list; names first
    seen after that get first_seen=now. Rows for deleted keys are
    pruned, so a deleted + recreated name is stamped fresh. Marzban
    servers never call this — their users carry a real created_at.
    v6.2.13: two guards. (1) An EMPTY live list seeds/prunes
    nothing — a zero-client answer is far more likely a fetch
    glitch than a server with no keys, and seeding on it sets the
    flag with zero rows; that broken state (flag set, no rows) was
    found live on Nov 30 on 6 servers (KHP-PRE1, SBH-PREMIUM1/2,
    SBH-JP-PREMIUM, WWW-PREMIUM/3), and every later scan then
    stamped ALL their live keys first_seen=now — the second flood
    behind admin 138 / SBH 298 / WWW 121. (2) If the flag is set
    but the server has NO rows at all, re-seed with 0 — that repairs
    the broken state on the next scan. Returns the name ->
    first_seen map for the server."""
    db = get_db()
    meta_key = "soldkey_seeded_%d" % server_id
    seeded = db.execute("SELECT value FROM meta WHERE key=?",
                        (meta_key,)).fetchone()
    now = int(time.time())
    live = set(live_names)
    # v6.2.15 (item 3/5): on a SHARED xui backend several entries scan
    # the same panel — without this, every entry stamps every live
    # name first_seen=now, and other owners' prefixed keys count as
    # this entry's sales (found live 2026-11-30: SBH*/W* keys stamped
    # on xxx09's new ALL-JP2 entry counted for xxx09). A name matching
    # a DIFFERENT reseller's prefix is never stamped here; unprefixed
    # names stay (ambiguous — the panel cannot tell whose they are,
    # same as the v6.2.14 Hoddify limitation) and the admin stamps
    # everything. The prune below also deletes any such wrong-entry
    # rows left by an earlier unfiltered scan, so the fix self-heals.
    try:
        _owner = (get_server(server_id) or {}).get("owner") or "admin"
    except Exception:  # noqa: BLE001
        _owner = "admin"
    if _owner != "admin":
        _resellers = ("xxx09", "sbh04", "www93", "sth28", "mk10",
                      "mt95")
        try:
            _th_xi = _is_th_xi_entry(get_server(server_id) or {})
        except Exception:  # noqa: BLE001
            _th_xi = False
        live = {n for n in live
                if name_matches_owner(n, _owner, th_xi=_th_xi) or not any(
                    name_matches_owner(n, o, th_xi=_th_xi)
                    for o in _resellers
                    if o != _owner)}
    # v6.2.9: first_seen is ONLY for keys this panel did NOT create —
    # panel-created keys are tracked in panel_keys (incl. swaps, which
    # the sold box must never count), so stamping them here would let a
    # swap leak back into today's list through the fallback chain.
    # v6.2.13: only REAL panel rows count as "created here" (source
    # 'add'/'swap') — a first-sight stamp (source='stamp') is just an
    # observation, so a TG/direct-panel key whose server page was
    # opened first still gets its first_seen stamp and counts.
    # v6.2.22 (W2): 'move' joins them — a moved key is panel-created
    # too, and stamping it would let it leak back into the target's
    # sold list through the same fallback (the sold loop ALSO skips
    # move names outright, so this is the second lock on that door).
    panel_names = {r["name"] for r in db.execute(
        "SELECT name FROM panel_keys WHERE server_id=? "
        "AND source IN ('add', 'swap', 'move', 'credit', "
        "'moved_grace')",
        (server_id,)).fetchall()}
    live = {n for n in live if n not in panel_names}
    if not live:
        return {}
    existing = first_seen_map(server_id)
    if not seeded or not existing:
        for n in live:
            db.execute("INSERT OR IGNORE INTO key_first_seen "
                       "(server_id, name, first_seen) VALUES (?, ?, 0)",
                       (server_id, n))
        db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES(?, '1')",
                   (meta_key,))
        db.commit()
        return {n: 0 for n in live}
    for n in live:
        if n not in existing:
            db.execute("INSERT INTO key_first_seen "
                       "(server_id, name, first_seen) VALUES (?, ?, ?)",
                       (server_id, n, now))
    for n in existing:
        if n not in live:
            db.execute("DELETE FROM key_first_seen "
                       "WHERE server_id=? AND name=?", (server_id, n))
    db.commit()
    return first_seen_map(server_id)


def ensure_created_stamps(server_id, live_names):
    """v6.2.10 (item 1): first-sight creation stamps for 3X-UI keys in
    panel_keys, so the server page's Newest sort has a real time for
    every live key — not just keys created through this panel. For
    each live name with no panel_keys row, INSERT created_at=now
    (INSERT OR IGNORE — a panel-created key's true time is never
    overwritten). v6.2.13: stamps carry source='stamp', NEVER 'add' —
    a stamp is an observation for the Newest sort, not a sale; with
    'add' they flooded TODAY'S SOLD KEY (770 phantom sales Nov 30).
    v6.2.64 (items 1+2): (1) the prune below deletes ONLY
    source='stamp' rows — an 'add'/'move'/'credit'/'swap' row (or a
    NULL-source row, which predates the source column and means
    'add') is NEVER deleted on a missed sighting: a stale fetch
    (the 60s inbounds cache, before the api_clients live refresh)
    used to delete the just-written row for a key created seconds
    earlier, and the later re-stamp then orphaned it (issuer='',
    invisible in every entry list on a shared backend). Stamp rows
    for non-live names are still pruned (their purpose for
    renames/deletes). (2) A NEW stamp first looks up audit_log for
    the latest key_created / key_moved event for this (server_id,
    name) and, when found, writes source='add' / 'move' with
    issuer=actor and created_at=audit time instead of a bare stamp
    — the pruned row rebuilds itself with its owner on the next
    fetch. Credit creations audit as key_created too (detail ends
    ' — credit'), so they are excluded — a credit is never an 'add'
    sale until Paid flips the row itself. Names with no audit event
    stay bare 'stamp'. Marzban servers NEVER call this — their users
    carry a real created_at, and a stamp here would override it
    (api_clients prefers the panel value). Called only from
    api_clients, after a successful fetch — the comparator lives
    only on the server page, so the dashboard/search paths need no
    stamps."""
    db = get_db()
    now = int(time.time())
    live = set(live_names)
    existing = {r["name"] for r in db.execute(
        "SELECT name FROM panel_keys WHERE server_id=?",
        (server_id,)).fetchall()}
    new_names = [n for n in live if n not in existing]
    audit = {}
    if new_names:
        # v6.2.64 (item 2): one query for the new names only — the
        # latest panel key_created / key_moved event per name.
        # (The bulk-create audit carries no per-name target, so a
        # bulk-created key keeps a bare stamp — see the docstring.)
        _ph = ",".join("?" for _ in new_names)
        for r in db.execute(
                "SELECT target, action, username, created_at "
                "FROM audit_log WHERE server_id=? AND target IN (" +
                _ph + ") "
                "AND action IN ('key_created', 'key_moved') "
                "AND detail NOT LIKE '% — credit' "
                "ORDER BY created_at DESC, id DESC",
                (server_id, *new_names)).fetchall():
            if r["target"] not in audit:
                audit[r["target"]] = r
    for n in new_names:
        ev = audit.get(n)
        if ev is not None:
            db.execute("INSERT OR IGNORE INTO panel_keys"
                       "(server_id, name, created_at, source, issuer) "
                       "VALUES(?, ?, ?, ?, ?)",
                       (server_id, n, ev["created_at"],
                        "add" if ev["action"] == "key_created"
                        else "move",
                        ev["username"]))
        else:
            db.execute("INSERT OR IGNORE INTO panel_keys"
                       "(server_id, name, created_at, source) "
                       "VALUES(?, ?, ?, 'stamp')", (server_id, n, now))
    for n in existing:
        if n not in live:
            db.execute("DELETE FROM panel_keys "
                       "WHERE server_id=? AND name=? AND source='stamp'",
                       (server_id, n))
    db.commit()


def repair_orphan_issuers(db):
    """v6.2.65 HOTFIX: rewrite of the v6.2.64 (item 4) startup repair
    of orphaned panel_keys rows — bare 'stamp' rows (issuer='')
    whose key the panel itself created or moved, but whose
    'add'/'move' row was pruned on a stale fetch (see
    ensure_created_stamps): the Dec 10 orphans
    KoEeeee__10_1_2027 / KHPDemo77__10_1_2027 (created by www93
    on server 65) and WarWarKhaing(9,1,2027)ထိ (moved by www93
    onto server 65), ~14 more on SBH-JP-PREMIUM, and any others
    on shared servers. WHY REWRITTEN: v6.2.64's repair used
    UPDATE...FROM (needs SQLite >= 3.33) plus a ROW_NUMBER()
    window function, but the live panel VPS (Ubuntu 20.04) has
    system libsqlite3 3.31.1 — the syntax error was swallowed by
    the best-effort try/except, startup continued, version showed
    6.2.64, but the three keys stayed bare 'stamp' rows. This
    version uses ONLY pre-3.33 syntax: one set-based UPDATE with
    correlated scalar subqueries (no UPDATE...FROM, no window
    functions, no RETURNING, no JSON operators, no MATERIALIZED
    CTEs) — verified by inspection, since this dev VM has SQLite
    3.45.1 and "it works here" proves nothing about the live VPS.
    Semantics unchanged: each bare stamp takes source='add' /
    'move' + issuer + created_at from the LATEST audit_log
    key_created / key_moved event for its (server_id, name).
    Rows with no audit event stay bare stamps; non-stamp rows
    are untouched. Idempotent — a second run finds no bare stamps
    with audit events. Best-effort: any failure (e.g. a DB lock)
    is logged and never blocks startup. Takes the caller's DB
    connection — it must NEVER call get_db() itself
    (ensure_schema calls it while holding _SCHEMA_LOCK; get_db()
    would re-enter ensure_schema and deadlock).
    Sales safety (verified in code before writing this): NO read
    path stages a sale merely because a panel_keys row exists —
    sold_created_map() selects source='add' only, and the overview
    scan's live loop dates a key from sold_map / the native
    created_at / key_first_seen, never from panel_keys existence
    (sold_stage is written at mutation time by _stage_sale_today
    and by stage_and_freeze_sold from scan-derived rows; frozen
    sold_ledger days win over live rows). So created_at IS set to
    the audit event time (the true creation time): the sale was
    already staged at creation under its issuer, and the repair
    only re-aligns the scan-derived row with that staged truth
    (same date / owner / server / name — the sold_stage PK
    prevents any double count). v6.2.67 (item 1): a SECOND
    set-based UPDATE, same pre-3.33 correlated-subquery pattern,
    restores bare stamps whose latest audit event is a CREDIT
    creation (action='key_created' AND detail LIKE '% — credit'):
    source='credit' + issuer=creator + created_at=audit time.
    The two event sets are disjoint (credit vs non-credit detail),
    so the credit update runs after the add/move one. A restored
    'credit' row is NOT a sale — sold_created_map() selects
    source='add' only, and the credit_names check excludes it —
    it stays a credit until Paid flips it. The stderr print counts
    both updates."""
    # The latest qualifying audit event for one (server_id, name):
    # key_created / key_moved, non-empty target, non-NULL server,
    # excluding credit creations. Written once as a plain string
    # (NO Python %-formatting anywhere near it — the '% — credit'
    # literal would crash a % operator, exactly how v6.2.64's
    # first landing died).
    _ev_where = (
        "action IN ('key_created', 'key_moved') "
        "AND target != '' AND server_id IS NOT NULL "
        "AND detail NOT LIKE '% — credit' "
        "AND server_id = panel_keys.server_id "
        "AND target = panel_keys.name "
        "ORDER BY created_at DESC, id DESC LIMIT 1")
    _ev_exists = (
        "EXISTS (SELECT 1 FROM audit_log WHERE "
        "action IN ('key_created', 'key_moved') "
        "AND target != '' AND server_id IS NOT NULL "
        "AND detail NOT LIKE '% — credit' "
        "AND server_id = panel_keys.server_id "
        "AND target = panel_keys.name)")
    # v6.2.67 (item 1): the latest CREDIT creation event for one
    # (server_id, name) — same shape as _ev_where above, but the
    # credit set only: action='key_created' AND detail LIKE
    # '% — credit'. Disjoint from the add/move set, so it runs
    # after it on the stamps that are left.
    _ev_credit_where = (
        "action = 'key_created' "
        "AND target != '' AND server_id IS NOT NULL "
        "AND detail LIKE '% — credit' "
        "AND server_id = panel_keys.server_id "
        "AND target = panel_keys.name "
        "ORDER BY created_at DESC, id DESC LIMIT 1")
    _ev_credit_exists = (
        "EXISTS (SELECT 1 FROM audit_log WHERE "
        "action = 'key_created' "
        "AND target != '' AND server_id IS NOT NULL "
        "AND detail LIKE '% — credit' "
        "AND server_id = panel_keys.server_id "
        "AND target = panel_keys.name)")
    try:
        cur = db.execute(
            "UPDATE panel_keys "
            "SET source = (SELECT CASE action "
            "WHEN 'key_created' THEN 'add' ELSE 'move' END "
            "FROM audit_log WHERE " + _ev_where + "), "
            "issuer = (SELECT username FROM audit_log WHERE "
            + _ev_where + "), "
            "created_at = (SELECT created_at FROM audit_log WHERE "
            + _ev_where + ") "
            "WHERE source = 'stamp' "
            "AND (issuer IS NULL OR issuer = '') "
            "AND " + _ev_exists)
        _add_move_count = cur.rowcount
        # v6.2.67 (item 1): credit creations restore to
        # source='credit' (never 'add') with the creator as issuer.
        cur = db.execute(
            "UPDATE panel_keys "
            "SET source = 'credit', "
            "issuer = (SELECT username FROM audit_log WHERE "
            + _ev_credit_where + "), "
            "created_at = (SELECT created_at FROM audit_log WHERE "
            + _ev_credit_where + ") "
            "WHERE source = 'stamp' "
            "AND (issuer IS NULL OR issuer = '') "
            "AND " + _ev_credit_exists)
        _credit_count = cur.rowcount
        db.commit()
        if _add_move_count or _credit_count:
            print("v6.2.65/6.2.67 orphan-issuer repair: %d panel_keys "
                  "row(s) re-attributed from audit_log "
                  "(%d add/move, %d credit)"
                  % (_add_move_count + _credit_count,
                     _add_move_count, _credit_count),
                  file=sys.stderr, flush=True)
    except Exception as exc:  # noqa: BLE001
        print("v6.2.65 orphan-issuer repair failed: %r" % (exc,),
              file=sys.stderr, flush=True)


def _fix_ledger_dec10_v6267(db):
    """v6.2.67 (item 6): ONE-TIME correction of the frozen Dec 10
    sold_ledger rows. (i) YawYing__9_1_2027 frozen under admin moves
    to www93 with price_ks=5000 — the credit_paid audit proves
    owner + amount + day (WWW created her on credit Dec 9, she paid
    Dec 10 03:20 UTC; the issuer was lost before payment, so the
    scan re-staged her under admin). (ii) Any frozen move-phantom
    row for 2026-12-10 is deleted: a panel_moves row exists for the
    name with to_server_id on the SAME backend as the ledger row's
    server AND the ledger row's server_id is neither from_server_id
    nor to_server_id (same test as the item-5 stage repair).
    Backends resolve live from the servers table via backend_key —
    never hardcoded ids. (iii) Stamp-only unproven deletion: a
    Dec 10 admin row is DELETED when ALL of these hold — (a) its
    server is on a SHARED backend (>1 entry; single-owner rows are
    never touched, which protects the admin's PRE2J native keys,
    which carry stamps); (b) tag_owner_for_name(name) is None
    (tagged keys are never touched); (c) the key HAS at least one
    bare 'stamp' panel_keys row on the backend AND NO non-stamp
    row (add/move/credit/swap) on any entry of it — no panel row
    at all is pure native (Dec 4 rule) and is KEPT; (d)
    proven_owner_for_stage() returns None for 2026-12-10 (no audit
    proof — a proven sale is never deleted); (e) the name is NOT
    in panel_credits on the backend (pending credit — never
    deleted). YawYing is skipped (handled by the move). The only
    known rows matching are the Khin trio (stamps only on entry
    66, untagged, no audit event, admin-owned on shared backend
    51/66) — so they are never left under admin. Only runs when
    sold_ledger already has 2026-12-10 rows (i.e. Dec 10 is
    frozen); if none, returns (0, 0) WITHOUT setting the flag, so
    the next scan retries. Guarded by the meta flag
    ledger_dec10_fix_v6267. Does NOT commit — the caller owns the
    transaction. Returns (moved, deleted), where deleted counts
    BOTH the move-phantoms from (ii) and the stamp-only unproven
    rows from (iii)."""
    if db.execute(
            "SELECT value FROM meta WHERE key="
            "'ledger_dec10_fix_v6267'").fetchone():
        return (0, 0)
    if not db.execute(
            "SELECT 1 FROM sold_ledger WHERE sale_date='2026-12-10' "
            "LIMIT 1").fetchone():
        return (0, 0)
    moved = 0
    _yy = db.execute(
        "SELECT sale_date, owner, server_id, name, months, country, "
        "server_name, created_at, protocol, gb, price_ks "
        "FROM sold_ledger WHERE sale_date='2026-12-10' "
        "AND owner='admin' AND name='YawYing__9_1_2027'").fetchone()
    if _yy:
        db.execute(
            "DELETE FROM sold_ledger WHERE sale_date=? AND "
            "server_id=? AND name=?",
            (_yy["sale_date"], _yy["server_id"], _yy["name"]))
        db.execute(
            "INSERT OR IGNORE INTO sold_ledger "
            "(sale_date, owner, server_id, name, months, country, "
            "server_name, created_at, protocol, gb, price_ks) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (_yy["sale_date"], "www93", _yy["server_id"], _yy["name"],
             _yy["months"], _yy["country"], _yy["server_name"],
             _yy["created_at"], _yy["protocol"], _yy["gb"], 5000))
        moved = 1
    servers = {}
    for _sid, _typ, _url, _path in db.execute(
            "SELECT id, type, base_url, panel_path FROM servers"):
        servers[_sid] = {"type": _typ, "base_url": _url or "",
                         "panel_path": _path or ""}
    deleted = 0
    for _row in db.execute(
            "SELECT sale_date, owner, server_id, name FROM sold_ledger "
            "WHERE sale_date='2026-12-10'").fetchall():
        if _row["name"] == "YawYing__9_1_2027":
            continue  # just moved above — never a phantom
        _sid = _row["server_id"]
        if _sid not in servers:
            continue
        _bk = backend_key(servers[_sid])
        _phantom = False
        for _mv in db.execute(
                "SELECT from_server_id, to_server_id FROM panel_moves "
                "WHERE key_name=?", (_row["name"],)).fetchall():
            _to = _mv["to_server_id"]
            if _to not in servers:
                continue
            if (backend_key(servers[_to]) == _bk
                    and _sid != _mv["from_server_id"]
                    and _sid != _to):
                _phantom = True
                break
        if _phantom:
            db.execute(
                "DELETE FROM sold_ledger WHERE sale_date=? AND "
                "server_id=? AND name=?",
                (_row["sale_date"], _sid, _row["name"]))
            deleted += 1
    # v6.2.67 (item 6, action iii): stamp-only unproven deletion.
    # A Dec 10 admin row on a shared backend is deleted when it is
    # untagged, has only bare 'stamp' panel_keys rows on the
    # backend (no non-stamp row anywhere on it), has no audit proof
    # of an owner, and is not a pending credit. Pure-native keys
    # (NO panel row on the backend) are KEPT by the Dec 4 rule.
    _by_backend = {}
    for _sid, _s in servers.items():
        _by_backend.setdefault(backend_key(_s), set()).add(_sid)
    _unproven_deleted = 0
    for _row in db.execute(
            "SELECT sale_date, owner, server_id, name FROM sold_ledger "
            "WHERE sale_date='2026-12-10' AND owner='admin'").fetchall():
        if _row["name"] == "YawYing__9_1_2027":
            continue  # handled by the move above
        _sid = _row["server_id"]
        if _sid not in servers:
            continue
        _entries = _by_backend.get(backend_key(servers[_sid]), set())
        if len(_entries) <= 1:
            continue  # (a) single-owner backend — never touched
        if tag_owner_for_name(_row["name"]) is not None:
            continue  # (b) tagged — never touched
        _ph = ",".join("?" for _ in _entries)
        _pk_rows = db.execute(
            "SELECT source FROM panel_keys WHERE name=? AND "
            "server_id IN (%s)" % _ph,
            (_row["name"], *sorted(_entries))).fetchall()
        if not _pk_rows:
            continue  # (c) no panel row at all = pure native — KEEP
        _has_stamp = any((r["source"] or "") == "stamp"
                         for r in _pk_rows)
        _has_non_stamp = any((r["source"] or "") != "stamp"
                             for r in _pk_rows)
        if not _has_stamp or _has_non_stamp:
            continue  # (c) needs stamp-only, no non-stamp row
        if proven_owner_for_stage(db, _sid, _row["name"],
                                  date(2026, 12, 10)) is not None:
            continue  # (d) audit proves an owner — never delete
        if db.execute(
                "SELECT 1 FROM panel_credits WHERE name=? AND "
                "server_id IN (%s) LIMIT 1" % _ph,
                (_row["name"], *sorted(_entries))).fetchone():
            continue  # (e) pending credit on the backend — never delete
        db.execute(
            "DELETE FROM sold_ledger WHERE sale_date=? AND "
            "server_id=? AND name=?",
            (_row["sale_date"], _sid, _row["name"]))
        deleted += 1
        _unproven_deleted += 1
    db.execute("INSERT OR IGNORE INTO meta(key, value) "
               "VALUES('ledger_dec10_fix_v6267', '1')")
    print("v6.2.67 Dec 10 ledger fix: %d row(s) moved to www93, "
          "%d row(s) deleted (%d move-phantom, %d stamp-only "
          "unproven)" % (moved, deleted, deleted - _unproven_deleted,
                         _unproven_deleted),
          file=sys.stderr, flush=True)
    return (moved, deleted)


def _fix_nainglin_dec9_v6267(db):
    """v6.2.67 (item 10): ONE-TIME date correction for
    NaingLin__9_3_2027 (server 6, TH-XI). He paid Dec 9 11:29 PM
    and the key was sent after midnight, so per the user's
    money-day rule he is a DEC 9 sale, not Dec 10 — but the live
    loop staged him Dec 10 (3M, price 0, first seen Dec 10 00:03
    MMT; no panel_keys row and no audit event — created natively).
    Moves the Dec 10 staged row — or the Dec 10 ledger row if
    already frozen — into the FROZEN Dec 9 ledger under admin, 3M,
    price_ks=10000 (VERIFIED: admin outline 3M preset = 10,000 Ks
    in user_presets). Also inserts a panel_keys row (server 6,
    source='stamp', dont_count=1, created_at = the moved row's
    created_at) so the live loop's dont_count check never re-stages
    him Dec 10 on the next scan. If a Dec 9 ledger row for him
    already exists, the move is skipped (already corrected) and
    only the dont_count guard is ensured. If neither a stage row
    nor a Dec 10 ledger row exists AND no Dec 9 row exists,
    returns (0, 0) WITHOUT setting the flag. Guarded by the meta
    flag ledger_nainglin_dec9_v6267. Does NOT commit — the caller
    owns the transaction. Returns (moved, blocked), where blocked
    is 1 when the dont_count guard is in place. CAVEAT: while
    dont_count is on, a future renewal of NaingLin will not count
    as a sale until it is unticked."""
    if db.execute(
            "SELECT value FROM meta WHERE key="
            "'ledger_nainglin_dec9_v6267'").fetchone():
        return (0, 0)
    _name = "NaingLin__9_3_2027"
    _dec9 = db.execute(
        "SELECT created_at FROM sold_ledger WHERE "
        "sale_date='2026-12-09' AND name=? LIMIT 1",
        (_name,)).fetchone()
    if _dec9:
        # Already corrected — ensure the guard, then mark done.
        db.execute(
            "INSERT OR IGNORE INTO panel_keys(server_id, name, "
            "created_at, source, dont_count) "
            "VALUES(6, ?, ?, 'stamp', 1)", (_name, _dec9["created_at"]))
        db.execute(
            "UPDATE panel_keys SET dont_count=1 WHERE server_id=6 "
            "AND name=?", (_name,))
        db.execute("INSERT OR IGNORE INTO meta(key, value) "
                   "VALUES('ledger_nainglin_dec9_v6267', '1')")
        print("v6.2.67 NaingLin Dec 9 fix: already in the Dec 9 "
              "ledger — dont_count guard ensured",
              file=sys.stderr, flush=True)
        return (0, 1)
    _row = db.execute(
        "SELECT sale_date, owner, server_id, name, months, country, "
        "server_name, created_at, protocol, gb, price_ks "
        "FROM sold_stage WHERE sale_date='2026-12-10' "
        "AND owner='admin' AND server_id=6 AND name=?",
        (_name,)).fetchone()
    _from_ledger = False
    if not _row:
        _row = db.execute(
            "SELECT sale_date, owner, server_id, name, months, "
            "country, server_name, created_at, protocol, gb, "
            "price_ks FROM sold_ledger WHERE "
            "sale_date='2026-12-10' AND owner='admin' AND "
            "server_id=6 AND name=?", (_name,)).fetchone()
        _from_ledger = True
    if not _row:
        return (0, 0)
    if _from_ledger:
        db.execute(
            "DELETE FROM sold_ledger WHERE sale_date=? AND "
            "server_id=? AND name=?",
            (_row["sale_date"], _row["server_id"], _row["name"]))
    else:
        db.execute(
            "DELETE FROM sold_stage WHERE sale_date=? AND "
            "server_id=? AND name=?",
            (_row["sale_date"], _row["server_id"], _row["name"]))
    db.execute(
        "INSERT OR IGNORE INTO sold_ledger "
        "(sale_date, owner, server_id, name, months, country, "
        "server_name, created_at, protocol, gb, price_ks) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("2026-12-09", "admin", _row["server_id"], _row["name"],
         _row["months"], _row["country"], _row["server_name"],
         _row["created_at"], _row["protocol"], _row["gb"], 10000))
    db.execute(
        "INSERT OR IGNORE INTO panel_keys(server_id, name, "
        "created_at, source, dont_count) "
        "VALUES(?, ?, ?, 'stamp', 1)",
        (_row["server_id"], _row["name"], _row["created_at"]))
    db.execute(
        "UPDATE panel_keys SET dont_count=1 WHERE server_id=? "
        "AND name=?", (_row["server_id"], _row["name"]))
    db.execute("INSERT OR IGNORE INTO meta(key, value) "
               "VALUES('ledger_nainglin_dec9_v6267', '1')")
    print("v6.2.67 NaingLin Dec 9 fix: moved from %s to the Dec 9 "
          "ledger (admin, 3M, 10000 Ks); dont_count guard set"
          % ("Dec 10 ledger" if _from_ledger else "Dec 10 stage"),
          file=sys.stderr, flush=True)
    return (1, 1)


def _clear_remedy_dont_count_v6267(db):
    """v6.2.67 (dont_count clear): ONE-TIME clear of the dont_count
    flags the Dec 10 22:36 remedy set on WarWarKhaing(9,1,2027)ထိ
    and WittYeeCho__10_1_2027. Those flags blocked the two keys
    from staging while the move-phantom was being fixed; the
    v6.2.67 stager/repair now handles phantoms generically, so the
    flags are cleared — ONLY these two names, any other key's
    dont_count flag is untouched. Guarded by the meta flag
    dont_count_clear_v6267. Does NOT commit — the caller owns the
    transaction. Returns the number of rows cleared."""
    if db.execute(
            "SELECT value FROM meta WHERE key="
            "'dont_count_clear_v6267'").fetchone():
        return 0
    cur = db.execute(
        "UPDATE panel_keys SET dont_count=0 WHERE name IN "
        "('WarWarKhaing(9,1,2027)ထိ', 'WittYeeCho__10_1_2027') "
        "AND COALESCE(dont_count, 0) != 0")
    db.execute("INSERT OR IGNORE INTO meta(key, value) "
               "VALUES('dont_count_clear_v6267', '1')")
    print("v6.2.67 dont_count clear: %d row(s) cleared"
          % cur.rowcount, file=sys.stderr, flush=True)
    return cur.rowcount


def _pending_ledger_correction_targets(db):
    """v6.2.68: (sale_date, name) pairs a pending one-time ledger
    correction will move — a staged row for one must never be
    deleted as "unproven" by clean_misattributed_stage_rows
    first (v6.2.67: the repair deleted YawYing's staged admin
    row, so the freeze had nothing to book and the Dec 10 ledger
    fix found no frozen admin row to move). A pair is pending
    while its meta flag is NOT set: YawYing__9_1_2027 on
    2026-12-10 (flag ledger_yawying_dec10_v6268) and
    NaingLin__9_3_2027 on 2026-12-10 (flag
    ledger_nainglin_dec9_v6267 — already set live, so the pair
    drops out once the flag is read). Pure function of the meta
    table — no writes, no commit."""
    _targets = set()
    if not db.execute(
            "SELECT value FROM meta WHERE key="
            "'ledger_yawying_dec10_v6268'").fetchone():
        _targets.add(("2026-12-10", "YawYing__9_1_2027"))
    if not db.execute(
            "SELECT value FROM meta WHERE key="
            "'ledger_nainglin_dec9_v6267'").fetchone():
        _targets.add(("2026-12-10", "NaingLin__9_3_2027"))
    if not db.execute(
            "SELECT value FROM meta WHERE key="
            "'bhone_mintikyi_dec11_v6275'").fetchone():
        _targets.add(("2026-12-11", "11-1-2027-BhoneMinTiKyi"))
    if not db.execute(
            "SELECT value FROM meta WHERE "
            "key='kyan_sawmoeyan_dec11_v6282'").fetchone():
        _targets.add(("2026-12-11", "KYan__11_3_2027"))
        _targets.add(("2026-12-11", "SawMoeYan__11_1_2027"))
    return _targets


def _fix_kyan_paid_date_v6270(db):
    """v6.2.70: ONE-TIME correction for KYan__11_3_2027 — the first
    live missed-payment case (rule 2026-12-11 ~00:38, sample
    approved ~00:42, build ordered 02:03 as a general rule, not
    KYan-only). KYan paid 10,000 Ks KPay on 2026-12-10, the slip
    was missed for ~18h, the key was issued 2026-12-11 (SG 3M,
    server 7 PRE5S, expiry 2027-03-11, full 90 days). He counts
    in Dec 11 — and his Dec 11 row must show the note
    "Dec 10 ငွေလွှဲ — Dec 11 ကီးထုတ်". The panel never recorded
    the payment date (native Telegram-loop creation), so this fix
    records it: upsert the sale_notes marker + set paid_date on
    his stage row (and his ledger row, if Dec 11 ever froze
    already). Idempotent; flag paid_date_kyan_dec11_v6270 is set
    after the marker upsert, and the scan's marker re-apply keeps
    the stage copy in sync afterwards. NEVER touches any other
    row, any count, or any money."""
    _now = int(time.time())
    db.execute(
        "INSERT INTO sale_notes(server_id, name, paid_date, "
        "created_at) VALUES(?, ?, ?, ?) ON CONFLICT(server_id, name) "
        "DO UPDATE SET paid_date=excluded.paid_date",
        (7, "KYan__11_3_2027", "2026-12-10", _now))
    db.execute(
        "UPDATE sold_stage SET paid_date='2026-12-10' WHERE "
        "sale_date='2026-12-11' AND server_id=7 AND "
        "name='KYan__11_3_2027'")
    db.execute(
        "UPDATE sold_ledger SET paid_date='2026-12-10' WHERE "
        "sale_date='2026-12-11' AND server_id=7 AND "
        "name='KYan__11_3_2027'")
    db.execute("INSERT OR IGNORE INTO meta(key, value) "
               "VALUES('paid_date_kyan_dec11_v6270', '1')")
    print("v6.2.70 KYan paid-date fix: marker set (paid 2026-12-10, "
          "issued 2026-12-11)", file=sys.stderr, flush=True)


def _fix_kyan_sawmoeyan_dec11_v6282(db):
    """v6.2.82: ONE-TIME correction restoring KYan__11_3_2027
    (entry 7 PRE5S, SG 3M) and SawMoeYan__11_1_2027 (entry 9
    PRE2J, JP 1M) to the Dec 11 ADMIN sales list. Both were
    native-issued on admin's own servers in the first hour of
    Dec 11 and staged correctly, until v6.2.81's khp77777
    test clones made those backends read as shared and the
    hard rule dropped both rows as uncertain (Dec 11 admin
    showed 17 of the real 19). The clone fix re-stages them
    naturally on a same-day scan; this correction covers an
    install after midnight, when Dec 11 is already frozen and
    the live scan can no longer stage that day. For each key:
    an existing Dec 11 row under admin is left exactly as is;
    a row under another owner is re-owned to admin; no row at
    all inserts one (stage — the freeze in the same scan
    books it if Dec 11 already passed; ledger directly when
    Dec 11 rows already froze). price_ks stays 0 (UI fills
    admin's preset: 3M 10,000 / 1M 4,000 — never hardcoded);
    KYan keeps his Dec 10 paid_date note. Flag
    kyan_sawmoeyan_dec11_v6282 sets only when both rows stand
    under admin; missing entries 7/9 retry next scan. Never
    touches any other row or day. Does NOT commit."""
    _targets = (
        # server_id, name, months, country, paid_date,
        # fallback created_at (panel row times Dec 11)
        (7, "KYan__11_3_2027", 3, "SG", "2026-12-10",
         int(datetime(2026, 12, 11, 0, 30,
                      tzinfo=MM).timestamp())),
        (9, "SawMoeYan__11_1_2027", 1, "JP", None,
         int(datetime(2026, 12, 11, 0, 37,
                      tzinfo=MM).timestamp())),
    )
    _done = True
    for _sid, _name, _months, _cc, _paid, _created in _targets:
        _srv = db.execute(
            "SELECT name, country FROM servers WHERE id=?",
            (_sid,)).fetchone()
        if _srv is None:
            _done = False
            continue
        _found = False
        for _tbl in ("sold_stage", "sold_ledger"):
            _row = db.execute(
                "SELECT owner FROM %s WHERE sale_date="
                "'2026-12-11' AND name=? LIMIT 1" % _tbl,
                (_name,)).fetchone()
            if _row is None:
                continue
            _found = True
            if _row[0] != "admin":
                db.execute(
                    "UPDATE %s SET owner='admin' WHERE "
                    "sale_date='2026-12-11' AND name=?" % _tbl,
                    (_name,))
            if _paid:
                db.execute(
                    "UPDATE %s SET paid_date=? WHERE "
                    "sale_date='2026-12-11' AND name=? AND "
                    "(paid_date IS NULL OR paid_date='')"
                    % _tbl, (_paid, _name))
        if _found:
            continue
        _stamp = db.execute(
            "SELECT created_at FROM panel_keys WHERE "
            "server_id=? AND name=?", (_sid, _name)).fetchone()
        if _stamp and _stamp[0]:
            _created = _stamp[0]
        _frozen = db.execute(
            "SELECT 1 FROM sold_ledger WHERE "
            "sale_date='2026-12-11' LIMIT 1").fetchone()
        _tbl = "sold_ledger" if _frozen else "sold_stage"
        db.execute(
            "INSERT OR IGNORE INTO %s(sale_date, owner, "
            "server_id, name, months, country, server_name, "
            "created_at, protocol, gb, price_ks, paid_date) "
            "VALUES('2026-12-11', 'admin', ?, ?, ?, ?, ?, ?, "
            "'outline', NULL, 0, ?)" % _tbl,
            (_sid, _name, _months, _srv[1] or _cc, _srv[0],
             _created, _paid))
    if _done:
        db.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES"
            "('kyan_sawmoeyan_dec11_v6282', '1')")
        print("v6.2.82 KYan/SawMoeYan fix: Dec 11 admin rows "
              "restored", file=sys.stderr, flush=True)
    return _done


def _fix_bhone_mintikyi_dec11_v6275(db):
    """v6.2.75: ONE-TIME correction for 11-1-2027-BhoneMinTiKyi
    (user 2026-12-11 14:41-14:49, angry). A native VLESS 1M key
    created directly on MK's backend (server 51 MK-TH157-186-V2,
    owner mk10; no audit row, no panel_keys row, untagged) was
    dumped into the ADMIN Dec 11 sales list by the old
    untagged-shared fallback. Server 51 is MK's own server —
    WWW only occasionally issues there and tags www/ww — so
    untagged there is MK's. Move the Dec 11 row admin -> mk10,
    in sold_stage, or in sold_ledger if Dec 11 already froze by
    install time. Price stays as recorded (0 = the UI fills
    MK's VLESS 1M 100GB preset, 4,000 Ks — never hardcoded
    here). Flag bhone_mintikyi_dec11_v6275; runs BEFORE
    clean_misattributed_stage_rows (and the row is a pending
    correction target until the flag sets, so the repair can
    never delete it first — the YawYing lesson). Absent row +
    Dec 11 not frozen yet = retry next scan (flag unset);
    absent + frozen = nothing to move, flag set. Never touches
    any other row or day. Does NOT commit. Returns
    (moved, where)."""
    _name = "11-1-2027-BhoneMinTiKyi"
    _date = "2026-12-11"
    for _tbl in ("sold_stage", "sold_ledger"):
        _mk = db.execute(
            "SELECT 1 FROM %s WHERE sale_date=? AND name=? "
            "AND owner='mk10' LIMIT 1" % _tbl,
            (_date, _name)).fetchone()
        _other = db.execute(
            "SELECT owner FROM %s WHERE sale_date=? AND name=? "
            "AND owner != 'mk10' LIMIT 1" % _tbl,
            (_date, _name)).fetchone()
        if _other and _mk:
            db.execute(
                "DELETE FROM %s WHERE sale_date=? AND name=? "
                "AND owner != 'mk10'" % _tbl, (_date, _name))
            db.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES"
                "('bhone_mintikyi_dec11_v6275', '1')")
            print("v6.2.75 BhoneMinTiKyi fix: duplicate %s row "
                  "dropped (mk10 row already there)" % _tbl,
                  file=sys.stderr, flush=True)
            return (1, _tbl)
        if _other:
            db.execute(
                "UPDATE %s SET owner='mk10' WHERE sale_date=? "
                "AND name=? AND owner != 'mk10'" % _tbl,
                (_date, _name))
            db.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES"
                "('bhone_mintikyi_dec11_v6275', '1')")
            print("v6.2.75 BhoneMinTiKyi fix: Dec 11 %s row "
                  "moved %s -> mk10" % (_tbl, _other[0]),
                  file=sys.stderr, flush=True)
            return (1, _tbl)
        if _mk:
            db.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES"
                "('bhone_mintikyi_dec11_v6275', '1')")
            return (0, "already")
    if not db.execute(
            "SELECT 1 FROM sold_ledger WHERE sale_date=? "
            "LIMIT 1", (_date,)).fetchone():
        return (0, "skip")
    db.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES"
        "('bhone_mintikyi_dec11_v6275', '1')")
    print("v6.2.75 BhoneMinTiKyi fix: no Dec 11 row anywhere "
          "and the day is frozen — nothing to move",
          file=sys.stderr, flush=True)
    return (0, "absent")


def _fix_yawying_dec10_v6268(db):
    """v6.2.68: ONE-TIME correction for YawYing__9_1_2027 — the
    gap v6.2.67 left. WWW created her on credit Dec 9 (audit:
    key_created by www93, "— credit") and she paid Dec 10
    03:20 UTC (audit: credit_paid by www93, 5000 Ks, sale dated
    2026-12-10), but her panel_keys row on server 65 is
    source='add', issuer='' — the issuer was lost before
    payment, so the scan re-staged her under admin. v6.2.67
    tested the repair and the ledger fix separately; their
    combined order was never tested: inside
    stage_and_freeze_sold the repair ran BEFORE the freeze and
    deleted her staged admin row (unproven: issuer-less 'add'),
    so the freeze had nothing to book, and
    _fix_ledger_dec10_v6267 then found no frozen admin row to
    move. v6.2.68 also moves the corrections before the repair,
    so this fix now runs first — but it must ALSO handle the
    live state v6.2.67 already produced (no staged row, no
    ledger row at all), so it has three paths, in order:
    (a) STAGED: a sold_stage row for 2026-12-10 under any owner
    except www93 is re-owned to www93 with price_ks=5000, so
    the freeze books it correctly — unless a www93 staged row
    already exists for the same (date, name) on another server,
    in which case the extra row is DELETED instead: re-owning
    it would leave two www93 staged rows and the freeze would
    book the sale twice (the v6.2.67 section-1c shape: www93 on
    65 + admin on 64). Either way the sale ends up staged
    exactly once, under www93. (b) FROZEN: a sold_ledger
    row for 2026-12-10 under admin is deleted and re-inserted
    under www93 with price_ks=5000 (same DELETE + INSERT OR
    IGNORE shape as the v6.2.67 move) — likewise, if a www93
    ledger row already exists on another server, the frozen
    non-www93 row is just deleted, never duplicated. (c) MISSING — the live
    case: no ledger row under any owner and no staged row, but
    Dec 10 IS frozen (it has ledger rows) — INSERT the www93
    row directly. (d) ALREADY: a www93 ledger row for
    2026-12-10 already exists — no-op. (e) SKIP: Dec 10 has no
    ledger rows at all (not frozen yet) and no staged row —
    returns (0, "skip") WITHOUT setting the flag, so the next
    scan retries; a www93 staged row is the same skip (the
    freeze will book it, and the next scan resolves to
    "already"). Guarded by the NEW meta flag
    ledger_yawying_dec10_v6268 — the v6.2.67 flag is already
    set live, so a new flag is mandatory. Does NOT commit —
    the caller owns the transaction. Returns (affected,
    action), where action is "staged" | "frozen" | "inserted" |
    "already" | "skip". INSERT values (path c), verified from
    the 2026-12-11 00:12 backup: server_id 65, months 1,
    country JP, price_ks 5000 (credit_paid audit + WWW 1M
    preset); server_name 'SBH-JP-PREMIUM' (her server's name,
    and the sibling www93 Dec-10 row on 65, KoKo__10_1_2027,
    carries it); protocol 'outline' (audit "Outline key" +
    sibling row); created_at 1796872806 — HER OWN panel_keys
    created_at on server 65, identical to the credit_paid
    timestamp (2026-12-10 03:20:06 UTC, the payment moment)
    and exactly the value _stage_sale_today would have staged
    with — NOT the sibling's created_at (1796901112 is KoKo's
    own creation time; copying it would stamp YawYing with
    another key's time); gb 250 — her actual totalGB is
    recorded nowhere in the backup (panel_keys has no gb
    column, her panel_credits row is gone after payment), so
    the WWW outline 1M preset, verified in user_presets
    (www93|outline|1|250|5000)."""
    if db.execute(
            "SELECT value FROM meta WHERE key="
            "'ledger_yawying_dec10_v6268'").fetchone():
        return (0, "already")
    _name = "YawYing__9_1_2027"
    _date = "2026-12-10"
    # (a) STAGED: re-own any non-www93 staged row — or drop it
    # when a www93 staged row already exists (see docstring).
    if db.execute(
            "SELECT 1 FROM sold_stage WHERE sale_date=? AND "
            "owner='www93' AND name=? LIMIT 1",
            (_date, _name)).fetchone():
        _cur = db.execute(
            "DELETE FROM sold_stage WHERE sale_date=? AND name=? "
            "AND owner != 'www93'", (_date, _name))
        _dup = True
    else:
        _cur = db.execute(
            "UPDATE sold_stage SET owner='www93', price_ks=5000 "
            "WHERE sale_date=? AND name=? AND owner != 'www93'",
            (_date, _name))
        _dup = False
    if _cur.rowcount:
        db.execute("INSERT OR IGNORE INTO meta(key, value) "
                   "VALUES('ledger_yawying_dec10_v6268', '1')")
        if _dup:
            print("v6.2.68 YawYing Dec 10 fix: %d duplicate staged "
                  "row(s) dropped (www93 row already staged)"
                  % _cur.rowcount, file=sys.stderr, flush=True)
        else:
            print("v6.2.68 YawYing Dec 10 fix: %d staged row(s) "
                  "re-owned to www93 (5000 Ks)"
                  % _cur.rowcount, file=sys.stderr, flush=True)
        return (1, "staged")
    # (b) FROZEN: move a frozen non-www93 row to www93. The
    # brief names the admin row; any other non-www93 owner is
    # moved the same way, so path (c)'s "no ledger row under ANY
    # owner" precondition always holds below.
    _yy = db.execute(
        "SELECT sale_date, owner, server_id, name, months, country, "
        "server_name, created_at, protocol, gb, price_ks "
        "FROM sold_ledger WHERE sale_date=? AND owner != 'www93' "
        "AND name=?", (_date, _name)).fetchone()
    if _yy:
        _has_www = db.execute(
            "SELECT 1 FROM sold_ledger WHERE sale_date=? AND "
            "owner='www93' AND name=? LIMIT 1",
            (_date, _name)).fetchone()
        db.execute(
            "DELETE FROM sold_ledger WHERE sale_date=? AND "
            "server_id=? AND name=?",
            (_yy["sale_date"], _yy["server_id"], _yy["name"]))
        if not _has_www:
            db.execute(
                "INSERT OR IGNORE INTO sold_ledger "
                "(sale_date, owner, server_id, name, months, country, "
                "server_name, created_at, protocol, gb, price_ks) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_yy["sale_date"], "www93", _yy["server_id"],
                 _yy["name"], _yy["months"], _yy["country"],
                 _yy["server_name"], _yy["created_at"],
                 _yy["protocol"], _yy["gb"], 5000))
        db.execute("INSERT OR IGNORE INTO meta(key, value) "
                   "VALUES('ledger_yawying_dec10_v6268', '1')")
        if _has_www:
            print("v6.2.68 YawYing Dec 10 fix: frozen duplicate "
                  "%s row dropped (www93 row already in the ledger)"
                  % _yy["owner"], file=sys.stderr, flush=True)
        else:
            print("v6.2.68 YawYing Dec 10 fix: frozen %s row moved "
                  "to www93 (5000 Ks)" % _yy["owner"],
                  file=sys.stderr, flush=True)
        return (1, "frozen")
    # (d) ALREADY: a www93 ledger row exists — no-op.
    if db.execute(
            "SELECT 1 FROM sold_ledger WHERE sale_date=? AND "
            "owner='www93' AND name=? LIMIT 1",
            (_date, _name)).fetchone():
        db.execute("INSERT OR IGNORE INTO meta(key, value) "
                   "VALUES('ledger_yawying_dec10_v6268', '1')")
        print("v6.2.68 YawYing Dec 10 fix: already in www93's "
              "Dec 10 ledger — nothing to do",
              file=sys.stderr, flush=True)
        return (0, "already")
    # (e) SKIP: Dec 10 not frozen yet and no staged row — retry
    # next scan, flag NOT set. A www93 staged row is the same
    # skip: the freeze will book it.
    if not db.execute(
            "SELECT 1 FROM sold_ledger WHERE sale_date=? LIMIT 1",
            (_date,)).fetchone():
        return (0, "skip")
    if db.execute(
            "SELECT 1 FROM sold_stage WHERE sale_date=? AND "
            "owner='www93' AND name=? LIMIT 1",
            (_date, _name)).fetchone():
        return (0, "skip")
    # (c) MISSING — the live case: Dec 10 is frozen, YawYing is
    # in no ledger and no stage. INSERT her www93 row directly
    # (values verified from the backup — see docstring).
    db.execute(
        "INSERT OR IGNORE INTO sold_ledger "
        "(sale_date, owner, server_id, name, months, country, "
        "server_name, created_at, protocol, gb, price_ks) "
        "VALUES ('2026-12-10', 'www93', 65, "
        "'YawYing__9_1_2027', 1, 'JP', 'SBH-JP-PREMIUM', "
        "1796872806, 'outline', 250, 5000)")
    db.execute("INSERT OR IGNORE INTO meta(key, value) "
               "VALUES('ledger_yawying_dec10_v6268', '1')")
    print("v6.2.68 YawYing Dec 10 fix: inserted missing www93 "
          "row (server 65, 1M, JP, 5000 Ks)",
          file=sys.stderr, flush=True)
    return (1, "inserted")


# v6.2.32 (item 1): the sold history starts here — FIXED. The
# panel only started tracking per-day sales ~Nov 29-30 (the frozen
# ledger exists from Nov 30; Nov 28-29 survive via the Nov 29
# backfill + Marzban real created_at); Nov 27 and earlier have NO
# record anywhere and are NOT reconstructed. The 30-day sliding
# window still applies on top: once Nov 28 falls out of it, it
# disappears naturally. Yangon date.
SOLD_HISTORY_START = date(2026, 11, 28)


def sold_payload(buyers, today, owner=None):
    """TODAY'S SOLD KEY payload for /api/key-overview: the detailed
    buyers list (newest sale first), the per-duration summary (only
    durations actually sold today, ascending), and the TRUE total —
    the buyers list itself is capped at 200 rows so one busy day
    cannot bloat the dashboard payload. v6.2.40 (item 4): when the
    caller passes the owner, the payload also carries "money" — the
    day's total Ks priced per sold row from that owner's OWN
    per-protocol presets (see _price_for_row), summed over ALL buyers
    (uncapped — the buyers list caps at 200, money must not). The
    summary stays months x count (chips unchanged); money rides
    beside it for _day_money. Callers without an owner (the empty
    fallbacks in _day_payload_from_full / _owner_day_payload) get no
    money key and _day_money falls back to the summary computation."""
    ordered = sorted(buyers, key=lambda b: (-b["created_at"], b["name"]))
    summary = {}
    for b in ordered:
        summary[b["months"]] = summary.get(b["months"], 0) + 1
    out = {"date": today.isoformat(),
           "buyers": ordered[:200],
           "summary": [{"months": m, "count": summary[m]}
                       for m in sorted(summary)],
           "total": len(ordered)}
    if owner is not None:
        _presets = get_user_presets(owner)
        out["money"] = sum(_price_for_row(owner, b, _presets)
                           for b in ordered)
    return out


# ---------------------------------------------------------------- v6.2.15 (item 4): closing-total ledger
_SOLD_LEDGER_LOCK = threading.Lock()


def repair_blank_issuers(db=None):
    """v6.2.76: heal blank-issuer move/swap/credit panel_keys
    rows from proof — audit_log key_moved / key_swapped actor
    (latest event for that destination server+name), or the
    panel_credits owner for a pending credit. A blank issuer on
    a shared backend buckets uncertain and the key vanishes
    from every entry list (KoKyawHtet__7_2_2027, API move
    TH-XI -> TH157 2026-12-11: destination row issuer='').
    Rows with no proof stay blank (unassigned/ask governs them).
    Idempotent, old-SQLite-safe; runs before the clean repair
    in stage_and_freeze_sold. Does NOT commit. Returns the
    number of rows healed."""
    db = db or get_db()
    healed = 0
    for r in db.execute(
            "SELECT server_id, name, source FROM panel_keys "
            "WHERE COALESCE(issuer, '') = '' AND source IN "
            "('move', 'swap', 'credit')").fetchall():
        actor = None
        if r[2] == "credit":
            crow = db.execute(
                "SELECT owner FROM panel_credits WHERE "
                "server_id=? AND name=?",
                (r[0], r[1])).fetchone()
            actor = crow[0] if crow else None
        if not actor:
            action = {"move": "key_moved",
                      "swap": "key_swapped"}.get(r[2])
            if action:
                arow = db.execute(
                    "SELECT username FROM audit_log WHERE "
                    "server_id=? AND target=? AND action=? "
                    "ORDER BY created_at DESC, id DESC LIMIT 1",
                    (r[0], r[1], action)).fetchone()
                actor = arow[0] if arow else None
        if actor:
            db.execute(
                "UPDATE panel_keys SET issuer=? WHERE "
                "server_id=? AND name=? AND "
                "COALESCE(issuer, '') = ''",
                (actor, r[0], r[1]))
            healed += 1
    return healed


def _fix_kohein_kohein_v6276(db):
    """v6.2.76 ONE-TIME correction (user direct order
    2026-12-11 15:47): KOHEIN_KOHEIN is the admin's own personal
    key — the first key he issued from his Marzban panel, before
    TH157-OUTLINE was added to the Family Panel. Stamp it
    admin-owned on the admin TH157 entry (70) so it shows in his
    entry-70 key list. PERSONAL, never a sale: dont_count=1 and
    created_at=0, so no scan ever stages/counts it, and the
    recorded issuer keeps it out of the unassigned backfill.
    Flag-guarded; absent entry 70 -> retry on a later scan
    (flag stays unset). Does NOT commit."""
    if db.execute(
            "SELECT value FROM meta WHERE "
            "key='kohein_kohein_v6276'").fetchone():
        return False
    row = db.execute(
        "SELECT id, owner FROM servers WHERE id=70").fetchone()
    if not row or row[1] != "admin":
        return False
    db.execute(
        "INSERT INTO panel_keys(server_id, name, created_at, "
        "source, issuer, dont_count) "
        "VALUES(70, 'KOHEIN_KOHEIN', 0, 'add', 'admin', 1) "
        "ON CONFLICT(server_id, name) DO UPDATE SET "
        "source='add', issuer='admin', dont_count=1")
    _ensure_unassigned_sales(db)
    db.execute(
        "UPDATE unassigned_sales SET status='resolved', "
        "assigned_owner='admin', assigned_at=? "
        "WHERE name='KOHEIN_KOHEIN' AND status='pending'",
        (int(time.time()),))
    db.execute(
        "INSERT OR IGNORE INTO meta(key, value) "
        "VALUES('kohein_kohein_v6276', '1')")
    return True


def _fix_unassigned_legacy_clear_v6277(db):
    """v6.2.77 ONE-TIME cleanup (user rule 2026-12-11 16:53):
    the unassigned ask card held 89 pending keys, every one on
    a LEGACY shared backend (TH-XI 80, SBH-JP-PREMIUM 7,
    ALL-JP2 2 — verified from the live backup; none on
    TH157-OUTLINE). Legacy backends are all-visible again and
    never ask, so their PENDING rows are deleted. Assigned /
    resolved rows are KEPT: they are ownership proof the
    bucketing reads, and deleting one could re-attribute a
    December sale — December must stay exact and earlier data
    is left as-is (user 16:54). No sold_stage / sold_ledger
    row is touched. Flag-guarded; returns rows cleared.
    Does NOT commit."""
    if db.execute(
            "SELECT value FROM meta WHERE "
            "key='unassigned_legacy_clear_v6277'").fetchone():
        return 0
    _ensure_unassigned_sales(db)
    legacy = legacy_backend_key_strs(db)
    cleared = 0
    if legacy:
        _ph = ",".join("?" for _ in legacy)
        cur = db.execute(
            "DELETE FROM unassigned_sales WHERE "
            "status='pending' AND backend_key IN (%s)" % _ph,
            tuple(sorted(legacy)))
        cleared = cur.rowcount or 0
    db.execute(
        "INSERT OR IGNORE INTO meta(key, value) "
        "VALUES('unassigned_legacy_clear_v6277', '1')")
    return cleared


def _seed_khp77777_v6278(db):
    """v6.2.78 (user 2026-12-11 18:12): @KHP77777 is a full
    RESELLER now, equal to SBH/WWW — no longer an admin account.
    Idempotent seed on ensure_schema's raw connection (tuples,
    index access; old-SQLite-3.31-safe SQL only; does NOT commit):

    1. Panel user khp77777 (role reseller, display KHP77777) when
       absent, with a random unusable password hash — nobody can
       web-login as khp77777 until the admin sets a password in
       Settings -> Users. An existing khp77777 user is left
       exactly as-is (role/password/display never overwritten).
    2. telegram_mapping khp77777 -> khp77777, status active. The
       live row (seeded khp77777 -> admin in v6.2.74) is repointed
       in place, telegram_id preserved; no row -> inserted active
       with telegram_id NULL (backfilled on first bot call).
    3. Presets: when khp77777 has none, copy the admin's current
       user_presets rows (both protocols); admin has none yet ->
       the generic admin tiers via _seed_user_presets.
    4. Server: clone a TH157-OUTLINE entry for khp77777 (same
       backend/name/country/credentials/share/sort/identity,
       is_sales=1, owner khp77777) — the shared-backend entry
       pattern the other resellers have. No admin server is
       stolen or re-owned. Skipped when khp77777 already owns any
       server, or when no TH157-OUTLINE entry exists yet.

    Flag meta khp77777_seeded_v6278 is set only when 1-3 are done
    AND (4 created an entry OR khp77777 already owns a server).
    With no TH157 backend yet the flag stays unset and the seed
    retries on the next process start (steps 1-3 are no-ops by
    then); deleting the cloned entry later never recreates it
    (flag set). No admin user yet (fresh install, setup not done)
    -> nothing is seeded and no flag is set. Returns True when
    the seed is complete."""
    if db.execute(
            "SELECT value FROM meta WHERE "
            "key='khp77777_seeded_v6278'").fetchone():
        return True
    tables = {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"users", "servers", "meta"} <= tables:
        return False
    if not db.execute(
            "SELECT 1 FROM users WHERE role='admin'").fetchone():
        return False
    now = int(time.time())
    # 1. the reseller user (random unusable password).
    if not db.execute(
            "SELECT 1 FROM users WHERE username='khp77777'"
            ).fetchone():
        salt = secrets.token_hex(16)
        pw_hash = hashlib.sha256(
            (salt + ":" + secrets.token_urlsafe(32)).encode()
        ).hexdigest()
        db.execute(
            "INSERT INTO users (username, pw_hash, pw_salt, role, "
            "display_name, created_at) VALUES "
            "('khp77777', ?, ?, 'reseller', 'KHP77777', ?)",
            (pw_hash, salt, now))
    # 2. telegram mapping -> the reseller, active.
    db.execute("""CREATE TABLE IF NOT EXISTS telegram_mapping (
                      id INTEGER PRIMARY KEY,
                      telegram_id INTEGER NULL UNIQUE,
                      telegram_username TEXT NULL UNIQUE,
                      panel_username TEXT NULL,
                      status TEXT NOT NULL DEFAULT 'pending',
                      created_at INTEGER NOT NULL,
                      updated_at INTEGER NOT NULL)""")
    row = db.execute(
        "SELECT id FROM telegram_mapping WHERE "
        "telegram_username='khp77777'").fetchone()
    if row:
        db.execute(
            "UPDATE telegram_mapping SET "
            "panel_username='khp77777', status='active', "
            "updated_at=? WHERE id=?", (now, row[0]))
    else:
        db.execute(
            "INSERT INTO telegram_mapping(telegram_id, "
            "telegram_username, panel_username, status, "
            "created_at, updated_at) VALUES"
            "(NULL, 'khp77777', 'khp77777', 'active', ?, ?)",
            (now, now))
    # 3. presets copied from admin (generic admin tiers as the
    # fallback when admin has no rows yet).
    db.execute("""CREATE TABLE IF NOT EXISTS user_presets (
                      username TEXT NOT NULL,
                      protocol TEXT NOT NULL,
                      months INTEGER NOT NULL,
                      gb INTEGER NOT NULL,
                      price_ks INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (username, protocol, months, gb))""")
    if not db.execute(
            "SELECT 1 FROM user_presets WHERE "
            "username='khp77777'").fetchone():
        copied = 0
        for r in db.execute(
                "SELECT protocol, months, gb, price_ks FROM "
                "user_presets WHERE username='admin'").fetchall():
            cur = db.execute(
                "INSERT OR IGNORE INTO user_presets (username, "
                "protocol, months, gb, price_ks) VALUES "
                "('khp77777', ?, ?, ?, ?)",
                (r[0], r[1], r[2], r[3]))
            copied += cur.rowcount or 0
        if not copied:
            _seed_user_presets(db, "khp77777")
    # 4. a TH157-OUTLINE entry of their own (clone, never steal).
    owns = db.execute(
        "SELECT 1 FROM servers WHERE owner='khp77777'").fetchone()
    if not owns:
        cols = [r[1] for r in db.execute(
            "PRAGMA table_info(servers)")]
        src = db.execute(
            "SELECT * FROM servers WHERE name='TH157-OUTLINE' "
            "ORDER BY CASE WHEN owner='admin' THEN 0 ELSE 1 END, id "
            "LIMIT 1").fetchone()
        if not src:
            return False
        d = dict(zip(cols, src))
        db.execute(
            "INSERT INTO servers (name, country, type, base_url, "
            "panel_path, admin_user, admin_pw_enc, share_host, "
            "share_port, is_free, is_sales, sort_order, "
            "created_at, owner, identity) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 'khp77777', ?)",
            (d["name"], d["country"], d["type"], d["base_url"],
             d.get("panel_path") or "", d["admin_user"],
             d["admin_pw_enc"], d["share_host"], d["share_port"],
             d.get("is_free") or 0, d.get("sort_order") or 0, now,
             d.get("identity") or ""))
    db.execute(
        "INSERT OR IGNORE INTO meta(key, value) "
        "VALUES('khp77777_seeded_v6278', '1')")
    return True



_COUNTRY_CODE = {"singapore": "SG", "japan": "JP", "thailand": "TH",
                 "sg": "SG", "jp": "JP", "th": "TH"}


def _country_code(c):
    """v6.2.93 (user 2026-12-14): short code only."""
    v = (c or "").strip()
    return _COUNTRY_CODE.get(v.lower(), v.upper())


def _fix_th45_country_v6293(db):
    """v6.2.93 (user 2026-12-14 23:32/23:39): country short
    code only (Thailand->TH etc.) everywhere, and rename the
    shared WWW-THAILAND backend to TH45-OUTLINE for ALL owners
    (every entry sharing its base_url). Idempotent; counts and
    attribution untouched."""
    if db.execute("SELECT value FROM meta WHERE key="
                  "'th45_country_v6293'").fetchone():
        return
    for tbl in ("servers", "sold_stage", "sold_ledger"):
        try:
            rows = db.execute(
                "SELECT DISTINCT country FROM %s" % tbl).fetchall()
        except Exception:
            continue
        for r in rows:
            old = r[0] or ""
            new = _country_code(old)
            if new != old:
                db.execute("UPDATE %s SET country=? WHERE country=?"
                           % tbl, (new, old))
    row = db.execute("SELECT base_url FROM servers "
                     "WHERE name='WWW-THAILAND' LIMIT 1").fetchone()
    if row:
        db.execute("UPDATE servers SET name='TH45-OUTLINE' "
                   "WHERE base_url=?", (row[0],))
    else:
        db.execute("UPDATE servers SET name='TH45-OUTLINE' "
                   "WHERE name='WWW-THAILAND'")
    for tbl in ("sold_stage", "sold_ledger"):
        try:
            db.execute("UPDATE %s SET server_name='TH45-OUTLINE' "
                       "WHERE server_name='WWW-THAILAND'" % tbl)
        except Exception:
            pass
    db.execute("INSERT OR REPLACE INTO meta(key, value) "
               "VALUES('th45_country_v6293', '1')")


def _seed_khp77777_all_servers_v6281(db):
    """v6.2.81 (user 2026-12-11 20:42 "@KHP77777 ကို
    ငါ့ဆာဗာအကုန်ပေးလိုက်", temporary — for his testing):
    khp77777 gets a parallel entry of his own for EVERY admin
    server entry, so in the bot and on the web he sees and can
    issue on all of admin's backends, like the other resellers'
    entries on shared backends. Admin keeps his own entries —
    nothing is transferred or re-owned, and sales attribution is
    untouched (keys he issues book under khp77777 via the normal
    issuer paths, never admin).

    Idempotent, on ensure_schema's raw connection (tuples,
    old-SQLite-3.31-safe SQL, does NOT commit):
    - Flag meta khp77777_all_servers_v6281 set when done; the
      seed then never runs again (deleting a cloned entry later
      does not recreate it).
    - A clone is skipped when khp77777 already owns an entry
      with the same name on the same backend (type + base_url +
      panel_path) — e.g. the TH157-OUTLINE entry from v6.2.78.
    - Clones copy name/country/type/base_url/panel_path/
      admin_user/admin_pw_enc/share_host/share_port/is_free/
      is_sales/sort_order/identity; owner='khp77777'.
    - Presets: admin's user_presets rows are copied with
      INSERT OR IGNORE, so tiers khp77777 already has keep
      their price and only missing tiers are added.
    - TEMPORARY / removable: the ids of the entries this seed
      created are recorded in meta
      khp77777_all_servers_v6281_entries (JSON list) so they
      can be removed cleanly later — see SPEC-v6281.md. Keys
      and sales created while testing live on the backends and
      in the sales records, not in the entry row, so removing
      the entries touches neither.
    No admin user / no khp77777 user / no admin servers yet ->
    nothing seeded, no flag, retried on the next start.
    Returns True when complete."""
    if db.execute(
            "SELECT value FROM meta WHERE "
            "key='khp77777_all_servers_v6281'").fetchone():
        return True
    tables = {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"users", "servers", "meta"} <= tables:
        return False
    if not db.execute(
            "SELECT 1 FROM users WHERE username='khp77777'"
            ).fetchone():
        return False
    cols = [r[1] for r in db.execute("PRAGMA table_info(servers)")]
    admin_rows = [dict(zip(cols, r)) for r in db.execute(
        "SELECT * FROM servers WHERE owner='admin' "
        "ORDER BY sort_order, id").fetchall()]
    if not admin_rows:
        return False
    now = int(time.time())
    mine = {(r[0], r[1], r[2], r[3] or "") for r in db.execute(
        "SELECT name, type, base_url, panel_path FROM servers "
        "WHERE owner='khp77777'").fetchall()}
    created = []
    for d in admin_rows:
        key = (d["name"], d["type"], d["base_url"],
               d.get("panel_path") or "")
        if key in mine:
            continue
        cur = db.execute(
            "INSERT INTO servers (name, country, type, base_url, "
            "panel_path, admin_user, admin_pw_enc, share_host, "
            "share_port, is_free, is_sales, sort_order, "
            "created_at, owner, identity) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "'khp77777', ?)",
            (d["name"], d["country"], d["type"], d["base_url"],
             d.get("panel_path") or "", d["admin_user"],
             d["admin_pw_enc"], d["share_host"], d["share_port"],
             d.get("is_free") or 0, d.get("is_sales") or 0,
             d.get("sort_order") or 0, now,
             d.get("identity") or ""))
        created.append(cur.lastrowid)
        mine.add(key)
    db.execute("""CREATE TABLE IF NOT EXISTS user_presets (
                      username TEXT NOT NULL,
                      protocol TEXT NOT NULL,
                      months INTEGER NOT NULL,
                      gb INTEGER NOT NULL,
                      price_ks INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (username, protocol, months, gb))""")
    for r in db.execute(
            "SELECT protocol, months, gb, price_ks FROM "
            "user_presets WHERE username='admin'").fetchall():
        db.execute(
            "INSERT OR IGNORE INTO user_presets (username, "
            "protocol, months, gb, price_ks) VALUES "
            "('khp77777', ?, ?, ?, ?)",
            (r[0], r[1], r[2], r[3]))
    db.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES"
        "('khp77777_all_servers_v6281_entries', ?)",
        (json.dumps(created),))
    db.execute(
        "INSERT OR IGNORE INTO meta(key, value) "
        "VALUES('khp77777_all_servers_v6281', '1')")
    return True


def clean_misattributed_stage_rows(db=None):
    """v6.2.46: delete sold_stage rows whose key-name tag proves a
    different owner than the row's owner (e.g. a WWW-tagged key staged
    under admin/sbh04/xxx09 — the Dec 5 leak: LoveLay 4x, KwayKway 3x).
    v6.2.50 (items 1+2+5): also delete staged rows that can never be
    sales — a *change / credit-tagged name (any owner), and an
    untagged name on a SHARED backend under anyone but admin (his
    2026-12-04 rule: untagged = KHP's). v6.2.58 (item 4): also delete
    staged rows for Don't-count keys (any owner — a key staged, then
    ticked in Edit, must drop before the freeze books it). Runs BEFORE the freeze inside
    stage_and_freeze_sold, on every complete overview scan, so a
    leaked day is repaired before midnight books it into the ledger.
    Idempotent: once the fixed scan re-stages correctly there is
    nothing left to delete. Only deletes rows the rules PROVE wrong
    (a reseller tag != row owner; a change/credit tag; an untagged
    shared-backend row under a non-admin); untagged rows on a
    single-owner server are never touched, and sold_ledger is never
    touched (a frozen day is FINAL — the v6.2.50 repair handles it).
    v6.2.68: rows a pending one-time ledger correction will move
    (see _pending_ledger_correction_targets) are never deleted —
    the repair must not eat the correction's row first.
    The right owner's row, when staged, stays; when it isn't staged
    yet, the 23:58 recount re-stages it before the freeze. Returns
    the number of rows deleted. Does NOT commit — the caller owns the
    transaction.
    """
    db = db or get_db()
    th_ids = {r[0] for r in db.execute(
        "SELECT id FROM servers WHERE type='marzban' "
        "AND base_url LIKE '%th-xi.giize.com%'").fetchall()}
    _servers = {}
    for _r in db.execute(
            "SELECT id, type, base_url, panel_path, owner "
            "FROM servers"):
        _servers[_r[0]] = dict(_r)
    _shared = {}
    _backend_owners = {}
    # v6.2.82: khp77777 test clones never make a backend
    # shared for attribution (see khp77777_clone_entry_ids) —
    # without this the repair doomed KYan/SawMoeYan's Dec 11
    # admin stage rows as "uncertain" on admin's own servers.
    _clones = khp77777_clone_entry_ids(db)
    for _sid, _s in _servers.items():
        _shared.setdefault(backend_key(_s), set()).add(_sid)
        if _sid not in _clones:
            _backend_owners.setdefault(
                backend_key(_s), set()).add(_s["owner"])
    # v6.2.75: non-stamp panel records per (server, name) and the
    # unassigned state, for the hard-rule check at the end.
    _nonstamp = {(r[0], r[1]) for r in db.execute(
        "SELECT server_id, name FROM panel_keys "
        "WHERE source != 'stamp'")}
    _unassigned = unassigned_state_map(db)
    # v6.2.76: sales-record proof — a staged row whose key has an
    # older ledger/stage row on this backend stands under the
    # proven owner (and is doomed under anyone else); conflicting
    # records doom it under every owner (uncertain — ask).
    _proof_map = sales_record_proof_map(db)
    doomed = []
    # v6.2.51 (item 3): a PENDING panel credit is never a sale —
    # a staged row for one, under ANY owner, is a pre-fix leak
    # (the credit key was counted on another entry of the same
    # shared backend). The credit entry is any entry of the
    # backend the staged row points at.
    _credit_owners = panel_credit_owners(db)
    # v6.2.58 (item 4): names ticked "Don't count this key as a
    # sale" — a staged row for one, under ANY owner, is a leak the
    # next scan must drop before the freeze (the key was staged,
    # then ticked in Edit — or staged by an older scan).
    _dc_owners = dont_count_owners(db)
    # v6.2.53 (item 3): panel-recorded issuers, for the check below
    # — 'add' rows keyed by (server_id, name), and 'move' rows
    # reached through the move record (a moved sale's staged row
    # points at its SOURCE entry, while the issuer rode along to
    # the destination's 'move' row).
    _issuers = {}
    _move_issuers = {}
    for _r in db.execute(
            "SELECT server_id, name, issuer, source FROM panel_keys "
            "WHERE issuer != ''"):
        if _r["source"] == "add":
            _issuers[(_r["server_id"], _r["name"])] = _r["issuer"]
        elif _r["source"] == "move":
            _move_issuers[(_r["server_id"], _r["name"])] = _r["issuer"]
    _move_dest = {}
    for _r in db.execute(
            "SELECT from_server_id, key_name, to_server_id "
            "FROM panel_moves"):
        _move_dest.setdefault((_r["from_server_id"], _r["key_name"]),
                              _r["to_server_id"])
    # v6.2.67 (item 5): every move per key name, for the
    # move-phantom doom below.
    _moves_by_name = {}
    for _r in db.execute(
            "SELECT key_name, from_server_id, to_server_id "
            "FROM panel_moves"):
        _moves_by_name.setdefault(_r["key_name"], []).append(
            (_r["from_server_id"], _r["to_server_id"]))
    # v6.2.68: rows a pending one-time ledger correction will move
    # (see _pending_ledger_correction_targets) are never deleted —
    # the repair must not eat the correction's row first (YawYing,
    # v6.2.67: her staged admin row was deleted, so the freeze had
    # nothing to book and the ledger fix found nothing to move).
    _pending = _pending_ledger_correction_targets(db)
    # v6.2.96: a staged row backed by an extension sale stands
    # under its editor even when the name tag points elsewhere.
    try:
        _ext_backed = {(r[0], r[1], r[2], r[3]) for r in db.execute(
            "SELECT sale_date, owner, server_id, name "
            "FROM extension_sales")}
    except sqlite3.Error:
        _ext_backed = set()
    for r in db.execute(
            "SELECT sale_date, owner, server_id, name FROM sold_stage"):
        if (r["sale_date"], r["owner"], r["server_id"],
                r["name"]) in _ext_backed:
            continue
        _name = r["name"]
        # v6.2.68: skip a staged row a pending ledger correction
        # will move. Belt and braces: proven_owner_for_stage
        # already keeps a www93 YawYing row on server 65 (the
        # credit_paid audit proves www93), but a www93 row staged
        # on a sibling entry (34/64 — the audit names only 65)
        # would fall through to the untagged-shared rule below and
        # be doomed, so the exemption covers every server/owner
        # shape of the row.
        if (r["sale_date"], _name) in _pending:
            continue
        # v6.2.86: a TEST-reseller staged row is never a sale.
        if r["owner"] == TEST_RESELLER:
            doomed.append((r["sale_date"], r["owner"],
                           r["server_id"], _name))
            continue
        # v6.2.50 (items 1+2): a change / credit-tagged name is
        # never a sale, under any owner.
        if is_change_key(_name) or is_credit_tagged(_name):
            doomed.append((r["sale_date"], r["owner"],
                           r["server_id"], _name))
            continue
        _srv = _servers.get(r["server_id"])
        if _srv is not None and credit_sids_on_backend(
                _name, _shared.get(backend_key(_srv), ()), _credit_owners):
            doomed.append((r["sale_date"], r["owner"],
                           r["server_id"], _name))
            continue
        # v6.2.58 (item 4): a Don't-count key is never a sale —
        # same backend-scoped check as the credit rule above. An
        # unknown server id (deleted server) cannot be proven
        # shared, so only its own row is checked.
        _dc_doomed = False
        if _srv is not None:
            _dc_doomed = bool(dont_count_sids_on_backend(
                _name, _shared.get(backend_key(_srv), ()), _dc_owners))
        elif r["server_id"] in _dc_owners.get(_name, ()):
            _dc_doomed = True
        if _dc_doomed:
            doomed.append((r["sale_date"], r["owner"],
                           r["server_id"], _name))
            continue
        # v6.2.67 (item 5): MOVE-PHANTOM doom. A move writes the
        # issuer only on the DESTINATION entry's row; sibling
        # entries of the same shared backend carry bare stamps,
        # and the old stager staged the first-sight on a sibling
        # stamp as an admin sale (WarWarKhaing / WittYeeCho on
        # server 64). A staged row is a phantom when a move exists
        # whose destination is on this row's backend AND this row's
        # server is neither the move's source nor its destination.
        # The original sale re-added on the source server is never
        # doomed: its server IS from_server_id.
        _phantom = False
        if _srv is not None:
            _bk_sids = _shared.get(backend_key(_srv), ())
            for _from_sid, _to_sid in _moves_by_name.get(_name, ()):
                if _to_sid in _bk_sids and r["server_id"] not in (
                        _from_sid, _to_sid):
                    _phantom = True
                    break
        if _phantom:
            doomed.append((r["sale_date"], r["owner"],
                           r["server_id"], _name))
            continue
        # v6.2.67 (item 5): AUDIT-PROVEN owner. When the latest
        # audit event for this (server, name) on the sale's own day
        # names an owner, that proof decides the row: doom it when
        # it names someone else (YawYing: credit_paid by www93 on
        # 2026-12-10 — her admin row is doomed), KEEP it when it
        # names this row's owner — skipping the issuer/tag/untagged
        # checks below, so the repair can never delete a
        # correctly-attributed reseller row whose issuer was lost.
        _proven = proven_owner_for_stage(
            db, r["server_id"], _name,
            datetime.fromisoformat(r["sale_date"]).date())
        if _proven is not None:
            if _proven != r["owner"]:
                doomed.append((r["sale_date"], r["owner"],
                               r["server_id"], _name))
            continue
        # v6.2.53 (item 3): a panel-recorded issuer OVERRIDES the
        # tag and untagged-shared rules below — a staged row under
        # its recorded issuer is CORRECT, never doomed; a staged
        # row under anyone else, when an issuer is recorded on this
        # backend, is still misattributed. A moved sale's issuer is
        # reached through its move record (see above).
        _iss = None
        if _srv is not None:
            for _sid in _shared.get(backend_key(_srv), ()):
                _iss = _issuers.get((_sid, _name))
                if _iss:
                    break
        if not _iss:
            _dest = _move_dest.get((r["server_id"], _name))
            if _dest is not None:
                _iss = _move_issuers.get((_dest, _name))
        if _iss:
            if _iss != r["owner"]:
                doomed.append((r["sale_date"], r["owner"],
                               r["server_id"], _name))
            continue
        t = tag_owner_for_name(_name,
                               th_xi=r["server_id"] in th_ids)
        if t and t != r["owner"]:
            doomed.append((r["sale_date"], r["owner"],
                           r["server_id"], _name))
        elif t is None:
            # v6.2.75 HARD RULE: an untagged staged row stands
            # only under the owner sale_bucket_owner proves —
            # a reseller's own server is that reseller's (never
            # admin), admin only on admin's own single-owner
            # servers, and a genuinely uncertain shared-backend
            # row is doomed under EVERY owner (it belongs in
            # the unassigned list, not in a guessed list; the
            # scan records it there). An admin-assigned row
            # stands under its chosen owner. The Khin trio is
            # doomed under every owner, always. An unknown
            # server id (deleted server) cannot be proven, so
            # it is left alone.
            _srv = _servers.get(r["server_id"])
            if _name in KHIN_TRIO:
                doomed.append((r["sale_date"], r["owner"],
                               r["server_id"], _name))
            elif _srv is not None:
                _bk = backend_key(_srv)
                _st = _unassigned.get(
                    (_backend_key_str(_bk), _name))
                _proof_entries = [
                    e for e in _proof_map.get(
                        (_backend_key_str(_bk), _name), ())
                    if e[1] != r["sale_date"]]
                _proof = proof_owner(_proof_entries)
                if _proof is not None:
                    # v6.2.76: sales-record proof decides ('' =
                    # conflicting records: doomed under every
                    # owner, it belongs in unassigned). Proof
                    # OLDER than this staged row means the sale
                    # is already booked on its own day — this
                    # row is a re-stage phantom, doomed even
                    # under the proven owner.
                    if _proof != r["owner"] or \
                            proof_latest_date(_proof_entries) \
                            < r["sale_date"]:
                        doomed.append((r["sale_date"], r["owner"],
                                       r["server_id"], _name))
                elif _st and _st[0] in ("assigned", "resolved") \
                        and _st[1]:
                    if _st[1] != r["owner"]:
                        doomed.append((r["sale_date"], r["owner"],
                                       r["server_id"], _name))
                else:
                    _has_ns = any(
                        (_sid, _name) in _nonstamp
                        for _sid in _shared.get(_bk, ()))
                    _want = sale_bucket_owner(
                        None, None, _srv["owner"],
                        _backend_owners.get(_bk, ()),
                        has_nonstamp_record=_has_ns)
                    if _want != r["owner"]:
                        doomed.append((r["sale_date"], r["owner"],
                                       r["server_id"], _name))
    for d, o, sid, n in doomed:
        db.execute(
            "DELETE FROM sold_stage WHERE sale_date=? AND owner=? "
            "AND server_id=? AND name=?", (d, o, sid, n))
    return len(doomed)


def _fix_ledger_tag_v6249(db):
    """v6.2.49 (item 1): ONE-TIME correction of the frozen sold_ledger
    rows for 2026-11-30..2026-12-04. Those days were staged/frozen
    before v6.2.46, when a shared-backend key counted under EVERY
    entry owner's scan instead of its name TAG (X-tagged -> X only;
    WWW/W/www-tagged -> WWW only; SBH anywhere in the name -> SBH
    only; untagged = the entry owner). Verified against the Dec 6
    03:35 backup before shipping: 765 rows in the window; the fix
    deletes 27 duplicate rows and reassigns 2 (admin -12 keys /
    -60,000 Ks, SBH -5 / -30,000, WWW -6 / -39,000, X -4 / -24,000).
    Works purely from sold_ledger + servers — key_first_seen /
    panel_keys are incomplete for this window (TH-XI/Marzban never
    stamps, deleted keys are pruned), so they are never consulted.
    Scope is strict: sold_ledger only, those 5 dates only, shared
    backends only (resolved live from the servers table via
    backend_key — never hardcoded ids); untagged rows are never
    touched (the panel can't tell whose they are); Dec 5+ rows are
    already clean (frozen after v6.2.46). A reassign moves owner AND
    server_id AND server_name together (DELETE + INSERT — both are
    PK columns, and an owner-only UPDATE would leave the row
    pointing at an entry the new owner can't open). Guarded by the
    meta flag ledger_tag_fix_v6249, so a second run finds nothing to
    change. Does NOT commit — the caller owns the transaction.
    Returns (groups_fixed, rows_deleted, rows_reassigned)."""
    if db.execute(
            "SELECT value FROM meta WHERE key="
            "'ledger_tag_fix_v6249'").fetchone():
        return (0, 0, 0)
    servers = {}
    for _sid, _typ, _url, _path, _own, _nm in db.execute(
            "SELECT id, type, base_url, panel_path, owner, name "
            "FROM servers"):
        servers[_sid] = ({"type": _typ, "base_url": _url or "",
                          "panel_path": _path or ""}, _own, _nm or "")
    by_backend = {}
    for _sid, (_s, _own, _nm) in servers.items():
        by_backend.setdefault(backend_key(_s), {})[_sid] = (_own, _nm)
    shared = {bk: ent for bk, ent in by_backend.items()
              if len(ent) > 1}
    groups = {}
    for _row in db.execute(
            "SELECT sale_date, owner, server_id, name, months, "
            "country, server_name, created_at, protocol, gb "
            "FROM sold_ledger WHERE sale_date>='2026-11-30' "
            "AND sale_date<='2026-12-04'"):
        _sid = _row[2]
        if _sid not in servers:
            continue
        _bk = backend_key(servers[_sid][0])
        if _bk not in shared:
            continue
        _tag = tag_owner_for_name(
            _row[3], th_xi=_is_th_xi_entry(servers[_sid][0]))
        if _tag is None:
            continue  # untagged: leave as-is
        groups.setdefault((_row[0], _bk, _row[3]), []).append(_row)
    fixed_groups = deleted = reassigned = 0
    for (_d, _bk, _name), _rows in sorted(groups.items()):
        _tag = tag_owner_for_name(
            _name, th_xi=_is_th_xi_entry(
                servers[_rows[0][2]][0]))
        _tag_sid = None
        _tag_sname = ""
        for _sid, (_own, _nm) in shared[_bk].items():
            if _own == _tag:
                _tag_sid, _tag_sname = _sid, _nm
                break
        if _tag_sid is None:
            continue  # tag owner has no entry here — leave
        _ordered = sorted(_rows, key=lambda r: (r[2], r[1]))
        _keep_key = None
        for _r in _ordered:
            if _r[1] == _tag and _r[2] == _tag_sid:
                _keep_key = (_r[0], _r[1], _r[2], _r[3])
                break
        if _keep_key is None:
            for _r in _ordered:
                if _r[1] == _tag:
                    _keep_key = (_r[0], _r[1], _r[2], _r[3])
                    break
        _group_deleted = 0
        _group_reassigned = 0
        _reassigned_src_key = None
        if _keep_key is None:
            # No row under the tag owner at all: reassign the first
            # row (deterministic order) to the tag owner/entry.
            _r0 = _ordered[0]
            _reassigned_src_key = (_r0[0], _r0[1], _r0[2], _r0[3])
            db.execute(
                "DELETE FROM sold_ledger WHERE sale_date=? AND "
                "owner=? AND server_id=? AND name=?",
                _reassigned_src_key)
            db.execute(
                "INSERT OR IGNORE INTO sold_ledger "
                "(sale_date, owner, server_id, name, months, "
                "country, server_name, created_at, protocol, gb) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_r0[0], _tag, _tag_sid, _r0[3], _r0[4], _r0[5],
                 _tag_sname, _r0[7], _r0[8], _r0[9]))
            _keep_key = (_r0[0], _tag, _tag_sid, _r0[3])
            reassigned += 1
            _group_reassigned = 1
        for _r in _rows:
            _k = (_r[0], _r[1], _r[2], _r[3])
            if _k == _keep_key or _k == _reassigned_src_key:
                continue
            db.execute(
                "DELETE FROM sold_ledger WHERE sale_date=? AND "
                "owner=? AND server_id=? AND name=?", _k)
            deleted += 1
            _group_deleted += 1
        if _group_deleted or _group_reassigned:
            fixed_groups += 1
    if fixed_groups or deleted or reassigned:
        print("v6.2.49 ledger tag fix: %d groups, %d rows deleted, "
              "%d rows reassigned" % (fixed_groups, deleted, reassigned),
              file=sys.stderr, flush=True)
    db.execute("INSERT OR IGNORE INTO meta(key, value) "
               "VALUES('ledger_tag_fix_v6249', '1')")
    return (fixed_groups, deleted, reassigned)


def _fix_ledger_tag_v6250(db):
    """v6.2.50 (item 5): ONE-TIME completion of the shared-server tag
    attribution across ALL frozen dates. The v6.2.49 fix covered only
    Nov 30–Dec 4 and deliberately skipped untagged rows; untagged keys
    on shared backends stayed booked once per row (up to 4x on TH-XI)
    and *change / credit-tagged keys stayed in the ledger as sales.
    Works purely from sold_ledger + servers — key_first_seen /
    panel_keys are incomplete for old dates, so they are never
    consulted. Shared backends are resolved live from the servers
    table via backend_key() — never hardcoded ids. For each
    (sale_date, backend, name) group on a shared backend: a
    *change / credit-tagged name loses ALL its rows (never a sale);
    any other name keeps exactly ONE row — under the tag owner if
    tagged, under admin if untagged (his 2026-12-04 rule: untagged =
    KHP's) — preferring a row already under the right owner on the
    right owner's entry on the backend, else a row under the right
    owner, else reassigning the first row (deterministic order) to
    the right owner + right entry (DELETE + INSERT moving owner AND
    server_id AND server_name together — both are PK columns; when
    the right owner has no entry on the backend, the entry stays the
    first row's entry and only the owner changes). Same-owner rows on
    two DIFFERENT backends are never merged (they may be two genuine
    sales). Solo-backend rows are never touched. Guarded by the meta
    flag ledger_tag_fix_v6250, so a second run finds nothing to
    change. Does NOT commit — the caller owns the transaction.
    Returns (groups_fixed, rows_deleted, rows_reassigned, deltas)
    where deltas maps (sale_date, owner) -> [dkeys, dmoney] (money
    per row via _price_for_row: stored actual price first, else the
    owner's own presets, read with this same db connection — never
    get_db(), which would re-enter ensure_schema). Prints the
    summary plus per-date per-owner deltas to stderr."""
    if db.execute(
            "SELECT value FROM meta WHERE key="
            "'ledger_tag_fix_v6250'").fetchone():
        return (0, 0, 0, {})
    servers = {}
    for _sid, _typ, _url, _path, _own, _nm in db.execute(
            "SELECT id, type, base_url, panel_path, owner, name "
            "FROM servers"):
        servers[_sid] = ({"type": _typ, "base_url": _url or "",
                          "panel_path": _path or ""}, _own, _nm or "")
    by_backend = {}
    for _sid, (_s, _own, _nm) in servers.items():
        by_backend.setdefault(backend_key(_s), {})[_sid] = (_own, _nm)
    shared = {bk: ent for bk, ent in by_backend.items()
              if len(ent) > 1}
    _presets_cache = {}

    def _presets_for(_owner):
        if _owner not in _presets_cache:
            _out = {"outline": [], "vless": []}
            for _r in db.execute(
                    "SELECT protocol, months, gb, price_ks "
                    "FROM user_presets WHERE username=?",
                    (_owner,)).fetchall():
                _out[_r[0]].append({"months": _r[1], "gb": _r[2],
                                    "price": _r[3]})
            _presets_cache[_owner] = _out
        return _presets_cache[_owner]

    def _row_price(_owner, _row):
        return _price_for_row(_owner, {
            "months": _row[4], "protocol": _row[8] or "",
            "gb": _row[9], "price_ks": _row[10] or 0},
            _presets_for(_owner))

    groups = {}
    for _row in db.execute(
            "SELECT sale_date, owner, server_id, name, months, "
            "country, server_name, created_at, protocol, gb, price_ks "
            "FROM sold_ledger"):
        _sid = _row[2]
        if _sid not in servers:
            continue
        _bk = backend_key(servers[_sid][0])
        if _bk not in shared:
            continue
        groups.setdefault((_row[0], _bk, _row[3]), []).append(_row)
    fixed_groups = deleted = reassigned = 0
    deltas = {}

    def _bump(_date, _owner, _dk, _dm):
        _d = deltas.setdefault((_date, _owner), [0, 0])
        _d[0] += _dk
        _d[1] += _dm

    for (_d, _bk, _name), _rows in sorted(groups.items()):
        if is_change_key(_name) or is_credit_tagged(_name):
            for _r in _rows:
                db.execute(
                    "DELETE FROM sold_ledger WHERE sale_date=? AND "
                    "owner=? AND server_id=? AND name=?",
                    (_r[0], _r[1], _r[2], _r[3]))
                _bump(_d, _r[1], -1, -_row_price(_r[1], _r))
                deleted += 1
            fixed_groups += 1
            continue
        _tag = tag_owner_for_name(
            _name, th_xi=_is_th_xi_entry(
                servers[_rows[0][2]][0]))
        _right_owner = _tag or "admin"
        _right_sid = _right_sname = None
        for _sid, (_own, _nm) in shared[_bk].items():
            if _own == _right_owner:
                _right_sid, _right_sname = _sid, _nm
                break
        _ordered = sorted(_rows, key=lambda r: (r[2], r[1]))
        if _right_sid is None:
            # Right owner has no entry on this backend: keep the
            # first row's entry (deterministically ordered), change
            # only the owner — the entry name comes from the
            # servers table, like the right-owner branch.
            _right_sid = _ordered[0][2]
            _right_sname = shared[_bk][_right_sid][1]
        _keep_key = None
        for _r in _ordered:
            if _r[1] == _right_owner and _r[2] == _right_sid:
                _keep_key = (_r[0], _r[1], _r[2], _r[3])
                break
        if _keep_key is None:
            for _r in _ordered:
                if _r[1] == _right_owner:
                    _keep_key = (_r[0], _r[1], _r[2], _r[3])
                    break
        _group_deleted = 0
        _group_reassigned = 0
        _handled = set()
        if _keep_key is None:
            _r0 = _ordered[0]
            _reassigned_src_key = (_r0[0], _r0[1], _r0[2], _r0[3])
            _r0_price = _row_price(_r0[1], _r0)
            db.execute(
                "DELETE FROM sold_ledger WHERE sale_date=? AND "
                "owner=? AND server_id=? AND name=?",
                _reassigned_src_key)
            _handled.add(_reassigned_src_key)
            # The ledger PK is (sale_date, server_id, name) —
            # owner is NOT in it. A row may already sit on the
            # right entry under another owner (e.g. an admin row
            # staged on a reseller's entry by the v6.2.50 live
            # scan); the INSERT below would conflict with it, so
            # delete it first — it is in this group and is deleted
            # anyway. Counted once, here.
            for _r in _rows:
                _k = (_r[0], _r[1], _r[2], _r[3])
                if _k in _handled or _r[2] != _right_sid:
                    continue
                db.execute(
                    "DELETE FROM sold_ledger WHERE sale_date=? AND "
                    "owner=? AND server_id=? AND name=?", _k)
                _handled.add(_k)
                _bump(_d, _r[1], -1, -_row_price(_r[1], _r))
                deleted += 1
                _group_deleted += 1
            db.execute(
                "INSERT OR IGNORE INTO sold_ledger "
                "(sale_date, owner, server_id, name, months, "
                "country, server_name, created_at, protocol, gb, "
                "price_ks) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_r0[0], _right_owner, _right_sid, _r0[3], _r0[4],
                 _r0[5], _right_sname, _r0[7], _r0[8], _r0[9],
                 _r0[10]))
            _bump(_d, _r0[1], -1, -_r0_price)
            # The row's money moves with it — repriced under the
            # NEW owner's presets (a stored actual price is the
            # same for both; a preset price differs per owner).
            _bump(_d, _right_owner, 1, _row_price(_right_owner, _r0))
            _keep_key = (_r0[0], _right_owner, _right_sid, _r0[3])
            reassigned += 1
            _group_reassigned = 1
        for _r in _rows:
            _k = (_r[0], _r[1], _r[2], _r[3])
            if _k == _keep_key or _k in _handled:
                continue
            db.execute(
                "DELETE FROM sold_ledger WHERE sale_date=? AND "
                "owner=? AND server_id=? AND name=?", _k)
            _bump(_d, _r[1], -1, -_row_price(_r[1], _r))
            deleted += 1
            _group_deleted += 1
        if _group_deleted or _group_reassigned:
            fixed_groups += 1
    if fixed_groups or deleted or reassigned:
        print("v6.2.50 ledger tag fix: %d groups, %d rows deleted, "
              "%d rows reassigned" % (fixed_groups, deleted, reassigned),
              file=sys.stderr, flush=True)
        for (_d, _o) in sorted(deltas):
            _dk, _dm = deltas[(_d, _o)]
            if _dk or _dm:
                print("v6.2.50 ledger tag fix %s %s: %+d keys, "
                      "%+d Ks" % (_d, _o, _dk, _dm),
                      file=sys.stderr, flush=True)
    db.execute("INSERT OR IGNORE INTO meta(key, value) "
               "VALUES('ledger_tag_fix_v6250', '1')")
    return (fixed_groups, deleted, reassigned, deltas)


def _fix_aung_v6253(db):
    """v6.2.53 (item 4): one-time correction of the Aung case — the
    key Aung__7_6_2027 on SBH-JP-PREMIUM (shared backend) was issued
    on credit by WWW, edited to 6M / 1550 GB, then Paid — and the
    panel booked it as ADMIN's Dec 7 sale at 10,000 Ks (the credit
    row was deleted on Paid, the key has no tag, and the
    untagged-shared rule buckets to admin). It must be WWW's Dec 7
    sale, 6M, 25,000 Ks (WWW's 6M preset). The server ids are
    resolved by server NAME (SBH-JP-PREMIUM), never hardcoded — the
    record may sit on either entry of the backend (64 or 65).
    Covers both states at install time: Paid already tapped (fix
    the staged/frozen Dec 7 rows) or still credit (fix the credit
    entry + panel record, so Paid books it right). The panel record
    takes issuer='www93' + price 25,000, so every later scan keeps
    it under WWW. Idempotent and guarded by the meta flag
    aung_fix_v6253. Does NOT commit — the caller owns the
    transaction. Returns (rows_changed,)."""
    if db.execute(
            "SELECT value FROM meta WHERE key='aung_fix_v6253'"
            ).fetchone():
        return (0,)
    _name = "Aung__7_6_2027"
    _day = "2026-12-07"
    _sids = [r[0] for r in db.execute(
        "SELECT id FROM servers WHERE name LIKE '%SBH-JP-PREMIUM%'"
        ).fetchall()]
    changed = 0
    if _sids:
        _ph = ",".join("?" for _ in _sids)
        # The panel record: issuer = WWW, final price 25,000 Ks.
        # (The GB is the server's own record — the panel never
        # stores a GB per key; the scan reads the live limit.)
        _cur = db.execute(
            "UPDATE panel_keys SET issuer='www93', "
            "actual_price_ks=25000 WHERE name=? AND server_id IN (%s)"
            % _ph, (_name, *_sids)).rowcount
        changed += _cur or 0
        # Still credit: the pending entry takes the final terms
        # under WWW (months 6, GB 1550, price 25,000).
        _cur = db.execute(
            "UPDATE panel_credits SET owner='www93', months=6, "
            "gb=1550, price_ks=25000 WHERE name=? AND server_id "
            "IN (%s)" % _ph, (_name, *_sids)).rowcount
        changed += _cur or 0
        # WWW's entry on this backend (the tap target for the row).
        _www = db.execute(
            "SELECT id, name FROM servers WHERE "
            "name LIKE '%SBH-JP-PREMIUM%' AND owner='www93'"
            ).fetchone()
        _www_sid = _www[0] if _www else None
        _www_name = _www[1] if _www else ""
        # Already staged / frozen as Dec 7: re-book under WWW at
        # 6M / 25,000 Ks (targeted one-row fix only — Dec 7 only,
        # this name only, these servers only). The row moves to
        # WWW's entry when no row already sits there (the PK is
        # sale_date, server_id, name); a duplicate on the other
        # entry is dropped (it would double-count the same sale).
        for _tbl in ("sold_stage", "sold_ledger"):
            _rows = db.execute(
                "SELECT server_id FROM %s WHERE sale_date=? AND "
                "name=? AND server_id IN (%s)" % (_tbl, _ph),
                (_day, _name, *_sids)).fetchall()
            for _rr in _rows:
                _sid = _rr[0]
                if _www_sid is not None and _sid != _www_sid:
                    _exists = db.execute(
                        "SELECT 1 FROM %s WHERE sale_date=? AND "
                        "server_id=? AND name=?" % _tbl,
                        (_day, _www_sid, _name)).fetchone()
                    if _exists:
                        db.execute(
                            "DELETE FROM %s WHERE sale_date=? AND "
                            "server_id=? AND name=?" % _tbl,
                            (_day, _sid, _name))
                        changed += 1
                        continue
                    db.execute(
                        "UPDATE %s SET server_id=?, server_name=?, "
                        "owner='www93', months=6, price_ks=25000 "
                        "WHERE sale_date=? AND server_id=? AND name=?"
                        % _tbl,
                        (_www_sid, _www_name, _day, _sid, _name))
                    changed += 1
                else:
                    db.execute(
                        "UPDATE %s SET owner='www93', months=6, "
                        "price_ks=25000 WHERE sale_date=? AND "
                        "server_id=? AND name=?" % _tbl,
                        (_day, _sid, _name))
                    changed += 1
    if changed:
        print("v6.2.53 Aung fix: %d rows corrected to www93 / 6M / "
              "25000 Ks" % changed, file=sys.stderr, flush=True)
    db.execute("INSERT OR IGNORE INTO meta(key, value) "
               "VALUES('aung_fix_v6253', '1')")
    return (changed,)


def _fix_aung_v6254(db):
    """v6.2.54 (item 1): one-time correction of the Aung/Aungw case —
    SUPERSEDES the v6.2.53 fix. WWW renamed the key to "Aungw"
    (adding the W tag, 11:07 AM Dec 7) BEFORE v6.2.53 was installed,
    so _fix_aung_v6253 — which matches ONLY "Aung__7_6_2027" — found
    no rows, set its flag, and never re-ran; the renamed key stayed
    booked as ADMIN's Dec 7 sale (a bare trailing 'w' is NOT a WWW
    tag — the tag rule is unchanged). This fix matches BOTH names and
    is gated by its OWN flag, so it runs even though aung_fix_v6253
    is already set. Result: the Dec 7 row moves to WWW's list as 6M
    / 25,000 Ks, and the panel record takes issuer='www93' + price
    25,000 so later scans keep it under WWW. The two names are the
    SAME physical key renamed, so if Dec 7 rows exist under BOTH
    names in one table, the stale old-name row is dropped — the sale
    must never count twice. Idempotent and guarded by the meta flag
    aung_fix_v6254. Does NOT commit — the caller owns the
    transaction. Returns (rows_changed,)."""
    if db.execute(
            "SELECT value FROM meta WHERE key='aung_fix_v6254'"
            ).fetchone():
        return (0,)
    _day = "2026-12-07"
    _sids = [r[0] for r in db.execute(
        "SELECT id FROM servers WHERE name LIKE '%SBH-JP-PREMIUM%'"
        ).fetchall()]
    changed = 0
    if _sids:
        _ph = ",".join("?" for _ in _sids)
        # WWW's entry on this backend (the tap target for the row).
        _www = db.execute(
            "SELECT id, name FROM servers WHERE "
            "name LIKE '%SBH-JP-PREMIUM%' AND owner='www93'"
            ).fetchone()
        _www_sid = _www[0] if _www else None
        _www_name = _www[1] if _www else ""
        # The live name first, then the pre-rename name.
        for _name in ("Aungw", "Aung__7_6_2027"):
            # The panel record: issuer = WWW, final price 25,000 Ks.
            _cur = db.execute(
                "UPDATE panel_keys SET issuer='www93', "
                "actual_price_ks=25000 WHERE name=? AND server_id "
                "IN (%s)" % _ph, (_name, *_sids)).rowcount
            changed += _cur or 0
            # Still credit: the pending entry takes the final terms
            # under WWW (months 6, GB 1550, price 25,000).
            _cur = db.execute(
                "UPDATE panel_credits SET owner='www93', months=6, "
                "gb=1550, price_ks=25000 WHERE name=? AND server_id "
                "IN (%s)" % _ph, (_name, *_sids)).rowcount
            changed += _cur or 0
            # Already staged / frozen as Dec 7: re-book under WWW
            # at 6M / 25,000 Ks (targeted one-row fix only — Dec 7
            # only, these names only, these servers only). The row
            # moves to WWW's entry when no row already sits there
            # (the PK is sale_date, server_id, name); a duplicate
            # on the other entry is dropped (it would double-count
            # the same sale). When the LIVE name ("Aungw") already
            # has a Dec 7 row on WWW's entry, a stale old-name row
            # for the same key is dropped outright — the rename
            # already moved the sale, it must never count twice.
            for _tbl in ("sold_stage", "sold_ledger"):
                _rows = db.execute(
                    "SELECT server_id FROM %s WHERE sale_date=? AND "
                    "name=? AND server_id IN (%s)" % (_tbl, _ph),
                    (_day, _name, *_sids)).fetchall()
                for _rr in _rows:
                    _sid = _rr[0]
                    if _name == "Aung__7_6_2027" \
                            and _www_sid is not None:
                        _live = db.execute(
                            "SELECT 1 FROM %s WHERE sale_date=? AND "
                            "server_id=? AND name='Aungw'" % _tbl,
                            (_day, _www_sid)).fetchone()
                        if _live:
                            db.execute(
                                "DELETE FROM %s WHERE sale_date=? AND "
                                "server_id=? AND name=?" % _tbl,
                                (_day, _sid, _name))
                            changed += 1
                            continue
                    if _www_sid is not None and _sid != _www_sid:
                        _exists = db.execute(
                            "SELECT 1 FROM %s WHERE sale_date=? AND "
                            "server_id=? AND name=?" % _tbl,
                            (_day, _www_sid, _name)).fetchone()
                        if _exists:
                            db.execute(
                                "DELETE FROM %s WHERE sale_date=? AND "
                                "server_id=? AND name=?" % _tbl,
                                (_day, _sid, _name))
                            changed += 1
                            continue
                        db.execute(
                            "UPDATE %s SET server_id=?, server_name=?, "
                            "owner='www93', months=6, price_ks=25000 "
                            "WHERE sale_date=? AND server_id=? AND name=?"
                            % _tbl,
                            (_www_sid, _www_name, _day, _sid, _name))
                        changed += 1
                    else:
                        db.execute(
                            "UPDATE %s SET owner='www93', months=6, "
                            "price_ks=25000 WHERE sale_date=? AND "
                            "server_id=? AND name=?" % _tbl,
                            (_day, _sid, _name))
                        changed += 1
    if changed:
        print("v6.2.54 Aung/Aungw fix: %d rows corrected to www93 / "
              "6M / 25000 Ks" % changed, file=sys.stderr, flush=True)
    db.execute("INSERT OR IGNORE INTO meta(key, value) "
               "VALUES('aung_fix_v6254', '1')")
    return (changed,)


def _fix_aung_v6255(db):
    """v6.2.55 (item 1): one-time correction of the Aung/Aungw case —
    SUPERSEDES the v6.2.53 and v6.2.54 fixes, which BOTH missed.
    Why they missed (verified from code, not guessed): the overview
    scan re-derives the owner on EVERY scan from the LIVE key name
    via issuer_for_backend(name, backend_ids, panel_issuers("add"))
    — panel_issuers reads panel_keys WHERE source='add' AND
    issuer != '', keyed by (server_id, name). The v6.2.54 fix only
    touched rows WHERE name IN ('Aungw', 'Aung__7_6_2027') AND
    server_id IN (entries named LIKE '%SBH-JP-PREMIUM%' = 64, 65).
    It misses the row when (a) the panel_keys row is still under
    the OLD name while the live name is 'Aungw' (the rename never
    propagated to panel_keys) — the scan looks up 'Aungw' and finds
    nothing; (b) the row sits on entry 34 (SBH-PREMIUM-JP, the same
    backend, whose name does NOT contain 'SBH-JP-PREMIUM'); (c) the
    row's source is still 'credit' (panel_issuers never sees it).
    In any of those cases the scan re-derives admin (untagged-shared
    rule) on the next overview scan and re-stages the admin row —
    undoing the staging-only fix. That is why Aungw is STILL in
    KHP's list after the v6.2.54 install (user's 12:02 screenshot).
    This fix repairs the PANEL RECORD, so the scan itself derives
    WWW: it resolves the backend by BASE_URL (the (type, base_url,
    panel_path) triple — entries 34, 64, 65), never by name LIKE;
    it unifies BOTH names to the live name 'Aungw' on ALL THREE
    entries, ANY source (issuer='www93', actual_price_ks=25000,
    source='add' — a still-credit key stays excluded from sales by
    the v6.2.51 panel_credits guard, never by panel_keys source, so
    flipping it cannot book a credit as a sale before Paid); it
    creates the panel record when none exists (staging-only state);
    and it re-books the Dec 7 staging + frozen rows under WWW at
    6M / 25,000 Ks with exactly ONE row surviving, never twice,
    never zero. Idempotent and guarded by the meta flag
    aung_fix_v6255. Does NOT commit — the caller owns the
    transaction. Returns (rows_changed,)."""
    if db.execute(
            "SELECT value FROM meta WHERE key='aung_fix_v6255'"
            ).fetchone():
        return (0,)
    _day = "2026-12-07"
    _live = "Aungw"
    _old = "Aung__7_6_2027"
    # The backend, by BASE_URL: every server sharing the jp-premium
    # (type, base_url, panel_path) triple is the same backend
    # (34 SBH-PREMIUM-JP + 64/65 SBH-JP-PREMIUM). NEVER by name
    # LIKE: 'SBH-PREMIUM-JP' does not contain 'SBH-JP-PREMIUM',
    # so the v6.2.53/54 fixes never saw entry 34.
    _anchor = db.execute(
        "SELECT type, base_url, panel_path FROM servers "
        "WHERE base_url LIKE '%jp-premium%'").fetchone()
    if _anchor is None:
        db.execute("INSERT OR IGNORE INTO meta(key, value) "
                   "VALUES('aung_fix_v6255', '1')")
        return (0,)
    _sids = [r[0] for r in db.execute(
        "SELECT id FROM servers WHERE type=? AND base_url=? "
        "AND COALESCE(panel_path, '')=?",
        (_anchor[0], _anchor[1], _anchor[2] or "")).fetchall()]
    if not _sids:
        db.execute("INSERT OR IGNORE INTO meta(key, value) "
                   "VALUES('aung_fix_v6255', '1')")
        return (0,)
    _ph = ",".join("?" for _ in _sids)
    _www = db.execute(
        "SELECT id, name FROM servers WHERE id IN (%s) "
        "AND owner='www93'" % _ph, tuple(_sids)).fetchone()
    _www_sid = _www[0] if _www else None
    _www_name = _www[1] if _www else ""
    changed = 0
    # created_at for a fresh panel record: the sale's own created_at
    # when a Dec 7 staged/frozen row exists, else now.
    _cat = db.execute(
        "SELECT created_at FROM sold_stage WHERE sale_date=? "
        "AND name IN (?, ?) ORDER BY created_at LIMIT 1",
        (_day, _live, _old)).fetchone()
    if _cat is None:
        _cat = db.execute(
            "SELECT created_at FROM sold_ledger WHERE sale_date=? "
            "AND name IN (?, ?) ORDER BY created_at LIMIT 1",
            (_day, _live, _old)).fetchone()
    _created = _cat[0] if _cat else int(time.time())
    # 1. panel_keys — unify BOTH names to the live name, per entry
    # (the (server_id, name) PK can never collide): where the live
    # name already has a row, the stale old-name row is dropped;
    # otherwise the old row is RENAMED to the live name.
    for _sid in _sids:
        _has_live = db.execute(
            "SELECT 1 FROM panel_keys WHERE server_id=? AND name=?",
            (_sid, _live)).fetchone()
        if _has_live:
            _cur = db.execute(
                "DELETE FROM panel_keys WHERE server_id=? AND name=?",
                (_sid, _old)).rowcount
            changed += _cur or 0
        else:
            _cur = db.execute(
                "UPDATE panel_keys SET name=? WHERE server_id=? "
                "AND name=?", (_live, _sid, _old)).rowcount
            changed += _cur or 0
    # 2. every surviving panel record for the live name on this
    # backend takes the final terms under WWW. source='add' is what
    # panel_issuers reads — and a still-credit key stays excluded
    # from sales by the v6.2.51 panel_credits guard
    # (credit_sids_on_backend), never by panel_keys source, so
    # flipping it cannot book a credit as a sale before Paid.
    _cur = db.execute(
        "UPDATE panel_keys SET issuer='www93', actual_price_ks=25000, "
        "source='add' WHERE name=? AND server_id IN (%s)" % _ph,
        (_live, *_sids)).rowcount
    changed += _cur or 0
    # 3. no panel record at all (staging-only): create the record
    # the scan's issuer lookup needs, on WWW's entry — but ONLY
    # when the sale/debt actually exists in this DB (a Dec 7
    # staged/frozen row or a pending credit for either name).
    # Without that evidence there is nothing to fix, and the
    # migration must stay a no-op: a fresh/pre-Aung DB must never
    # gain a fabricated panel record for a key that isn't there.
    _exists = db.execute(
        "SELECT 1 FROM panel_keys WHERE name=? AND server_id "
        "IN (%s)" % _ph, (_live, *_sids)).fetchone()
    if not _exists and _www_sid is not None:
        _evidence = (
            db.execute(
                "SELECT 1 FROM sold_stage WHERE sale_date=? AND "
                "name IN (?, ?) AND server_id IN (%s)" % _ph,
                (_day, _live, _old, *_sids)).fetchone()
            or db.execute(
                "SELECT 1 FROM sold_ledger WHERE sale_date=? AND "
                "name IN (?, ?) AND server_id IN (%s)" % _ph,
                (_day, _live, _old, *_sids)).fetchone()
            or db.execute(
                "SELECT 1 FROM panel_credits WHERE name IN (?, ?) "
                "AND server_id IN (%s)" % _ph,
                (_live, _old, *_sids)).fetchone())
        if _evidence:
            db.execute(
                "INSERT INTO panel_keys(server_id, name, created_at, "
                "source, issuer, actual_price_ks) VALUES(?, ?, ?, "
                "'add', 'www93', 25000)",
                (_www_sid, _live, _created))
            changed += 1
    # 4. panel_credits — same unification (a still-unpaid Aung
    # keeps its debt under WWW at the final terms).
    for _sid in _sids:
        _has_live = db.execute(
            "SELECT 1 FROM panel_credits WHERE server_id=? AND name=?",
            (_sid, _live)).fetchone()
        if _has_live:
            _cur = db.execute(
                "DELETE FROM panel_credits WHERE server_id=? AND name=?",
                (_sid, _old)).rowcount
            changed += _cur or 0
        else:
            _cur = db.execute(
                "UPDATE panel_credits SET name=? WHERE server_id=? "
                "AND name=?", (_live, _sid, _old)).rowcount
            changed += _cur or 0
    _cur = db.execute(
        "UPDATE panel_credits SET owner='www93', months=6, gb=1550, "
        "price_ks=25000 WHERE name=? AND server_id IN (%s)" % _ph,
        (_live, *_sids)).rowcount
    changed += _cur or 0
    # 5. sold_stage + sold_ledger — Dec 7 rows for BOTH names on ALL
    # backend entries: exactly ONE row survives per table, under
    # WWW, at 6M / 25,000 Ks, named with the live name. (The PK is
    # (sale_date, server_id, name), so a move across entries is
    # DELETE + INSERT; a same-slot fix is an UPDATE.)
    for _tbl in ("sold_stage", "sold_ledger"):
        _rows = db.execute(
            "SELECT server_id, name FROM %s WHERE sale_date=? "
            "AND name IN (?, ?) AND server_id IN (%s)" % (_tbl, _ph),
            (_day, _live, _old, *_sids)).fetchall()
        if not _rows:
            continue
        _target = None
        if _www_sid is not None:
            _target = db.execute(
                "SELECT server_id FROM %s WHERE sale_date=? "
                "AND server_id=? AND name=?" % _tbl,
                (_day, _www_sid, _live)).fetchone()
        if _target is not None:
            db.execute(
                "UPDATE %s SET owner='www93', months=6, "
                "price_ks=25000 WHERE sale_date=? AND server_id=? "
                "AND name=?" % _tbl, (_day, _www_sid, _live))
            changed += 1
            for _rr in _rows:
                if (_rr[0], _rr[1]) != (_www_sid, _live):
                    db.execute(
                        "DELETE FROM %s WHERE sale_date=? AND "
                        "server_id=? AND name=?" % _tbl,
                        (_day, _rr[0], _rr[1]))
                    changed += 1
        else:
            _keep = None
            for _rr in _rows:
                if _rr[1] == _live:
                    _keep = _rr
                    break
            if _keep is None:
                _keep = _rows[0]
            for _rr in _rows:
                if (_rr[0], _rr[1]) != (_keep[0], _keep[1]):
                    db.execute(
                        "DELETE FROM %s WHERE sale_date=? AND "
                        "server_id=? AND name=?" % _tbl,
                        (_day, _rr[0], _rr[1]))
                    changed += 1
            if _www_sid is not None and _keep[0] != _www_sid:
                _src = db.execute(
                    "SELECT country, server_name, created_at, "
                    "protocol, gb FROM %s WHERE sale_date=? "
                    "AND server_id=? AND name=?" % _tbl,
                    (_day, _keep[0], _keep[1])).fetchone()
                db.execute(
                    "DELETE FROM %s WHERE sale_date=? AND "
                    "server_id=? AND name=?" % _tbl,
                    (_day, _keep[0], _keep[1]))
                db.execute(
                    "INSERT INTO %s(sale_date, owner, server_id, "
                    "name, months, country, server_name, created_at, "
                    "protocol, gb, price_ks) VALUES(?, 'www93', ?, "
                    "?, 6, ?, ?, ?, ?, ?, 25000)" % _tbl,
                    (_day, _www_sid, _live, _src["country"],
                     _www_name, _src["created_at"], _src["protocol"],
                     _src["gb"]))
                changed += 1
            else:
                db.execute(
                    "UPDATE %s SET owner='www93', months=6, "
                    "price_ks=25000, name=? WHERE sale_date=? "
                    "AND server_id=? AND name=?" % _tbl,
                    (_live, _day, _keep[0], _keep[1]))
                changed += 1
    if changed:
        print("v6.2.55 Aung/Aungw fix: %d rows corrected to www93 / "
              "6M / 25000 Ks" % changed, file=sys.stderr, flush=True)
    db.execute("INSERT OR IGNORE INTO meta(key, value) "
               "VALUES('aung_fix_v6255', '1')")
    return (changed,)


def _fix_aung_v6256(db):
    """v6.2.56 (item 1): one-time correction of the Aung/Aungw case —
    SUPERSEDES the v6.2.53, v6.2.54 and v6.2.55 fixes, which ALL
    missed for the SAME reason, finally verified from the user's
    screenshot (khp25.com/server/65, 12:41 Dec 7): the LIVE key
    name is 'Aungw__7_6_2027' (server-65 key card, full name;
    Active, 199 MB / 1550 GB, exp 07 Jun 2027). The sales list
    DISPLAY strips the __DD_MM_YYYY suffix (static/app.js
    baseNameOf) — 'Aungw__7_6_2027' shows as 'Aungw', exactly as
    'Ytkyaw__7_1_2027' shows as 'Ytkyaw'. All three earlier fixes
    matched the DISPLAY name 'Aungw' (and the old name
    'Aung__7_6_2027'); the live name 'Aungw__7_6_2027' matches
    NEITHER, so the scan — which looks up the LIVE name via
    issuer_for_backend(live name, backend_ids,
    panel_issuers("add")) — never found the row, re-derived admin
    (untagged-shared) and re-staged it under KHP. The v6.2.55 fix
    may ALSO have renamed a panel_keys row 'Aung__7_6_2027' ->
    'Aungw' (its step 1) — a row under the display name that the
    scan NEVER looks up.
    This fix matches ALL THREE names — live 'Aungw__7_6_2027',
    old 'Aung__7_6_2027', v6.2.55 artifact 'Aungw' — and unifies
    ALL of them to the LIVE name on ALL THREE backend entries
    (34, 64, 65, resolved by BASE_URL exactly as in v6.2.55),
    ANY source (issuer='www93', actual_price_ks=25000,
    source='add' — a still-credit key stays excluded from sales
    by the v6.2.51 panel_credits guard, never by panel_keys
    source, so flipping it cannot book a credit as a sale before
    Paid); it creates the panel record when none exists
    (staging-only state) — but ONLY when the sale/debt actually
    exists in the DB (a Dec 7 staged/frozen row or a pending
    credit for any of the three names), so a fresh/pre-Aung DB
    gains no fabricated row; and it re-books the Dec 7 staging +
    frozen rows under WWW at 6M / 25,000 Ks with exactly ONE row
    surviving per table, never twice, never zero. Idempotent and
    guarded by the meta flag aung_fix_v6256. Does NOT commit —
    the caller owns the transaction. Returns (rows_changed,)."""
    if db.execute(
            "SELECT value FROM meta WHERE key='aung_fix_v6256'"
            ).fetchone():
        return (0,)
    _day = "2026-12-07"
    _live = "Aungw__7_6_2027"
    _old = "Aung__7_6_2027"
    _art = "Aungw"
    _names = (_live, _old, _art)
    # The backend, by BASE_URL: every server sharing the jp-premium
    # (type, base_url, panel_path) triple is the same backend
    # (34 SBH-PREMIUM-JP + 64/65 SBH-JP-PREMIUM). NEVER by name
    # LIKE: 'SBH-PREMIUM-JP' does not contain 'SBH-JP-PREMIUM',
    # so the v6.2.53/54 fixes never saw entry 34.
    _anchor = db.execute(
        "SELECT type, base_url, panel_path FROM servers "
        "WHERE base_url LIKE '%jp-premium%'").fetchone()
    if _anchor is None:
        db.execute("INSERT OR IGNORE INTO meta(key, value) "
                   "VALUES('aung_fix_v6256', '1')")
        return (0,)
    _sids = [r[0] for r in db.execute(
        "SELECT id FROM servers WHERE type=? AND base_url=? "
        "AND COALESCE(panel_path, '')=?",
        (_anchor[0], _anchor[1], _anchor[2] or "")).fetchall()]
    if not _sids:
        db.execute("INSERT OR IGNORE INTO meta(key, value) "
                   "VALUES('aung_fix_v6256', '1')")
        return (0,)
    _ph = ",".join("?" for _ in _sids)
    _np = ",".join("?" for _ in _names)
    _www = db.execute(
        "SELECT id, name FROM servers WHERE id IN (%s) "
        "AND owner='www93'" % _ph, tuple(_sids)).fetchone()
    _www_sid = _www[0] if _www else None
    _www_name = _www[1] if _www else ""
    changed = 0
    # created_at for a fresh panel record: the sale's own created_at
    # when a Dec 7 staged/frozen row exists, else now.
    _cat = db.execute(
        "SELECT created_at FROM sold_stage WHERE sale_date=? "
        "AND name IN (%s) ORDER BY created_at LIMIT 1" % _np,
        (_day, *_names)).fetchone()
    if _cat is None:
        _cat = db.execute(
            "SELECT created_at FROM sold_ledger WHERE sale_date=? "
            "AND name IN (%s) ORDER BY created_at LIMIT 1" % _np,
            (_day, *_names)).fetchone()
    _created = _cat[0] if _cat else int(time.time())
    # 1. panel_keys — unify ALL THREE names to the live name, per
    # entry (the (server_id, name) PK can never collide): where
    # the live name already has a row, the stale old/artifact rows
    # are dropped; otherwise an artifact row is RENAMED to the
    # live name (and the old row dropped); otherwise the old row
    # is RENAMED to the live name.
    for _sid in _sids:
        _has_live = db.execute(
            "SELECT 1 FROM panel_keys WHERE server_id=? AND name=?",
            (_sid, _live)).fetchone()
        if _has_live:
            _cur = db.execute(
                "DELETE FROM panel_keys WHERE server_id=? AND "
                "name IN (?, ?)", (_sid, _old, _art)).rowcount
            changed += _cur or 0
        elif db.execute(
                "SELECT 1 FROM panel_keys WHERE server_id=? "
                "AND name=?", (_sid, _art)).fetchone():
            _cur = db.execute(
                "UPDATE panel_keys SET name=? WHERE server_id=? "
                "AND name=?", (_live, _sid, _art)).rowcount
            changed += _cur or 0
            _cur = db.execute(
                "DELETE FROM panel_keys WHERE server_id=? AND "
                "name=?", (_sid, _old)).rowcount
            changed += _cur or 0
        else:
            _cur = db.execute(
                "UPDATE panel_keys SET name=? WHERE server_id=? "
                "AND name=?", (_live, _sid, _old)).rowcount
            changed += _cur or 0
    # 2. every surviving panel record for the live name on this
    # backend takes the final terms under WWW. source='add' is what
    # panel_issuers reads — and a still-credit key stays excluded
    # from sales by the v6.2.51 panel_credits guard
    # (credit_sids_on_backend), never by panel_keys source, so
    # flipping it cannot book a credit as a sale before Paid.
    _cur = db.execute(
        "UPDATE panel_keys SET issuer='www93', actual_price_ks=25000, "
        "source='add' WHERE name=? AND server_id IN (%s)" % _ph,
        (_live, *_sids)).rowcount
    changed += _cur or 0
    # 3. no panel record at all (staging-only): create the record
    # the scan's issuer lookup needs, on WWW's entry — but ONLY
    # when the sale/debt actually exists in this DB (a Dec 7
    # staged/frozen row or a pending credit for any of the three
    # names). Without that evidence there is nothing to fix, and
    # the migration must stay a no-op: a fresh/pre-Aung DB must
    # never gain a fabricated panel record for a key that isn't
    # there.
    _exists = db.execute(
        "SELECT 1 FROM panel_keys WHERE name=? AND server_id "
        "IN (%s)" % _ph, (_live, *_sids)).fetchone()
    if not _exists and _www_sid is not None:
        _evidence = (
            db.execute(
                "SELECT 1 FROM sold_stage WHERE sale_date=? AND "
                "name IN (%s) AND server_id IN (%s)" % (_np, _ph),
                (_day, *_names, *_sids)).fetchone()
            or db.execute(
                "SELECT 1 FROM sold_ledger WHERE sale_date=? AND "
                "name IN (%s) AND server_id IN (%s)" % (_np, _ph),
                (_day, *_names, *_sids)).fetchone()
            or db.execute(
                "SELECT 1 FROM panel_credits WHERE name IN (%s) "
                "AND server_id IN (%s)" % (_np, _ph),
                (*_names, *_sids)).fetchone())
        if _evidence:
            db.execute(
                "INSERT INTO panel_keys(server_id, name, created_at, "
                "source, issuer, actual_price_ks) VALUES(?, ?, ?, "
                "'add', 'www93', 25000)",
                (_www_sid, _live, _created))
            changed += 1
    # 4. panel_credits — same unification (a still-unpaid Aung
    # keeps its debt under WWW at the final terms).
    for _sid in _sids:
        _has_live = db.execute(
            "SELECT 1 FROM panel_credits WHERE server_id=? AND name=?",
            (_sid, _live)).fetchone()
        if _has_live:
            _cur = db.execute(
                "DELETE FROM panel_credits WHERE server_id=? AND "
                "name IN (?, ?)", (_sid, _old, _art)).rowcount
            changed += _cur or 0
        elif db.execute(
                "SELECT 1 FROM panel_credits WHERE server_id=? "
                "AND name=?", (_sid, _art)).fetchone():
            _cur = db.execute(
                "UPDATE panel_credits SET name=? WHERE server_id=? "
                "AND name=?", (_live, _sid, _art)).rowcount
            changed += _cur or 0
            _cur = db.execute(
                "DELETE FROM panel_credits WHERE server_id=? AND "
                "name=?", (_sid, _old)).rowcount
            changed += _cur or 0
        else:
            _cur = db.execute(
                "UPDATE panel_credits SET name=? WHERE server_id=? "
                "AND name=?", (_live, _sid, _old)).rowcount
            changed += _cur or 0
    _cur = db.execute(
        "UPDATE panel_credits SET owner='www93', months=6, gb=1550, "
        "price_ks=25000 WHERE name=? AND server_id IN (%s)" % _ph,
        (_live, *_sids)).rowcount
    changed += _cur or 0
    # 5. sold_stage + sold_ledger — Dec 7 rows for ALL THREE names
    # on ALL backend entries: exactly ONE row survives per table,
    # under WWW, at 6M / 25,000 Ks, named with the live name. (The
    # PK is (sale_date, server_id, name), so a move across entries
    # is DELETE + INSERT; a same-slot fix is an UPDATE.)
    for _tbl in ("sold_stage", "sold_ledger"):
        _rows = db.execute(
            "SELECT server_id, name FROM %s WHERE sale_date=? "
            "AND name IN (%s) AND server_id IN (%s)"
            % (_tbl, _np, _ph),
            (_day, *_names, *_sids)).fetchall()
        if not _rows:
            continue
        _target = None
        if _www_sid is not None:
            _target = db.execute(
                "SELECT server_id FROM %s WHERE sale_date=? "
                "AND server_id=? AND name=?" % _tbl,
                (_day, _www_sid, _live)).fetchone()
        if _target is not None:
            db.execute(
                "UPDATE %s SET owner='www93', months=6, "
                "price_ks=25000 WHERE sale_date=? AND server_id=? "
                "AND name=?" % _tbl, (_day, _www_sid, _live))
            changed += 1
            for _rr in _rows:
                if (_rr[0], _rr[1]) != (_www_sid, _live):
                    db.execute(
                        "DELETE FROM %s WHERE sale_date=? AND "
                        "server_id=? AND name=?" % _tbl,
                        (_day, _rr[0], _rr[1]))
                    changed += 1
        else:
            _keep = None
            for _rr in _rows:
                if _rr[1] == _live:
                    _keep = _rr
                    break
            if _keep is None:
                _keep = _rows[0]
            for _rr in _rows:
                if (_rr[0], _rr[1]) != (_keep[0], _keep[1]):
                    db.execute(
                        "DELETE FROM %s WHERE sale_date=? AND "
                        "server_id=? AND name=?" % _tbl,
                        (_day, _rr[0], _rr[1]))
                    changed += 1
            if _www_sid is not None and _keep[0] != _www_sid:
                _src = db.execute(
                    "SELECT country, server_name, created_at, "
                    "protocol, gb FROM %s WHERE sale_date=? "
                    "AND server_id=? AND name=?" % _tbl,
                    (_day, _keep[0], _keep[1])).fetchone()
                db.execute(
                    "DELETE FROM %s WHERE sale_date=? AND "
                    "server_id=? AND name=?" % _tbl,
                    (_day, _keep[0], _keep[1]))
                db.execute(
                    "INSERT INTO %s(sale_date, owner, server_id, "
                    "name, months, country, server_name, created_at, "
                    "protocol, gb, price_ks) VALUES(?, 'www93', ?, "
                    "?, 6, ?, ?, ?, ?, ?, 25000)" % _tbl,
                    (_day, _www_sid, _live, _src["country"],
                     _www_name, _src["created_at"], _src["protocol"],
                     _src["gb"]))
                changed += 1
            else:
                db.execute(
                    "UPDATE %s SET owner='www93', months=6, "
                    "price_ks=25000, name=? WHERE sale_date=? "
                    "AND server_id=? AND name=?" % _tbl,
                    (_live, _day, _keep[0], _keep[1]))
                changed += 1
    if changed:
        print("v6.2.56 Aung/Aungw fix: %d rows corrected to www93 / "
              "6M / 25000 Ks" % changed, file=sys.stderr, flush=True)
    db.execute("INSERT OR IGNORE INTO meta(key, value) "
               "VALUES('aung_fix_v6256', '1')")
    return (changed,)


def stage_and_freeze_sold(sold_rows, today, server_ids=None,
                          freeze=True):
    """Freeze each day's sold list at midnight as it stands live in
    the panel — the user's closing total (ပိတ်စာရင်း, 2026-11-30
    14:15): after 00:00, deletions/renames must never change a
    frozen day. Pragmatic lazy freeze: every overview scan stages
    TODAY's live list (replaced each scan, caller's own servers
    only); when the first scan of a new day runs, the staged rows
    for earlier dates — the LAST scan before midnight — are moved
    into the ledger and never touched again. A frozen day is
    therefore the last scan before midnight — v6.2.23 added the
    23:58 confirmation recount (recount_2358.py, VPS cron installed
    by install.sh), so the staged rows are the final scan of the day
    rather than whenever anyone last opened the dashboard; keys
    created after the recount (23:58–00:00) are still missed.
    v6.2.49 (item 12): staging is PER-SERVER now — server_ids is
    the set of entry ids whose backend scan succeeded, and only
    their staged rows are replaced; a down server's earlier-staged
    rows for today survive a partial scan (before, ANY failure
    skipped staging entirely, so one slow server silently killed
    the whole night's staging). The FREEZE half stays all-or-nothing
    (freeze=False on a partial scan): a partially-frozen day would
    drop the unfrozen servers' live rows from the day view, so a
    day freezes only on a complete scan — the safe degradation is
    that it stays live-derived until a complete scan runs. Callers
    that pass neither new argument get the old behaviour exactly
    (whole-day replace + freeze)."""
    with _SOLD_LEDGER_LOCK:
        db = get_db()
        today_iso = today.isoformat()
        # v6.2.67 (items 6 + 10 + dont_count clear) + v6.2.68
        # (YawYing): one-time ledger corrections, run on the first
        # scan where their conditions hold. Each is flag-checked
        # and failure-proof — a failure only prints to stderr and
        # never aborts the scan (same pattern as the
        # _fix_ledger_tag calls in ensure_schema); the flag stays
        # unset so the next scan retries. The functions do NOT
        # commit — this function's commit at the end books them.
        # v6.2.68: the corrections run FIRST, before the repair
        # and the freeze below. v6.2.67 ran them after the freeze,
        # so the repair deleted YawYing's staged admin row before
        # the Dec 10 fix could move it, and the freeze then had
        # nothing to book. (One-scan consequence: on the first
        # scan of a new day a day-bound fix now sees the day
        # unfrozen and retries on the next scan — Dec 10 is
        # already frozen live, so this does not affect the live
        # YawYing fix.)
        if not db.execute(
                "SELECT value FROM meta WHERE key="
                "'ledger_dec10_fix_v6267'").fetchone():
            try:
                _fix_ledger_dec10_v6267(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.67 Dec 10 ledger fix failed: %r" % (exc,),
                      file=sys.stderr, flush=True)
        if not db.execute(
                "SELECT value FROM meta WHERE key="
                "'ledger_nainglin_dec9_v6267'").fetchone():
            try:
                _fix_nainglin_dec9_v6267(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.67 NaingLin Dec 9 fix failed: %r" % (exc,),
                      file=sys.stderr, flush=True)
        if not db.execute(
                "SELECT value FROM meta WHERE key="
                "'dont_count_clear_v6267'").fetchone():
            try:
                _clear_remedy_dont_count_v6267(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.67 dont_count clear failed: %r" % (exc,),
                      file=sys.stderr, flush=True)
        if not db.execute(
                "SELECT value FROM meta WHERE key="
                "'ledger_yawying_dec10_v6268'").fetchone():
            try:
                _fix_yawying_dec10_v6268(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.68 YawYing Dec 10 fix failed: %r" % (exc,),
                      file=sys.stderr, flush=True)
        if not db.execute(
                "SELECT value FROM meta WHERE key="
                "'paid_date_kyan_dec11_v6270'").fetchone():
            try:
                _fix_kyan_paid_date_v6270(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.70 KYan paid-date fix failed: %r" % (exc,),
                      file=sys.stderr, flush=True)
        if not db.execute(
                "SELECT value FROM meta WHERE key="
                "'bhone_mintikyi_dec11_v6275'").fetchone():
            try:
                _fix_bhone_mintikyi_dec11_v6275(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.75 BhoneMinTiKyi fix failed: %r"
                      % (exc,), file=sys.stderr, flush=True)
        if not db.execute(
                "SELECT value FROM meta WHERE "
                "key='kohein_kohein_v6276'").fetchone():
            try:
                _fix_kohein_kohein_v6276(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.76 KOHEIN_KOHEIN fix failed: %r"
                      % (exc,), file=sys.stderr, flush=True)
        if not db.execute(
                "SELECT value FROM meta WHERE "
                "key='kyan_sawmoeyan_dec11_v6282'").fetchone():
            try:
                _fix_kyan_sawmoeyan_dec11_v6282(db)
            except Exception as exc:  # noqa: BLE001
                print("v6.2.82 KYan/SawMoeYan fix failed: %r"
                      % (exc,), file=sys.stderr, flush=True)
        # v6.2.92: the six Dec 13 test keys (MOE/LOE/AOE/KOE/
        # LOEE/DOE) were deleted but stayed in the Dec 13 sales
        # list — drop their rows once (idempotent).
        if not db.execute(
                "SELECT value FROM meta WHERE "
                "key='dec13_test6_v6292'").fetchone():
            for _n in ("MOE__13_3_2027", "LOE__13_3_2027",
                       "AOE__13_3_2027", "KOE__13_2_2027",
                       "LOEE__13_3_2027", "DOE__13_3_2027"):
                db.execute("DELETE FROM sold_ledger WHERE "
                           "sale_date='2026-12-13' AND name=?",
                           (_n,))
                db.execute("DELETE FROM sold_stage WHERE name=?",
                           (_n,))
            db.execute("INSERT OR REPLACE INTO meta(key, value) "
                       "VALUES('dec13_test6_v6292', '1')")
        # v6.2.86: TEST-reseller stage rows never freeze into the
        # ledger — drop any that exist before the repair/freeze
        # below (belt and braces; the staging funnels already
        # refuse them, this covers rows staged by older code).
        db.execute("DELETE FROM sold_stage WHERE owner=?",
                   (TEST_RESELLER,))
        # v6.2.76: heal blank-issuer move/swap/credit rows from
        # audit/credit proof before the repair judges staged
        # rows (KoKyawHtet shape).
        try:
            repair_blank_issuers(db)
        except Exception as exc:  # noqa: BLE001
            print("v6.2.76 blank-issuer repair failed: %r"
                  % (exc,), file=sys.stderr, flush=True)
        # v6.2.46: repair any misattributed staged rows BEFORE the
        # freeze below books them into the ledger.
        clean_misattributed_stage_rows(db)
        if freeze:
            for (d,) in db.execute(
                    "SELECT DISTINCT sale_date FROM sold_stage "
                    "WHERE sale_date < ?", (today_iso,)).fetchall():
                db.execute(
                    "INSERT OR IGNORE INTO sold_ledger "
                    "(sale_date, owner, server_id, name, months, country, "
                    "server_name, created_at, protocol, gb, price_ks, "
                    "paid_date) "
                    "SELECT sale_date, owner, server_id, name, months, "
                    "country, server_name, created_at, protocol, gb, "
                    "price_ks, paid_date FROM sold_stage "
                    "WHERE sale_date=?", (d,))
                db.execute("DELETE FROM sold_stage WHERE sale_date=?",
                           (d,))
        me = current_user()["username"]
        if server_ids is None:
            db.execute("DELETE FROM sold_stage WHERE sale_date=? "
                       "AND owner=?", (today_iso, me))
        else:
            _ids = sorted(server_ids)
            if _ids:
                # v6.2.49 (item 12): replace ONLY the successful
                # servers' staged rows for today — a down server's
                # rows staged earlier today stay put.
                _ph = ",".join("?" for _ in _ids)
                db.execute(
                    "DELETE FROM sold_stage WHERE sale_date=? "
                    "AND owner=? AND server_id IN (%s)" % _ph,
                    (today_iso, me, *_ids))
        # v6.2.86: the TEST reseller's own scan stages nothing.
        if me == TEST_RESELLER:
            sold_rows = []
        # v6.2.96: same-day original + extension rows share the
        # sold_stage PK — merge them (months + price summed) so
        # the staged/frozen day keeps the true totals.
        _merged_rows = {}
        _merged_order = []
        for b in sold_rows:
            _mk = (b["server_id"], b["key"])
            if _mk in _merged_rows:
                _m = _merged_rows[_mk]
                _m["months"] = int(_m["months"] or 0) + \
                    int(b["months"] or 0)
                _m["price_ks"] = int(_m.get("price_ks") or 0) + \
                    int(b.get("price_ks") or 0)
                _m["created_at"] = max(_m["created_at"],
                                       b["created_at"])
            else:
                _merged_rows[_mk] = dict(b)
                _merged_order.append(_mk)
        for _mk in _merged_order:
            b = _merged_rows[_mk]
            db.execute(
                "INSERT OR IGNORE INTO sold_stage "
                "(sale_date, owner, server_id, name, months, country, "
                "server_name, created_at, protocol, gb, price_ks) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (today_iso, me, b["server_id"], b["key"], b["months"],
                 b["country"], b.get("server", ""), b["created_at"],
                 b.get("protocol") or "", b.get("gb"),
                 b.get("price_ks") or 0))
        # v6.2.70: the re-stage above DELETEs + re-INSERTs today's
        # rows, which would wipe a recorded paid_date — re-apply
        # the sale_notes markers now (caller-scoped, today only).
        # The marker is the source of truth: it always wins over
        # the stage copy. A row with no marker keeps paid_date
        # NULL (same-day pay, no note).
        db.execute(
            "UPDATE sold_stage SET paid_date=(SELECT paid_date "
            "FROM sale_notes WHERE sale_notes.server_id="
            "sold_stage.server_id AND sale_notes.name=sold_stage.name) "
            "WHERE sale_date=? AND owner=? "
            "AND EXISTS (SELECT 1 FROM sale_notes WHERE "
            "sale_notes.server_id=sold_stage.server_id AND "
            "sale_notes.name=sold_stage.name)",
            (today_iso, me))
        db.commit()


def ledger_rows_for(owner, start_date, end_date):
    """Frozen sold rows for past dates, bucketed by Yangon date —
    the ledger is authoritative for its dates: live rows for those
    dates are dropped by the caller (a key deleted after midnight
    still counts, exactly as the closing total demands). Dates with
    no ledger rows (before v6.2.15, or days with no scans) fall back
    to the live scan."""
    rows = get_db().execute(
        "SELECT sale_date, server_id, name, months, country, "
        "server_name, created_at, protocol, gb, price_ks, paid_date "
        "FROM sold_ledger "
        "WHERE owner=? AND sale_date>=? AND sale_date<? "
        "ORDER BY sale_date DESC, created_at DESC",
        (owner, start_date.isoformat(), end_date.isoformat())).fetchall()
    by_date = {}
    for r in rows:
        d = datetime.fromisoformat(r["sale_date"]).date()
        by_date.setdefault(d, []).append({
            "name": strip_key_date(r["name"]),
            "months": r["months"], "country": r["country"],
            "server": r["server_name"], "server_id": r["server_id"],
            "key": r["name"], "created_at": r["created_at"],
            "protocol": r["protocol"] or "",
            "gb": r["gb"], "price_ks": r["price_ks"] or 0,
            "paid_date": r["paid_date"] or None})
    return by_date


def _backfill_ledger_protocol(scan_by_server, scan_by_name=None):
    """v6.2.40 (item 4): ONE-TIME backfill of protocol/gb for ledger
    rows frozen before v6.2.40 (protocol '' / NULL) — without it, the
    Dec 3 MK money stays wrong (two 100GB VLESS keys priced at the
    5,000 Outline 1M rate instead of their 4,000 VLESS tier). Admin
    scans only (the caller sees every server); guarded by the meta
    flag ledger_protocol_backfilled, so it runs once even though some
    rows stay unfilled. Fills ONLY from the already-fetched scan
    lists passed in — no new server fetch, no re-scan. A row is
    looked up on its recorded server first; when the key moved away,
    the global name map is the fallback (the live copy on the
    destination server carries the same protocol — a VLESS key stays
    VLESS after a move; a same-named unrelated key elsewhere is the
    only misattribution risk, and it only affects one historical
    row's price). Rows whose keys are gone from every server stay
    blank (months-only pricing). NEVER touches name, months,
    created_at or sale_date — only the two new columns. Returns the
    number of rows filled."""
    if meta_get("ledger_protocol_backfilled"):
        return 0
    db = get_db()
    rows = db.execute(
        "SELECT sale_date, server_id, name FROM sold_ledger "
        "WHERE protocol IS NULL OR protocol=''").fetchall()
    filled = 0
    for r in rows:
        rec = (scan_by_server or {}).get(r["server_id"], {}).get(r["name"])
        if not rec and scan_by_name:
            rec = scan_by_name.get(r["name"])
        if not rec:
            continue
        proto, gb = rec
        db.execute(
            "UPDATE sold_ledger SET protocol=?, gb=? "
            "WHERE sale_date=? AND server_id=? AND name=?",
            (proto, gb, r["sale_date"], r["server_id"], r["name"]))
        filled += 1
    meta_set("ledger_protocol_backfilled", "1")
    db.commit()
    return filled


def user_hash(password, salt=None):
    """Same scheme as the legacy admin hash: sha256(salt + ':' + pw)."""
    salt = salt or secrets.token_hex(16)
    h = hashlib.sha256((salt + ":" + password).encode()).hexdigest()
    return salt, h


def admin_hash(password, salt=None):
    # Back-compat alias — the legacy meta hash used this name.
    return user_hash(password, salt)


def get_user(username):
    row = get_db().execute(
        "SELECT username, pw_hash, pw_salt, role, display_name, "
        "created_at FROM users WHERE username=?",
        (username,)).fetchone()
    return dict(row) if row else None


def list_users():
    rows = get_db().execute(
        "SELECT username, role, display_name, created_at FROM users "
        "ORDER BY role DESC, username").fetchall()
    return [dict(r) for r in rows]


def create_user(username, password, role, display_name):
    salt, h = user_hash(password)
    db = get_db()
    db.execute(
        "INSERT INTO users (username, pw_hash, pw_salt, role, "
        "display_name, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (username, h, salt, role, display_name, int(time.time())))
    db.commit()


def set_user_password(username, password):
    salt, h = user_hash(password)
    db = get_db()
    db.execute("UPDATE users SET pw_hash=?, pw_salt=? WHERE username=?",
               (h, salt, username))
    db.commit()


def set_user_display_name(username, display_name):
    db = get_db()
    db.execute("UPDATE users SET display_name=? WHERE username=?",
               (display_name, username))
    db.commit()


def delete_user(username):
    db = get_db()
    db.execute("DELETE FROM users WHERE username=?", (username,))
    db.execute("DELETE FROM user_presets WHERE username=?", (username,))
    db.execute("DELETE FROM user_labels WHERE username=?", (username,))
    db.execute("DELETE FROM user_server_notes WHERE username=?",
               (username,))
    db.commit()


# ---------------------------------------------------------------- v6.2.25 (W4, k/w/x/r)
# Per-user labels (k): {"channel": str|None, "servers": {id: label}}.
# Per-user server notes (w): {server_id: note}. Both read/write
# only the caller's own rows — callers validate visibility first.
def get_user_labels(username):
    _ensure_v6225_w4_tables(get_db())
    rows = get_db().execute(
        "SELECT kind, ref_id, label FROM user_labels WHERE username=?",
        (username,)).fetchall()
    out = {"channel": None, "servers": {}}
    for r in rows:
        if r["kind"] == "channel":
            out["channel"] = r["label"]
        elif r["kind"] == "server":
            try:
                out["servers"][int(r["ref_id"])] = r["label"]
            except (TypeError, ValueError):
                continue
    return out


def set_user_labels(username, channel=None, servers=None):
    """channel=None leaves it alone; channel='' clears it. servers is
    {server_id: label} — a label of '' clears that server's label."""
    db = get_db()
    _ensure_v6225_w4_tables(db)
    now = int(time.time())
    if channel is not None:
        if channel:
            db.execute(
                "INSERT INTO user_labels(username, kind, ref_id, label, "
                "updated_at) VALUES(?, 'channel', '', ?, ?) "
                "ON CONFLICT(username, kind, ref_id) DO UPDATE SET "
                "label=excluded.label, updated_at=excluded.updated_at",
                (username, channel, now))
        else:
            db.execute("DELETE FROM user_labels WHERE username=? "
                       "AND kind='channel'", (username,))
    if servers is not None:
        for sid, label in servers.items():
            try:
                sid = int(sid)
            except (TypeError, ValueError):
                continue
            if label:
                db.execute(
                    "INSERT INTO user_labels(username, kind, ref_id, "
                    "label, updated_at) VALUES(?, 'server', ?, ?, ?) "
                    "ON CONFLICT(username, kind, ref_id) DO UPDATE SET "
                    "label=excluded.label, "
                    "updated_at=excluded.updated_at",
                    (username, str(sid), label, now))
            else:
                db.execute("DELETE FROM user_labels WHERE username=? "
                           "AND kind='server' AND ref_id=?",
                           (username, str(sid)))
    db.commit()


def get_user_notes(username):
    _ensure_v6225_w4_tables(get_db())
    rows = get_db().execute(
        "SELECT server_id, note FROM user_server_notes "
        "WHERE username=?", (username,)).fetchall()
    return {r["server_id"]: r["note"] for r in rows}


def set_user_note(username, server_id, note):
    db = get_db()
    _ensure_v6225_w4_tables(db)
    if note:
        db.execute(
            "INSERT INTO user_server_notes(server_id, username, note, "
            "updated_at) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(server_id, username) DO UPDATE SET "
            "note=excluded.note, updated_at=excluded.updated_at",
            (int(server_id), username, note, int(time.time())))
    else:
        db.execute("DELETE FROM user_server_notes WHERE server_id=? "
                   "AND username=?", (int(server_id), username))
    db.commit()


# v6.2.48: auto-lock is REMOVED entirely (user order 2026-12-06).
# The per-user idle timeout (get/set_idle_timeout_minutes,
# IDLE_TIMEOUT_CHOICES, the /api/me/auto-lock endpoint and the
# server-side idle enforcement in login_required) is gone: the
# 15-minute idle logout was killing the dashboard's 60s
# auto-refresh, so reseller keys piled up unseen for hours and
# landed on the wrong day. Sessions now stay logged in until an
# explicit logout (or a revoked/unknown token); the session
# token + session_last_seen bookkeeping below is untouched.

# KHP notice (r) + v6.2.26 (W5, item 18): per-user notices with a
# recipient picker. The admin notice lives in meta "khp_notice";
# each reseller's own notice lives in "reseller_notice_<username>".
# JSON: {"text": str, "updated_at": epoch, "posted_by": username,
# "recipients": [usernames] | None}. recipients None = legacy / all
# (everyone the writer can message); a list is resolved at SAVE
# time — "all" expands to the writer's current can_message
# contacts. Visibility is enforced server-side: a caller sees a
# notice only when they wrote it, or their username is in
# recipients, or recipients is None (all).
def _notice_meta_key(username):
    return "khp_notice" if username == "admin" else \
        "reseller_notice_%s" % username


def _notice_short_label(username):
    """Short poster label for a notice bar / picker: KHP for the
    admin, else the username with trailing digits stripped (sbh04
    -> SBH, www93 -> WWW, mk10 -> MK, mt95 -> MT, xxx09 -> X)."""
    if username == "admin":
        return "KHP"
    if username == "xxx09":
        return "X"
    return re.sub(r"\d+$", "", username).upper() or username.upper()


def notice_get_for(username):
    try:
        raw = meta_get(_notice_meta_key(username))
        d = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        d = {}
    text = (d.get("text") or "").strip()
    if not text:
        return {"text": "", "updated_at": 0, "posted_by": ""}
    recips = d.get("recipients")
    if recips is not None and not isinstance(recips, list):
        recips = None
    return {"text": text, "updated_at": d.get("updated_at") or 0,
            "posted_by": d.get("posted_by") or username,
            "recipients": recips}


def notice_get():
    return notice_get_for("admin")


def _resolve_notice_recipients(writer, recipients):
    """Validate + resolve the recipients the writer picked.
    recipients: "all" (or None) -> the writer's current can_message
    contacts; a list -> kept only where the writer may message that
    user (server-side, never trusting the request). Returns the
    concrete list to store."""
    contacts = [u["username"] for u in list_users()
                if u["username"] != writer
                and can_message(writer, u["username"])]
    if recipients is None or recipients == "all":
        return list(contacts)
    if not isinstance(recipients, list):
        return list(contacts)
    allowed = set(contacts)
    return [r for r in recipients
            if isinstance(r, str) and r in allowed]


def notice_set_for(username, text, posted_by, recipients=None):
    text = (text or "").strip()
    key = _notice_meta_key(username)
    if not text:
        meta_set(key, json.dumps({"text": ""}))
        return {"text": "", "updated_at": 0, "posted_by": ""}
    d = {"text": text, "updated_at": int(time.time()),
         "posted_by": posted_by,
         "recipients": _resolve_notice_recipients(posted_by, recipients)}
    meta_set(key, json.dumps(d))
    return d


def notice_set(text, posted_by, recipients=None):
    return notice_set_for("admin", text, posted_by, recipients)

# v6.3.13 item 4: admin notices are a LIST (different text per
# recipient group, e.g. WWW vs SBH new-server notices), controlled
# ONLY from Admin Settings — text + ticks visible there, clearable
# there. Stored meta "khp_admin_notices": [{text,recipients,
# updated_at,posted_by}]. Legacy single khp_notice folds in.
def admin_notices_get():
    _migrate_admin_notices()
    try:
        d = json.loads(meta_get("khp_admin_notices") or "[]")
    except (TypeError, ValueError):
        d = []
    out = []
    if isinstance(d, list):
        for n in d:
            if isinstance(n, dict) and (n.get("text") or "").strip():
                out.append({"text": n["text"].strip(),
                            "recipients": n.get("recipients"),
                            "updated_at": n.get("updated_at") or 0,
                            "posted_by": "admin"})
    if not out:
        legacy = notice_get_for("admin")
        if legacy.get("text"):
            out = [legacy]
    return out

def admin_notices_set(items):
    clean = []
    for n in (items or [])[:20]:
        text = ((n or {}).get("text") or "").strip()
        if not text:
            continue
        clean.append({"text": text[:500],
                      "recipients": _resolve_notice_recipients(
                          "admin", (n or {}).get("recipients")),
                      "updated_at": int(time.time()),
                      "posted_by": "admin"})
    meta_set("khp_admin_notices", json.dumps(clean))
    meta_set("khp_notice", json.dumps({"text": ""}))
    return clean

def _migrate_admin_notices():
    """One-time: WWW/SBH new-server notices were inserted into
    their OWN slots (2026-12-17 morning), invisible in Admin
    Settings. Move those exact notices into the admin list,
    ticked only that reseller, and clear their slot."""
    if meta_get("khp_admin_notices_migrated_v6313"):
        return
    meta_set("khp_admin_notices_migrated_v6313", "1")
    try:
        existing = json.loads(meta_get("khp_admin_notices") or "[]")
    except (TypeError, ValueError):
        existing = []
    if not isinstance(existing, list):
        existing = []
    changed = False
    for user in ("sbh04", "www93"):
        n = notice_get_for(user)
        text = n.get("text") or ""
        if text and ("ဆာဗာအသစ်" in text or "PREMIUM10" in text
                     or "PREMIUM8" in text or "WWW+SBH-JP2" in text):
            if not any((x or {}).get("text") == text for x in existing):
                existing.append({"text": text, "recipients": [user],
                                 "updated_at": n.get("updated_at") or int(time.time()),
                                 "posted_by": "admin"})
            meta_set(_notice_meta_key(user), json.dumps({"text": ""}))
            changed = True
    if changed:
        meta_set("khp_admin_notices", json.dumps(existing))

# v6.3.13 item 11: KEYS TO CHECK "Checked" — per-user persisted
# dismissals (server_id|name). List-only: key untouched.
def check_checked_get(username):
    try:
        d = json.loads(meta_get("check_checked_" + username) or "[]")
    except (TypeError, ValueError):
        d = []
    return set(d) if isinstance(d, list) else set()

def check_checked_add(username, server_id, name):
    # v6.3.34: PERMANENT dismissal for this key. Store exact
    # server|name AND name-only (*|name) so a move/rename-server
    # re-scan can never re-add it by rule; never truncate/expire.
    cur = check_checked_get(username)
    cur.add("%s|%s" % (server_id, name))
    cur.add("*|%s" % name)
    meta_set("check_checked_" + username, json.dumps(sorted(cur)))

def check_checked_contains(username, name):
    done = check_checked_get(username)
    return any(x.split("|", 1)[-1] == name for x in done)


def _filter_checked(rows, username):
    if not rows:
        return rows
    done = check_checked_get(username)
    if not done:
        return rows
    done_names = {x.split("|", 1)[1] for x in done if "|" in x}
    return [r for r in rows
            if "%s|%s" % (r.get("server_id"), r.get("key") or r.get("name")) not in done
            and (r.get("key") or r.get("name")) not in done_names]

# v6.3.14 item 1: deleted-key tombstones (1h) so a key deleted
# inside its server vanishes from KEYS TO CHECK at once, even
# when another worker still holds a stale overview cache.
def _deleted_tombstones():
    try:
        d = json.loads(meta_get("deleted_check_tombstones") or "[]")
    except (TypeError, ValueError):
        d = []
    now = int(time.time())
    return [x for x in d if isinstance(x, list) and len(x) == 3
            and now - int(x[2] or 0) < 3600]

def _add_deleted_tombstone(server_id, name):
    cur = [x for x in _deleted_tombstones()
           if not (x[0] == server_id and x[1] == name)]
    cur.append([server_id, name, int(time.time())])
    meta_set("deleted_check_tombstones", json.dumps(cur[-500:]))

def _filter_deleted(rows):
    if not rows:
        return rows
    dead = {(x[0], x[1]) for x in _deleted_tombstones()}
    if not dead:
        return rows
    return [r for r in rows
            if (r.get("server_id"), r.get("key") or r.get("name")) not in dead]


def _notice_visible_to(notice, writer, viewer):
    if viewer == writer:
        return True
    recips = notice.get("recipients")
    if recips is None:
        return True  # legacy notice: everyone
    return viewer in recips


def visible_notices_for(viewer):
    """Every notice the caller may see, admin's first, then newest
    first. The writer's own notices carry their recipients (so the
    editor can restore the picker); anyone else's never do — the
    recipient list is the writer's business, not the reader's."""
    writers = [u["username"] for u in list_users()
                           if u["username"] != "admin"]
    out, rest = [], []
    for n in admin_notices_get():
        if _notice_visible_to(n, "admin", viewer):
            item = {"text": n["text"], "updated_at": n["updated_at"],
                    "posted_by": "admin",
                    "posted_by_label": _notice_short_label("admin")}
            if viewer == "admin":
                item["recipients"] = n.get("recipients")
            out.append(item)
    for w in writers:
        n = notice_get_for(w)
        if not n.get("text"):
            continue
        if not _notice_visible_to(n, w, viewer):
            continue
        item = {"text": n["text"], "updated_at": n["updated_at"],
                "posted_by": n["posted_by"],
                "posted_by_label": _notice_short_label(n["posted_by"])}
        if viewer == w:
            item["recipients"] = n.get("recipients")
        rest.append(item)
    rest.sort(key=lambda x: x["updated_at"], reverse=True)
    return out + rest


# Today's-money price (m): the Outline preset price for a duration
# in months. Outline tiers are unique per months for every user, so
# months alone resolves the price; a VLESS tier with the same months
# is the fallback (MK's three 1M VLESS tiers share months, so the
# first — cheapest — is used only when no Outline tier matches).
# Returns 0 when the user has no tier for those months.
def _price_for_months(username, months):
    presets = get_user_presets(username)
    for t in presets.get("outline", []):
        if t["months"] == months:
            return t["price"]
    for t in presets.get("vless", []):
        if t["months"] == months:
            return t["price"]
    return 0


def _price_for_row(username, row, presets=None):
    """v6.2.40 (item 4): the price of ONE sold row from the owner's
    OWN presets, per-protocol. A VLESS row whose (months, GB) matches
    a VLESS tier exactly takes that tier's price (MK's 1M 100GB =
    4,000, not the 5,000 Outline 1M). Anything else — an Outline /
    Marzban / dual row, a VLESS row with a custom GB no tier matches,
    a row with no protocol recorded (pre-v6.2.40 ledger rows) — falls
    back to the months-only _price_for_months (Outline months, then
    VLESS months, then 0). A months value with no tier anywhere stays
    0: never borrow another owner's price. `presets` lets a caller
    pass the already-fetched tiers instead of re-reading them per row."""
    row = row or {}
    # v6.2.49 (item 9): the ACTUAL price paid wins over the preset —
    # a customer who paid a different amount keeps that amount in
    # every money read (TODAY'S SOLD KEY, the MONEY bar, the frozen
    # ledger). 0 / missing = preset price, same as before.
    if (row.get("price_ks") or 0) > 0:
        return int(row["price_ks"])
    if row.get("protocol") == "vless" and row.get("gb") is not None:
        tiers = (presets or get_user_presets(username)).get("vless", [])
        for t in tiers:
            if t["months"] == row.get("months") and t["gb"] == row["gb"]:
                return t["price"]
    if presets is not None:
        for t in presets.get("outline", []):
            if t["months"] == row.get("months"):
                return t["price"]
        for t in presets.get("vless", []):
            if t["months"] == row.get("months"):
                return t["price"]
        return 0
    return _price_for_months(username, row.get("months"))


# ---------------------------------------------------------------- v6.2.25 (W3): TOTP / audit / login history / sessions
# TOTP is stdlib only (hmac/hashlib, RFC 6238) — requirements.txt has
# no pyotp and no new dependency is added. The secret is encrypted
# with the panel Fernet key at rest (same as panel passwords);
# recovery codes are stored as sha256 hashes, single-use.
_TOTP_STEP = 30
_TOTP_WINDOW = 1  # accept the previous / current / next 30s step


def _client_ip():
    # v6.2.87: audit writes also happen outside a request (the
    # scan's credit auto-reconcile) — no request, no IP.
    try:
        fwd = (request.headers.get("X-Forwarded-For") or "") \
            .split(",")[0].strip()
        return fwd or (request.remote_addr or "")
    except RuntimeError:
        return ""


def _audit(action, detail="", target="", server_id=None, username=None):
    """Best-effort audit write — an audit failure must never break
    the action it records (same philosophy as _touch_presence)."""
    try:
        db = get_db()
        db.execute(
            "INSERT INTO audit_log(username, action, detail, target, "
            "server_id, created_at, ip) VALUES(?, ?, ?, ?, ?, ?, ?)",
            (username or (current_user().get("username") or ""),
             action, detail or "", target or "",
             server_id, int(time.time()), _client_ip()))
        db.commit()
    except Exception:  # noqa: BLE001
        pass


def _record_login(username, success, method, detail=""):
    try:
        db = get_db()
        db.execute(
            "INSERT INTO login_history(username, created_at, ip, "
            "user_agent, success, method, detail) VALUES(?, ?, ?, ?, "
            "?, ?, ?)",
            (username, int(time.time()), _client_ip(),
             (request.headers.get("User-Agent") or "")[:300],
             1 if success else 0, method, detail or ""))
        db.commit()
    except Exception:  # noqa: BLE001
        pass


def _totp_secret_new():
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _totp_code(secret_b32, when=None):
    secret = base64.b32decode(secret_b32 + "=" * (-len(secret_b32) % 8))
    counter = int((when if when is not None else time.time()) // _TOTP_STEP)
    msg = counter.to_bytes(8, "big")
    digest = hmac.new(secret, msg, hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    code = ((digest[off] & 0x7F) << 24 | (digest[off + 1] & 0xFF) << 16
            | (digest[off + 2] & 0xFF) << 8 | (digest[off + 3] & 0xFF))
    return "%06d" % (code % 1000000), counter


def _totp_verify(secret_b32, code, last_counter):
    """Verify a 6-digit code against steps -1..+1. Returns the
    matching counter, or None (wrong code, or a replayed step)."""
    code = (code or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return None
    now = int(time.time())
    for delta in (-_TOTP_WINDOW, 0, _TOTP_WINDOW):
        cand, counter = _totp_code(secret_b32, now + delta * _TOTP_STEP)
        if secrets.compare_digest(cand, code) and counter > last_counter:
            return counter
    return None


def _recovery_code_new():
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    raw = "".join(secrets.choice(alphabet) for _ in range(8))
    return raw[:4] + "-" + raw[4:]


def _recovery_hash(code):
    norm = (code or "").replace("-", "").replace(" ", "").upper()
    return hashlib.sha256(norm.encode()).hexdigest()


def _new_recovery_codes(username):
    """Replace all of a user's recovery codes; returns the 8 plain
    codes — shown to the user ONCE, never stored in plain text."""
    codes = [_recovery_code_new() for _ in range(8)]
    db = get_db()
    db.execute("DELETE FROM tfa_recovery_codes WHERE username=?",
               (username,))
    now = int(time.time())
    for c in codes:
        db.execute("INSERT INTO tfa_recovery_codes(username, code_hash, "
                   "created_at) VALUES(?, ?, ?)",
                   (username, _recovery_hash(c), now))
    db.commit()
    return codes


def _verify_recovery_code(username, code):
    h = _recovery_hash(code)
    db = get_db()
    row = db.execute(
        "SELECT id FROM tfa_recovery_codes WHERE username=? "
        "AND code_hash=? AND used=0", (username, h)).fetchone()
    if not row:
        return False
    db.execute("UPDATE tfa_recovery_codes SET used=1, used_at=? "
               "WHERE id=?", (int(time.time()), row["id"]))
    db.commit()
    return True


def get_tfa(username):
    row = get_db().execute(
        "SELECT username, secret_enc, enabled, last_counter, "
        "created_at, updated_at FROM user_tfa WHERE username=?",
        (username,)).fetchone()
    return dict(row) if row else None


def _tfa_enabled(username):
    t = get_tfa(username)
    return bool(t and t["enabled"])


def _register_panel_session(user):
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    db = get_db()
    db.execute(
        "INSERT INTO panel_sessions(token, username, created_at, "
        "last_seen, ip, user_agent) VALUES(?, ?, ?, ?, ?, ?)",
        (token, user["username"], now, now, _client_ip(),
         (request.headers.get("User-Agent") or "")[:300]))
    db.commit()
    session["session_token"] = token
    session["session_last_seen"] = now
    return token


def _revoke_panel_session(token):
    db = get_db()
    db.execute("UPDATE panel_sessions SET revoked=1, revoked_at=? "
               "WHERE token=?", (int(time.time()), token))
    db.commit()


# ---------------------------------------------------------------- v6.1.6: per-user price/GB presets
# Seed values (months, GB, price in Ks) — the user's own tiers plus
# the six resellers' tiers as given 2026-11-28. "vless": None means
# "copy the Outline tiers" (only MK sells VLESS on different tiers).
DEFAULT_PRESETS = {
    "admin": {"outline": [(1, 400, 4000), (2, 1000, 7000),
                          (3, 1500, 10000)], "vless": None},
    "sth28": {"outline": [(1, 200, 5000), (2, 600, 10000),
                          (3, 1000, 15000)], "vless": None},
    "sbh04": {"outline": [(1, 300, 5000), (2, 700, 10000),
                          (3, 1100, 15000), (4, 1500, 20000),
                          (5, 1900, 25000), (6, 2300, 30000)],
              "vless": None},
    "www93": {"outline": [(1, 250, 5000), (2, 500, 9500),
                          (3, 750, 13500), (6, 1500, 25000)],
              "vless": None},
    "xxx09": {"outline": [(1, 300, 5000), (2, 700, 9000),
                          (3, 1100, 13000), (4, 1500, 17000)],
              "vless": None},
    "mt95": {"outline": [(1, 300, 6000)], "vless": None},
    "mk10": {"outline": [(1, 300, 5000), (2, 700, 9500),
                         (3, 1100, 14000), (4, 1500, 18000)],
             "vless": [(1, 100, 4000), (1, 150, 5000), (1, 200, 6000)]},
}
# A user nobody seeded yet (e.g. a reseller added later) gets the
# admin's tiers — the admin can change them in Settings → Users.
GENERIC_PRESETS = DEFAULT_PRESETS["admin"]


def _seed_user_presets(db, username):
    """Insert the seed tiers for a user that has no preset rows yet.
    VLESS seeds copy the Outline tiers unless the seed says otherwise.
    Idempotent: a user with ANY preset row is left alone, so admin
    edits survive reinstalls (the DB is preserved)."""
    have = db.execute(
        "SELECT COUNT(*) FROM user_presets WHERE username=?",
        (username,)).fetchone()[0]
    if have:
        return
    seed = DEFAULT_PRESETS.get(username) or GENERIC_PRESETS
    for protocol in ("outline", "vless"):
        tiers = seed.get(protocol)
        if tiers is None:
            tiers = seed["outline"]
        for months, gb, price in tiers:
            db.execute(
                "INSERT OR IGNORE INTO user_presets "
                "(username, protocol, months, gb, price_ks) "
                "VALUES (?, ?, ?, ?, ?)",
                (username, protocol, months, gb, price))


def ensure_user_presets(username):
    db = get_db()
    _seed_user_presets(db, username)
    db.commit()


def get_user_presets(username):
    """{protocol: [{months, gb, price}]} sorted by months, then GB.
    Lazily seeds the defaults on first read."""
    ensure_user_presets(username)
    rows = get_db().execute(
        "SELECT protocol, months, gb, price_ks FROM user_presets "
        "WHERE username=? ORDER BY protocol, months, gb",
        (username,)).fetchall()
    out = {"outline": [], "vless": []}
    for r in rows:
        out[r["protocol"]].append({"months": r["months"], "gb": r["gb"],
                                   "price": r["price_ks"]})
    return out


def validate_preset_tiers(tiers):
    """A protocol's tier list: 1..6 tiers, months 1..12, GB > 0,
    price >= 0, no duplicate (months, GB) pair. Returns the cleaned
    list of (months, gb, price) tuples or raises ValueError."""
    if not isinstance(tiers, list) or not 1 <= len(tiers) <= 6:
        raise ValueError("each protocol needs 1..6 tiers")
    seen, clean = set(), []
    for t in tiers:
        if not isinstance(t, dict):
            raise ValueError("each tier needs months, gb and price")
        try:
            months = int(t["months"])
            gb = int(t["gb"])
            price = int(t["price"])
        except (TypeError, ValueError, KeyError):
            raise ValueError("each tier needs months, gb and price")
        if not 1 <= months <= 12:
            raise ValueError("months must be 1..12")
        if gb <= 0 or gb > 100000:
            raise ValueError("gb must be a positive number")
        if price < 0 or price > 100000000:
            raise ValueError("price must be 0 or more")
        if (months, gb) in seen:
            raise ValueError("duplicate tier (months + GB)")
        seen.add((months, gb))
        clean.append((months, gb, price))
    clean.sort(key=lambda x: (x[0], x[1]))
    return clean


def set_user_presets(username, outline, vless):
    """Replace one or both protocols' tiers for a user. A protocol
    passed as None is left unchanged."""
    db = get_db()
    for protocol, tiers in (("outline", outline), ("vless", vless)):
        if tiers is None:
            continue
        clean = validate_preset_tiers(tiers)
        db.execute("DELETE FROM user_presets WHERE username=? "
                   "AND protocol=?", (username, protocol))
        for months, gb, price in clean:
            db.execute(
                "INSERT INTO user_presets (username, protocol, months, "
                "gb, price_ks) VALUES (?, ?, ?, ?, ?)",
                (username, protocol, months, gb, price))
    db.commit()


def resolve_preset_gb(username, protocol, months, gb=None):
    """Resolve the GB for a key create. Returns (gb, is_preset).
    gb is the tier's GB when (months, gb) matches a preset tier, or
    the single tier for that month; a GB that matches no tier is a
    custom GB (is_preset False); None when the month has no tier and
    no GB was given (ambiguous or missing — e.g. MK's three 1M VLESS
    tiers with months alone)."""
    tiers = get_user_presets(username).get(protocol, [])
    if gb is not None:
        gb = int(gb) if float(gb).is_integer() else gb
        for t in tiers:
            if t["months"] == months and t["gb"] == gb:
                return gb, True
        return gb, False
    matches = [t for t in tiers if t["months"] == months]
    if len(matches) == 1:
        return matches[0]["gb"], True
    return None, False


def user_check(username, password):
    """Verify a username + password. Returns the user dict or None —
    callers must NOT distinguish 'unknown user' from 'wrong password'."""
    u = get_user(username)
    if not u:
        return None
    _, h = user_hash(password, u["pw_salt"])
    if not secrets.compare_digest(h, u["pw_hash"]):
        return None
    return u


def admin_is_set():
    """An admin user exists (migrated legacy hash counts — the
    migration runs at startup in init_db)."""
    row = get_db().execute(
        "SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()
    return bool(row and row[0])


def admin_check(password):
    """Legacy helper: check the admin password. Kept for compat."""
    return bool(user_check("admin", password))


def set_admin_password(password):
    """Legacy helper: set the admin password (creates the admin user
    if missing, otherwise resets it)."""
    if get_user("admin"):
        set_user_password("admin", password)
    else:
        create_user("admin", password, "admin", "KHP PANEL")


# first-run admin password from env (testing convenience only)
_env_pw = os.environ.get("KHP_PANEL_ADMIN_PASSWORD")
if _env_pw:
    with app.app_context():
        if not admin_is_set():
            set_admin_password(_env_pw)


# ---------------------------------------------------------------- auth
def current_user():
    """The logged-in user from the session (admin when nothing is set,
    e.g. the legacy single-admin session). v6.2.74: a bot-token call
    sets g.bot_actor — the panel-resolved Telegram actor — which wins
    over the (empty) session, so _owned_server, _audit, the issuer
    in note_key_created and sale staging all see the TRUE actor."""
    try:
        as_user = getattr(g, "as_user", None)
        bot = getattr(g, "bot_actor", None)
    except RuntimeError:
        as_user = bot = None
    if as_user:
        # v6.2.97 (item 11): WWW viewing SBH's dashboard read-only
        # (?as=sbh04 on a supported GET) — every owner-scoped read
        # below resolves to sbh04 for this request only.
        return dict(as_user)
    if bot:
        return {"username": bot["username"], "role": bot["role"],
                "display_name": bot["display_name"]}
    return {"username": session.get("username") or "admin",
            "role": session.get("role") or "admin",
            "display_name": session.get("display_name") or "KHP PANEL"}


def owner_key():
    """Cache/ownership key for the current user: 'admin' for the Super
    Admin, the reseller username otherwise."""
    u = current_user()
    return "admin" if u["role"] == "admin" else u["username"]


# v6.2.97 (item 11): WWW -> SBH dashboard view. Session user
# www93 ONLY may read sbh04's dashboard data with ?as=sbh04 on
# the supported GET endpoints below (read-only: any write with
# as= is 403, sbh04 with as=www93 is 403, the admin is unchanged
# — as= is ignored for the admin's own full view). The override
# is request-scoped via g.as_user; current_user()/owner_key()/
# list_servers()/_owned_server() then scope every read to sbh04.
AS_VIEW_PAIR = ("www93", "sbh04")
AS_SUPPORTED_GET = (
    re.compile(r"^/api/servers$"),
    re.compile(r"^/api/health$"),
    re.compile(r"^/api/today-sales$"),
    re.compile(r"^/api/key-overview$"),
    re.compile(r"^/api/key-overview/lists$"),
    re.compile(r"^/api/moves$"),
    re.compile(r"^/api/moved-keys$"),
    re.compile(r"^/api/credits$"),
    re.compile(r"^/api/check-keys$"),
    re.compile(r"^/api/expiring$"),
    re.compile(r"^/api/search$"),
    re.compile(r"^/api/presets$"),
    re.compile(r"^/api/server/\d+/clients$"),
    re.compile(r"^/api/server/\d+/vless-clients$"),
)


def _as_supported_path(path):
    return any(rx.match(path or "") for rx in AS_SUPPORTED_GET)


def _apply_as_owner():
    """Resolve ?as= for a supported GET endpoint. Returns None to
    proceed (no as=, admin unchanged, own-name as=, or the
    www93->sbh04 override installed on g), else a 403 response.
    Session-only: a bot/API-token actor can never use as=."""
    as_owner = (request.args.get("as") or "").strip()
    if not as_owner:
        return None
    if request.method != "GET":
        return jsonify({"ok": False,
                        "error": "as view is read-only"}), 403
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    me = session.get("username") or "admin"
    if session.get("role") == "admin":
        return None  # admin unchanged: full view either way
    if as_owner == me:
        return None
    if (me, as_owner) != AS_VIEW_PAIR:
        return jsonify({"ok": False, "error": "forbidden"}), 403
    row = get_db().execute(
        "SELECT username, role, display_name FROM users "
        "WHERE username=?", (as_owner,)).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "forbidden"}), 403
    g.as_user = {"username": row["username"], "role": row["role"],
                 "display_name": row["display_name"]
                 or row["username"]}
    return None


@app.before_request
def _as_param_guard():
    """v6.2.97 (item 11): ?as= anywhere else is refused up front —
    any write with as= (403, even for the admin), and a GET with
    as= on an endpoint that does not support the view (403 rather
    than silently serving the caller's own data as if it were
    sbh04's). Page routes pass through (the dashboard page itself
    may carry ?as=sbh04; its APIs enforce the rule)."""
    if "as" not in request.args:
        return None
    if not request.path.startswith("/api/"):
        return None
    if request.method != "GET":
        return jsonify({"ok": False,
                        "error": "as view is read-only"}), 403
    if not _as_supported_path(request.path):
        return jsonify({"ok": False,
                        "error": "as view not supported here"}), 403
    return None


def login_required(fn):
    from functools import wraps

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("logged_in"):
            if request.path.startswith("/api/"):
                # v6.2.62 (item 4): a VALID panel API token on a
                # non-key route is out of scope, not unauthenticated
                # — 403, so a script can tell "wrong route" from
                # "not logged in". Any other (or no) credential is
                # still 401, exactly as before. v6.2.74: a valid
                # BOT token is out of scope on admin routes too —
                # same 403, never a session.
                auth = (request.headers.get("Authorization") or "")
                tok = auth[7:].strip() \
                    if auth.startswith("Bearer ") else ""
                want = _api_token()
                want_bot = _bot_token()
                if tok and ((want
                             and hmac.compare_digest(tok, want))
                            or (want_bot
                                and hmac.compare_digest(tok, want_bot))):
                    return jsonify({"ok": False,
                                    "error": "admin only"}), 403
                return jsonify({"ok": False, "error": "login required"}), 401
            return redirect(url_for("login"))
        # v6.2.25 (W3): a login registers a panel_sessions row; a
        # revoked (kicked) or unknown token ends the session here.
        # Sessions created before 6.2.25 have no token — register
        # one now so they can be kicked too.
        try:
            tok = session.get("session_token")
            if not tok:
                _register_panel_session(current_user())
            else:
                row = get_db().execute(
                    "SELECT revoked FROM panel_sessions WHERE token=?",
                    (tok,)).fetchone()
                if not row or row["revoked"]:
                    session.clear()
                    if request.path.startswith("/api/"):
                        return jsonify({"ok": False,
                                        "error": "session revoked"}), 401
                    return redirect(url_for("login"))
                now = int(time.time())
                if now - int(session.get("session_last_seen") or 0) >= 60:
                    get_db().execute(
                        "UPDATE panel_sessions SET last_seen=? "
                        "WHERE token=?", (now, tok))
                    get_db().commit()
                    session["session_last_seen"] = now
        except Exception:  # noqa: BLE001 — a session-store failure
            pass           # must never lock a logged-in user out
        # v6.2.48: auto-lock is REMOVED — no idle enforcement here
        # any more. Sessions end only on explicit logout or a
        # revoked/unknown token (checked above). The 60s dashboard
        # refresh is a plain GET and must keep working forever.
        # v6.2.17 (item 3): authenticated API activity stamps the
        # caller's last_seen (throttled to ~1 write/min per user
        # inside _touch_presence). Pages are excluded — only API
        # activity counts as "using the panel".
        if request.path.startswith("/api/"):
            try:
                _touch_presence(get_db(),
                                session.get("username") or "admin")
            except Exception:  # noqa: BLE001 — presence must never
                pass           # break an API call (old DB, locked DB)
        return fn(*args, **kwargs)
    return wrapper


def require_admin(fn):
    """Super Admin only. API routes get a 403 JSON, pages get a 403."""
    from functools import wraps

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if current_user()["role"] != "admin":
            if request.path.startswith("/api/"):
                return jsonify({"ok": False,
                                "error": "admin only"}), 403
            abort(403)
        return fn(*args, **kwargs)
    return wrapper


def _api_token():
    return meta_get("api_token") or ""


def _bot_token():
    """v6.2.74: the dedicated Telegram Admin Bot token (meta)."""
    return meta_get("bot_token") or ""


def key_api_auth(fn):
    """v6.2.74: key APIs accept three callers — a logged-in session
    (ANY user — resellers keep working exactly as today, via the
    login_required checks below), the panel API token
    (Authorization: Bearer <token>, acts as the admin — see
    v6.2.62), OR the dedicated bot token (Bearer <bot token>) plus
    the Telegram caller in X-Telegram-User-Id /
    X-Telegram-Username headers. The bot token resolves its actor
    through the panel's OWN telegram_mapping table
    (_resolve_bot_actor) and sets g.bot_actor, so current_user()
    is the TRUE actor and _owned_server, _audit, the issuer and
    sale staging all work unchanged. The actor is NEVER taken from
    a caller-asserted issuer / as_user parameter — no such
    parameter exists on any endpoint. The bot token is scoped to
    the key APIs plus the v6.2.78 actor-scoped read/write routes
    (today-sales, server-pins, moves, credits, check-keys,
    expiring, key-overview(+lists), presets, notice GET, notices,
    health, and audit-log behind require_admin) — every one of
    those handlers scopes by current_user()/owner_key(), verified
    before the decorator swap. It is NEVER accepted on admin
    routes (servers CRUD, users, settings, backup, messages,
    calls, 2FA, panel update, unassigned assign); those keep
    login_required, which answers a valid bot token with 403. No credentials at
    all -> 401; a wrong or rotated-old token -> 403; a valid bot
    token whose Telegram user is unmapped / pending / stale ->
    403 telegram_not_linked. Neither token value is ever logged,
    printed, or returned except by the Settings get/regenerate
    endpoints."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if session.get("logged_in"):
            return login_required(fn)(*args, **kwargs)
        auth = (request.headers.get("Authorization") or "")
        token = auth[7:].strip() if auth.startswith("Bearer ") else ""
        if not token:
            return jsonify({"ok": False, "error": "login required"}), 401
        want = _api_token()
        if want and hmac.compare_digest(token, want):
            g.api_token_auth = True
            return fn(*args, **kwargs)
        want_bot = _bot_token()
        if want_bot and hmac.compare_digest(token, want_bot):
            tid = _parse_telegram_id(
                request.headers.get("X-Telegram-User-Id"))
            actor = _resolve_bot_actor(
                tid, request.headers.get("X-Telegram-Username") or "")
            if actor is None:
                return jsonify({
                    "ok": False, "error": "telegram_not_linked",
                    "message": "This Telegram account is not linked "
                               "to a panel user yet — ask the admin to "
                               "approve it in Settings."}), 403
            g.bot_actor = actor
            g.bot_auth = True
            return fn(*args, **kwargs)
        return jsonify({"ok": False, "error": "admin only"}), 403
    return wrapper


# Backwards-compat alias: the decorator was api_token_auth before
# v6.2.74 (same behaviour for session + API-token callers).
api_token_auth = key_api_auth


def bot_token_auth(fn):
    """v6.2.74: the /api/bot/mapping/* endpoints — bot token only,
    with NO actor resolution (these exist precisely for callers
    who are not mapped yet: propose + status). A logged-in session
    is accepted too (the admin checking a mapping from the web).
    The panel API token is NOT accepted here. No token -> 401;
    a wrong token -> 403."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if session.get("logged_in"):
            return login_required(fn)(*args, **kwargs)
        auth = (request.headers.get("Authorization") or "")
        token = auth[7:].strip() if auth.startswith("Bearer ") else ""
        if not token:
            return jsonify({"ok": False, "error": "login required"}), 401
        want = _bot_token()
        if want and hmac.compare_digest(token, want):
            return fn(*args, **kwargs)
        return jsonify({"ok": False, "error": "admin only"}), 403
    return wrapper


def _set_session(user):
    session["logged_in"] = True
    session["username"] = user["username"]
    session["role"] = user["role"]
    session["display_name"] = user["display_name"] or user["username"]


@app.before_request
def require_setup():
    if request.path.startswith("/static/"):
        return
    if not admin_is_set() and request.endpoint not in ("setup",):
        return redirect(url_for("setup"))


# ---------------------------------------------------------------- pages
@app.route("/")
def index():
    if not admin_is_set():
        return redirect(url_for("setup"))
    if not session.get("logged_in"):
        return redirect(url_for("login"))
    return redirect(url_for("dashboard"))


@app.route("/sw.js")
def service_worker():
    # v6.1.11: PWA — the service worker must be served from the site
    # root (not /static/) or its scope would be /static/ only and it
    # could never control the app. No-cache so a new deploy's worker
    # (new CACHE name) is picked up on the next load, never a stale one.
    # v6.1.13: sw.js is rendered as a Jinja template with
    # version=APP_VERSION, so the CACHE name always matches the
    # release — the file itself holds a {{ version }} placeholder,
    # never a hardcoded version string.
    body = render_template_string(
        open(os.path.join(BASE_DIR, "static", "sw.js"),
             encoding="utf-8").read(),
        version=APP_VERSION)
    resp = Response(body, mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if admin_is_set():
        return redirect(url_for("login"))
    error = None
    if request.method == "POST":
        pw = request.form.get("password", "")
        pw2 = request.form.get("password2", "")
        if len(pw) < 6:
            error = "Password must be at least 6 characters."
        elif pw != pw2:
            error = "Passwords do not match."
        else:
            # v6: first run creates the Super Admin user (username admin).
            create_user("admin", pw, "admin", "KHP PANEL")
            _set_session(get_user("admin"))
            try:
                _register_panel_session(get_user("admin"))
                _record_login("admin", True, "setup")
            except Exception:  # noqa: BLE001
                pass
            return redirect(url_for("dashboard"))
    return render_template("setup.html", error=error)


def _login_wants_json():
    # The login page's fetch (submitLogin) sends Accept:
    # application/json; a plain form POST does not. JSON replies
    # carry tfa_required so the page can reveal the Step 2 field
    # without a reload; plain POSTs re-render the template.
    return "application/json" in request.headers.get("Accept", "")


@app.route("/login", methods=["GET", "POST"])
def login():
    if not admin_is_set():
        return redirect(url_for("setup"))
    # v6.2.19 (item 3): a logged-in session that lands on /login
    # (e.g. a system-back press that walked past the guard) bounces
    # straight back to the dashboard — the login form is never
    # shown to a live session.
    if request.method == "GET" and session.get("logged_in"):
        return redirect(url_for("dashboard"))
    error = None
    tfa_required = False
    username = ""
    if request.method == "POST":
        # v6: username + password; one generic message for both an
        # unknown user and a wrong password (never say which).
        username = request.form.get("username", "").strip()
        user = user_check(username, request.form.get("password", ""))
        if not user:
            _record_login(username, False, "password", "wrong password")
            _audit("login_failed", "wrong username or password",
                   target=username, username=username)
            error = "Wrong username or password."
        else:
            # v6.2.25 (W3, item t): per-account opt-in TFA. Password
            # first; only when it is right AND TFA is enabled for
            # this account is a code asked for. Password-only
            # accounts log in exactly as before.
            tfa = get_tfa(user["username"])
            if tfa and tfa["enabled"]:
                code = (request.form.get("totp_code") or "").strip()
                if not code:
                    tfa_required = True
                    error = "Enter the code from your app."
                else:
                    method = None
                    secret = FERNET.decrypt(
                        tfa["secret_enc"].encode()).decode()
                    counter = _totp_verify(secret, code,
                                           tfa["last_counter"])
                    if counter is not None:
                        db = get_db()
                        db.execute("UPDATE user_tfa SET last_counter=?, "
                                   "updated_at=? WHERE username=?",
                                   (counter, int(time.time()),
                                    user["username"]))
                        db.commit()
                        method = "totp"
                    elif _verify_recovery_code(user["username"], code):
                        method = "recovery"
                    if method is None:
                        tfa_required = True
                        _record_login(user["username"], False, "totp",
                                      "wrong authenticator code")
                        _audit("login_failed",
                               "wrong authenticator code",
                               target=user["username"],
                               username=user["username"])
                        error = ("Wrong authenticator code. Try again "
                                 "or use a recovery code.")
                    else:
                        _set_session(user)
                        _register_panel_session(user)
                        _record_login(user["username"], True, method)
                        _audit("login", "logged in (%s)" % method,
                               target=user["username"],
                               username=user["username"])
                        return redirect(url_for("dashboard"))
            else:
                _set_session(user)
                _register_panel_session(user)
                _record_login(user["username"], True, "password")
                _audit("login", "logged in (password only)",
                       target=user["username"],
                       username=user["username"])
                return redirect(url_for("dashboard"))
        if error and _login_wants_json():
            return jsonify({"ok": False, "error": error,
                            "tfa_required": tfa_required})
    return render_template("login.html", error=error,
                           tfa_required=tfa_required, username=username)


@app.route("/logout")
def logout():
    # v6.2.25 (W3): revoke this session's registry row so a copied
    # cookie cannot keep working after logout.
    try:
        _audit("logout", "logged out")
        tok = session.get("session_token")
        if tok:
            _revoke_panel_session(tok)
    except Exception:  # noqa: BLE001
        pass
    session.clear()
    return redirect(url_for("login"))


@app.route("/dashboard")
@login_required
def dashboard():
    return render_template("dashboard.html")


@app.route("/server/<int:server_id>")
@login_required
def server_page(server_id):
    server = visible_server(server_id)
    if server is None:
        if get_server(server_id):
            abort(403)
        abort(404)
    # v6.2.2: SALE badge in the page header when this server is in
    # its owner's picks for today.
    server["sale_today"] = server["id"] in today_sale_server_ids(
        server.get("owner"))
    return render_template("server.html", server=server)


@app.route("/settings")
@login_required
def settings():
    # v6.2.15 (item 12): resellers get their own Settings page —
    # channel name + own presets + Contact KHP only. The admin page
    # stays admin-only through its APIs (all @require_admin); the
    # template itself never renders admin sections for a reseller.
    if current_user()["role"] == "admin":
        return render_template("settings.html")
    return render_template("reseller_settings.html")


# ---------------------------------------------------------------- servers
def get_server(server_id):
    row = get_db().execute("SELECT * FROM servers WHERE id=?",
                           (server_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["admin_pw"] = decrypt_pw(d["admin_pw_enc"]) if d["admin_pw_enc"] else ""
    return d


def list_servers():
    """Servers the CURRENT user may see: ALL for the Super Admin,
    only owner == username for a reseller. Ownership is enforced HERE
    (server-side), never by hiding rows in the UI."""
    u = current_user()
    if u["role"] == "admin":
        rows = get_db().execute(
            "SELECT * FROM servers ORDER BY is_sales DESC, sort_order, name"
        ).fetchall()
    else:
        rows = get_db().execute(
            "SELECT * FROM servers WHERE owner=? "
            "ORDER BY is_sales DESC, sort_order, name",
            (u["username"],)).fetchall()
    # v6.1: attach the owner's channel display name (resellers see their
    # channel name in the admin's owner-grouped dashboard).
    users = {r["username"]: (r["display_name"] or r["username"])
             for r in get_db().execute(
                 "SELECT username, display_name FROM users").fetchall()}
    out = []
    for row in rows:
        d = dict(row)
        d.pop("admin_pw_enc", None)
        d["owner_display"] = users.get(d.get("owner") or "admin",
                                       d.get("owner") or "admin")
        out.append(d)
    return out


def visible_server(server_id):
    """The server row if the current user may see it, else None."""
    s = get_server(server_id)
    if not s:
        return None
    u = current_user()
    if u["role"] != "admin" and s.get("owner") != u["username"]:
        return None
    return s


def _owned_server(server_id):
    """(server, error_response) for API routes: 404 when the server
    does not exist, 403 JSON when it belongs to someone else."""
    s = get_server(server_id)
    if not s:
        return None, (jsonify({"ok": False, "error": "server not found"}), 404)
    u = current_user()
    if u["role"] != "admin" and s.get("owner") != u["username"]:
        return None, (jsonify({"ok": False, "error": "not your server"}), 403)
    return s, None


# health cache: server_id -> (checked_at, online, clients, used_bytes, error)
HEALTH_CACHE = {}
HEALTH_TTL = 60
# expiring scan cache: owner_key -> [checked_at, results] — the scan hits
# all visible panels, so a 60s cache keeps the dashboard + auto-refresh
# from re-scanning. Keyed per owner: a reseller must NEVER see another
# owner's cached expiring keys.
EXPIRING_CACHE = {}
# v6.1: key-overview cache: owner_key -> [checked_at, payload] — same
# one-pass scan, same 60s TTL, same per-owner keying.
OVERVIEW_CACHE = {}
# v6.2.34 (W1, item 3): the FULL (unslimmed) overview payload behind
# the slimmed one, same keying + 60s TTL: the on-demand
# /api/key-overview/lists endpoint serves its full capped-100 lists
# from here, so a "See all" tap within 60s of the dashboard load
# re-scans nothing. Only a successful (non-partial) scan is stored;
# a partial scan never overwrites the last good full payload.
_OVERVIEW_FULL_CACHE = {}
# v6.2.29 (W1, item 2): on-demand day cache: (owner_key, ISO date) ->
# [checked_at, day_response] — a ‹ › tap re-reads the same day for
# 60s instead of re-scanning every backend. Same per-owner keying as
# OVERVIEW_CACHE, so a reseller never sees another owner's day.
_SOLD_DAY_CACHE = {}
# v6.2.12: how old a previous overview payload may be and still be
# served when a fresh scan comes back partial (a server failed).
# 10 minutes: long enough to ride out a transient backend hiccup
# without the numbers plunging, short enough that a real prolonged
# outage stops showing frozen numbers (the DOWN banner, from
# /api/health, is what reports the outage).
STALE_MAX_OVERVIEW = 600
# last successful check per server (for "last seen" on down servers)
LAST_SEEN = {}
# v6.2.83: false-DOWN hysteresis, per BACKEND (backend_key tuple):
# consecutive failed check cycles + last good counts. One failed
# cycle on a previously-online backend keeps showing online
# (stale counts); DOWN only after 2 consecutive failed cycles.
# Per-worker memory like the other health caches.
_HEALTH_FAIL_STREAK = {}
_HEALTH_LAST_GOOD = {}
_BACKEND_LAST_SEEN = {}


# v6.2.22 (W3, S1): search index cache — backend_key ->
# [fetched_at, merged_clients]. /api/search used to re-scan every
# panel on every keystroke (216 round trips, ~4.5s at L=0.2s); a
# repeat/keystroke search now reads lists fetched <SEARCH_TTL ago
# and only re-fetches stale backends in the pool. The cached lists
# are raw panel data, NOT rendered rows: visibility filtering and
# the per-entry created/meta maps still happen at read time, so a
# reseller never sees another owner's keys through the cache.
# Cleared by invalidate_overview() on add/delete/renew/swap, so a
# mutation the user just made is never stale. Per-worker memory,
# like OVERVIEW_CACHE (a cold worker pays one scan per TTL).
SEARCH_TTL = 45
SEARCH_CACHE = {}
_SEARCH_LOCK = threading.Lock()
# v6.2.22 (W3, K3 folded into S1): the per-backend Online set, 30s
# TTL. The list cache alone left every repeat search paying one
# /clients/onlines round trip per XUI backend (41 RTs, 0.42s at
# L=0.2 in the bench — the 0.1-0.3s S1 target needs this too). The
# pill may read up to 30s stale, the same staleness the dashboard
# already accepts for health (60s); a key action still triggers a
# server-page reload, which re-reads. Cleared with SEARCH_CACHE.
SEARCH_ONLINE_TTL = 30
SEARCH_ONLINE_CACHE = {}


def _search_backend_online(full, client):
    """Online-email set for one XUI backend, via SEARCH_ONLINE_CACHE.
    Returns None when the endpoint cannot be read (callers omit the
    pill — never mark everyone Offline)."""
    key = backend_key(full)
    now = time.time()
    with _SEARCH_LOCK:
        ent = SEARCH_ONLINE_CACHE.get(key)
        if ent and now - ent[0] < SEARCH_ONLINE_TTL:
            return ent[1]
    try:
        online = set((client or make_client(full)).online_emails())
    except Exception:  # noqa: BLE001
        online = None
    if online is not None:
        with _SEARCH_LOCK:
            SEARCH_ONLINE_CACHE[key] = [now, online]
    return online


def _search_backend_clients(full):
    """(clients, client_or_None) for one backend, via SEARCH_CACHE.
    On a hit the client object is None (the caller builds a fresh
    one only if it needs the online read). Raises on a failed list
    fetch — the caller turns that into [] for that backend."""
    key = backend_key(full)
    now = time.time()
    with _SEARCH_LOCK:
        ent = SEARCH_CACHE.get(key)
        if ent and now - ent[0] < SEARCH_TTL:
            return ent[1], None
    client = make_client(full)
    if full["type"] == "xui":
        clients = client.list_merged_clients()
    else:
        clients = client.list_users()
    with _SEARCH_LOCK:
        SEARCH_CACHE[key] = [now, clients]
    return clients, client


def invalidate_overview():
    """v6.1.2: a delete changes the dashboard's key-overview scan, so
    drop the cached payloads — otherwise the next quiet refresh (the
    server cache lives 60s) would resurrect the deleted rows in the
    dashboard sections and undo the client's in-place patch. The next
    fetch re-scans the panels."""
    OVERVIEW_CACHE.clear()
    _OVERVIEW_FULL_CACHE.clear()
    EXPIRING_CACHE.clear()
    # v6.2.29 (W1, item 2): the on-demand day cache goes too — a
    # mutation must never leave a stale ‹ › day behind for 60s.
    _SOLD_DAY_CACHE.clear()
    # v6.2.22 (W3, S1): the search index goes too — every caller of
    # this function is a key mutation (add/delete/renew/swap), and a
    # search right after it must see the new state, not a 45s-old list.
    SEARCH_CACHE.clear()
    SEARCH_ONLINE_CACHE.clear()
    try:
        _bump_overview_mutation_seq()
    except Exception:
        pass


# ---------------------------------------------------------------- v6.2.59 (item 2): lists update IMMEDIATELY after a mutation
# Diagnosis (verified in code 2026-12-07): the dashboard/sales lists
# come from /api/key-overview, cached 60s per worker (OVERVIEW_CACHE,
# _OVERVIEW_FULL_CACHE, _SOLD_DAY_CACHE). Mutations called
# invalidate_overview(), which cleared the caches — so the next fetch
# triggered a FULL scan of all 62 backends (~1-2 min in production)
# while the UI kept showing the old data (no spinner after the first
# load). Worse, gunicorn runs 4 workers and the caches are per-worker
# memory: a mutation on worker A cleared only A's cache, so a fetch
# landing on worker B could serve B's stale pre-mutation payload for
# up to 60s — and the stale-on-failure rule could serve a
# pre-mutation payload for up to 10 minutes. /api/credits is
# DB-direct (already instant), so CREDIT and TODAY'S SALES disagreed
# during the window: a credit key sat in BOTH lists, a Paid key in
# NEITHER, and a credit key already in CREDIT seemed to flicker
# against the stale sales list.
# Fix (backend only, no frontend change): mutations that change the
# sales/credit lists (Add, Edit, Paid) no longer clear the overview
# caches. Instead they (a) maintain today's sold_stage rows eagerly
# (the staging table the scan itself uses), (b) bump a DB-backed
# mutation sequence (meta: overview_mutation_seq — the DB is the only
# state shared by all 4 workers), and (c) patch the local worker's
# cached payloads in place from local-DB state only (no backend
# scan). A fetch on any worker whose cached payload lags the sequence
# patches it the same way before serving — a stale payload can never
# overwrite a newer mutation. The patch touches ONLY today's sold
# sections (sold / sold_by_owner / sold_history-today / today_money /
# today_vs_yesterday-today, plus unfrozen past history days in a FULL
# payload, drop-only); frozen past days (sold_ledger) are never
# touched, and expiring / low_gb / expired / stats keep the scan's
# values until the next scan (at most the accepted 60s TTL).
_OVERVIEW_MUTATION_KEY = "overview_mutation_seq"


def _overview_mutation_seq(db=None):
    """Current overview mutation sequence (0 when never mutated)."""
    db = db or get_db()
    row = db.execute("SELECT value FROM meta WHERE key=?",
                     (_OVERVIEW_MUTATION_KEY,)).fetchone()
    try:
        return int((row["value"] if row else 0) or 0)
    except (TypeError, ValueError):
        return 0


def _bump_overview_mutation_seq():
    """Atomically bump the sequence (one UPDATE under SQLite's write
    lock, so two workers bumping at once cannot lose one)."""
    db = get_db()
    db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES(?, '0')",
               (_OVERVIEW_MUTATION_KEY,))
    db.execute("UPDATE meta SET value = CAST(value AS INTEGER) + 1 "
               "WHERE key=?", (_OVERVIEW_MUTATION_KEY,))
    db.commit()
    return _overview_mutation_seq(db)


def _stage_sale_today(server_id, name, owner, months, created_at,
                      protocol, gb, price_ks):
    """Record one of TODAY's sales in sold_stage the moment the
    mutation happens (the scan's stage_and_freeze_sold writes the
    same table on every scan, so a later scan replaces this row with
    the live-derived one — the scan stays the eventual authority).
    ON CONFLICT updates: the table's PK is (sale_date, server_id,
    name), so an upsert keeps the owner / terms current when a sale
    flips issuer. Never touches sold_ledger (frozen days) or any
    other date. v6.2.70: paid_date comes from the sale_notes marker
    when one exists (a missed-payment payment date) — it is in the
    INSERT list but NEVER in the DO UPDATE SET list, so a later
    scan never overwrites a recorded payment date.
    v6.2.86: the TEST reseller's keys never stage (see
    TEST_RESELLER) — every add/renew/edit/paid path that stages
    today funnels through here."""
    if owner == TEST_RESELLER:
        return
    srv = get_server(server_id)
    db = get_db()
    _paid = db.execute(
        "SELECT paid_date FROM sale_notes WHERE server_id=? "
        "AND name=?", (server_id, name)).fetchone()
    db.execute(
        "INSERT INTO sold_stage(sale_date, owner, server_id, name, "
        "months, country, server_name, created_at, protocol, gb, "
        "price_ks, paid_date) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(sale_date, server_id, name) DO UPDATE SET "
        "owner=excluded.owner, months=excluded.months, "
        "country=excluded.country, server_name=excluded.server_name, "
        "created_at=excluded.created_at, protocol=excluded.protocol, "
        "gb=excluded.gb, price_ks=excluded.price_ks",
        (today_mm_date().isoformat(), owner, server_id, name,
         int(months or 0), (srv.get("country") or "") if srv else "",
         (srv["name"] if srv else ""), int(created_at or time.time()),
         protocol or "", gb, price_ks or 0,
         _paid["paid_date"] if _paid else None))
    db.commit()


def _unstage_sale_today(name, server_id=None):
    """Drop TODAY's staged row(s) for a key — a Don't-count tick, a
    flip back to credit, or a rename (the old name can never be a
    sale again). Today only; frozen days and other keys are
    untouched. A no-op when nothing is staged."""
    db = get_db()
    if server_id is not None:
        db.execute("DELETE FROM sold_stage WHERE sale_date=? AND "
                   "name=? AND server_id=?",
                   (today_mm_date().isoformat(), name, server_id))
    else:
        db.execute("DELETE FROM sold_stage WHERE sale_date=? AND "
                   "name=?", (today_mm_date().isoformat(), name))
    db.commit()


def _attach_paid_dates(rows_by_owner, today, db=None):
    """v6.2.71: attach the missed-payment paid_date to TODAY's
    live-scan buyer dicts. The scan builds buyer dicts from the
    server client lists, which carry no paid_date; the marker lives
    on today's sold_stage rows (and sale_notes). Without this the
    drill-in never sees paid_date for a today sale — the patch
    dedupe below drops the staged copy as a duplicate of the live
    buyer (v6.2.70's live gap, found by the browser check
    2026-12-11 02:27: DB right, note invisible). Matched by full
    key name across entries: paid_date is a property of the sale,
    and a moved key keeps the same full name. Mutates the dicts in
    place (they are the scan's own fresh objects)."""
    db = db or get_db()
    _paid = {}
    for r in db.execute(
            "SELECT name, paid_date FROM sold_stage "
            "WHERE sale_date=? AND paid_date IS NOT NULL",
            (today.isoformat(),)).fetchall():
        _paid[r["name"]] = r["paid_date"]
    if not _paid:
        return
    for _rows in (rows_by_owner or {}).values():
        for b in _rows or []:
            _pd = _paid.get(b.get("key") or b.get("name") or "")
            if _pd and not b.get("paid_date"):
                b["paid_date"] = _pd


def _overview_patch_state(db=None):
    """Local-DB inputs for patching a cached overview payload to the
    current mutation state — no backend scan, only small indexed
    reads. staged: today's staged sales per owner (the add-step);
    frozen: ledger-backed dates per owner (history days that must
    never be patched); swap_or_credit: (server_id, name) panel rows
    whose source proves the key is not a sale; dc / credits: the
    backend-wide Don't-count / pending-credit maps; backend_sids:
    server_id -> the entry ids sharing its backend."""
    db = db or get_db()
    today = today_mm_date()
    groups = backend_entry_ids()
    _servers = {r["id"]: dict(r) for r in db.execute(
        "SELECT id, type, base_url, panel_path FROM servers").fetchall()}
    _sid_backend = {}
    for _sid, _s in _servers.items():
        _sid_backend[_sid] = sorted(groups.get(backend_key(_s), {_sid}))

    def _backend_sids(sid):
        return _sid_backend.get(sid) or [sid]

    staged = {}
    for r in db.execute(
            "SELECT owner, server_id, name, months, country, "
            "server_name, created_at, protocol, gb, price_ks, paid_date "
            "FROM sold_stage WHERE sale_date=?", (today.isoformat(),)):
        staged.setdefault(r["owner"], []).append({
            "name": strip_key_date(r["name"]),
            "months": r["months"], "country": r["country"],
            "server": r["server_name"], "server_id": r["server_id"],
            "key": r["name"], "created_at": r["created_at"],
            "protocol": r["protocol"] or "", "gb": r["gb"],
            "price_ks": r["price_ks"] or 0,
            "paid_date": r["paid_date"] or None})
    frozen = {}
    for r in db.execute(
            "SELECT DISTINCT owner, sale_date FROM sold_ledger "
            "WHERE sale_date>=? AND sale_date<?",
            ((today - timedelta(days=29)).isoformat(),
             today.isoformat())).fetchall():
        frozen.setdefault(r["owner"], set()).add(
            datetime.fromisoformat(r["sale_date"]).date())
    swap_or_credit = {
        (r["server_id"], r["name"]) for r in db.execute(
            "SELECT server_id, name FROM panel_keys "
            "WHERE source IN ('swap', 'credit')").fetchall()}
    return {"today": today, "backend_sids": _backend_sids,
            "staged": staged, "frozen": frozen,
            "swap_or_credit": swap_or_credit,
            "dc": dont_count_owners(db),
            "credits": panel_credit_owners(db)}


def _overview_patch_row_excluded(state, row):
    """True when a sold buyer row must NOT be in any sales list under
    the CURRENT local-DB state — the same exclusions the live scan
    applies, restricted to what the DB can prove without a backend:
    a change / credit-tagged name, a Don't-count flag or a pending
    credit anywhere on the row's backend, or a panel row whose source
    is 'swap' / 'credit' on the row's server. A missing panel row
    proves nothing (native keys have none; a moved sale's source row
    is gone) — those rows are kept, exactly like the scan's move-out
    re-add keeps them."""
    key = (row or {}).get("key") or (row or {}).get("name") or ""
    if not key:
        return False
    if is_change_key(key) or is_credit_tagged(key):
        return True
    sids = state["backend_sids"](row.get("server_id"))
    if dont_count_sids_on_backend(key, sids, state["dc"]):
        return True
    if credit_sids_on_backend(key, sids, state["credits"]):
        return True
    if (row.get("server_id"), key) in state["swap_or_credit"]:
        return True
    return False


def _patch_day_payload(day, owner, state, add_staged=True):
    """A day payload rebuilt from the cached one: drop every buyer
    row the current DB state excludes, add today's staged sales for
    this owner that are not already listed, and re-derive summary /
    total / money surgically (total and summary start from the
    cached values, so a list capped at 200 rows keeps its TRUE
    total — only visible rows are adjusted). Returns a NEW dict;
    the cached day object is never mutated (the slim and full
    caches can share it). Money is adjusted only when the cached
    day carries it; otherwise the summary fallback in _day_money
    stays consistent on its own. A past day keeps its own date."""
    today = state["today"]
    buyers = list((day or {}).get("buyers") or [])
    total = (day or {}).get("total", len(buyers))
    summary = {}
    for s in (day or {}).get("summary") or []:
        summary[s["months"]] = summary.get(s["months"], 0) + s["count"]
    money = (day or {}).get("money")
    _presets = [None]

    def _price(row):
        if _presets[0] is None:
            _presets[0] = get_user_presets(owner)
        return _price_for_row(owner, row, _presets[0])

    kept = []
    for b in buyers:
        if _overview_patch_row_excluded(state, b):
            total -= 1
            _m = b.get("months")
            if _m in summary:
                summary[_m] -= 1
                if summary[_m] <= 0:
                    del summary[_m]
            if money is not None:
                money -= _price(b)
            continue
        kept.append(b)
    if add_staged:
        have = {}
        for _i, _b in enumerate(kept):
            have[_b.get("key") or _b.get("name")] = _i
        for st in state["staged"].get(owner, []):
            _idx = have.get(st["key"])
            if _idx is not None:
                # v6.2.71: the cached buyer predates the paid_date
                # marker — backfill it from the staged row (the
                # marker is the source of truth) without
                # double-counting; copy the dict so the cached day
                # object is never mutated.
                if (not kept[_idx].get("paid_date")
                        and st.get("paid_date")):
                    kept[_idx] = dict(kept[_idx])
                    kept[_idx]["paid_date"] = st["paid_date"]
                continue
            if _overview_patch_row_excluded(state, st):
                continue
            kept.append(st)
            have[st["key"]] = len(kept) - 1
            total += 1
            summary[st["months"]] = summary.get(st["months"], 0) + 1
            if money is not None:
                money += _price(st)
    kept.sort(key=lambda b: (-b["created_at"], b["name"]))
    out = {"date": (day or {}).get("date") or today.isoformat(),
           "buyers": kept[:200],
           "summary": [{"months": m, "count": summary[m]}
                       for m in sorted(summary)],
           "total": total}
    if money is not None:
        out["money"] = money
    return out


def _patch_overview_payload(payload, state, today, slim, caller_owner):
    """Patch one cached overview payload (slim or full) to the
    current mutation state, in place (its day-payload slots are
    replaced with fresh dicts; the old day objects are never
    mutated). Only today's sold sections change; expiring / low_gb /
    expired / stats / per-server counts keep the scan's values until
    the next scan. Returns the payload."""
    me = caller_owner

    def _day_months_total(day):
        return sum(s["months"] * s["count"]
                   for s in (day or {}).get("summary") or [])

    def _patch_full_history(history, owner, today_day):
        days = list((history or {}).get("days") or [])
        frozen = state["frozen"].get(owner, set())
        new_days = []
        total30 = 0
        _has_today = False
        for d in days:
            try:
                _dd = datetime.fromisoformat(d["date"]).date()
            except (TypeError, ValueError):
                _dd = None
            if _dd == today:
                _has_today = True
                nd = today_day
            elif _dd is not None and _dd not in frozen:
                nd = _patch_day_payload(d, owner, state,
                                        add_staged=False)
            else:
                nd = d
            new_days.append(nd)
            total30 += nd.get("total", 0)
        if not _has_today and today_day.get("total", 0) > 0:
            new_days.append(today_day)
            new_days.sort(key=lambda x: x["date"], reverse=True)
            total30 += today_day.get("total", 0)
        out = dict(history or {})
        out["days"] = new_days
        out["total30"] = total30
        return out

    def _patch_slim_history(history, owner, today_day, old_today_total):
        out = dict(history or {})
        index = []
        _has_today = False
        for e in (history or {}).get("index") or []:
            if e.get("date") == today.isoformat():
                _has_today = True
                index.append({"date": e["date"],
                              "total": today_day.get("total", 0),
                              "months": _day_months_total(today_day)})
            else:
                index.append(dict(e))
        if not _has_today and today_day.get("total", 0) > 0:
            index.append({"date": today.isoformat(),
                          "total": today_day.get("total", 0),
                          "months": _day_months_total(today_day)})
            index.sort(key=lambda x: x["date"], reverse=True)
        out["index"] = index
        out["days"] = [today_day]
        out["total30"] = ((history or {}).get("total30", 0)
                          - old_today_total
                          + today_day.get("total", 0))
        return out

    # v6.3.14 item 1: drop just-deleted keys from cached
    # KEYS TO CHECK on every worker.
    _ck = payload.get("check_keys")
    if isinstance(_ck, dict) and isinstance(_ck.get("keys"), list):
        _ck["keys"] = _filter_deleted(_filter_checked(_ck["keys"], me))
        _ck["count"] = len(_ck["keys"])
    _cko = payload.get("check_keys_by_owner")
    if isinstance(_cko, dict):
        for _b in _cko.values():
            if isinstance(_b, dict) and isinstance(_b.get("keys"), list):
                _b["keys"] = _filter_deleted(_filter_checked(_b["keys"], me))
                _b["count"] = len(_b["keys"])
    old_sold = payload.get("sold") or {}
    new_sold = _patch_day_payload(old_sold, me, state, add_staged=True)
    payload["sold"] = new_sold
    if slim:
        payload["sold_history"] = _patch_slim_history(
            payload.get("sold_history"), me, new_sold,
            old_sold.get("total", 0))
    else:
        payload["sold_history"] = _patch_full_history(
            payload.get("sold_history"), me, new_sold)
    sbo = payload.get("sold_by_owner")
    if sbo:
        for owner, d in sbo.items():
            old_t = (d or {}).get("total", 0)
            nd = _patch_day_payload(d, owner, state, add_staged=True)
            d["date"] = nd["date"]
            d["buyers"] = nd["buyers"]
            d["summary"] = nd["summary"]
            d["total"] = nd["total"]
            if "money" in nd:
                d["money"] = nd["money"]
            if slim:
                d["history"] = _patch_slim_history(
                    d.get("history"), owner, nd, old_t)
            else:
                d["history"] = _patch_full_history(
                    d.get("history"), owner, nd)
    tm = payload.get("today_money")
    if tm:
        by_owner = {me: new_sold}
        if sbo:
            for owner, d in sbo.items():
                by_owner[owner] = d
        for r in tm.get("rows") or []:
            day = by_owner.get(r["owner"])
            if day is None:
                continue
            r["keys"] = day.get("total", 0)
            r["months"] = _day_months_total(day)
            if isinstance(day.get("money"), int):
                r["money"] = day["money"]
            else:
                r["money"] = _day_money(day, r["owner"])
        tm["total_keys"] = sum(r["keys"] for r in tm.get("rows") or [])
        tm["total_months"] = sum(r["months"]
                                 for r in tm.get("rows") or [])
        tm["total_money"] = sum(r["money"] for r in tm.get("rows") or [])
    tvy = payload.get("today_vs_yesterday")
    if tvy:
        if slim:
            _t = new_sold.get("total", 0)
            _m = _day_months_total(new_sold)
            if sbo:
                for d in sbo.values():
                    _t += d.get("total", 0)
                    _m += _day_months_total(d)
            tvy["today"] = _t
            tvy["today_months"] = _m
            # Yesterday keeps the cached (frozen) values — the slim
            # payload carries no past-day rows to recompute it from.
        else:
            tvy["today"] = _day_totals(payload, today, today)
            tvy["yesterday"] = _day_totals(
                payload, today - timedelta(days=1), today)
            tvy["today_months"] = _day_months(payload, today, today)
            tvy["yesterday_months"] = _day_months(
                payload, today - timedelta(days=1), today)
    return payload


def _patch_day_response(resp, state, today, caller_owner):
    """Patch a cached /api/key-overview?day=<today> response to the
    current mutation state (same surgical day-payload patch as the
    main payload). Past-day responses are never patched here — their
    days are frozen or re-scanned, never rewritten from a mutation.
    Returns the response dict."""
    try:
        _day = datetime.fromisoformat(resp.get("date")).date()
    except (TypeError, ValueError):
        return resp
    if _day != today:
        return resp
    resp["sold"] = _patch_day_payload(resp.get("sold"), caller_owner,
                                      state, add_staged=True)
    sbo = resp.get("sold_by_owner")
    if sbo:
        for owner, d in sbo.items():
            nd = _patch_day_payload(d, owner, state, add_staged=True)
            d["date"] = nd["date"]
            d["buyers"] = nd["buyers"]
            d["summary"] = nd["summary"]
            d["total"] = nd["total"]
            if "money" in nd:
                d["money"] = nd["money"]
    if "day_money" in resp:
        resp["day_money"] = {"date": resp["date"],
                             "money": _day_money(resp["sold"],
                                                 caller_owner)}
    if resp.get("day_money_by_owner") is not None:
        by_owner = {caller_owner: resp["sold"]}
        if sbo:
            by_owner.update(sbo)
        _adm = {}
        for owner in list(resp.get("day_money_by_owner") or {}):
            _adm[owner] = _day_money(by_owner.get(owner), owner)
        resp["day_money_by_owner"] = _adm
        resp["day_money_total"] = sum(_adm.values())
    tvy = resp.get("today_vs_yesterday")
    if tvy:
        _t = resp["sold"].get("total", 0)
        _m = sum(s["months"] * s["count"]
                 for s in resp["sold"].get("summary") or [])
        if sbo:
            for d in sbo.values():
                _t += d.get("total", 0)
                _m += sum(s["months"] * s["count"]
                          for s in d.get("summary") or [])
        tvy["today"] = _t
        tvy["today_months"] = _m
    return resp


def _patch_all_overview_caches(seq):
    """Patch every cached overview payload on THIS worker to the
    current DB state (see the v6.2.59 note above). Past-day
    _SOLD_DAY_CACHE entries are only re-stamped, never rewritten."""
    state = _overview_patch_state()
    today = today_mm_date()
    for key, ent in list(OVERVIEW_CACHE.items()):
        OVERVIEW_CACHE[key] = [ent[0], _patch_overview_payload(
            ent[1], state, today, True, key), seq]
    for key, ent in list(_OVERVIEW_FULL_CACHE.items()):
        _OVERVIEW_FULL_CACHE[key] = [ent[0], _patch_overview_payload(
            ent[1], state, today, False, key), seq]
    for key, ent in list(_SOLD_DAY_CACHE.items()):
        _okey, _day_arg = key
        try:
            _d = datetime.fromisoformat(_day_arg).date()
        except (TypeError, ValueError):
            continue
        if _d == today:
            _SOLD_DAY_CACHE[key] = [ent[0], _patch_day_response(
                ent[1], state, today, _okey), seq]
        else:
            _SOLD_DAY_CACHE[key] = [ent[0], ent[1], seq]


def refresh_overview_after_mutation():
    """v6.2.59 (item 2): what Add / Edit / Paid call INSTEAD of
    invalidate_overview(). Bumps the shared mutation sequence,
    patches this worker's cached overview payloads in place (the
    sales/credit lists are correct on the very next fetch, no
    scan), and clears the search + expiring caches (those feeds
    re-read live, as before). Delete / swap / move / renew keep
    invalidate_overview() — their effect is not derivable from the
    local DB (no tombstone for a deleted key), so the next fetch
    re-scans for them, exactly as before."""
    seq = _bump_overview_mutation_seq()
    _patch_all_overview_caches(seq)
    EXPIRING_CACHE.clear()
    SEARCH_CACHE.clear()
    SEARCH_ONLINE_CACHE.clear()
    return seq


def _overview_cache_entry():
    """This viewer's cached slim overview, patched to the current
    mutation sequence when it lags it (local DB only, no scan), or
    None when there is no entry fresh enough to serve."""
    ent = OVERVIEW_CACHE.get(owner_key())
    if not ent or time.time() - ent[0] >= 60:
        return None
    seq = _overview_mutation_seq()
    if len(ent) >= 3 and ent[2] == seq:
        return ent
    state = _overview_patch_state()
    patched = _patch_overview_payload(ent[1], state, today_mm_date(),
                                      True, owner_key())
    ent = [ent[0], patched, seq]
    OVERVIEW_CACHE[owner_key()] = ent
    return ent


def backend_key(server):
    """v6.2.12: what identifies ONE panel backend. Several server
    entries can point at the same backend — TH-XI / SBH-TH / WWW-TH /
    X-TH are all the same Marzban instance (http://th-xi.giize.com:8001).
    Fetching once per backend (not once per entry) stops the panel
    hammering that backend 4x every refresh, and makes the 4 entries
    succeed or fail together instead of flapping independently."""
    return (server["type"], server["base_url"],
            server.get("panel_path") or "")


def server_health(server, force=False):
    now = time.time()
    cached = HEALTH_CACHE.get(server["id"])
    if cached and not force and now - cached[0] < HEALTH_TTL:
        return cached[1]
    # v6.2.12: ONE retry before calling a server down. A single slow
    # answer (backend busy, a Cloudflare hiccup) used to paint the
    # server DOWN for 60s — the user saw "TH-XI is down" while the
    # keys on it worked fine and the direct panel opened. A retry
    # costs one more round-trip only on failure.
    bkey = backend_key(server)
    last_exc = None
    for _ in range(2):
        try:
            client = make_client(server)
            online, count, used, limit = client.health()
            LAST_SEEN[server["id"]] = now
            _BACKEND_LAST_SEEN[bkey] = now
            _HEALTH_FAIL_STREAK[bkey] = 0
            _HEALTH_LAST_GOOD[bkey] = (count, used, limit)
            result = {"online": True, "clients": count, "used": used,
                      "limit": limit, "error": ""}
            break
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            last_exc = exc
    else:
        # v6.2.83: hysteresis — one failed check CYCLE (the inner
        # retry above already ran) must not flip a previously
        # online backend to DOWN; a slow route painted TH-XI down
        # on 2026-12-12 while it answered fine. Keep showing
        # online with last-known counts (stale) until 2
        # consecutive cycles fail. Never seen online = down now.
        streak = _HEALTH_FAIL_STREAK.get(bkey, 0) + 1
        _HEALTH_FAIL_STREAK[bkey] = streak
        last_good = _HEALTH_LAST_GOOD.get(bkey)
        if last_good is not None and streak < 2:
            result = {"online": True, "clients": last_good[0],
                      "used": last_good[1], "limit": last_good[2],
                      "error": str(last_exc)[:200], "stale": True}
        else:
            result = {"online": False, "clients": 0, "used": 0,
                      "limit": 0, "error": str(last_exc)[:200]}
    result["last_seen"] = max(LAST_SEEN.get(server["id"], 0),
                              _BACKEND_LAST_SEEN.get(bkey, 0))
    HEALTH_CACHE[server["id"]] = (now, result)
    return result


def server_clients(server):
    client = make_client(server)
    if server["type"] == "xui":
        return client.list_clients()
    return client.list_users()


def server_all_clients(server):
    """Outline + VLESS clients (3X-UI) or Marzban users, normalised.
    v6.1.5: 3X-UI returns ONE record per customer (email) — a dual
    Outline+VLESS customer is protocol='both' with both sub-records;
    Outline-only / VLESS-only stay protocol='outline' / 'vless'."""
    client = make_client(server)
    if server["type"] == "xui":
        return client.list_merged_clients()
    return client.list_users()


def public_client(server_id, c, created=None, is_new=False, moved=None,
                  actual_price_ks=None, is_credit=None, channel=None,
                  dont_count=None, moved_old=None, display_name=None):
    """Client dict safe for JSON (no password, no raw link unless asked).
    v6.2.22 (W3, U1): the panel's per-client subId is deliberately NOT
    copied here — it lives only in the server-side merged records and
    the SUBID_CACHE, so it never reaches the browser payload.
    v6.2.53 (item 1): actual_price_ks / is_credit ride along when the
    caller passes them (the server page, for the Edit dialog's
    pre-fill) — absent elsewhere, so no other payload grows.
    v6.2.57 (item 2): channel rides along the same way ('tg' /
    'viber') — the key card shows the TG/VB pill from it; absent
    (None) = Facebook / pre-v6.2.57, no pill.
    v6.2.58 (item 4): dont_count rides along the same way — the Edit
    dialog reads it to pre-fill the "Don't count this key as a sale"
    box. Unlike channel it is a real boolean: present (True/False)
    whenever the caller passes it, so unchecked is distinguishable
    from unknown; absent (None) = the caller did not ask (overview
    rows)."""
    d = {
        "name": c["name"],
        "server_id": server_id,
        "status": c["status"],
        "enable": c.get("enable", True),
        "used": c.get("used", 0),
        "used_h": fmt_gb(c.get("used", 0)),
        "limit": c.get("limit", 0),
        "limit_h": fmt_gb(c["limit"]) if c.get("limit") else "∞",
        "expiry": c.get("expiry") or 0,
        "expiry_h": (datetime.fromtimestamp(c["expiry"], MM).strftime("%d %b %Y")
                     if c.get("expiry") else "never"),
        "pct": (min(100, int(c["used"] * 100 / c["limit"]))
                if c.get("limit") else 0),
        # v4: unix time this panel created the key (0 = created elsewhere
        # or before v4); drives the "Newest" sort and the NEW badge.
        # v6.2.8: the caller may pass the server's own created_at
        # instead (Marzban users carry one); 3X-UI has none, so 0.
        "created_at": created or 0,
        # v6.2.18 (item 1): the green New badge — computed by the
        # caller from key_meta_map + the server's native created_at
        # (is_new_key). Never derived from created_at alone: a
        # first-sight stamp would light old keys (v6.2.12 lesson).
        "is_new": bool(is_new),
        # v6: which protocol this key is (outline / vless / both).
        # v6.1.5: "both" = one customer holding an Outline key AND a
        # VLESS key; "protocols" lists the sides present.
        "protocol": c.get("protocol", "outline"),
        "protocols": c.get("protocols",
                           [c.get("protocol", "outline")]),
        # v6.2.97 (item 4): arrived-key origin for the from-badge —
        # exact origin server display name + move time (epoch
        # seconds) when this key arrived by a move, else null.
        # v6.2.98: + origin entry id, the old key's pending-grace
        # delete_at, and when the old key was actually deleted
        # (epoch seconds; null = still in grace / unknown / old
        # record without the data).
        "from_server_name": None,
        "moved_at": None,
        "from_old_server_id": None,
        "from_old_delete_at": None,
        "from_old_deleted_at": None,
    }
    # v6.2.53 (item 1): the Edit dialog's pre-fill — the recorded
    # actual price (0 = none recorded) and whether the key is a
    # pending credit. Only present when the caller passes them.
    if actual_price_ks is not None:
        d["actual_price_ks"] = int(actual_price_ks)
    if is_credit is not None:
        d["is_credit"] = bool(is_credit)
    # v6.2.57 (item 2): the TG/VB source marker — only present when
    # the caller passes it ('' is never passed: Facebook = no pill).
    if channel:
        d["channel"] = channel
    # v6.2.58 (item 4): the Don't-count flag — present whenever the
    # caller passes it (True or False), so the Edit dialog can
    # pre-fill the box checked or unchecked.
    if dont_count is not None:
        d["dont_count"] = bool(dont_count)
    # v6.3.12: key-card display name (no GB segment) when the
    # backend username carries one; absent = show name as before.
    if display_name:
        d["display_name"] = display_name
    # v6.2.22 (W2, item 2): the moved-key tag — the latest move
    # INTO this server for this key, if any. from/to are country
    # CODES only (the tag reads "SG → JP"); the full origin server
    # name + move date ride along for the tap (toast) and the
    # moved-keys list. Absent = never moved here, and the card
    # renders no tag.
    if moved:
        d["moved_from"] = (moved.get("from_country") or "").upper()
        # v6.2.96: the arrived key's origin country code, under
        # both names the frontend may read.
        d["from_country"] = d["moved_from"]
        d["moved_from_country"] = d["moved_from"]
        d["moved_to"] = (moved.get("to_country") or "").upper()
        d["moved_from_server"] = moved.get("from_server_name") or ""
        d["from_server_name"] = moved.get("from_server_name") or None
        d["moved_at"] = int(moved["moved_at"]) \
            if moved.get("moved_at") else None
        # v6.2.98: latest_move_for_server enriches the move row
        # with these; a bare/old move dict falls back to the
        # panel_moves columns it does carry (nulls, never a crash).
        _fos = moved.get("from_old_server_id",
                         moved.get("from_server_id"))
        d["from_old_server_id"] = int(_fos) if _fos else None
        _foda = moved.get("from_old_delete_at")
        d["from_old_delete_at"] = int(_foda) if _foda else None
        _fod = (moved.get("from_old_deleted_at")
                or moved.get("old_deleted_at"))
        d["from_old_deleted_at"] = int(_fod) if _fod else None
    # v6.2.96: the OLD key left on the source server for its 24h
    # grace — the card shows the Moved badge + Online/Offline +
    # Show/Hide only, and tapping Moved jumps to the target key.
    if moved_old:
        d["moved_old"] = {
            "from_server_id": moved_old.get("from_server_id"),
            "to_server_id": moved_old.get("to_server_id"),
            "to_country": (moved_old.get("to_country")
                           or "").upper(),
            "from_country": (moved_old.get("from_country")
                             or "").upper(),
            "from_server_name":
                moved_old.get("from_server_name") or None,
            "to_server_name":
                moved_old.get("to_server_name") or None,
            "delete_at": moved_old.get("delete_at") or 0,
            "moved_at": moved_old.get("moved_at") or 0,
        }
        d["is_moved_old"] = True
        # v6.2.98: the grace card itself carries the same from_*
        # fields (it IS the old key: origin entry + when it will
        # be deleted; not deleted yet, so deleted_at stays null)
        # unless an arrival move already filled them above.
        if not moved:
            _fos = moved_old.get("from_server_id")
            d["from_old_server_id"] = int(_fos) if _fos else None
            _foda = moved_old.get("delete_at")
            d["from_old_delete_at"] = int(_foda) if _foda else None
            d["from_old_deleted_at"] = None
    # v6.1: online is included ONLY when the panel actually supplied it
    # (3X-UI onlines endpoint, or Marzban online_at). Absent = unknown,
    # and the UI omits the pill instead of showing Offline.
    if isinstance(c.get("online"), bool):
        d["online"] = c["online"]
    if c.get("uuid"):
        d["uuid"] = c["uuid"]
    return d


# ---------------------------------------------------------------- API
# ---------------------------------------------------------------- today sales (v6.2.2)
def today_mm_date():
    """Today's date in Myanmar time (Asia/Yangon) — the sale list is
    dated by this, so the box resets each morning."""
    return datetime.now(MM).date()


def today_sale_server_ids(owner=None):
    """Server ids picked for sale TODAY. owner=None = every owner
    (admin view); otherwise just that reseller's picks."""
    if owner is None:
        rows = get_db().execute(
            "SELECT server_id FROM today_sales WHERE sale_date=?",
            (today_mm_date().isoformat(),)).fetchall()
    else:
        rows = get_db().execute(
            "SELECT server_id FROM today_sales WHERE owner=? AND sale_date=?",
            (owner, today_mm_date().isoformat())).fetchall()
    return {r["server_id"] for r in rows}


def today_sales_list(owner=None):
    """Today's picked servers with name/country (for the box + the
    badge set). Servers that no longer exist — or no longer belong
    to the owner — are left out, never shown as ghosts."""
    if owner is None:
        rows = get_db().execute(
            "SELECT s.id, s.name, s.country, s.owner FROM today_sales t "
            "JOIN servers s ON s.id = t.server_id "
            "WHERE t.sale_date=? AND t.owner = s.owner "
            "ORDER BY s.country, s.name",
            (today_mm_date().isoformat(),)).fetchall()
    else:
        rows = get_db().execute(
            "SELECT s.id, s.name, s.country, s.owner FROM today_sales t "
            "JOIN servers s ON s.id = t.server_id "
            "WHERE t.owner=? AND t.sale_date=? AND s.owner=? "
            "ORDER BY s.country, s.name",
            (owner, today_mm_date().isoformat(), owner)).fetchall()
    return [{"id": r["id"], "name": r["name"], "country": r["country"],
             "owner": r["owner"]} for r in rows]


# v6.2.84: last-known dashboard summary, persisted per viewer in
# meta so a cold worker / fresh login paints real numbers at once
# (rides the fast /api/servers response) while the live health +
# overview scans run in the background and replace them. Written
# by /api/health and the main /api/key-overview route after a real
# check; checked_at is when those numbers were actually checked,
# so the header "Last checked" stays truthful.
def _dash_last_known_load():
    try:
        raw = meta_get("dash_last_known:" + owner_key())
        d = json.loads(raw) if raw else None
        return d if isinstance(d, dict) and d else None
    except Exception:  # noqa: BLE001 — paint aid only, never fatal
        return None


def _dash_last_known_save(part, payload, checked_at):
    try:
        key = "dash_last_known:" + owner_key()
        raw = meta_get(key)
        d = json.loads(raw) if raw else {}
        if not isinstance(d, dict):
            d = {}
        # throttle: the 60s tick re-saves the same numbers; a write
        # per feed per minute is plenty for a paint aid.
        prev_ts = d.get(part + "_checked_at") or 0
        if prev_ts and checked_at - prev_ts < 20:
            return
        d[part] = payload
        d[part + "_checked_at"] = int(checked_at)
        d["checked_at"] = int(checked_at)
        meta_set(key, json.dumps(d, ensure_ascii=False))
    except Exception:  # noqa: BLE001 — paint aid only, never fatal
        pass


# v6.2.85: last-known key list per server ENTRY, persisted in meta
# so opening a server page paints its keys at once (DB read only)
# while the live backend fetch runs behind it and replaces them.
# The payload is the exact owner-filtered /clients response, so
# scoping is identical to live; checked_at is when it was really
# fetched and the UI labels it "updating" until live lands.
def _clients_last_known_load(server_id):
    try:
        raw = meta_get("clients_last_known:%d" % int(server_id))
        d = json.loads(raw) if raw else None
        if isinstance(d, dict) and isinstance(d.get("payload"), dict):
            return d
    except Exception:  # noqa: BLE001 — paint aid only, never fatal
        pass
    return None


def _clients_last_known_save(server_id, payload, checked_at):
    try:
        prev = _clients_last_known_load(server_id)
        if prev and checked_at - (prev.get("checked_at") or 0) < 20:
            return
        blob = json.dumps({"checked_at": int(checked_at),
                           "payload": payload}, ensure_ascii=False)
        if len(blob) > 2_000_000:  # never bloat meta with a huge list
            return
        meta_set("clients_last_known:%d" % int(server_id), blob)
    except Exception:  # noqa: BLE001 — paint aid only, never fatal
        pass


def _warm_search_cache(server, clients, online=None):
    """v6.2.85: a raw client list another path already fetched
    (server page, overview scan) warms SEARCH_CACHE, so the first
    global search of a session can answer from known data at once
    instead of scanning ~55 backends. Copies, so later mutation of
    the caller's dicts (online stamps) never leaks into search."""
    try:
        key = backend_key(server)
        with _SEARCH_LOCK:
            SEARCH_CACHE[key] = [time.time(),
                                 [dict(c) for c in clients]]
            if online is not None:
                SEARCH_ONLINE_CACHE[key] = [time.time(), set(online)]
    except Exception:  # noqa: BLE001 — cache aid only, never fatal
        pass


@app.route("/api/servers")
@login_required
def api_servers():
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    _maybe_cleanup_moved_grace_async()  # v6.2.96 grace expiry
    # v6.1: the dashboard needs the role to pick owner-grouping (admin)
    # vs country-grouping (reseller).
    # v6.2.84: last_known rides along (additive) for instant paint.
    return jsonify({"ok": True, "role": current_user()["role"],
                    "servers": list_servers(),
                    "last_known": _dash_last_known_load()})


@app.route("/api/today-sales")
@key_api_auth
def api_today_sales():
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    # v6.2.2: today's picks — a reseller sees only their own; the
    # admin sees every owner's (the frontend needs the full set so
    # SALE badges render on reseller rows in the OTHERS' view too).
    u = current_user()
    owner = None if u["role"] == "admin" else u["username"]
    return jsonify({"ok": True, "date": today_mm_date().isoformat(),
                    "servers": today_sales_list(owner)})


@app.route("/api/server-pins")
@key_api_auth
def api_server_pins():
    """v6.2.51 (item 7): the caller's MANUAL server pins, in the
    order they were pinned (pinned_at). Only pins for servers the
    caller can still see are returned — a deleted server's pin
    drops out silently (the row stays, so re-adding the server
    restores the pin)."""
    u = current_user()
    visible = {s["id"] for s in list_servers()}
    pins = [r["server_id"] for r in get_db().execute(
        "SELECT server_id FROM user_server_pins WHERE username=? "
        "ORDER BY pinned_at, server_id",
        (u["username"],)).fetchall() if r["server_id"] in visible]
    return jsonify({"ok": True, "pins": pins})


@app.route("/api/server-pins/toggle", methods=["POST"])
@key_api_auth
def api_server_pins_toggle():
    """v6.2.51 (item 7): pin / unpin one server. A reseller can
    only pin their own servers (visible_server enforces it); the
    admin can pin any visible server. Returns the new state and
    the full ordered pin list."""
    u = current_user()
    data = request.get_json(force=True, silent=True) or {}
    try:
        sid = int(data.get("server_id") or 0)
    except (TypeError, ValueError):
        sid = 0
    s = visible_server(sid) if sid else None
    if not s:
        return jsonify({"ok": False, "error": "server not found"}), 404
    db = get_db()
    row = db.execute(
        "SELECT 1 FROM user_server_pins WHERE username=? "
        "AND server_id=?", (u["username"], sid)).fetchone()
    if row:
        db.execute(
            "DELETE FROM user_server_pins WHERE username=? "
            "AND server_id=?", (u["username"], sid))
        pinned = False
    else:
        db.execute(
            "INSERT INTO user_server_pins(username, server_id, "
            "pinned_at) VALUES(?, ?, ?)",
            # Milliseconds, not seconds: two pins in the same
            # second must still keep their pin order (the list
            # is ORDER BY pinned_at, server_id).
            (u["username"], sid, int(time.time() * 1000)))
        pinned = True
    db.commit()
    visible = {x["id"] for x in list_servers()}
    pins = [r["server_id"] for r in db.execute(
        "SELECT server_id FROM user_server_pins WHERE username=? "
        "ORDER BY pinned_at, server_id",
        (u["username"],)).fetchall() if r["server_id"] in visible]
    return jsonify({"ok": True, "pinned": pinned, "pins": pins})


# v6.2.52 (item 2): /api/server-december-sales is GONE — the
# "N sales" count badge is removed (the user corrected the
# meaning: "sales" is NOT the sold-key count; pinned servers are
# the ones he will sell from today, marked with a gold "sales"
# word pill, no number, rendered by the frontend alone). No
# caller remains; the ledger queries are deleted with it.
def _today_sales_ids_from(data):
    """Validated server ids from a POST body: ints only, deduped,
    capped at 100 (a reseller owns at most 14 servers today)."""
    raw = data.get("server_ids")
    if not isinstance(raw, list):
        return None
    ids = []
    for v in raw:
        try:
            i = int(v)
        except (TypeError, ValueError):
            continue
        if i > 0 and i not in ids:
            ids.append(i)
    return ids[:100]


@app.route("/api/today-sales/add", methods=["POST"])
@key_api_auth
def api_today_sales_add():
    # v6.2.4: the admin manages his OWN servers' sale picks too (the
    # owner-page box on MY SERVERS) — the blanket admin 403 is gone;
    # the ownership filter below does the work (a server only passes
    # when its owner == the logged-in username, so other owners'
    # servers are still refused, for admin and resellers alike).
    u = current_user()
    data = request.get_json(force=True, silent=True) or {}
    ids = _today_sales_ids_from(data)
    if ids is None:
        return jsonify({"ok": False,
                        "error": "server_ids must be a list"}), 400
    db = get_db()
    today = today_mm_date().isoformat()
    added = []
    for sid in ids:
        s = get_server(sid)
        if not s or s.get("owner") != u["username"]:
            # not theirs (or gone) — skip silently, never leak which
            # server ids exist for other owners.
            continue
        cur = db.execute("INSERT OR IGNORE INTO today_sales "
                   "(owner, server_id, sale_date) VALUES (?, ?, ?)",
                   (u["username"], sid, today))
        if cur.rowcount:
            added.append(sid)
    db.commit()
    # v6.2.4: the response list is the caller's full visible set
    # (every owner's picks for the admin — the same list GET returns),
    # so the frontend's SALES stays complete after an add.
    owner = None if u["role"] == "admin" else u["username"]
    return jsonify({"ok": True, "date": today,
                    "servers": today_sales_list(owner),
                    "added": added})


@app.route("/api/today-sales/remove", methods=["POST"])
@key_api_auth
def api_today_sales_remove():
    # v6.2.4: same as add — no blanket admin 403; the ownership
    # filter below refuses any server the caller does not own.
    u = current_user()
    data = request.get_json(force=True, silent=True) or {}
    ids = _today_sales_ids_from(data)
    if ids is None:
        return jsonify({"ok": False,
                        "error": "server_ids must be a list"}), 400
    db = get_db()
    today = today_mm_date().isoformat()
    removed = []
    for sid in ids:
        s = get_server(sid)
        if not s or s.get("owner") != u["username"]:
            continue
        cur = db.execute("DELETE FROM today_sales WHERE owner=? AND "
                         "server_id=? AND sale_date=?",
                         (u["username"], sid, today))
        if cur.rowcount:
            removed.append(sid)
    db.commit()
    # v6.2.4: same as add — the caller's full visible set.
    owner = None if u["role"] == "admin" else u["username"]
    return jsonify({"ok": True, "date": today,
                    "servers": today_sales_list(owner),
                    "removed": removed})


def _health_for_servers(servers):
    """v6.2.79: {server_id: health dict} for full server rows,
    one check per BACKEND in parallel (the api_health grouping,
    shared with /api/bot/servers so the bot's online dots are
    real even when HEALTH_CACHE is cold after a panel restart).
    server_health() itself caches per entry for HEALTH_TTL, so
    repeat calls inside the TTL cost no backend round-trips."""
    groups = {}
    for s in servers:
        groups.setdefault(backend_key(s), []).append(s)
    firsts = [g[0] for g in groups.values()]
    results = {}
    if firsts:
        with ThreadPoolExecutor(max_workers=25) as pool:
            for full, h in zip(firsts, pool.map(
                    lambda s: server_health(s), firsts)):
                results[backend_key(full)] = h
    now = time.time()
    out = {}
    for full in servers:
        h = results[backend_key(full)]
        HEALTH_CACHE[full["id"]] = (now, h)
        # v6.2.83: a stale (hysteresis) online is NOT a fresh
        # sighting — last_seen must stay at the last real success.
        if h.get("online") and not h.get("stale"):
            LAST_SEEN[full["id"]] = now
        out[full["id"]] = h
    return out


@app.route("/api/health")
@key_api_auth
def api_health():
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    # v4: check the 12 servers in PARALLEL, not one by one — a cold
    # check used to take the sum of 12 panel round-trips. The full
    # server rows are read in this thread first (get_db needs the Flask
    # request context); only the network checks run in the pool.
    _maybe_cleanup_moved_grace_async()  # v6.2.96 grace expiry
    force = request.args.get("force") == "1"
    servers = [get_server(s["id"]) for s in list_servers()]
    if force:
        for s in servers:
            HEALTH_CACHE.pop(s["id"], None)
    # v6.2.12: check each BACKEND once, not each entry (see
    # _health_for_servers); force clears the cache first so the
    # shared check really re-runs.
    health = _health_for_servers(servers)
    # v6.2.83: opaque backend id per row (hash of backend_key —
    # never the URL) so the dashboard can dedupe down cards /
    # the Down Servers count per BACKEND: TH-XI's 5 entries used
    # to render 5 identical down cards for one server.
    out = [{"id": full["id"], "name": full["name"],
            "backend": hashlib.sha1(
                repr(backend_key(full)).encode()).hexdigest()[:12],
            **health[full["id"]]} for full in servers]
    checked_at = int(time.time())
    _dash_last_known_save("health", out, checked_at)  # v6.2.84
    return jsonify({"ok": True, "health": out,
                    "checked_at": checked_at})


@app.route("/api/server/<int:server_id>/clients")
@key_api_auth
def api_clients(server_id):
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    server, err = _owned_server(server_id)
    if err:
        return err
    # v6.2.96: a moved old key past its 24h grace is deleted
    # before this list is built (scoped to this entry; sibling
    # entries of the same backend clean up through their own
    # from_server_id row when that entry loads, and the async
    # dashboard cleanup covers the rest).
    try:
        _cleanup_moved_grace(server_id=server_id)
    except Exception:  # noqa: BLE001 - never block the list
        pass
    # v6.2.85: ?cached=1 — instant paint from the persisted
    # last-known payload (DB only, no backend round trip). Same
    # ownership gate as live above; the live fetch follows and
    # replaces it. No payload yet -> clients null, UI just waits.
    if request.args.get("cached") == "1":
        lk = _clients_last_known_load(server_id)
        if lk:
            out = dict(lk["payload"])
            out.update({"cached": True,
                        "checked_at": lk.get("checked_at") or 0})
            return jsonify(out)
        return jsonify({"ok": True, "cached": False, "clients": None})
    try:
        client = make_client(server)
        if server["type"] == "xui":
            # v6.1.5: ONE row per customer (email) — dual Outline+VLESS
            # customers come back as a single protocol='both' record
            # carrying both links; VLESS-only as protocol='vless'.
            # v6.2.64: refresh=True forces a LIVE inbounds fetch —
            # the 60s cross-request cache would otherwise serve a
            # stale pre-create list on a Refresh right after Add,
            # and ensure_created_stamps below would then prune the
            # just-written 'add'/'move' row for the new key (the
            # Dec 10 orphan bug: KoEeeee / KHPDemo77 /
            # WarWarKhaing on server 65). Dashboard / search keep
            # the cached path (no prune there, a 60s delay is
            # harmless).
            clients = client.list_merged_clients(refresh=True)
            _warm_search_cache(server, clients)  # v6.2.85
            # v6.1: one extra POST for the currently-connected list; a
            # failed read returns None and the pill is omitted (never
            # "everyone Offline"). Marzban users already carry "online"
            # from list_users (online_at recency).
            online = client.online_emails()
            if online is not None:
                for c in clients:
                    c["online"] = c["name"] in online
            # v6: tell the page which VLESS inbounds exist (network +
            # port only — no credentials), so it can show the VLESS
            # section and the Outline/VLESS switch in the Add Key modal.
            vless_info = [{"network": v["network"], "port": v["port"]}
                          for v in client.detect_inbounds()["vless"]]
            # v6.2.10 (item 1): stamp first-sight creation times for
            # every live key on this 3X-UI server, so the Newest sort
            # has a real time for keys created outside this panel too.
            # Runs only after a successful fetch (the list is complete).
            ensure_created_stamps(server_id,
                                  [c["name"] for c in clients])
        else:
            clients = client.list_users()
            _warm_search_cache(server, clients)  # v6.2.85
            vless_info = []
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    created = created_map(server_id)
    meta = key_meta_map(server_id)
    _now = int(time.time())
    # v6.2.22 (W2, item 2): the moved-key tag — the latest move
    # into this server per key, so the card shows "SG → JP".
    _moves = latest_move_for_server(server_id)
    # v6.2.96: moved-old grace keys on this backend + carried
    # usage records (Marzban Edit renames) for the lifetime display.
    _grace = grace_map_for_server(server)
    _carried = key_carried_map(server_id)
    # v6.2.57 (item 2): the TG/VB channel per key ('' = Facebook,
    # no pill) — one query for this server only.
    _channels = channel_map(server_id)
    # v6.2.58 (item 4): the Don't-count flag per key — one query
    # for this server only; the Edit dialog pre-fills its box
    # from it (True = ticked, False = counts as a sale).
    # v6.2.49 (item 5): the card warning strip — the same
    # check_key_issues the overview scan uses for the CHECK KEYS bar,
    # so the strip and the bar always agree. Test keys are skipped
    # (transient, not customer keys).
    # v6.2.50 (item 3): the warnings use the REAL creation time —
    # a batch first-sight stamp is not a creation date, so the term
    # check must not see it (see real_created_map). The Newest sort
    # above still uses the full created map (stamps are real sort
    # times).
    # v6.3.01: warnings judge by the TRUE owner's presets (tag
    # rule on shared/legacy backends), never the entry owner's —
    # an untagged admin key on WWW's TH45 entry was judged with
    # WWW tiers and false-flagged. Issuer/credit maps are built
    # here and reused by the list filter below.
    _issuers = panel_issuers("add")
    for _k, _v in panel_issuers("move").items():
        _issuers.setdefault(_k, _v)
    for _k, _v in panel_issuers("moved_grace").items():
        _issuers.setdefault(_k, _v)
    _all_backend_ids = backend_entry_ids()
    _backend_owners = backend_owners_map()
    _credit_map = credit_owner_map()
    _presets_by_owner = {}
    _real_created = real_created_map(server_id)
    # v6.3.00: warnings judge the term from the TRUE issue time —
    # a move/swap row date is the arrival, not the creation.
    _orig_candidates = original_created_candidates()
    # v6.2.53 (item 1): the Edit dialog's pre-fill — the recorded
    # actual price per key, and whether the key is a pending credit.
    # One query each, for this server only. The credit state reads
    # panel_credits (the pending-debt table — the source of truth,
    # see panel_credit_owners): a MOVED credit key's panel_keys row
    # is source='move' while its debt is re-recorded on the target,
    # so panel_keys source='credit' would miss it (v6.2.51 lesson).
    _prices = {r["name"]: r["actual_price_ks"] for r in get_db().execute(
        "SELECT name, COALESCE(actual_price_ks, 0) AS actual_price_ks "
        "FROM panel_keys WHERE server_id=?", (server_id,)).fetchall()}
    _credits = {r["name"] for r in get_db().execute(
        "SELECT name FROM panel_credits WHERE server_id=?",
        (server_id,)).fetchall()}
    _dont_count = dont_count_map(server_id)
    _display_names = display_name_map(server_id)
    _clients_out = []
    for c in clients:
        # v6.2.57 (item 4): a moved key's card shows its LIFETIME
        # usage (carried + live, original limit) — the adjusted
        # copy drives the card, the warnings and the GB tier check.
        _ca = _with_carried(
            c, effective_carried(server_id, c["name"],
                                 _moves.get(c["name"]), _carried))
        _pc = public_client(server_id, _ca,
                            created.get(c["name"]) or
                            c.get("created_at") or 0,
                            _is_new_for(meta, c, _now),
                            _moves.get(c["name"]),
                            actual_price_ks=_prices.get(c["name"], 0),
                            is_credit=c["name"] in _credits,
                            channel=_channels.get(c["name"]),
                            dont_count=_dont_count.get(c["name"],
                                                       False),
                            moved_old=_grace.get(c["name"]),
                            display_name=_display_names.get(
                                c["name"]))
        if is_test_key(c["name"]):
            _pc["warnings"] = []
        else:
            _proto, _gb = _sold_proto_gb(server["type"], _ca)
            _w_owner = warnings_owner_for_key(
                c["name"], server,
                issuer=issuer_for_backend(
                    c["name"],
                    _all_backend_ids.get(backend_key(server), ()),
                    _issuers),
                backend_owners=_backend_owners.get(
                    backend_key(server)),
                credit_owner=_credit_map.get(
                    (_backend_key_str(backend_key(server)),
                     c["name"])))
            if _w_owner not in _presets_by_owner:
                _presets_by_owner[_w_owner] = get_user_presets(
                    _w_owner)
            _pc["warnings"] = check_key_issues(
                c["name"],
                warnings_created(
                    c["name"], _real_created.get(c["name"]) or 0,
                    (meta.get(c["name"]) or (0, "", 0))[1],
                    _orig_candidates,
                    native=c.get("created_at") or 0),
                c.get("expiry") or 0, _ca.get("used") or 0,
                _ca.get("limit") or 0, _proto, _gb,
                _w_owner, _presets_by_owner[_w_owner])
        # v6.3.14 items 2+3: exact created time only from real
        # evidence (panel record / audit / Marzban native); a
        # first-sight stamp is never shown as created. 3X-UI
        # native with no evidence = Unknown.
        _pc["created_exact"] = warnings_created(
            c["name"], _real_created.get(c["name"]) or 0,
            (meta.get(c["name"]) or (0, "", 0))[1],
            _orig_candidates,
            native=c.get("created_at") or 0) or 0
        _pc["server_type"] = server["type"]
        _clients_out.append(_pc)
    # v6.2.62 (item 1): the server page lists ONLY this entry's
    # owner's keys — the Dec 7 two-part attribution (see
    # _list_key_owner): a panel-issued key belongs to its issuer
    # (panel_keys.issuer wins — 'add' rows, plus 'move' rows, whose
    # issuer rode along to the destination entry), a native key to
    # its name tag, untagged by the v6.2.75 hard rule (a
    # reseller's own server is theirs, never admin; uncertain
    # shared-backend keys belong to nobody's list). Shared
    # backends are resolved live via backend_key (never a hardcoded
    # server list), so any future shared server follows the same
    # rule. The TOTAL count (all owners' keys on this backend) is
    # still returned, and each listed client carries its owner.
    _entry_owner = server.get("owner") or "admin"
    # _issuers / _all_backend_ids / _backend_owners / _credit_map
    # were built above for the warnings pass (v6.3.01).
    _unassigned_map = unassigned_state_map()
    _proof_map = sales_record_proof_map()
    _total_clients = len(_clients_out)
    _owned_out = []
    # v6.2.77: a LEGACY backend (shared-sold before
    # TH157-OUTLINE, see legacy_backend_key_strs) lists ALL its
    # keys in every entry again — the pre-owner-filter behavior
    # the user ordered back 2026-12-11 16:53. Each client still
    # carries its bucket owner for display; only the filter is
    # lifted. TH157-OUTLINE and future servers keep the
    # issuer-own filter exactly as v6.2.76.
    _legacy_list = is_legacy_backend(backend_key(server))
    for _pc in _clients_out:
        _pc["owner"] = _list_key_owner(
            _pc["name"], server, _issuers, _all_backend_ids,
            _backend_owners, _unassigned_map, _proof_map,
            _credit_map)
        if _legacy_list or _pc["owner"] == _entry_owner:
            _owned_out.append(_pc)
    # v6.3.26: shared backend header — this entry owner's
    # ACTIVE keys / total ACTIVE keys on the backend
    # (e.g. WWW = 10 keys / Active 33 keys on WWW+SBH-JP2).
    _owners_here = _backend_owners.get(backend_key(server)) or set()
    _shared_active = None
    if len(_owners_here) > 1:
        _shared_active = {
            "label": _notice_short_label(_entry_owner),
            "own": sum(1 for _pc in _clients_out
                       if _pc.get("owner") == _entry_owner
                       and _pc.get("status") == "active"),
            "total": sum(1 for _pc in _clients_out
                         if _pc.get("status") == "active")}
    _payload = {"ok": True, "server": server["name"],
                "vless": vless_info,
                "owner": _entry_owner,
                "shared_active": _shared_active,
                "total_clients": _total_clients,
                # v6.2.8 (item 4): the panel's own created_at wins;
                # otherwise the server's own (Marzban users carry
                # created_at; 3X-UI clients have none, so 0).
                "clients": _owned_out}
    # v6.2.85: persist for instant paint next open (paint aid).
    _clients_last_known_save(server_id, _payload, _now)
    return jsonify(dict(_payload, cached=False, checked_at=_now))


def key_times(server, name, native_created=0, native_updated=0):
    """v6.3.38: Created / Updated / Moved lines for the exp-date
    tap, per the user's source rules (2026-12-19):
    - old 3X-UI native key: Created + Updated from 3X-UI itself,
      Moved from the KHP Panel when it was moved;
    - Marzban key: Created from Marzban (it records no Updated),
      Updated + Moved from the KHP Panel;
    - KHP-Panel-issued key: Created from the Panel record,
      Updated / Moved only when they exist.
    A moved key's target-side native Created is the arrival, not
    the issue — evidence (audit / panel add / sold ledger /
    panel_moves.orig_created_at) wins there. Only times that
    actually exist are returned; nothing is guessed."""
    db = get_db()
    candidates = original_created_candidates()
    evidence = resolve_original_created(
        name, native_created, candidates)
    audit_created = db.execute(
        "SELECT MIN(created_at) FROM audit_log "
        "WHERE action='key_created' AND target=?",
        (name,)).fetchone()[0] or 0
    audit_edited = db.execute(
        "SELECT MAX(created_at) FROM audit_log "
        "WHERE action='key_edited' AND target=?",
        (name,)).fetchone()[0] or 0
    panel_issued = bool(audit_created) or bool(db.execute(
        "SELECT 1 FROM panel_keys WHERE name=? AND "
        "(source IS NULL OR source IN ('add', 'credit')) LIMIT 1",
        (name,)).fetchone())
    moves = [dict(r) for r in db.execute(
        "SELECT * FROM panel_moves WHERE key_name=? "
        "OR target_name=? ORDER BY moved_at, id",
        (name, name)).fetchall()]
    moved_at = int(moves[-1]["moved_at"]) if moves else 0
    orig = min([int(m["orig_created_at"]) for m in moves
                if m.get("orig_created_at")], default=0)
    # Created
    if panel_issued or moves:
        created = evidence or orig or 0
        created_src = "KHP Panel"
        if not created and native_created and not moves:
            created = int(native_created)
            created_src = ("3X-UI" if server["type"] == "xui"
                           else "Marzban")
    else:
        created = int(native_created or evidence or 0)
        created_src = ("3X-UI" if server["type"] == "xui"
                       else "Marzban") if native_created \
            else "KHP Panel"
    lines = []
    if created:
        lines.append({"label": "Created", "ts": int(created),
                      "source": created_src})
    else:
        lines.append({"label": "Created", "ts": 0,
                      "source": ""})
    # Updated
    updated, updated_src = 0, ""
    if audit_edited and audit_edited > (created or 0) + 60:
        updated, updated_src = int(audit_edited), "KHP Panel"
    if server["type"] == "xui" and native_updated:
        # Native Updated counts when it is a real later edit, or
        # always for an old native key (its dialog shows it).
        if (not panel_issued and not moves) or (
                native_updated > max(created or 0, moved_at) + 60
                and native_updated > updated):
            updated, updated_src = int(native_updated), "3X-UI"
    if updated:
        lines.append({"label": "Updated", "ts": updated,
                      "source": updated_src})
    if moved_at:
        lines.append({"label": "Moved", "ts": moved_at,
                      "source": "KHP Panel"})
    return lines


@app.route("/api/server/<int:server_id>/key-times/<path:name>")
@key_api_auth
def api_key_times(server_id, name):
    """v6.3.38: exp-date tap — one backend read (only on tap, so
    lists stay light) + Panel evidence. A backend failure still
    returns the Panel-side lines, never an error toast."""
    server, err = _owned_server(server_id)
    if err:
        return err
    native_created = native_updated = 0
    try:
        client = make_client(server)
        if server["type"] == "xui":
            rec = client.get_client(name) \
                or client.get_merged_client(name)
        else:
            rec = client.get_user(name)
        if rec:
            native_created = int(rec.get("created_at") or 0)
            native_updated = int(
                rec.get("native_updated_at") or 0)
    except Exception:  # noqa: BLE001
        pass
    return jsonify({"ok": True, "name": name,
                    "server_type": server["type"],
                    "lines": key_times(server, name,
                                       native_created,
                                       native_updated)})


@app.route("/api/server/<int:server_id>/link/<path:name>")
@key_api_auth
def api_link(server_id, name):
    server, err = _owned_server(server_id)
    if err:
        return err
    try:
        client = make_client(server)
        if server["type"] == "xui":
            c = client.get_client(name)
        else:
            c = client.get_user(name)
        if not c:
            return jsonify({"ok": False, "error": "client not found"}), 404
        _prev = effective_carried(
            server_id, name,
            latest_move_for_server(server_id).get(name),
            key_carried_map(server_id)) or {}
        c = _annotate_intended(c, _prev.get("orig_limit_bytes"))
        link = client.build_link(c)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    return jsonify({"ok": True, "name": name, "link": link})


def _parse_expiry_time(data):
    """v6.2.5: 'HH:MM' -> datetime.time, or None when absent. A time
    only ever applies WITH a custom date (manual create / edit) —
    preset keys keep the midnight default. Returns (time, error)."""
    raw = data.get("expiry_time")
    if raw is None or str(raw).strip() == "":
        return None, None
    if not re.match(r"^([01]\d|2[0-3]):([0-5]\d)$", str(raw).strip()):
        return None, "expiry_time must be HH:MM (24-hour, e.g. 15:30)"
    return datetime.strptime(str(raw).strip(), "%H:%M").time(), None


@app.route("/api/server/<int:server_id>/add-key", methods=["POST"])
@key_api_auth
def api_add_key(server_id):
    server, err = _owned_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    # v4: optional custom GB and custom expiry date override the preset.
    custom_gb = None
    if data.get("gb") is not None:
        try:
            custom_gb = float(data.get("gb"))
        except (TypeError, ValueError):
            custom_gb = 0
        if not custom_gb or custom_gb <= 0 or custom_gb > 100000:
            return jsonify({"ok": False,
                            "error": "gb must be a positive number"}), 400
    custom_date = None
    if data.get("expiry_date"):
        try:
            custom_date = datetime.strptime(
                str(data["expiry_date"]).strip(), "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"ok": False,
                            "error": "expiry_date must be YYYY-MM-DD"}), 400
    # v6.2.5: an exact hour applies ONLY with a custom date (manual
    # create) — a preset key keeps the midnight default.
    custom_time, terr = _parse_expiry_time(data)
    if terr:
        return jsonify({"ok": False, "error": terr}), 400
    if custom_time is not None and custom_date is None:
        custom_time = None
    try:
        months = int(data.get("months") or 1)
    except (TypeError, ValueError):
        months = 0
    if not 1 <= months <= 12:
        return jsonify({"ok": False, "error": "months must be 1..12"}), 400
    # v6.2.49 (item 9): the ACTUAL price the customer paid — the
    # preset price is the default, the reseller overrides it only
    # when the customer paid a different amount; the sale records
    # this, not the preset.
    actual_price = None
    if data.get("actual_price") is not None:
        try:
            actual_price = int(float(data.get("actual_price")))
        except (TypeError, ValueError):
            actual_price = 0
        if not actual_price or actual_price <= 0 \
                or actual_price > 100000000:
            return jsonify({"ok": False,
                            "error": "actual_price must be a positive "
                                     "number of Ks"}), 400
    # v6.2.49 (item 4): credit — the key is created on the server
    # but recorded as credit, NOT staged as a sale.
    is_credit = bool(data.get("credit"))
    # v6.2.57 (item 2): channel — where the customer came from
    # ('' = Facebook, 'tg', 'viber'). Anything else is a 400.
    channel = (data.get("channel") or "").strip().lower()
    if channel not in ("", "tg", "viber"):
        return jsonify({"ok": False,
                        "error": "channel must be '', 'tg' or "
                                 "'viber'"}), 400
    # v6.2.58 (item 4): Don't count this key as a sale — the key
    # never appears in any sales list, even after Paid (when it is
    # also a credit key). Stored on the panel row, like channel.
    dont_count = bool(data.get("dont_count"))
    # v6.1.6 (v6.2.45): the GB comes from the SERVER OWNER's preset
    # tier for this protocol — an admin creating a key on a reseller's
    # server must get the reseller's GB, not the admin's own tier. A
    # GB matching no tier is a custom GB. Months with no tier and no
    # GB (e.g. MK's three 1M VLESS tiers, months alone) cannot resolve
    # and must pick a tier / enter a GB.
    gb, is_preset = resolve_preset_gb(server.get("owner") or "admin",
                                      "outline", months, custom_gb)
    if gb is None:
        return jsonify({"ok": False,
                        "error": "months is not one of the server "
                                 "owner's presets — pick a preset tier "
                                 "or enter a custom GB"}), 400
    total_bytes = (GB_BYTES[int(gb)] if float(gb).is_integer()
                   and int(gb) in GB_BYTES else int(gb * 1073741824))
    # explicit full name override (testing / advanced); otherwise build from
    # the customer name + the expiry date in his convention.
    full_name = (data.get("client_name") or "").strip()
    if full_name:
        name = full_name
        if custom_date:
            exp_date = custom_date
        else:
            exp_date, _suffix = expiry_for(months)
    else:
        raw = (data.get("name") or "").strip()
        raw = "".join(ch for ch in raw if ch.isalnum() or ch in "_-")
        if not raw:
            return jsonify({"ok": False, "error": "customer name needed"}), 400
        if custom_date:
            exp_date = custom_date
            suffix = "%d_%d_%d" % (exp_date.day, exp_date.month,
                                   exp_date.year)
        else:
            exp_date, suffix = expiry_for(months)
        name = "%s__%s" % (raw, suffix)
    try:
        client = make_client(server)
        if server["type"] == "xui":
            exp_ms = xui_expiry_ms(exp_date, custom_time)
            created = client.create_client(name, total_bytes, exp_ms)
            exp_ts = exp_ms // 1000
        else:
            exp_s = marzban_expiry_s(exp_date, custom_time)
            created = client.create_user(name, total_bytes, exp_s)
            exp_ts = exp_s
        link = client.build_link(created)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    note_key_created(server_id, name,
                     source="credit" if is_credit else "add",
                     # v6.2.53 (item 3, universal scope): the ISSUER is
                     # the person who issued the key — admin issues =
                     # admin's sale, a reseller issues = theirs. Never
                     # the server owner, no exceptions.
                     issuer=current_user()["username"],
                     # v6.2.57 (item 2): the channel rides on the
                     # panel row ('' = Facebook).
                     channel=channel,
                     # v6.2.58 (item 4): Don't-count rides on the
                     # panel row too (never a sale, even after Paid).
                     dont_count=dont_count)
    # v6.2.49 (item 9): store the actual price paid — the scan
    # prices this sale from it instead of the preset.
    _price = actual_price
    if _price is None:
        _price = _price_for_row(server.get("owner") or "admin",
                                {"months": months, "protocol": "outline",
                                 "gb": gb})
    if actual_price:
        get_db().execute(
            "UPDATE panel_keys SET actual_price_ks=? "
            "WHERE server_id=? AND name=?",
            (actual_price, server_id, name))
        get_db().commit()
    if is_credit:
        # v6.2.49 (item 4): record the pending debt — the key is
        # live on the server, but the sale counts only on the day
        # the customer pays (see /api/credits/paid).
        # v6.2.53 (item 3, universal scope): the credit belongs to
        # the ISSUER (who created it), not the server owner — the
        # credit is the sale-in-waiting, so it follows the sale.
        note_credit_created(server_id, name,
                            current_user()["username"], months, gb,
                            _price, "outline",
                            current_user()["username"])
    _audit("key_created", "Outline key %s created (%dM)%s" % (
        name, months, " — credit" if is_credit else ""),
        target=name, server_id=server_id)
    # v6.2.59 (item 2): stage a fresh sale dated today at once (the
    # scan's own guards: not a credit, not Don't-count, not a test
    # key, a real term of 15+ days) and refresh the overview caches
    # in place — the next fetch shows the key without a full scan.
    _now = int(time.time())
    _scan_months = months_for_duration(_now, exp_ts) if exp_ts else 0
    if (not is_credit and not dont_count and exp_ts and _scan_months
            and (exp_ts - _now) >= 15 * 86400
            and not is_test_key(name)):
        _stage_sale_today(server_id, name,
                          current_user()["username"], _scan_months,
                          _now, "outline", None, actual_price or 0)
    refresh_overview_after_mutation()
    HEALTH_CACHE.pop(server_id, None)
    gb_disp = str(int(gb)) if float(gb).is_integer() else str(gb)
    if is_preset and custom_date is None:
        summary = "%dM • %s GB • exp %s" % (months, gb_disp,
                                            exp_date.isoformat())
    else:
        summary = "%s GB • exp %s" % (gb_disp, exp_date.isoformat())
    return jsonify({"ok": True, "name": name, "link": link,
                    "expiry": exp_date.isoformat(), "expiry_ts": exp_ts,
                    "expiry_h": exp_date.strftime("%d %b %Y"),
                    "gb": gb, "months": months,
                    "limit": total_bytes, "created_at": int(time.time()),
                    "custom": bool(not is_preset
                                  or custom_date is not None),
                    "summary": summary,
                    "credit": is_credit, "price_ks": _price,
                    "channel": channel, "dont_count": dont_count})


@app.route("/api/server/<int:server_id>/delete-key", methods=["POST"])
@key_api_auth
def api_delete_key(server_id):
    server, err = _owned_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "client name needed"}), 400
    try:
        client = make_client(server)
        if server["type"] == "xui":
            # v6.1.5: deletes BOTH sides of a dual customer.
            client.delete_merged_client(name)
        else:
            client.delete_user(name)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    # v6.2.96: manually deleting a moved-old grace key early
    # never removes the sale (it lives under the target / its
    # original day).
    _is_grace = name in grace_map_for_server(server)
    note_key_deleted(server_id, name, remove_sale=not _is_grace)
    _audit("key_deleted", "Outline key %s deleted from %s" % (name, server["name"]), target=name, server_id=server_id)
    HEALTH_CACHE.pop(server_id, None)
    invalidate_overview()  # v6.1.2: keep dashboard sections from resurrecting this row
    return jsonify({"ok": True, "name": name, "gone": True})


# ---------------------------------------------------------------- key actions (v2)
def _key_action_server(server_id):
    return _owned_server(server_id)


def _edit_old_terms(server_id, name, old_rec, protocol):
    """v6.2.58 (item 3, rule 5): the key's terms BEFORE an edit, for
    telling a no-change edit from a real one. Returns
    {gb, expiry, months, price} or None when the old live record
    could not be read (then the edit is treated as a real change —
    the v6.2.53 behaviour — never assumed to be none).
      gb: the live limit, rounded the way the Edit dialog pre-fills
        it (Math.round(limit / 1 GiB)); expiry: the live expiry
        (unix seconds, 0 = never); months: months_for_duration from
        the best creation time the panel knows (panel row, native
        created_at, first-sight stamp — else now, exactly like the
        dialog's own curMonths pre-fill); price: the recorded actual
        price, else the EDITOR's preset price for the old terms
        (the dialog pre-fills the same way: recorded price wins,
        else the tier price)."""
    if not old_rec:
        return None
    db = get_db()
    _row = db.execute(
        "SELECT COALESCE(created_at, 0), COALESCE(actual_price_ks, 0) "
        "FROM panel_keys WHERE server_id=? AND name=?",
        (server_id, name)).fetchone()
    _cred = db.execute(
        "SELECT COALESCE(price_ks, 0) FROM panel_credits "
        "WHERE server_id=? AND name=?",
        (server_id, name)).fetchone()
    _fs = db.execute(
        "SELECT first_seen FROM key_first_seen "
        "WHERE server_id=? AND name=?",
        (server_id, name)).fetchone()
    _old_expiry = int(old_rec.get("expiry") or 0)
    _old_gb = int(round((old_rec.get("limit") or 0) / 1073741824))
    _created = int(_row[0]) if _row and _row[0] else 0
    if not _created:
        _created = int(old_rec.get("created_at") or 0)
    if not _created and _fs and _fs[0]:
        _created = int(_fs[0])
    if not _created:
        _created = int(time.time())
    _old_months = (months_for_duration(_created, _old_expiry)
                   if _old_expiry else 0)
    _recorded = int(_row[1]) if _row and _row[1] else 0
    if not _recorded and _cred and _cred[0]:
        _recorded = int(_cred[0])
    _editor = current_user()["username"]
    _old_price = _recorded or (_price_for_row(
        _editor, {"months": _old_months, "protocol": protocol,
                  "gb": _old_gb}) or 0)
    return {"gb": _old_gb, "expiry": _old_expiry,
            "months": _old_months, "price": int(_old_price)}


def _edit_terms_changed(old_terms, gb, months_param, actual_price,
                        final_expiry_ts):
    """v6.2.58 (item 3, rule 5): did this edit ACTUALLY change the
    term, the GB, or the price? Compares the request + the FINAL
    live state against the pre-edit terms (see _edit_old_terms):
    a GB typed equal to the live limit, a date/time that leaves the
    expiry timestamp untouched, a preset tier equal to the current
    months, a price typed equal to the current price — none of
    those is a change. None old_terms (unreadable old state) =
    changed (the safe direction: keep the v6.2.53 behaviour)."""
    if old_terms is None:
        return True
    if gb is not None and int(round(gb)) != old_terms["gb"]:
        return True
    if int(final_expiry_ts or 0) != int(old_terms["expiry"] or 0):
        return True
    if (months_param is not None
            and months_param != old_terms["months"]):
        return True
    if (actual_price is not None
            and int(actual_price) != int(old_terms["price"] or 0)):
        return True
    return False


def _edit_extension_plan(data, months_param, new_date, new_full_name,
                         old_terms, name, server_type):
    """v6.2.96: decide whether an Edit is an EXTENSION sale, and
    the expiry date it sets. Returns (extension_months, new_date).
      - Explicit preset extension: {"extend_months": N} or
        {"preset_extend": true, "months": N} — the term counts
        FROM the edit day: new expiry = today + 30*N days, name
        date updated, sale booked on the edit day for N months.
        This is how a same-tier renewal (1M key extended 1M) is
        told apart from a no-change re-save, which sends only the
        pre-selected tier.
      - A preset tier DIFFERENT from the key's current term with
        no explicit date is also a preset extension (the v6.2.60
        behaviour, now with the full-days term + edit-day sale).
      - A custom expiry date later than the old named date by a
        bucket of added days (28-30/57-59/88-90) is a custom
        extension sale of 1/2/3 months; other added-day counts
        book no sale. An explicit custom date always wins the
        expiry itself over a preset.
    An unreadable old state never invents an extension from a
    tier difference or a custom date (explicit extend_months
    still counts — the caller stated it)."""
    today = today_mm_date()
    extend_months = None
    if data.get("extend_months") is not None:
        try:
            extend_months = int(data.get("extend_months"))
        except (TypeError, ValueError):
            extend_months = None
    elif data.get("preset_extend"):
        extend_months = months_param
    if extend_months is not None and not 1 <= extend_months <= 12:
        extend_months = None
    explicit_date = new_date is not None
    if explicit_date:
        _old_named = parse_name_date(name)[1]
        if _old_named is None and old_terms and old_terms.get("expiry"):
            _exp_date = datetime.fromtimestamp(
                old_terms["expiry"], MM).date()
            _old_named = (_exp_date if server_type == "marzban"
                          else _exp_date - timedelta(days=1))
        if _old_named is not None:
            added = (new_date - _old_named).days
            bucket = custom_added_days_months(added)
            if bucket:
                return bucket, new_date
        # Custom date outside the buckets: no sale, unless the
        # caller explicitly stated an extension.
        return (extend_months or 0), new_date
    if extend_months:
        return extend_months, today + timedelta(
            days=30 * extend_months)
    if (months_param is not None and new_full_name is None
            and old_terms is not None
            and months_param != old_terms["months"]):
        return months_param, today + timedelta(
            days=30 * months_param)
    return 0, new_date


def _apply_edit_terms(server_id, old_name, new_name, protocol,
                      months_param, actual_price_param, credit_param,
                      final_gb, final_expiry_ts, terms_changed=True,
                      dont_count_param=None, channel_param=None,
                      extension_months=0, old_months=None,
                      suppress_new_sale=False):
    """v6.2.53 (item 2): after an Edit, refresh the panel record to the
    FINAL edited state under the EDITOR. Called AFTER the server edit
    and AFTER note_key_renamed, so it works on the NEW name.
      months_param: picked preset months (1..12) or None -> recomputed
        from the edit day to the final expiry (the same rule the scan
        uses for a sale's months).
      actual_price_param: typed actual price (Ks) or None -> the
        EDITOR's preset price for the final months (the editor is the
        seller, so their price list prices the key); if the editor has
        no tier for those months, the previously recorded price is
        kept (never zeroed).
      credit_param: True/False to set the credit state, None to leave it.
      final_gb / final_expiry_ts: the key's state after the edit.
      terms_changed: False when the edit changed NOTHING in the
        term/GB/price (v6.2.58 item 3, rule 5 — the RayM fix): the
        recorded issuer and price are then left EXACTLY as they
        were (a rename-only edit must not flip the sale to the
        editor, and the first-sight stamp rides along with the
        rename — see note_key_renamed). True (the default, and the
        v6.2.53 behaviour) refreshes the record under the editor.
      dont_count_param: True/False to set the "Don't count this key
        as a sale" flag, None to leave it (v6.2.58 item 4). It is
        stored independently of terms_changed — ticking the box
        alone must not flip the issuer either.
      channel_param: '' / 'tg' / 'viber' to set the TG/VIBER
        channel, None to leave it (v6.2.59 item 1 — the Edit
        dialog's TG/VIBER boxes). Stored independently of
        terms_changed, exactly like dont_count_param — a
        channel-only change must not flip the issuer or the price.
    An edit UPDATES the existing sale/credit record (never a second
    one — no double-count); an already-counted sale keeps its
    created_at (frozen days never move); a credit stays a credit
    until Paid, and un-ticking Credit on a credit key makes it a sale
    dated the edit day (the money arrived today). A key the panel
    never recorded (native key, no sale/credit row) gets its editor +
    price recorded but NO sale is fabricated — sales accuracy first.
    A no-change edit records NOTHING except a dont_count toggle:
    no issuer flip, no price rewrite, no 'renew' row for a native
    key (the rename already carried its first-sight stamp)."""
    editor = current_user()["username"]
    now = int(time.time())
    db = get_db()
    _row = db.execute(
        "SELECT created_at, source, COALESCE(actual_price_ks, 0), "
        "COALESCE(dont_count, 0) "
        "FROM panel_keys WHERE server_id=? AND name=?",
        (server_id, new_name)).fetchone()
    _cred = db.execute(
        "SELECT owner, months, gb, price_ks, protocol, created_at, "
        "created_by FROM panel_credits "
        "WHERE server_id=? AND name=?",
        (server_id, new_name)).fetchone()
    _was_credit = _cred is not None
    if suppress_new_sale:
        # v6.3.34: Edit entered from KEYS TO CHECK never adds a sale
        # for any reason: credit stays credit (no Paid conversion),
        # Don't-count stays on, no extension sale below. An existing
        # original sale is preserved as-is (not re-added/duplicated).
        if credit_param is False and _was_credit:
            credit_param = None
        if dont_count_param is False and _row and _row[3]:
            dont_count_param = True
        # Scan-derived sale guard: a check-key edit rename/recreate
        # must not look like a fresh sale on next scan. No existing
        # sale -> Don't-count on. Existing sale preserved untouched.
        if not (_row and _row[1] == "add" and _row[0]):
            dont_count_param = True
    _old_price = int((_row[2] if _row else 0) or 0)
    if not _old_price and _cred:
        _old_price = int(_cred["price_ks"] or 0)
    # Final months: the picked tier wins; otherwise the term from the
    # edit day to the final expiry; a key with no expiry keeps the
    # credit's months (or 1).
    if extension_months:
        # v6.2.96: an Edit extension (preset term from the edit
        # day, or a custom added-days bucket) — its months are
        # the extension's, never recomputed from the remaining
        # term (a custom +57d on a key with 20d left is a 2M
        # sale, not the 3M the final expiry alone would suggest).
        final_months = int(extension_months)
    elif months_param is not None:
        final_months = months_param
    elif final_expiry_ts:
        final_months = months_for_duration(now, final_expiry_ts)
        if not final_months:
            final_months = int(_cred["months"]) if _cred else 1
    else:
        final_months = int(_cred["months"]) if _cred else 1
    # Final price: the typed actual price wins; otherwise the editor's
    # preset price for the final months; otherwise the recorded price.
    # v6.2.96: for an EXTENSION sale the preset price for the
    # extension months wins when one exists (the dialog pre-fills
    # the actual-price box with the old/tier price, so a pre-filled
    # value must not price the extension); a price typed DIFFERENT
    # from both the recorded price and the preset is a real typed
    # price and wins. No preset tier -> the actual-price logic.
    _preset_price = _price_for_row(
        editor, {"months": final_months, "protocol": protocol,
                 "gb": final_gb}) or 0
    if extension_months and _preset_price and not (
            actual_price_param is not None
            and int(actual_price_param) != _old_price
            and int(actual_price_param) != _preset_price):
        final_price = int(_preset_price)
    elif actual_price_param is not None:
        final_price = int(actual_price_param)
    else:
        final_price = int(_preset_price)
        if not final_price:
            final_price = _old_price
    if credit_param is True:
        # Credit: ensure the pending entry with the FINAL terms under
        # the editor; the panel row flips to source='credit' (a sale
        # flipped back to credit is un-counted — it is not a sale
        # until Paid).
        # v6.2.58 (item 3, rule 5): a STILL-credit key edited with
        # no term/GB/price change keeps its recorded owner — only
        # the terms refresh (they equal the current ones anyway).
        # A NEW credit (was a sale) is created under the editor.
        if _cred:
            if terms_changed and not suppress_new_sale:
                db.execute("UPDATE panel_credits SET owner=?, months=?, "
                           "gb=?, price_ks=?, protocol=?, created_by=? "
                           "WHERE server_id=? AND name=?",
                           (editor, final_months, final_gb, final_price,
                            protocol, editor, server_id, new_name))
            else:
                db.execute("UPDATE panel_credits SET months=?, gb=?, "
                           "price_ks=?, protocol=? "
                           "WHERE server_id=? AND name=?",
                           (final_months, final_gb, final_price,
                            protocol, server_id, new_name))
        else:
            note_credit_created(server_id, new_name, editor,
                                final_months, final_gb, final_price,
                                protocol, editor)
        if _row:
            db.execute("UPDATE panel_keys SET source='credit' "
                       "WHERE server_id=? AND name=?",
                       (server_id, new_name))
        else:
            db.execute("INSERT INTO panel_keys(server_id, name, "
                       "created_at, source, issuer) "
                       "VALUES(?, ?, 0, 'credit', ?)",
                       (server_id, new_name, editor))
    elif credit_param is False and _was_credit:
        # The money arrived today: the credit becomes a sale dated the
        # edit day, under the editor, at the final terms.
        db.execute("DELETE FROM panel_credits "
                   "WHERE server_id=? AND name=?",
                   (server_id, new_name))
        db.execute("INSERT INTO panel_keys(server_id, name, created_at, "
                   "source, issuer) VALUES(?, ?, ?, 'add', ?) "
                   "ON CONFLICT(server_id, name) DO UPDATE SET "
                   "created_at=excluded.created_at, source='add', "
                   "issuer=excluded.issuer",
                   (server_id, new_name, now, editor))
    elif credit_param is None and _was_credit:
        # Credit untouched, but its terms refresh to the final state
        # (months / GB / price). v6.2.58 (item 3, rule 5): the owner
        # only moves to the editor when the terms actually changed —
        # a no-change edit of a pending credit leaves the owner
        # alone, exactly like the panel row below.
        if terms_changed and not suppress_new_sale:
            db.execute("UPDATE panel_credits SET owner=?, months=?, gb=?, "
                       "price_ks=?, protocol=?, created_by=? "
                       "WHERE server_id=? AND name=?",
                       (editor, final_months, final_gb, final_price,
                        protocol, editor, server_id, new_name))
        else:
            db.execute("UPDATE panel_credits SET months=?, gb=?, "
                       "price_ks=?, protocol=? "
                       "WHERE server_id=? AND name=?",
                       (final_months, final_gb, final_price,
                        protocol, server_id, new_name))
    # v6.2.58 (item 4): the Don't-count flag is stored on its own —
    # a tick/untick alone never flips the issuer or the price. A key
    # with no panel row gets a 'renew' row (created_at=0, never a
    # sale) carrying the flag, so the scan can exclude it.
    _dc_stored = None
    if dont_count_param is not None:
        db.execute("INSERT INTO panel_keys(server_id, name, created_at, "
                   "source, dont_count) VALUES(?, ?, 0, 'renew', ?) "
                   "ON CONFLICT(server_id, name) DO UPDATE SET "
                   "dont_count=excluded.dont_count",
                   (server_id, new_name, 1 if dont_count_param else 0))
        _dc_stored = bool(dont_count_param)
    # v6.2.59 (item 1): the channel is stored on its own too — a
    # channel-only change never flips the issuer or the price, and a
    # key with no panel row gets a 'renew' row (created_at=0, never
    # a sale) carrying the channel, so the card can show the pill.
    _ch_stored = None
    if channel_param is not None:
        db.execute("INSERT INTO panel_keys(server_id, name, created_at, "
                   "source, channel) VALUES(?, ?, 0, 'renew', ?) "
                   "ON CONFLICT(server_id, name) DO UPDATE SET "
                   "channel=excluded.channel",
                   (server_id, new_name, channel_param))
        _ch_stored = channel_param
    # Record the editor + final price on the panel row (never
    # fabricates a sale — see note_key_edited). v6.2.58 (item 3,
    # rule 5): ONLY when the terms actually changed, or when the
    # credit state itself changed (a sale flipped to credit, or
    # Paid — the money arrived today, under the editor). A
    # no-change edit leaves the recorded issuer and price alone.
    _credit_state_changed = (
        (credit_param is True and not _was_credit)
        or (credit_param is False and _was_credit))
    if (terms_changed or _credit_state_changed) and not suppress_new_sale:
        note_key_edited(server_id, new_name, editor, final_price)
    if _dc_stored is None:
        _dc_row = db.execute(
            "SELECT COALESCE(dont_count, 0) FROM panel_keys "
            "WHERE server_id=? AND name=?",
            (server_id, new_name)).fetchone()
        _dc_stored = bool(_dc_row[0]) if _dc_row else False
    if _ch_stored is None:
        _ch_row = db.execute(
            "SELECT COALESCE(channel, '') FROM panel_keys "
            "WHERE server_id=? AND name=?",
            (server_id, new_name)).fetchone()
        _ch_stored = _ch_row[0] if _ch_row else ""
    # v6.2.59 (item 2): keep today's staged sale in step with the
    # edit, so the next overview fetch (patched from the local DB)
    # shows the edit at once instead of waiting for a full scan.
    # A rename unstages the old name (it can never be a sale again);
    # a Don't-count tick or a flip back to credit unstages the new
    # name; a sale dated today is (re-)staged under its current
    # issuer whenever the edit renamed it, changed its terms, flipped
    # its credit state, or unticked Don't-count. A sale dated on an
    # earlier day is never staged here — frozen days stay frozen and
    # the scan governs its history.
    if old_name != new_name:
        _unstage_sale_today(old_name)
    _row2 = db.execute(
        "SELECT created_at, source, COALESCE(issuer, '') AS issuer, "
        "COALESCE(dont_count, 0) AS dont_count FROM panel_keys "
        "WHERE server_id=? AND name=?",
        (server_id, new_name)).fetchone()
    _sale_today = False
    if _row2 and _row2["source"] == "add" and _row2["created_at"]:
        _sale_today = (datetime.fromtimestamp(
            _row2["created_at"], MM).date() == today_mm_date())
    if credit_param is True or (_row2 and _row2["dont_count"]):
        _unstage_sale_today(new_name)
    elif _sale_today and (old_name != new_name or terms_changed
                          or _credit_state_changed
                          or dont_count_param is False):
        _unstage_sale_today(new_name)
        # v6.2.96: with an extension, today's ORIGINAL sale keeps
        # its own months/price here; the extension row below
        # merges into the same staged PK by summing.
        _stage_sale_today(
            server_id, new_name, _row2["issuer"] or editor,
            (old_months or final_months) if (extension_months or suppress_new_sale)
            else final_months,
            _row2["created_at"], protocol,
            final_gb if protocol == "vless" else None,
            (_old_price or final_price) if (extension_months or suppress_new_sale)
            else final_price)
    # v6.2.96: record the extension as a sale ON THE EDIT DAY
    # (extension_sales — the scan merges it into that day's list
    # and stage/freeze books it; the original sale keeps its own
    # day). Never for a credit key (the debt carries the final
    # terms until Paid), a Don't-count key, a test key, or the
    # TEST reseller. The staged row merges with an original sale
    # staged today (same PK) by summing months + price, so the
    # frozen day keeps the true totals.
    _ext_recorded = False
    _is_credit_final = bool(credit_param) if credit_param is not None \
        else _was_credit
    if extension_months and not suppress_new_sale and not _is_credit_final \
            and not _dc_stored and editor != TEST_RESELLER \
            and not is_test_key(new_name):
        try:
            db.execute(
                "INSERT INTO extension_sales(sale_date, owner, "
                "server_id, name, months, price_ks, protocol, gb, "
                "created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (today_mm_date().isoformat(), editor, server_id,
                 new_name, int(extension_months), int(final_price),
                 protocol or "",
                 final_gb if protocol == "vless" else None, now))
            _ext_recorded = True
        except sqlite3.Error:
            _ext_recorded = False
        if _ext_recorded:
            _staged = db.execute(
                "SELECT months, price_ks FROM sold_stage "
                "WHERE sale_date=? AND server_id=? AND name=?",
                (today_mm_date().isoformat(), server_id,
                 new_name)).fetchone()
            if _staged:
                db.execute(
                    "UPDATE sold_stage SET months=?, price_ks=? "
                    "WHERE sale_date=? AND server_id=? AND name=?",
                    (int(_staged["months"] or 0)
                     + int(extension_months),
                     int(_staged["price_ks"] or 0)
                     + int(final_price),
                     today_mm_date().isoformat(), server_id,
                     new_name))
                db.commit()
            else:
                _stage_sale_today(
                    server_id, new_name, editor,
                    int(extension_months), now, protocol,
                    final_gb if protocol == "vless" else None,
                    int(final_price))
    db.commit()
    return {"months": final_months, "price_ks": final_price,
            "credit": bool(credit_param) if credit_param is not None
            else _was_credit,
            "dont_count": _dc_stored,
            "channel": _ch_stored,
            "extension_months": int(extension_months or 0),
            "extension_sale_recorded": _ext_recorded}


def _annotate_intended(rec, intended_limit):
    """Copy a client record (and its merged sides) stamped with
    the INTENDED limit, so link fragments name the key's real GB
    even when the backend limit is only the remaining GB."""
    if not rec or not intended_limit:
        return rec
    rec = dict(rec, _intended_limit=int(intended_limit))
    for side in ("outline", "vless"):
        if isinstance(rec.get(side), dict):
            rec[side] = dict(rec[side],
                             _intended_limit=int(intended_limit))
    return rec


def _merged_links(client, rec):
    """v6.1.5: (link, links) for a merged 3X-UI record — the Outline
    ss:// link first; the VLESS links dict when a VLESS side exists
    (else None). A VLESS-only record's link is its WS primary link."""
    rec = _annotate_intended(
        rec, rec.get("_intended_limit")
        or rec.get("_edit_intended_limit"))
    links = None
    if rec.get("vless"):
        try:
            links = client.build_vless_links(rec["vless"])
        except Exception:  # noqa: BLE001
            links = None
    if rec.get("outline"):
        link = client.build_link(rec["outline"])
    elif links:
        link = links.get("primary") or ""
    else:
        link = ""
    return link, links


@app.route("/api/server/<int:server_id>/clients/<path:name>/renew",
           methods=["POST"])
@key_api_auth
def api_renew_key(server_id, name):
    """Renew +1..+6 months: new expiry = old expiry + 30..180 days.
    The key is RENAMED to the new date (the name encodes the expiry) and
    the expiry moves in the same update call. GB is unchanged."""
    server, err = _key_action_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    try:
        months = int(data.get("months") or 1)
    except (TypeError, ValueError):
        months = 0
    if not 1 <= months <= 6:
        return jsonify({"ok": False, "error": "months must be 1..6"}), 400
    try:
        client = make_client(server)
        if server["type"] == "xui":
            # v6.1.5: renews BOTH sides of a dual customer (same new
            # name + expiry); a single-protocol customer renews its
            # one side.
            rec, new_name = client.renew_merged_client(name, months)
            link, links = _merged_links(client, rec)
        else:
            rec, new_name = client.renew_user(name, months)
            link = client.build_link(rec)
            links = None
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    if new_name != name:
        note_key_renamed(server_id, name, new_name)
    # v6.2.18 (item 1): a renewal is a fresh issue for 24h — stamp
    # renewed_at on the (new) name so the green New badge lights.
    note_key_renewed(server_id, new_name)
    _audit("key_renewed", "Key %s renewed +%dM -> %s" % (name, months, new_name), target=new_name, server_id=server_id)
    HEALTH_CACHE.pop(server_id, None)
    resp = {"ok": True, "old_name": name, "name": new_name,
            "link": link,
            "expiry": rec.get("expiry") or 0,
            "expiry_h": (datetime.fromtimestamp(rec["expiry"], MM)
                         .strftime("%d %b %Y") if rec.get("expiry")
                         else "never"),
            "gb": int((rec.get("limit") or 0) // 1073741824),
            "months": months}
    if links:
        resp["links"] = links
    if server["type"] == "xui":
        resp["protocol"] = rec.get("protocol", "outline")
    return jsonify(resp)


@app.route("/api/server/<int:server_id>/clients/<path:name>/swap",
           methods=["POST"])
@key_api_auth
def api_swap_key(server_id, name):
    """Swap: DELETE the old client first, then create a fresh one with the
    SAME name / expiry / GB but a fresh password. Used when a key does not
    connect."""
    server, err = _key_action_server(server_id)
    if err:
        return err
    try:
        client = make_client(server)
        if server["type"] == "xui":
            # v6.1.5: swaps BOTH sides of a dual customer (fresh
            # Outline password + fresh VLESS UUID).
            rec = client.swap_merged_client(name)
            link, links = _merged_links(client, rec)
        else:
            rec = client.swap_user(name)
            link = client.build_link(rec)
            links = None
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    # Swap = delete + fresh create, so it is a NEW key: fresh created_at.
    # v6.2.9: source='swap' — a swap is a replacement, not a sale, so
    # the sold-key box ignores it.
    note_key_created(
        server_id, name, source="swap",
        issuer=_issuer_or_actor(
            server_id, name, current_user()["username"]))
    _audit("key_swapped", "Key %s swapped (new password/UUID)" % name, target=name, server_id=server_id)
    HEALTH_CACHE.pop(server_id, None)
    invalidate_overview()  # v6.2.9: a swap changes the sold-key box
    # (the swapped key leaves today's list) — without this the next
    # dashboard fetch inside the 60s overview cache resurrects it.
    resp = {"ok": True, "name": name, "link": link,
            "expiry": rec.get("expiry") or 0,
            "limit": rec.get("limit") or 0,
            "created_at": int(time.time())}
    if links:
        resp["links"] = links
    if server["type"] == "xui":
        resp["protocol"] = rec.get("protocol", "outline")
    return jsonify(resp)


# ---------------------------------------------------------------- v6.2.22 (W2, items 2+4): change server + moved keys
def marzban_move_names(name, gb_bytes, expiry):
    """v6.3.12 (user 2026-12-17): a 3X-UI key name Marzban would
    reject (parentheses, Burmese, spaces) must never block
    Change Server. Returns (backend_name, display_name): the
    Marzban username carries the original GB before the date
    (AungAung_300GB_17_1_2027), the key card shows the name
    without the GB segment (AungAung_17_1_2027). Sanitizing:
    characters outside A-Z a-z 0-9 _ - . become '_', repeated
    '_' collapse, leading/trailing separators strip, a trailing
    D.M.YYYY / D-M-YYYY date normalizes to D_M_YYYY. A name with
    no date gains the expiry date; a name that sanitizes to
    nothing (all Burmese) falls back to Key. An unlimited key
    (gb_bytes 0) gets no GB segment. An existing _<n>GB segment
    is replaced, never doubled."""
    s = re.sub(r"[^A-Za-z0-9_.-]", "_", name or "")
    s = re.sub(r"_+", "_", s).strip("_.-")
    s = re.sub(r"_\d+GB(?=_\d{1,2}[._-]\d{1,2}[._-]\d{4}$)", "", s)
    s = re.sub(r"_\d+GB$", "", s)
    m = re.search(r"^(.*?)[._-]?(\d{1,2})[._-](\d{1,2})[._-](\d{4})$", s)
    if m:
        base = m.group(1).strip("_.-")
        date = "%d_%d_%d" % (int(m.group(2)), int(m.group(3)),
                             int(m.group(4)))
    else:
        base = s
        date = ""
        if expiry:
            _d = datetime.fromtimestamp(int(expiry), MM)
            date = "%d_%d_%d" % (_d.day, _d.month, _d.year)
    if not base:
        base = "Key"
    display = base + ("_" + date if date else "")
    gb = int(round((gb_bytes or 0) / 1073741824.0))
    if gb > 0:
        backend = base + "_%dGB" % gb + ("_" + date if date else "")
    else:
        backend = display
    return backend, display


# ---------------------------------------------------------------- v6.3.33: bulk Change Server (backend)
# All-or-nothing batch move: preflight ALL keys, create+verify ALL
# on the target, and only then finalize (grace / records / sales /
# credit / audit) per key with the exact single-move invariants
# below. Any preflight/create failure rolls back every target key
# already created and leaves the source untouched. The job runs in
# a background thread (100 keys = several remote calls each, far
# past the gunicorn 120s timeout as one request) and its state
# lives in the bulk_move_jobs DB table, so any gunicorn worker can
# answer the progress poll. Plans (which hold passwords/UUIDs)
# exist only in the job thread's memory — never in the DB.
BULK_MOVE_MAX = 100
BULK_MOVE_STALE_SECS = 1800


class _MoveError(Exception):
    """A move refusal with its HTTP status (single move) — the bulk
    job records the same message as its error."""

    def __init__(self, message, status=400):
        Exception.__init__(self, message)
        self.message = message
        self.status = status


def _prepare_move(source, target, name, me, sclient=None,
                  tclient=None, reserved_target_names=None,
                  created_candidates=None, prev_move_map=None,
                  carried_map=None, target_inbounds=None):
    """Preflight ONE move, creating nothing: source key exists,
    remaining GB, everything that rides along (issuer / channel /
    Don't-count / price / dates / credit / carried usage / sale
    attribution), target name conflict + carry sides. Returns the
    plan dict _create_move_target / _finalize_move consume.
    Refusals raise _MoveError with the single-move status/message;
    backend failures propagate (single move answers 502).
    Bulk-only inputs (shared clients, reserved target names from
    earlier keys in the batch, preloaded candidate/move/carried
    maps, pre-detected target inbounds) change nothing about the
    checks — they only avoid repeating the same remote/DB reads
    100 times."""
    server_id = source["id"]
    sclient = sclient or make_client(source)
    if source["type"] == "xui":
        cur = sclient.get_merged_client(name)
    else:
        cur = sclient.get_user(name)
    if not cur:
        raise _MoveError("client not found", 404)
    # Sides to move = the sides the source key actually has
    # (Outline and/or VLESS); a dual customer moves both.
    if source["type"] == "xui":
        protocols = list(cur.get("protocols")
                         or [cur.get("protocol", "outline")])
    else:
        protocols = ["outline"]  # Marzban users are shadowsocks
    limit = cur.get("limit") or 0
    used = cur.get("used") or 0
    if limit:
        remaining = limit - used
        if remaining <= 0:
            raise _MoveError("key has no GB left to move", 400)
    else:
        remaining = 0  # unlimited key: no cap on the target either
    expiry = cur.get("expiry") or 0
    expiry_ms = int(expiry * 1000) if expiry else 0
    was_enabled = bool(cur.get("enable", True))
    # Sale attribution for the source server/day, BEFORE the
    # source panel_keys row is deleted (see _move_sale_attribution).
    orig_created, orig_months = _move_sale_attribution(
        server_id, name, cur)
    # v6.2.49 (item 4): a credit key keeps its pending entry —
    # capture it BEFORE note_key_deleted (below) drops it, so
    # it can be re-recorded on the target server.
    _credit_row = get_db().execute(
        "SELECT owner, months, gb, price_ks, protocol, created_at, "
        "created_by FROM panel_credits "
        "WHERE server_id=? AND name=?",
        (server_id, name)).fetchone()
    # v6.2.53 (item 3): the issuer rides along to the target —
    # a moved panel-issued key keeps its sale attribution.
    _moved_issuer_row = get_db().execute(
        "SELECT COALESCE(issuer, '') FROM panel_keys "
        "WHERE server_id=? AND name=?",
        (server_id, name)).fetchone()
    # v6.2.76: a native key (no source row / blank issuer)
    # records the ACTOR as issuer — never blank (see
    # _issuer_or_actor). current_user() is the session user,
    # the API token's admin, or the bot-mapped reseller.
    _moved_issuer = (_moved_issuer_row[0]
                     if _moved_issuer_row else "") or me
    # v6.2.57 (item 2): the channel rides along too — a moved
    # TG/VB key keeps its pill on the destination card.
    _moved_channel_row = get_db().execute(
        "SELECT COALESCE(channel, '') FROM panel_keys "
        "WHERE server_id=? AND name=?",
        (server_id, name)).fetchone()
    _moved_channel = (_moved_channel_row[0]
                      if _moved_channel_row else "") or ""
    # v6.2.58 (item 4): Don't-count rides along too — a moved
    # Don't-count key stays excluded on the destination (the
    # source row is deleted below, so the flag must be passed
    # explicitly, exactly like the channel).
    _moved_dc_row = get_db().execute(
        "SELECT COALESCE(dont_count, 0) FROM panel_keys "
        "WHERE server_id=? AND name=?",
        (server_id, name)).fetchone()
    _moved_dont_count = bool(_moved_dc_row[0]) \
        if _moved_dc_row else False
    # v6.2.57 (item 4): the usage carried INTO the source (from
    # its latest move in, if it was itself a move arrival) plus
    # the live used on the source = the TOTAL used at move time;
    # the original limit rides along too. The destination card
    # shows the lifetime usage from these. v6.2.96: a
    # key_carried record (Marzban Edit rename) counts the same.
    if prev_move_map is None:
        prev_move_map = latest_move_for_server(server_id)
    if carried_map is None:
        carried_map = key_carried_map(server_id)
    _prev_move = effective_carried(
        server_id, name, prev_move_map.get(name),
        carried_map) or {}
    _carried_total = ((_prev_move.get("carried_used_bytes") or 0)
                      + used)
    _orig_limit = ((_prev_move.get("orig_limit_bytes") or 0)
                   or limit)
    # v6.2.96: everything rides along — recorded price, the
    # original created/renewed stamps.
    _src_row = get_db().execute(
        "SELECT created_at, source, "
        "COALESCE(renewed_at, 0) AS renewed_at, "
        "COALESCE(actual_price_ks, 0) AS actual_price_ks "
        "FROM panel_keys WHERE server_id=? AND name=?",
        (server_id, name)).fetchone()
    _moved_price = int(_src_row["actual_price_ks"]) \
        if _src_row else 0
    # v6.3.00: the TRUE issue time rides along, never the
    # arrival date of an earlier move. A key created Dec 7
    # and moved Dec 12 (before v6.2.96 carried the stamp)
    # carries a Dec 12 move-row date; moving it again must
    # restore Dec 7 from the audit / first-move evidence,
    # not propagate Dec 12 (KEYS TO CHECK then read a 26d
    # term on a 31d key).
    if created_candidates is None:
        created_candidates = original_created_candidates()
    _moved_created = warnings_created(
        name,
        int(_src_row["created_at"])
        if _src_row and _src_row["created_at"] else 0,
        (_src_row["source"] if _src_row else ""),
        created_candidates,
        native=cur.get("created_at") or 0) or int(
            (_src_row["created_at"] if _src_row else 0)
            or cur.get("created_at") or time.time())
    _moved_renewed = int(_src_row["renewed_at"]) \
        if _src_row else 0
    _src_password = cur.get("password") or None
    _src_uuid = cur.get("uuid") or None
    _src_method = cur.get("method") or None
    # The target must not already hold a key with this name —
    # refuse before creating anything. v6.2.86: a cached hit
    # is re-checked LIVE (bypassing the 60s inbounds cache)
    # before refusing, so a same-name key deleted moments ago
    # cannot false-positive; the error names the target server
    # and the side(s) found there.
    # v6.3.12: only a 3X-UI -> Marzban Change renames (see
    # marzban_move_names); every other direction keeps the
    # name verbatim, exactly as before.
    reserved = reserved_target_names or set()
    target_name = name
    _display_name = ""
    tclient = tclient or make_client(target)
    if target["type"] == "xui":
        _existing = tclient.get_merged_client(name)
        if _existing:
            _existing = tclient.get_merged_client(name,
                                                  refresh=True)
        if _existing or name in reserved:
            raise _MoveError(
                target["name"] +
                " already has a key named " + name +
                " (" + "/".join(
                    (_existing.get("protocols")
                     if _existing else None)
                    or ["outline"]) + ")", 409)
        # v6.2.86 (user 2026-12-12): carry the side(s) the
        # target CAN hold — a dual key moving to an
        # Outline-only server carries Outline only (and vice
        # versa), never a refusal for the missing protocol.
        # Inbounds detected by protocol, never assumed (a
        # panel's Outline is not always id 1; some panels
        # have no Outline at all). Refuse only when NO wanted
        # side can land.
        inbounds = target_inbounds
        if inbounds is None:
            inbounds = tclient.detect_inbounds()
        carry = [p for p in protocols
                 if (inbounds.get("outline") if p == "outline"
                     else inbounds.get("vless"))]
        if not carry:
            raise _MoveError(
                target["name"] +
                " has no " +
                "/".join(protocols) +
                " inbound for this key", 400)
    else:
        if source["type"] == "xui":
            # v6.3.12: sanitize + GB segment; a name already
            # on the target takes _2, _3, ... — the Change
            # never blocks on the name. A name an earlier key
            # in the same bulk batch will land under counts as
            # taken the same way.
            target_name, _display_name = marzban_move_names(
                name, _orig_limit, expiry)
            _base_target = target_name
            _suffix = 2
            while target_name in reserved or \
                    tclient.get_user(target_name):
                target_name = "%s_%d" % (_base_target, _suffix)
                _suffix += 1
        elif name in reserved or tclient.get_user(name):
            # Marzban get_user is a live read already.
            raise _MoveError(
                target["name"] +
                " already has a key named " + name +
                " (outline)", 409)
        # Marzban carries Outline only — a dual key carries
        # its Outline side; a VLESS-only key cannot land.
        carry = [p for p in protocols if p == "outline"]
        if not carry:
            raise _MoveError(
                target["name"] +
                " has no VLESS inbound for "
                "this key", 400)
    return {
        "source": source, "target": target,
        "server_id": server_id, "target_id": target["id"],
        "name": name, "target_name": target_name,
        "display_name": _display_name, "me": me,
        "sclient": sclient, "tclient": tclient, "cur": cur,
        "protocols": protocols, "carry": carry,
        "limit": limit, "used": used, "remaining": remaining,
        "expiry": expiry, "expiry_ms": expiry_ms,
        "was_enabled": was_enabled,
        "orig_created": orig_created,
        "orig_months": orig_months,
        "credit_row": bool(_credit_row),
        "moved_issuer": _moved_issuer,
        "moved_channel": _moved_channel,
        "moved_dont_count": _moved_dont_count,
        "prev_move": _prev_move,
        "prev_carried_row": carried_map.get(name),
        "carried_total": _carried_total,
        "orig_limit": _orig_limit,
        "moved_price": _moved_price,
        "moved_created": _moved_created,
        "moved_renewed": _moved_renewed,
        "src_password": _src_password,
        "src_uuid": _src_uuid, "src_method": _src_method,
        "src_row_exists": bool(_src_row),
        "src_source": (_src_row["source"] if _src_row else ""),
        "created": False, "created_sides": [],
        "rec": None, "link": "", "links": None,
        "finalize_started": False, "finalized": False,
        "grace_cap_ok": None, "credit_moved": False,
        "sale_moved": False, "move_row_id": None,
        "moved_at": 0,
    }


def _create_move_target(plan):
    """Create + verify the plan's key on the TARGET. A failure
    rolls back whatever landed for THIS key and re-raises; the
    source is untouched either way."""
    target = plan["target"]
    tclient = plan["tclient"]
    name = plan["name"]
    target_name = plan["target_name"]
    carry = plan["carry"]
    # Create on the TARGET first; verify before touching the
    # source. v6.2.86: both sides in ONE clients/add call
    # (create_merged_client) — the old side-by-side adds
    # collided with 3X-UI email uniqueness on the second side
    # ("Email Already Exist"). A failure rolls back whatever
    # landed on the target.
    created_sides = []
    try:
        if target["type"] == "xui":
            rec, created_sides = tclient.create_merged_client(
                name, plan["remaining"], plan["expiry_ms"],
                want_outline="outline" in carry,
                want_vless="vless" in carry,
                password=plan["src_password"]
                if "outline" in carry else None,
                uuid_value=plan["src_uuid"]
                if "vless" in carry else None,
                method=plan["src_method"]
                if "outline" in carry else None)
            if not rec:
                raise PanelError("move: key not found on target "
                                 "after create")
            if not plan["was_enabled"]:
                rec = tclient.toggle_merged_client(name, False)
            rec = _annotate_intended(rec, plan["orig_limit"])
            link, links = _merged_links(tclient, rec)
        else:
            tclient.create_user(target_name, plan["remaining"],
                                plan["expiry"],
                                password=plan["src_password"])
            created_sides.append("outline")
            rec = tclient.get_user(target_name)
            if not rec:
                raise PanelError("move: key not found on target "
                                 "after create")
            if not plan["was_enabled"]:
                rec = tclient.update_user(target_name,
                                          status="disabled")
            rec = _annotate_intended(rec, plan["orig_limit"])
            link = tclient.build_link(rec)
            links = None
    except Exception:  # noqa: BLE001 - roll back, source untouched
        # v6.2.86: roll back whatever landed on the target —
        # even when create_merged_client raised AFTER its add
        # (a missing-side verify), created_sides is still
        # empty, so delete by name, not by recorded side.
        # Best effort: absent key = nothing to roll back.
        try:
            if target["type"] == "xui":
                if tclient.get_merged_client(name,
                                             refresh=True):
                    tclient.delete_merged_client(name)
            elif created_sides:
                tclient.delete_user(target_name)
        except Exception:  # noqa: BLE001 - best effort only
            pass
        raise
    plan["created"] = True
    plan["created_sides"] = created_sides
    plan["rec"] = rec
    plan["link"] = link
    plan["links"] = links
    return plan


def _delete_created_target(plan):
    """Bulk rollback: delete a target key this job created and
    verified. Raises on failure so the job error can say the
    rollback itself did not complete."""
    if not plan.get("created"):
        return
    if plan["target"]["type"] == "xui":
        if plan["tclient"].get_merged_client(plan["name"],
                                             refresh=True):
            plan["tclient"].delete_merged_client(plan["name"])
    else:
        plan["tclient"].delete_user(plan["target_name"])
    plan["created"] = False


def _finalize_move(plan, invalidate=True):
    """Finalize ONE verified target key: 24h grace on the source
    (20GB cap), grace/target records, credit row, move record,
    same-day sale re-attribution, audit. Returns the single-move
    response payload. Bulk passes invalidate=False and clears
    the caches once after the whole batch (same end state)."""
    source = plan["source"]
    target = plan["target"]
    server_id = plan["server_id"]
    target_id = plan["target_id"]
    name = plan["name"]
    target_name = plan["target_name"]
    _display_name = plan["display_name"]
    me = plan["me"]
    sclient = plan["sclient"]
    cur = plan["cur"]
    carry = plan["carry"]
    rec = plan["rec"]
    link = plan["link"]
    links = plan["links"]
    remaining = plan["remaining"]
    _prev_move = plan["prev_move"]
    _carried_total = plan["carried_total"]
    _orig_limit = plan["orig_limit"]
    _moved_created = plan["moved_created"]
    _moved_issuer = plan["moved_issuer"]
    _moved_channel = plan["moved_channel"]
    _moved_dont_count = plan["moved_dont_count"]
    _moved_price = plan["moved_price"]
    _moved_renewed = plan["moved_renewed"]
    orig_created = plan["orig_created"]
    orig_months = plan["orig_months"]
    plan["finalize_started"] = True
    # v6.2.96: target verified — the OLD key stays on the source
    # for exactly 24h. Its panel row flips to source='moved_grace'
    # (issuer/channel/price/dates kept, so the card still buckets
    # to its owner; every sales path skips it), a moved_grace row
    # records delete_at = moved_at + 86400 with the key's
    # fingerprint, and the opportunistic cleanup deletes it then.
    _moved_at = int(time.time())
    plan["moved_at"] = _moved_at
    _delete_at = grace_delete_at(_moved_at)
    # Cap the OLD grace key at lifetime used + 20 GB (see
    # grace_cap_plan) while it stays usable for its 24h. The
    # target key above already holds the full remaining GB.
    # Best-effort with audit: the move itself has succeeded, so a
    # cap failure never fails the response — it is logged and
    # reported in the payload instead.
    _grace_carried_before = int(
        (_prev_move or {}).get("carried_used_bytes") or 0)
    _grace_intended, _grace_backend = grace_cap_plan(
        _carried_total, _grace_carried_before)
    _grace_cap_ok = True
    try:
        if source["type"] == "xui":
            sclient.set_gb_merged_client(name, _grace_backend)
        else:
            sclient.set_gb_user(name, _grace_backend)
    except Exception as exc:  # noqa: BLE001 - audit + report
        _grace_cap_ok = False
        _audit("key_moved_grace_cap_failed",
               "Moved old key %s on %s: 20GB grace cap failed: %s"
               % (name, source["name"], str(exc)[:200]),
               target=name, server_id=server_id, username="panel")
    plan["grace_cap_ok"] = _grace_cap_ok
    if _grace_cap_ok:
        # Display follows the cap: lifetime used /
        # (lifetime used at move + 20.0 GB).
        record_key_carried(server_id, name, _grace_carried_before,
                           _grace_intended)
    db = get_db()
    _grace_row = db.execute(
        "SELECT 1 FROM panel_keys WHERE server_id=? AND name=?",
        (server_id, name)).fetchone()
    if _grace_row:
        db.execute(
            "UPDATE panel_keys SET source='moved_grace' "
            "WHERE server_id=? AND name=?", (server_id, name))
    else:
        db.execute(
            "INSERT INTO panel_keys(server_id, name, created_at, "
            "source, issuer, channel, dont_count, actual_price_ks, "
            "renewed_at) VALUES(?, ?, ?, 'moved_grace', ?, ?, ?, "
            "?, ?)",
            (server_id, name, _moved_created, _moved_issuer,
             _moved_channel, 1 if _moved_dont_count else 0,
             _moved_price, _moved_renewed))
    db.execute(
        "INSERT INTO moved_grace(key_name, from_server_id, "
        "to_server_id, from_country, to_country, from_server_name, "
        "to_server_name, moved_at, delete_at, grace_done, "
        "key_fingerprint) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
        (name, server_id, target_id,
         source.get("country") or "", target.get("country") or "",
         source.get("name") or "", target.get("name") or "",
         _moved_at, _delete_at,
         grace_fingerprint(plan["src_password"],
                           plan["src_uuid"])))
    db.commit()
    # The target row carries EVERYTHING: issuer, channel,
    # Don't-count, recorded price, original created/renewed
    # stamps. source='move' — never a sale, on either server.
    note_key_created(target_id, target_name,
                     created_at=_moved_created,
                     source="move", issuer=_moved_issuer,
                     channel=_moved_channel,
                     dont_count=_moved_dont_count,
                     actual_price_ks=_moved_price,
                     renewed_at=_moved_renewed,
                     display_name=(_display_name
                                   if _display_name != target_name
                                   else ""))
    # v6.2.96 (item 11): a credit key's debt row MOVES to the
    # target — CREDIT shows the target, Paid books there.
    if plan["credit_row"]:
        move_credit_row(db, server_id, target_id, name,
                        new_name=target_name)
        plan["credit_moved"] = True
    _proto = ("both" if len(carry) > 1 else carry[0]) if carry \
        else (cur.get("protocol") or "outline")
    # v6.3.00: orig_created_at records the true issue time even
    # on a second move (months stays None there, so the sale
    # re-add — which requires both — never double-counts).
    note_move(name, source, target, me,
              orig_created or _moved_created, orig_months,
              _carried_total, _orig_limit, proto=_proto,
              target_name=(target_name
                           if target_name != name else ""))
    _mr = db.execute(
        "SELECT MAX(id) FROM panel_moves WHERE key_name=? "
        "AND from_server_id=? AND to_server_id=?",
        (name, server_id, target_id)).fetchone()
    plan["move_row_id"] = _mr[0] if _mr else None
    # v6.2.96 (item 7): bought + changed the SAME day — today's
    # staged sale moves under the TARGET server/country. A later
    # change leaves the original sale exactly where it was.
    if orig_created and move_sale_server_id(
            orig_created, _moved_at, server_id,
            target_id) == target_id:
        try:
            db.execute(
                "UPDATE sold_stage SET server_id=?, country=?, "
                "server_name=? WHERE sale_date=? AND server_id=? "
                "AND name=?",
                (target_id, target.get("country") or "",
                 target["name"], today_mm_date().isoformat(),
                 server_id, name))
            db.execute(
                "UPDATE extension_sales SET server_id=? "
                "WHERE sale_date=? AND server_id=? AND name=?",
                (target_id, today_mm_date().isoformat(),
                 server_id, name))
            db.commit()
            plan["sale_moved"] = True
        except sqlite3.Error:
            pass
    _audit("key_moved", "Key %s moved %s -> %s" % (name, source["name"], target["name"]), target=name, server_id=target_id, username=me)
    if invalidate:
        HEALTH_CACHE.pop(server_id, None)
        HEALTH_CACHE.pop(target_id, None)
        invalidate_overview()
    plan["finalized"] = True
    resp = {"ok": True, "name": target_name, "link": link,
            "display_name": _display_name or target_name,
            "expiry": rec.get("expiry") or 0,
            "limit": remaining,
            "remaining_h": fmt_gb(remaining) if remaining else "∞",
            "from_server": {"id": source["id"], "name": source["name"],
                            "country": source.get("country") or ""},
            "to_server": {"id": target["id"], "name": target["name"],
                          "country": target.get("country") or ""},
            "from_country": (source.get("country") or "").upper(),
            "to_country": (target.get("country") or "").upper(),
            "moved_by": me,
            "moved_at": _moved_at,
            "grace_delete_at": _delete_at,
            "moved_old": {"to_server_id": target_id,
                          "to_country":
                              (target.get("country") or "").upper(),
                          "from_server_name": source.get("name"),
                          "to_server_name": target.get("name"),
                          "delete_at": _delete_at,
                          "moved_at": _moved_at},
            "grace_limit_bytes": _grace_intended,
            "grace_backend_limit_bytes": _grace_backend,
            "grace_cap_ok": _grace_cap_ok,
            "created_at": _moved_created}
    if links:
        resp["links"] = links
    if target["type"] == "xui":
        resp["protocol"] = rec.get("protocol", "outline")
    return resp


def _undo_finalized_move(plan):
    """Bulk rollback of a key whose finalize already ran (or
    partly ran): delete the created target key, restore the
    source grace cap + panel row, drop the grace/move/target
    records, move credit + same-day sale back. Best effort per
    step; returns a list of step errors ([] = fully undone).
    The key_moved audit row stays (history) and a rollback
    audit row is added."""
    errors = []
    name = plan["name"]
    server_id = plan["server_id"]
    target_id = plan["target_id"]
    try:
        _delete_created_target(plan)
    except Exception as exc:  # noqa: BLE001
        errors.append("target delete: %s" % str(exc)[:150])
    if plan.get("grace_cap_ok"):
        try:
            if plan["source"]["type"] == "xui":
                plan["sclient"].set_gb_merged_client(
                    name, plan["limit"])
            else:
                plan["sclient"].set_gb_user(name, plan["limit"])
        except Exception as exc:  # noqa: BLE001
            errors.append("grace cap restore: %s"
                          % str(exc)[:150])
        try:
            _prev = plan.get("prev_carried_row")
            if _prev:
                record_key_carried(
                    server_id, name,
                    _prev.get("carried_used_bytes") or 0,
                    _prev.get("orig_limit_bytes") or 0)
            else:
                db = get_db()
                db.execute(
                    "DELETE FROM key_carried WHERE server_id=? "
                    "AND name=?", (server_id, name))
                db.commit()
        except Exception as exc:  # noqa: BLE001
            errors.append("carried restore: %s" % str(exc)[:150])
    try:
        db = get_db()
        if plan.get("credit_moved"):
            move_credit_row(db, target_id, server_id,
                            plan["target_name"], new_name=name)
        if plan.get("sale_moved"):
            db.execute(
                "UPDATE sold_stage SET server_id=?, country=?, "
                "server_name=? WHERE sale_date=? AND server_id=? "
                "AND name=?",
                (server_id, plan["source"].get("country") or "",
                 plan["source"]["name"],
                 today_mm_date().isoformat(), target_id, name))
            db.execute(
                "UPDATE extension_sales SET server_id=? "
                "WHERE sale_date=? AND server_id=? AND name=?",
                (server_id, today_mm_date().isoformat(),
                 target_id, name))
        db.execute(
            "DELETE FROM panel_keys WHERE server_id=? AND name=?",
            (target_id, plan["target_name"]))
        if plan.get("src_row_exists"):
            db.execute(
                "UPDATE panel_keys SET source=? WHERE server_id=? "
                "AND name=?",
                (plan.get("src_source") or "add", server_id, name))
        else:
            db.execute(
                "DELETE FROM panel_keys WHERE server_id=? "
                "AND name=?", (server_id, name))
        db.execute(
            "DELETE FROM moved_grace WHERE key_name=? "
            "AND from_server_id=? AND to_server_id=? "
            "AND moved_at=?",
            (name, server_id, target_id, plan.get("moved_at") or 0))
        if plan.get("move_row_id"):
            db.execute("DELETE FROM panel_moves WHERE id=?",
                       (plan["move_row_id"],))
        db.commit()
    except Exception as exc:  # noqa: BLE001
        errors.append("records restore: %s" % str(exc)[:150])
    _audit("key_moved_bulk_rollback",
           "Bulk move rolled back: %s %s -> %s%s"
           % (name, plan["source"]["name"], plan["target"]["name"],
              ("; errors: " + "; ".join(errors)) if errors else ""),
           target=name, server_id=target_id, username=plan["me"])
    plan["finalized"] = False
    plan["finalize_started"] = False
    return errors


@app.route("/api/server/<int:server_id>/clients/<path:name>/move",
           methods=["POST"])
@key_api_auth
def api_move_key(server_id, name):
    """Change Server: move a key to another server the caller owns.
    v6.2.96: the target key is created with the SAME name, SAME
    expiry, REMAINING GB (limit − used) and the SAME password /
    VLESS UUID — only the domain differs. Everything rides along:
    issuer, TG/VB channel, price, dates, Don't-count, credit debt.
    The OLD key stays on the source for exactly 24h (moved_grace;
    the card shows Moved + Online/Offline + Show/Hide only), then
    the opportunistic cleanup deletes it. A move is NOT a sale:
    the target row is source='move', the grace row source=
    'moved_grace', and neither stages; bought + changed the same
    day, the sale counts that day under the TARGET server, a
    later change leaves the original sale untouched. Order
    matters: the target is created and verified FIRST; a failed
    create leaves the source UNTOUCHED (target rolled back)."""
    source, err = _key_action_server(server_id)
    if err:
        return err
    _maybe_cleanup_moved_grace_async()  # v6.2.96 grace expiry
    data = request.get_json(force=True, silent=True) or {}
    try:
        target_id = int(data.get("target_server_id") or 0)
    except (TypeError, ValueError):
        target_id = 0
    if not target_id:
        return jsonify({"ok": False,
                        "error": "target_server_id is required"}), 400
    if target_id == server_id:
        return jsonify({"ok": False,
                        "error": "target is the current server"}), 400
    target, terr = _owned_server(target_id)
    if terr:
        return terr
    # v6.2.24 (item 1): a move stays inside ONE owner's servers —
    # the picker filters the same way, but the backend enforces it
    # (a reseller can never move a key onto another owner's server,
    # even by hand-crafting the request).
    if source.get("owner") != target.get("owner"):
        return jsonify({"ok": False,
                        "error": "target is another owner's server"}), 403
    # v6.3.33: never race a running bulk job on either server.
    if _active_bulk_move_conflict(server_id, target_id):
        return jsonify({"ok": False,
                        "error": "bulk move in progress on this "
                                 "server"}), 409
    me = current_user()["username"]
    try:
        plan = _prepare_move(source, target, name, me)
        _create_move_target(plan)
    except _MoveError as exc:
        return jsonify({"ok": False, "error": exc.message}), \
            exc.status
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    resp = _finalize_move(plan)
    return jsonify(resp)


# ---------------------------------------------------------------- v6.3.33 bulk job state + endpoints
def _bulk_jobs_table(db):
    _ensure_v6333_tables(db)


def _bulk_job_public(row):
    try:
        moved_keys = json.loads(row["moved_names_json"] or "[]")
    except (TypeError, ValueError):
        moved_keys = []
    return {"ok": True, "job_id": row["id"],
            "status": row["status"], "phase": row["phase"],
            "done": row["done"], "total": row["total"],
            "error": row["error"] or "",
            "moved": row["moved"],
            "moved_names": [m.get("name") for m in moved_keys
                            if isinstance(m, dict)],
            "moved_keys": moved_keys,
            "source_server_id": row["source_server_id"],
            "target_server_id": row["target_server_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"]}


def _bulk_job_mark_stale(db, row):
    """A queued/running job with no progress for
    BULK_MOVE_STALE_SECS lost its worker (restart/crash) — mark
    it failed so it stops blocking moves. Target keys it may
    have created before dying cannot be rolled back from here
    (plans/passwords are never stored); the error says so."""
    if row["status"] not in ("queued", "running"):
        return row
    if int(time.time()) - int(row["updated_at"] or 0) \
            <= BULK_MOVE_STALE_SECS:
        return row
    err = ("bulk move interrupted (worker stopped); no keys "
           "were finalized by this job after its last progress "
           "— check the target server for created keys")
    db.execute(
        "UPDATE bulk_move_jobs SET status='failed', error=?, "
        "updated_at=? WHERE id=? AND status IN ('queued', "
        "'running')", (err, int(time.time()), row["id"]))
    db.commit()
    return db.execute(
        "SELECT * FROM bulk_move_jobs WHERE id=?",
        (row["id"],)).fetchone()


def _active_bulk_move_conflict(server_id, target_id):
    """True when a live bulk job already involves either server
    (bulk vs bulk and single vs bulk must never interleave on
    the same source/target — target-name and grace races)."""
    db = get_db()
    _bulk_jobs_table(db)
    rows = db.execute(
        "SELECT * FROM bulk_move_jobs WHERE status IN "
        "('queued', 'running') AND (source_server_id IN (?, ?) "
        "OR target_server_id IN (?, ?))",
        (server_id, target_id, server_id, target_id)).fetchall()
    for row in rows:
        if _bulk_job_mark_stale(db, row)["status"] in \
                ("queued", "running"):
            return True
    return False


def _bulk_job_update(job_id, **fields):
    fields["updated_at"] = int(time.time())
    cols = ", ".join("%s=?" % k for k in fields)
    db = get_db()
    db.execute("UPDATE bulk_move_jobs SET %s WHERE id=?" % cols,
               tuple(fields.values()) + (job_id,))
    db.commit()


def _run_bulk_move_job(job_id):
    """Background thread body: preflight ALL -> create+verify ALL
    -> finalize ALL. Sequential remote calls on purpose (3X-UI
    whole-inbound writes must not race each other); progress is
    written to the DB after every key."""
    with app.app_context():
        phase = "preflight"
        current_name = ""
        plans = []
        finalized = []
        phase_done = 0
        moved_keys = []
        total = 0
        me = ""
        source_id = target_id = None
        try:
            db = get_db()
            _bulk_jobs_table(db)
            row = db.execute(
                "SELECT * FROM bulk_move_jobs WHERE id=?",
                (job_id,)).fetchone()
            if not row:
                return
            me = row["username"]
            source_id = row["source_server_id"]
            target_id = row["target_server_id"]
            names = json.loads(row["names_json"] or "[]")
            total = len(names)
            source = get_server(source_id)
            target = get_server(target_id)
            if not source or not target:
                raise _MoveError("server not found", 404)
            if source.get("owner") != target.get("owner"):
                raise _MoveError(
                    "target is another owner's server", 403)
            _bulk_job_update(job_id, status="running",
                             phase="preflight", done=0, moved=0,
                             error="")
            sclient = make_client(source)
            tclient = make_client(target)
            inbounds = tclient.detect_inbounds() \
                if target["type"] == "xui" else None
            candidates = original_created_candidates()
            prev_move_map = latest_move_for_server(source_id)
            carried_map = key_carried_map(source_id)
            reserved = set()
            for name in names:
                current_name = name
                plan = _prepare_move(
                    source, target, name, me, sclient=sclient,
                    tclient=tclient,
                    reserved_target_names=reserved,
                    created_candidates=candidates,
                    prev_move_map=prev_move_map,
                    carried_map=carried_map,
                    target_inbounds=inbounds)
                reserved.add(plan["target_name"])
                plans.append(plan)
                phase_done = len(plans)
                _bulk_job_update(job_id, phase="preflight",
                                 done=len(plans))
            phase = "create"
            phase_done = 0
            _bulk_job_update(job_id, phase="create", done=0)
            created = 0
            for plan in plans:
                current_name = plan["name"]
                _create_move_target(plan)
                created += 1
                phase_done = created
                _bulk_job_update(job_id, phase="create",
                                 done=created)
            phase = "finalize"
            phase_done = 0
            _bulk_job_update(job_id, phase="finalize", done=0,
                             moved=0)
            for plan in plans:
                current_name = plan["name"]
                _finalize_move(plan, invalidate=False)
                finalized.append(plan)
                phase_done = len(finalized)
                moved_keys.append(
                    {"name": plan["name"],
                     "target_name": plan["target_name"]})
                _bulk_job_update(
                    job_id, phase="finalize",
                    done=len(finalized), moved=len(finalized),
                    moved_names_json=json.dumps(moved_keys))
            HEALTH_CACHE.pop(source_id, None)
            HEALTH_CACHE.pop(target_id, None)
            invalidate_overview()
            _audit("keys_moved_bulk",
                   "Bulk moved %d keys %s -> %s"
                   % (total, source["name"], target["name"]),
                   target="", server_id=target_id, username=me)
            _bulk_job_update(job_id, status="done", phase="done",
                             done=total, moved=total, error="")
        except Exception as exc:  # noqa: BLE001 - job records it
            message = exc.message if isinstance(exc, _MoveError) \
                else str(exc)[:300]
            if current_name:
                message = "%s: %s" % (current_name, message)
            rollback_errors = []
            # All-or-nothing: undo in reverse. Finalized keys get
            # the full undo; created-but-not-finalized keys only
            # lose their target key (source was never touched).
            for plan in reversed(plans):
                try:
                    if plan.get("finalize_started"):
                        rollback_errors.extend(
                            "%s: %s" % (plan["name"], e)
                            for e in _undo_finalized_move(plan))
                    elif plan.get("created"):
                        _delete_created_target(plan)
                except Exception as rb_exc:  # noqa: BLE001
                    rollback_errors.append(
                        "%s: %s" % (plan["name"],
                                    str(rb_exc)[:150]))
            moved_left = len([p for p in finalized
                              if p.get("finalized")])
            if rollback_errors:
                message += ("; rollback incomplete: "
                            + "; ".join(rollback_errors)[:400])
            try:
                HEALTH_CACHE.pop(source_id, None)
                HEALTH_CACHE.pop(target_id, None)
                invalidate_overview()
            except Exception:  # noqa: BLE001
                pass
            _audit("keys_moved_bulk_failed",
                   "Bulk move failed in %s: %s" % (phase, message),
                   target=current_name, server_id=target_id,
                   username=me or "panel")
            try:
                _bulk_job_update(
                    job_id, status="failed", phase=phase,
                    done=phase_done,
                    moved=moved_left, error=message[:800],
                    moved_names_json=json.dumps(
                        [{"name": p["name"],
                          "target_name": p["target_name"]}
                         for p in finalized
                         if p.get("finalized")]))
            except Exception:  # noqa: BLE001
                pass


@app.route("/api/server/<int:server_id>/bulk-move-key",
           methods=["POST"])
@key_api_auth
def api_bulk_move_key(server_id):
    """v6.3.33 Bulk Change: POST {target_server_id, names:[..]}
    (1..100 names) starts the all-or-nothing background job and
    answers 202 {ok, job_id, status, phase, done, total, error,
    moved, source_server_id, target_server_id}. Owner checks are
    the single move's: caller owns source+target, both servers
    share one owner. Poll GET /api/bulk-move-job/<job_id>."""
    source, err = _key_action_server(server_id)
    if err:
        return err
    _maybe_cleanup_moved_grace_async()
    data = request.get_json(force=True, silent=True) or {}
    try:
        target_id = int(data.get("target_server_id") or 0)
    except (TypeError, ValueError):
        target_id = 0
    if not target_id:
        return jsonify({"ok": False,
                        "error": "target_server_id is required"}), 400
    if target_id == server_id:
        return jsonify({"ok": False,
                        "error": "target is the current server"}), 400
    names = data.get("names")
    if not isinstance(names, list) or not names:
        return jsonify({"ok": False,
                        "error": "names is required"}), 400
    if len(names) > BULK_MOVE_MAX:
        return jsonify({"ok": False,
                        "error": "at most %d keys per bulk move"
                                 % BULK_MOVE_MAX}), 400
    if any(not isinstance(n, str) or not n.strip()
           for n in names):
        return jsonify({"ok": False,
                        "error": "names must be non-empty "
                                 "strings"}), 400
    if len(set(names)) != len(names):
        return jsonify({"ok": False,
                        "error": "duplicate names in bulk move"}), 400
    target, terr = _owned_server(target_id)
    if terr:
        return terr
    if source.get("owner") != target.get("owner"):
        return jsonify({"ok": False,
                        "error": "target is another owner's server"}), 403
    if _active_bulk_move_conflict(server_id, target_id):
        return jsonify({"ok": False,
                        "error": "bulk move in progress on this "
                                 "server"}), 409
    me = current_user()["username"]
    job_id = secrets.token_hex(16)
    now = int(time.time())
    db = get_db()
    _bulk_jobs_table(db)
    db.execute(
        "INSERT INTO bulk_move_jobs(id, username, "
        "source_server_id, target_server_id, names_json, total, "
        "done, moved, status, phase, error, moved_names_json, "
        "created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, 0, 0, "
        "'queued', 'queued', '', '[]', ?, ?)",
        (job_id, me, server_id, target_id, json.dumps(names),
         len(names), now, now))
    db.commit()
    try:
        threading.Thread(target=_run_bulk_move_job,
                         args=(job_id,), daemon=True,
                         name="bulk-move-%s" % job_id[:8]).start()
    except Exception as exc:  # noqa: BLE001
        _bulk_job_update(job_id, status="failed", phase="queued",
                         error=str(exc)[:300])
        return jsonify({"ok": False,
                        "error": "could not start bulk move"}), 502
    return jsonify({"ok": True, "job_id": job_id,
                    "status": "queued", "phase": "queued",
                    "done": 0, "total": len(names), "error": "",
                    "moved": 0,
                    "source_server_id": server_id,
                    "target_server_id": target_id}), 202


@app.route("/api/bulk-move-job/<job_id>")
@key_api_auth
def api_bulk_move_job(job_id):
    """v6.3.33 bulk progress: {ok, job_id, status
    (queued|running|done|failed), phase
    (queued|preflight|create|finalize|done, or the failing
    phase), done (keys completed in the current phase), total,
    error, moved (finalized keys), moved_names, moved_keys,
    source_server_id, target_server_id, created_at,
    updated_at}. The job's owner (or the admin) only."""
    db = get_db()
    _bulk_jobs_table(db)
    row = db.execute(
        "SELECT * FROM bulk_move_jobs WHERE id=?",
        (job_id,)).fetchone()
    if not row:
        return jsonify({"ok": False,
                        "error": "job not found"}), 404
    u = current_user()
    if u["role"] != "admin" and row["username"] != u["username"]:
        return jsonify({"ok": False,
                        "error": "not your job"}), 403
    row = _bulk_job_mark_stale(db, row)
    return jsonify(_bulk_job_public(row))


@app.route("/api/moves")
@key_api_auth
def api_moves():
    """Moved-keys list for the cyan MOVED KEYS bars (item 4).
    ?date=YYYY-MM-DD (default today, Yangon). The caller's own
    moves ride `moves` + `moves_history` (a reseller sees ONLY
    their own — moved_by == username); the admin additionally gets
    `total_moves` (every owner, for the TOTAL bar) and
    `moves_by_owner` (one bucket per owner, for the channel bars).
    Counts stay SEPARATE from sold totals — this endpoint reads
    only panel_moves, never panel_keys 'add' rows, and no sold
    path reads panel_moves as sales."""
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    u = current_user()
    today = today_mm_date()
    raw_date = (request.args.get("date") or "").strip()
    try:
        day = (datetime.strptime(raw_date, "%Y-%m-%d").date()
               if raw_date else today)
    except ValueError:
        return jsonify({"ok": False,
                        "error": "date must be YYYY-MM-DD"}), 400
    if day > today:
        day = today
    display_names = {r["username"]: (r["display_name"] or r["username"])
                     for r in get_db().execute(
                         "SELECT username, display_name FROM users"
                         ).fetchall()}
    db = get_db()
    if u["role"] == "admin":
        rows = [dict(r) for r in db.execute(
            "SELECT * FROM panel_moves ORDER BY moved_at DESC, id DESC"
            ).fetchall()]
    else:
        rows = [dict(r) for r in db.execute(
            "SELECT * FROM panel_moves WHERE moved_by=? "
            "ORDER BY moved_at DESC, id DESC", (u["username"],)).fetchall()]
    # v6.2.23 (item 1): panel_moves is kept forever, but a key deleted
    # from its target server must stop counting — the Saw key (moved
    # 2026-12-01 08:59 KHP-PRE1S → KHP-PRE3S, then deleted) kept
    # showing TOTAL MOVED KEYS = 1 because nothing checked it still
    # existed. Filter to moves whose key still has a live panel_keys
    # row on its target server (DB-only, no panel calls; the overview
    # scan prunes panel_keys rows for keys no longer live, and the
    # move flow itself writes the target's panel_keys row with
    # source='move', so a live moved key always passes). The
    # panel_moves rows stay — they carry the original sale's
    # attribution (see _move_sale_attribution). Every payload below
    # derives from `own`, so this one filter covers the day list,
    # the 30-day history, the TOTAL bar and the per-owner buckets.
    live = {(r["server_id"], r["name"]) for r in db.execute(
        "SELECT server_id, name FROM panel_keys").fetchall()}
    rows = [r for r in rows
            if (r["to_server_id"], r["key_name"]) in live]
    server_names = {r["id"]: r["name"] for r in db.execute(
        "SELECT id, name FROM servers").fetchall()}
    own = [_move_row_public(r, display_names, server_names)
           for r in rows]
    payload = {"ok": True, "date": day.isoformat(),
               "moves": _moves_day_payload(
                   [m for m in own if m["date"] == day.isoformat()], day),
               "moves_history": _moves_history_payload(own, today)}
    if u["role"] == "admin":
        # TOTAL bar: every owner's moves, same day navigation
        # (for the admin, `own` already IS every move).
        total_rows = own
        payload["total_moves"] = _moves_day_payload(
            [m for m in total_rows if m["date"] == day.isoformat()], day)
        payload["total_moves_history"] = _moves_history_payload(
            total_rows, today)
        # One bucket per owner (moved_by), for the channel bars.
        by_owner = {}
        for owner in sorted({m["moved_by"] for m in total_rows}):
            orows = [m for m in total_rows if m["moved_by"] == owner]
            by_owner[owner] = {
                "moves": _moves_day_payload(
                    [m for m in orows
                     if m["date"] == day.isoformat()], day),
                "moves_history": _moves_history_payload(orows, today)}
        payload["moves_by_owner"] = by_owner
    return jsonify(payload)


@app.route("/api/moved-keys")
@key_api_auth
def api_moved_keys():
    """v6.2.97 (item 12): one day's moved keys for the MOVED KEYS
    list tap. GET /api/moved-keys?day=YYYY-MM-DD (Yangon day,
    default today; ?date= accepted as an alias) ->
    {ok, day, keys: [{name, from_server, to_server, moved_at,
    server_id, to_server_id, from_server_id, from_country,
    to_country, old_deleted_at, proto, moved_by}]} newest first.
    Same source and scoping
    as /api/moves (panel_moves, moved_by == caller, admin all,
    keys deleted from their target filtered out) so the list and
    the 30-day counts always agree. from/to are the exact server
    display names recorded at move time (falling back to the
    current server row's name, else null — the frontend shows
    '-'); proto is recorded on new moves, null on old ones.
    Supports ?as=sbh04 for www93 (item 11)."""
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    u = current_user()
    raw_day = (request.args.get("day")
               or request.args.get("date") or "").strip()
    try:
        day = (datetime.strptime(raw_day, "%Y-%m-%d").date()
               if raw_day else today_mm_date())
    except ValueError:
        return jsonify({"ok": False,
                        "error": "day must be YYYY-MM-DD"}), 400
    db = get_db()
    if u["role"] == "admin":
        rows = [dict(r) for r in db.execute(
            "SELECT * FROM panel_moves ORDER BY moved_at DESC, "
            "id DESC").fetchall()]
    else:
        rows = [dict(r) for r in db.execute(
            "SELECT * FROM panel_moves WHERE moved_by=? "
            "ORDER BY moved_at DESC, id DESC",
            (u["username"],)).fetchall()]
    live = {(r["server_id"], r["name"]) for r in db.execute(
        "SELECT server_id, name FROM panel_keys").fetchall()}
    server_names = {r["id"]: r["name"] for r in db.execute(
        "SELECT id, name FROM servers").fetchall()}
    owner = (request.args.get("owner") or "").strip()
    keys = []
    for r in rows:
        if owner and owner != "total" and r.get("moved_by") != owner:
            continue
        if (r["to_server_id"], r["key_name"]) not in live:
            continue
        if datetime.fromtimestamp(
                r["moved_at"], MM).date() != day:
            continue
        keys.append({
            "name": r["key_name"],
            "from_server": (r.get("from_server_name")
                            or server_names.get(r["from_server_id"])
                            or None),
            "to_server": (r.get("to_server_name")
                          or server_names.get(r["to_server_id"])
                          or None),
            "moved_at": int(r["moved_at"]),
            "server_id": r["to_server_id"],
            "to_server_id": r["to_server_id"],
            "from_server_id": r.get("from_server_id"),
            "from_country": (r.get("from_country") or "").upper(),
            "to_country": (r.get("to_country") or "").upper(),
            "old_deleted_at": (int(r["old_deleted_at"])
                               if r.get("old_deleted_at") else None),
            "proto": r.get("proto") or None,
            "moved_by": r.get("moved_by"),
        })
    return jsonify({"ok": True, "day": day.isoformat(),
                    "keys": keys})


# ---------------------------------------------------------------- v6.2.49 (item 4): credit keys
# v6.2.87: orphan credit records. A credit key deleted OUTSIDE the
# panel (native 3X-UI / Marzban — WWW's DawYeYeCho2, 2026-12-10)
# left its panel_credits row behind forever: the debt showed in the
# CREDIT list, Paid refused (409, key gone), and no dismiss path
# existed. Two fixes: POST /api/credits/dismiss (✕ on the row) and
# reconcile_orphan_credits() in the overview scan (auto-clear when
# a SUCCESSFUL backend scan proves the key is gone). The grace
# window keeps a just-issued credit safe from a scan whose backend
# list was fetched (or 60s-cached) before the key was created.
CREDIT_RECONCILE_GRACE = 180


def reconcile_orphan_credits(live_by_backend, now=None):
    """v6.2.87: drop panel_credits rows whose key is absent from a
    successfully scanned backend's live client list. live_by_backend
    maps backend_key -> {live names} for backends that ANSWERED
    only — a down/failed backend is absent from the map, so its
    credits are never touched. Shared backends reconcile by
    backend, not entry: a credit row on any entry of the backend
    clears when the key is gone from that backend (a moved credit's
    stale source row clears the same way; its destination row sits
    on another backend and is untouched). Rows younger than
    CREDIT_RECONCILE_GRACE are kept (scan/cache race). The
    panel_keys row is left alone — source='credit' keeps the name
    out of sales forever. Returns the removed rows."""
    now = int(now or time.time())
    if not live_by_backend:
        return []
    db = get_db()
    entries = {}
    for r in db.execute(
            "SELECT id, type, base_url, panel_path FROM servers"):
        entries[r["id"]] = backend_key(dict(r))
    removed = []
    for r in db.execute("SELECT * FROM panel_credits").fetchall():
        bk = entries.get(r["server_id"])
        if bk is None or bk not in live_by_backend:
            continue
        if r["name"] in live_by_backend[bk]:
            continue
        if int(r["created_at"] or 0) > now - CREDIT_RECONCILE_GRACE:
            continue
        removed.append(dict(r))
    for r in removed:
        db.execute(
            "DELETE FROM panel_credits WHERE server_id=? AND name=?",
            (r["server_id"], r["name"]))
    if removed:
        db.commit()
    for r in removed:
        _audit("credit_dismissed",
               "Credit key %s auto-cleared — key no longer on the "
               "server (deleted outside the panel); %s Ks no "
               "longer owed" % (r["name"], r["price_ks"]),
               target=r["name"], server_id=r["server_id"],
               username="panel")
    return removed


@app.route("/api/credits")
@key_api_auth
def api_credits():
    """Pending credit keys: keys this panel created on credit that
    the customer has not paid for yet. A reseller sees ONLY their
    own; the admin sees all. Each row carries the amount owed (the
    actual price when one was recorded, else the preset price at
    issue), the issue date and the days waiting — the CREDIT bar and
    its list read this, NOT the sold totals (a credit key is not a
    sale until it is paid)."""
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    u = current_user()
    today = today_mm_date()
    db = get_db()
    if u["role"] == "admin":
        rows = db.execute(
            "SELECT * FROM panel_credits ORDER BY created_at DESC"
            ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM panel_credits WHERE owner=? "
            "ORDER BY created_at DESC", (u["username"],)).fetchall()
    servers = {r["id"]: r for r in db.execute(
        "SELECT id, name, country, type, base_url, panel_path, "
        "owner FROM servers").fetchall()}
    out = []
    total_owed = 0
    for r in rows:
        srv = servers.get(r["server_id"])
        created_date = datetime.fromtimestamp(
            r["created_at"], MM).date()
        out.append({
            "server_id": r["server_id"],
            "server_name": srv["name"] if srv is not None else "",
            "country": srv["country"] if srv is not None else "",
            "name": r["name"],
            "owner": r["owner"],
            "months": r["months"],
            "gb": r["gb"],
            "price_ks": r["price_ks"],
            "protocol": r["protocol"] or "outline",
            # v6.2.98: issued date+time as epoch seconds
            # (panel_credits.created_at has always stored the
            # full epoch, not just the date).
            "created_at": int(r["created_at"] or 0),
            "created_date": created_date.isoformat(),
            "days_waiting": max(0, (today - created_date).days),
            "created_by": r["created_by"] or ""})
    # v6.2.80: a moved credit can leave a stale duplicate row on
    # the moved-from entry — one debt per (name, owner), keeping
    # the latest move destination's row, and count/money follow
    # the deduped list.
    _pairs = []
    for _row in out:
        _srv = servers.get(_row["server_id"])
        if _srv is not None:
            _pairs.append((dict(_srv), _row))
    _deduped = _dedupe_backend_rows(_pairs, u["username"]) \
        if len(_pairs) == len(out) else out
    _seen_credit = set()
    out = []
    for _row in _deduped:
        _ck = (_row["name"], _row["owner"])
        if _ck in _seen_credit:
            continue
        _seen_credit.add(_ck)
        out.append(_row)
    total_owed = sum(r["price_ks"] or 0 for r in out)
    return jsonify({"ok": True, "credits": out,
                    "count": len(out), "total_owed": total_owed})


@app.route("/api/credits/paid", methods=["POST"])
@key_api_auth
def api_credits_paid():
    """Mark a credit key PAID: the sale lands in TODAY's (the
    payment day's) sales, not the issue day's. The panel_keys row
    flips from source='credit' to source='add' with created_at=now,
    so the next overview scan stages it as a sale dated today —
    the same mechanism as a fresh Add Key, with months bucketed
    from payment day to expiry (a 1M key paid a few days late still
    buckets 1M: months_for_duration rounds days/30 half-up, with a
    floor of 1). The panel_credits row is deleted, so the CREDIT
    bar drops by one and the amount stops being owed. A reseller
    can only mark their own credits paid; the admin can mark any.
    If the key no longer exists (deleted before payment), the sale
    cannot be staged — the request fails; the entry is cleared by
    the ✕ dismiss button or the scan's auto-reconcile (v6.2.87). v6.2.67 (item 2): the paid flip
    passes issuer=row["owner"] to note_key_created — the credit
    record KNOWS the owner, so even a key whose issuer was lost
    (pruned to a bare stamp before payment, e.g. YawYing) is
    restored to its true issuer at payment, before the next scan
    can re-stage it under admin by the untagged fallback."""
    u = current_user()
    data = request.get_json(force=True, silent=True) or {}
    try:
        server_id = int(data.get("server_id") or 0)
    except (TypeError, ValueError):
        server_id = 0
    name = (data.get("name") or "").strip()
    if not server_id or not name:
        return jsonify({"ok": False,
                        "error": "server_id and name are required"}), 400
    db = get_db()
    row = db.execute(
        "SELECT * FROM panel_credits WHERE server_id=? AND name=?",
        (server_id, name)).fetchone()
    if not row:
        return jsonify({"ok": False,
                        "error": "no pending credit for that key"}), 404
    if u["role"] != "admin" and row["owner"] != u["username"]:
        return jsonify({"ok": False,
                        "error": "not your credit"}), 403
    pk = db.execute(
        "SELECT 1 FROM panel_keys WHERE server_id=? AND name=?",
        (server_id, name)).fetchone()
    if not pk:
        return jsonify({"ok": False,
                        "error": "key no longer exists — it was deleted "
                                 "before payment; the sale cannot be "
                                 "staged"}), 409
    now = int(time.time())
    # Flip to a sale dated the PAYMENT day (see docstring).
    note_key_created(server_id, name, created_at=now, source="add",
                     issuer=row["owner"])
    db.execute("DELETE FROM panel_credits WHERE server_id=? AND name=?",
               (server_id, name))
    db.commit()
    # v6.2.59 (item 2): stage the sale dated the PAYMENT day at once
    # (months / GB / price ride the credit row), so the next overview
    # fetch shows it in today's sales without a full scan.
    # Don't-count wins over Credit — a dont_count key never stages.
    _dc = db.execute(
        "SELECT COALESCE(dont_count, 0) FROM panel_keys "
        "WHERE server_id=? AND name=?", (server_id, name)).fetchone()
    if not (_dc and _dc[0]):
        _stage_sale_today(
            server_id, name, row["owner"], row["months"], now,
            row["protocol"] or "outline",
            row["gb"] if (row["protocol"] or "outline") == "vless"
            else None, row["price_ks"])
    _audit("credit_paid",
           "Credit key %s paid (%s Ks) — sale dated %s"
           % (name, row["price_ks"], today_mm_date().isoformat()),
           target=name, server_id=server_id)
    refresh_overview_after_mutation()
    return jsonify({"ok": True, "name": name, "server_id": server_id,
                    "price_ks": row["price_ks"],
                    "paid_date": today_mm_date().isoformat()})


@app.route("/api/credits/dismiss", methods=["POST"])
@key_api_auth
def api_credits_dismiss():
    """v6.2.87: remove a pending credit RECORD (the ✕ on a CREDIT
    row) — for a cancelled credit whose key was deleted outside
    the panel, or a debt the owner writes off. Only the
    panel_credits row goes: the key itself (if it still exists) is
    untouched and never becomes a sale (its panel_keys row stays
    source='credit'). Owner or admin only, same as Paid."""
    u = current_user()
    data = request.get_json(force=True, silent=True) or {}
    try:
        server_id = int(data.get("server_id") or 0)
    except (TypeError, ValueError):
        server_id = 0
    name = (data.get("name") or "").strip()
    if not server_id or not name:
        return jsonify({"ok": False,
                        "error": "server_id and name are required"}), 400
    db = get_db()
    row = db.execute(
        "SELECT * FROM panel_credits WHERE server_id=? AND name=?",
        (server_id, name)).fetchone()
    if not row:
        return jsonify({"ok": False,
                        "error": "no pending credit for that key"}), 404
    if u["role"] != "admin" and row["owner"] != u["username"]:
        return jsonify({"ok": False,
                        "error": "not your credit"}), 403
    db.execute("DELETE FROM panel_credits WHERE server_id=? AND name=?",
               (server_id, name))
    db.commit()
    _audit("credit_dismissed",
           "Credit key %s dismissed (%s Ks no longer owed)"
           % (name, row["price_ks"]),
           target=name, server_id=server_id)
    refresh_overview_after_mutation()
    return jsonify({"ok": True, "name": name, "server_id": server_id,
                    "price_ks": row["price_ks"]})


@app.route("/api/sales/paid-date", methods=["POST"])
@key_api_auth
def api_sales_paid_date():
    """v6.2.70: record the PAYMENT date of a sale for the
    missed-payment note rule. Body {server_id, name, paid_date}:
    when a customer paid on an earlier day than the key was
    issued, the issue day's row shows "Dec 10 ငွေလွှဲ — Dec 11
    ကီးထုတ်" under it. The Telegram loop calls this right after
    issuing a missed-payment key (it knows the slip's date); the
    panel itself never sees the slip. The marker in sale_notes is
    the durable record — the scan re-applies it to the stage row
    on every scan and the freeze carries it to the ledger. Names
    carry the expiry date, so a later re-purchase has a different
    name and a marker never leaks onto another sale. A token call
    (or admin session) may mark any sale; a reseller session may
    mark only their own (the staged / frozen row's owner when one
    exists, else the server entry's owner). paid_date must be a
    real YYYY-MM-DD not in the future. Returns {ok, applied}:
    'stage' (today's row updated), 'ledger' (a frozen row
    updated), 'pending' (no row yet — the marker covers the next
    stage). A same-day paid_date is stored but renders no note
    (the renderer only shows paid_date < sale_date)."""
    data = request.get_json(silent=True) or {}
    try:
        server_id = int(data.get("server_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False,
                        "error": "server_id required"}), 400
    name = (data.get("name") or "").strip()
    paid_raw = (data.get("paid_date") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "name required"}), 400
    try:
        paid_date = datetime.strptime(paid_raw, "%Y-%m-%d").date()
    except ValueError:
        return jsonify({"ok": False,
                        "error": "paid_date must be YYYY-MM-DD"}), 400
    if paid_date > today_mm_date():
        return jsonify({"ok": False,
                        "error": "paid_date cannot be in the future"}), 400
    srv = get_server(server_id)
    if not srv:
        return jsonify({"ok": False,
                        "error": "server not found"}), 404
    me = current_user()
    if me["role"] != "admin" and not getattr(g, "api_token_auth",
                                             False):
        # Reseller session: the sale must be theirs — the staged /
        # frozen row's owner when one exists, else the server
        # entry's owner.
        _row = get_db().execute(
            "SELECT owner FROM sold_stage WHERE server_id=? AND "
            "name=? UNION ALL SELECT owner FROM sold_ledger WHERE "
            "server_id=? AND name=? LIMIT 1",
            (server_id, name, server_id, name)).fetchone()
        _owner = _row["owner"] if _row else srv.get("owner")
        if _owner != me["username"]:
            return jsonify({"ok": False,
                            "error": "not your sale"}), 403
    db = get_db()
    _now = int(time.time())
    db.execute(
        "INSERT INTO sale_notes(server_id, name, paid_date, "
        "created_at) VALUES(?, ?, ?, ?) ON CONFLICT(server_id, name) "
        "DO UPDATE SET paid_date=excluded.paid_date",
        (server_id, name, paid_date.isoformat(), _now))
    _applied = "pending"
    _cur = db.execute(
        "UPDATE sold_stage SET paid_date=? WHERE server_id=? AND "
        "name=?", (paid_date.isoformat(), server_id, name))
    if _cur.rowcount:
        _applied = "stage"
    else:
        _cur = db.execute(
            "UPDATE sold_ledger SET paid_date=? WHERE server_id=? "
            "AND name=?", (paid_date.isoformat(), server_id, name))
        if _cur.rowcount:
            _applied = "ledger"
    db.commit()
    _audit("paid_date_set",
           "Sale %s paid %s (%s)" % (name, paid_date.isoformat(),
                                     _applied),
           target=name, server_id=server_id)
    refresh_overview_after_mutation()
    return jsonify({"ok": True, "name": name, "server_id": server_id,
                    "paid_date": paid_date.isoformat(),
                    "applied": _applied})



@app.route("/api/sales/unassigned/assign", methods=["POST"])
@login_required
@require_admin
def api_sales_unassigned_assign():
    """v6.2.75: the admin assigns an uncertain sale to its owner
    (one tap in the unassigned list — "if unsure whose list,
    ask me"). Body {id, owner}. Books the sale under the chosen
    owner on the key's first-seen date exactly once: today ->
    sold_stage, a past (frozen) date -> sold_ledger like the
    one-time corrections. A second assign of the same row is a
    no-op answer, never a second sale. Session admin only —
    tokens never reach here (login_required + require_admin)."""
    data = request.get_json(silent=True) or {}
    try:
        uid = int(data.get("id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "id required"}), 400
    owner = (data.get("owner") or "").strip()
    if not owner:
        return jsonify({"ok": False,
                        "error": "owner required"}), 400
    db = get_db()
    _ensure_unassigned_sales(db)
    if not db.execute(
            "SELECT 1 FROM users WHERE username=?",
            (owner,)).fetchone():
        return jsonify({"ok": False,
                        "error": "unknown owner"}), 400
    urow = db.execute(
        "SELECT * FROM unassigned_sales WHERE id=?",
        (uid,)).fetchone()
    if not urow:
        return jsonify({"ok": False,
                        "error": "not found"}), 404
    if urow["status"] != "pending":
        return jsonify({"ok": True, "already": True,
                        "owner": urow["assigned_owner"],
                        "name": urow["name"]})
    where = _book_assigned_sale(db, urow, owner)
    db.execute(
        "UPDATE unassigned_sales SET status='assigned', "
        "assigned_owner=?, assigned_at=? WHERE id=? "
        "AND status='pending'",
        (owner, int(time.time()), uid))
    db.commit()
    _audit("unassigned_assigned",
           "Sale %s assigned to %s (%s, %s)"
           % (urow["name"], owner, urow["sale_date"], where),
           target=urow["name"], server_id=urow["server_id"])
    refresh_overview_after_mutation()
    return jsonify({"ok": True, "owner": owner,
                    "name": urow["name"],
                    "sale_date": urow["sale_date"],
                    "applied": where})

@app.route("/api/check-keys")
@key_api_auth
def api_check_keys():
    """v6.2.62 (W4, item 5): CHECK KEYS from its own FAST feed —
    the same check_keys / check_keys_by_owner the overview scan
    computes with check_key_issues, read off the warm 60s overview
    cache (_overview_cache_entry: per-viewer keying, patched to the
    current mutation sequence) — NO backend scan, so this answers
    in milliseconds even while a full 62-server scan is still
    running. When the cache is cold (no overview has ever landed
    for this viewer) it answers {loading: true} with no data and
    triggers NO scan: the dashboard keeps its last-known bars (or
    the loading state) instead of blanking or showing a fake 0.
    Same shapes as the /api/key-overview fields, so the frontend
    applies them with one shared applyCheckKeys."""
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    ent = _overview_cache_entry()
    if not ent:
        return jsonify({"ok": True, "loading": True,
                        "check_keys": None,
                        "check_keys_by_owner": None})
    main = ent[1] or {}
    me = current_user()["username"]
    ck = main.get("check_keys")
    if isinstance(ck, dict) and isinstance(ck.get("keys"), list):
        ck = dict(ck); ck["keys"] = _filter_deleted(_filter_checked(ck["keys"], me))
        ck["count"] = len(ck["keys"])
    by_owner = main.get("check_keys_by_owner")
    if isinstance(by_owner, dict):
        by_owner = {o: (dict(b, keys=_filter_deleted(_filter_checked(b.get("keys") or [], me)),
                             count=len(_filter_deleted(_filter_checked(b.get("keys") or [], me))))
                        if isinstance(b, dict) else b)
                    for o, b in by_owner.items()}
    return jsonify({"ok": True, "loading": False,
                    "check_keys": ck,
                    "check_keys_by_owner": by_owner})


@app.route("/api/check-keys/checked", methods=["POST"])
@key_api_auth
def api_check_keys_checked():
    """v6.3.13 item 11: mark one KEYS TO CHECK row Checked —
    removes it from THIS user's list only; key never deleted."""
    data = request.get_json(force=True, silent=True) or {}
    name = data.get("name")
    try:
        sid = int(data.get("server_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "server_id required"}), 400
    if not isinstance(name, str) or not name:
        return jsonify({"ok": False, "error": "name required"}), 400
    check_checked_add(current_user()["username"], sid, name)
    return jsonify({"ok": True})


@app.route("/api/server/<int:server_id>/clients/<path:name>/toggle",
           methods=["POST"])
@key_api_auth
def api_toggle_key(server_id, name):
    """Disable / enable a key. Body: {"enable": true/false}."""
    server, err = _key_action_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    enable = bool(data.get("enable"))
    try:
        client = make_client(server)
        if server["type"] == "xui":
            # v6.1.5: toggles BOTH sides of a dual customer.
            rec = client.toggle_merged_client(name, enable)
        else:
            rec = client.toggle_user(name, enable)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    HEALTH_CACHE.pop(server_id, None)
    _audit("key_toggled", "Key %s %s" % (name, "enabled" if enable else "disabled"), target=name, server_id=server_id)
    return jsonify({"ok": True, "name": name, "enable": rec.get("enable"),
                    "status": rec.get("status")})


@app.route("/api/server/<int:server_id>/clients/<path:name>/gb",
           methods=["POST"])
@key_api_auth
def api_gb_key(server_id, name):
    """Change a key's GB limit. Body: {"gb": 400|500|1000|1500}."""
    server, err = _key_action_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    try:
        gb = int(data.get("gb") or 0)
    except (TypeError, ValueError):
        gb = 0
    if gb not in GB_BYTES:
        return jsonify({"ok": False,
                        "error": "gb must be one of 400, 500, 1000, 1500"}), 400
    _backend, _carried_before, _had_carried = gb_change_backend(
        server_id, name, GB_BYTES[gb])
    try:
        client = make_client(server)
        if server["type"] == "xui":
            # v6.1.5: sets the GB limit on BOTH sides of a dual customer.
            rec = client.set_gb_merged_client(name, _backend)
        else:
            rec = client.set_gb_user(name, _backend)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    if _had_carried:
        record_key_carried(server_id, name, _carried_before,
                           GB_BYTES[gb])
    HEALTH_CACHE.pop(server_id, None)
    _audit("key_gb_changed", "Key %s GB limit set to %d GB" % (name, gb), target=name, server_id=server_id)
    return jsonify({"ok": True, "name": name, "gb": gb,
                    "limit": rec.get("limit")})


@app.route("/api/server/<int:server_id>/clients/<path:name>/gb-reset",
           methods=["POST"])
@key_api_auth
def api_gb_reset_key(server_id, name):
    """v6.2.96: GB Reset — zero used traffic only (limit, expiry,
    password and name unchanged), replacing the Renew button.
    Same auth/ownership as renew/edit. Carried lifetime usage is
    cleared too, so the card reads 0 used, not carried + 0."""
    server, err = _key_action_server(server_id)
    if err:
        return err
    try:
        client = make_client(server)
        if server["type"] == "xui":
            rec = client.reset_traffic_client(name)
        else:
            rec = client.reset_user_traffic(name)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    clear_carried(server_id, name)
    HEALTH_CACHE.pop(server_id, None)
    invalidate_overview()
    _audit("key_gb_reset", "Key %s GB usage reset to 0" % name,
           target=name, server_id=server_id)
    return jsonify({"ok": True, "name": name, "used": 0,
                    "limit": rec.get("limit") or 0,
                    "expiry": rec.get("expiry") or 0,
                    "enable": rec.get("enable"),
                    "status": rec.get("status")})

@app.route("/api/server/<int:server_id>/clients/<path:name>/edit",
           methods=["POST"])
@key_api_auth
def api_edit_key(server_id, name):
    """Edit a key (v3): custom GB limit and/or expiry date. Body:
    {"gb": <GB number, optional>, "expiry_date": "YYYY-MM-DD", optional,
     "name": <new customer name, optional>}. A date change RENAMES the
    key to the new date (the name encodes the expiry); a GB-only change
    does not rename. v6.2.4: a customer NAME change renames the key to
    the new name (same password/UUID kept — the old link still works);
    an unchanged name behaves exactly as before. Returns the new name +
    new link, like the renew endpoint."""
    server, err = _key_action_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    gb = None
    if data.get("gb") is not None:
        try:
            gb = float(data.get("gb"))
        except (TypeError, ValueError):
            gb = 0
        if not gb or gb <= 0 or gb > 100000:
            return jsonify({"ok": False,
                            "error": "gb must be a positive number of GB"}), 400
    new_date = None
    if data.get("expiry_date"):
        try:
            new_date = datetime.strptime(
                str(data["expiry_date"]).strip(), "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"ok": False,
                            "error": "expiry_date must be YYYY-MM-DD"}), 400
    # v6.2.5: an exact hour (HH:MM) — a time-only change moves the
    # expiry without renaming.
    new_time, terr = _parse_expiry_time(data)
    if terr:
        return jsonify({"ok": False, "error": terr}), 400
    # v6.2.4: optional customer-name change — same alnum/_- rule as
    # Add Key; only a base name DIFFERENT from the current one counts
    # as a change (an unchanged name is not a rename).
    new_name_base = None
    if data.get("name") is not None:
        raw = "".join(ch for ch in str(data.get("name")).strip()
                      if ch.isalnum() or ch in "_-")
        if not raw:
            return jsonify({"ok": False,
                            "error": "customer name needed"}), 400
        if raw != parse_name_date(name)[0]:
            new_name_base = raw
    # v6.2.5 (item 7): the Edit box holds the FULL name — the typed
    # name wins verbatim. When it carries a date suffix, that date
    # wins over the expiry field (never silently mangle the typed
    # name); a dateless typed name leaves the expiry to the field.
    new_full_name = None
    if data.get("full_name") is not None:
        raw_full = "".join(ch for ch in str(data.get("full_name")).strip()
                           if ch.isalnum() or ch in "_-")
        if not raw_full:
            return jsonify({"ok": False,
                            "error": "customer name needed"}), 400
        if raw_full != name:
            new_full_name = raw_full
            _fb, _fd = parse_name_date(raw_full)
            if _fd is not None:
                new_date = _fd
    # v6.2.53 (items 1+2): the Edit dialog's Preset / Actual Price /
    # Credit fields. months = picked preset tier (1..12); actual_price
    # = typed actual price (Ks); credit = checkbox state (True/False
    # when sent, None when the caller did not send it).
    months_param = None
    if data.get("months") is not None:
        try:
            months_param = int(data.get("months"))
        except (TypeError, ValueError):
            months_param = None
        if months_param is not None and not 1 <= months_param <= 12:
            return jsonify({"ok": False,
                            "error": "months must be 1..12"}), 400
    actual_price = None
    if data.get("actual_price") is not None:
        try:
            actual_price = int(data.get("actual_price"))
        except (TypeError, ValueError):
            actual_price = None
        if actual_price is not None and actual_price <= 0:
            return jsonify({"ok": False,
                            "error": "actual_price must be positive"}), 400
    credit = None
    if "credit" in data:
        credit = bool(data.get("credit"))
    # v6.2.58 (item 4): Don't count this key as a sale — True/False
    # when sent, None when the caller did not send it (leave it).
    dont_count = None
    if "dont_count" in data:
        dont_count = bool(data.get("dont_count"))
    # v6.2.59 (item 1): channel — TG/VIBER boxes in the Edit dialog,
    # same rule as Add Key ('' = Facebook, 'tg', 'viber'). None when
    # the caller did not send it (leave it).
    channel = None
    if "channel" in data:
        channel = (data.get("channel") or "").strip().lower()
        if channel not in ("", "tg", "viber"):
            return jsonify({"ok": False,
                            "error": "channel must be '', 'tg' or "
                                     "'viber'"}), 400
    if (gb is None and new_date is None and new_name_base is None
            and new_time is None and new_full_name is None
            and months_param is None and actual_price is None
            and credit is None and dont_count is None
            and channel is None
            and data.get("extend_months") is None
            and not data.get("preset_extend")):
        return jsonify({"ok": False, "error": "nothing to change"}), 400
    _extension_months = 0
    try:
        client = make_client(server)
        # v6.2.58 (item 3, rule 5): the key's state BEFORE the edit
        # (see _edit_old_terms) — a no-change edit must not re-date
        # the key or flip its issuer. An unreadable old state means
        # the edit is treated as a real change (never assumed none).
        _old_rec = None
        try:
            if server["type"] == "xui":
                _old_rec = client.get_merged_client(name)
            else:
                _old_rec = client.get_user(name)
        except Exception:  # noqa: BLE001 - old state unknown
            _old_rec = None
        _old_terms = _edit_old_terms(server_id, name, _old_rec,
                                     "outline")
        # v6.2.60 (item 5): a Preset pick in Edit moves the expiry
        # to the Preset date (edit day + preset months, same as Add
        # Key's expiry_for) and renames the key's date to match —
        # exactly as a calendar date change does. Only when the
        # picked tier DIFFERS from the key's current term months
        # (a no-change re-save with the same tier must not re-date
        # the key — v6.2.58 rule 5), only when no explicit date was
        # given (a typed full-name date or a custom expiry date
        # wins), and only when the old terms could be read (an
        # unreadable old state means the tier change cannot be
        # proven — never move the expiry on a guess). The typed
        # full name wins verbatim, so a typed name blocks the move.
        # v6.2.96: preset extension term counts FROM the edit day
        # (today + 30/60/90 days) and books an edit-day sale;
        # custom added days book by bucket. See _edit_extension_plan.
        _extension_months, new_date = _edit_extension_plan(
            data, months_param, new_date, new_full_name,
            _old_terms, name, server["type"])
        gb_bytes = int(gb * 1073741824) if gb is not None else None
        # v6.2.96/97: Edit preserves password + used GB on BOTH
        # backends. Previous carried (move / earlier Edit rename)
        # + live used = lifetime used; intended limit = new GB,
        # else the original intended limit. 3X-UI renames orphan
        # the email-keyed stats exactly like a Marzban recreate,
        # so both paths carry the same way (panels.py computes
        # the remaining backend limit from these inputs).
        _prev_carried = effective_carried(
            server_id, name,
            latest_move_for_server(server_id).get(name),
            key_carried_map(server_id)) or {}
        _carried_before = int(
            _prev_carried.get("carried_used_bytes") or 0)
        _used_total = _carried_before + int(
            (_old_rec or {}).get("used") or 0)
        _intended = gb_bytes if gb_bytes is not None else int(
            _prev_carried.get("orig_limit_bytes") or 0) or None
        if server["type"] == "xui":
            # v6.1.5: edits BOTH sides of a dual customer (a date
            # change renames both records to the same new date).
            rec, new_name = client.edit_merged_client(
                name, gb_bytes, new_date, new_name_base, new_time,
                new_full_name,
                carried_before_bytes=_carried_before,
                intended_limit_bytes=_intended)
            link, links = _merged_links(client, rec)
        else:
            rec, new_name = client.edit_user(
                name, gb_bytes, new_date, new_name_base, new_time,
                new_full_name, preserve_used_bytes=_used_total,
                intended_limit_bytes=_intended)
            link = client.build_link(rec)
            links = None
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    # v6.2.58 (item 3, rule 5): did the term, GB or price ACTUALLY
    # change? A rename-only edit carries the first-sight stamp to
    # the new name (no re-date) and keeps the recorded issuer.
    _terms_changed = _edit_terms_changed(
        _old_terms, gb, months_param, actual_price,
        rec.get("expiry") or 0) or bool(_extension_months)
    if new_name != name:
        note_key_renamed(server_id, name, new_name,
                         carry_first_seen=not _terms_changed or bool(data.get("from_check_keys")) or check_checked_contains(current_user()["username"], name))
    # v6.2.97 (item 3): record the lifetime carry (rename or GB
    # change, either backend) so the card shows used / intended,
    # never a reset. A GB-only edit keeps the carried record.
    record_edit_carried(server_id, new_name, rec, gb is not None)
    # v6.2.18 (item 1): an Edit that EXTENDS the expiry is a renewal
    # too — stamp it so the New badge lights for 24h. A GB-only or
    # name-only edit is not a renewal.
    _old_date = parse_name_date(name)[1]
    if _extension_months or (
            new_date is not None and _old_date is not None
            and new_date > _old_date):
        note_key_renewed(server_id, new_name)
    # v6.2.53 (item 2): refresh the panel record to the FINAL edited
    # state under the EDITOR (see _apply_edit_terms). v6.2.58
    # (item 3, rule 5): a no-change edit refreshes nothing except a
    # dont_count toggle — the issuer and price stay as recorded.
    if gb is not None:
        _final_gb = gb
    elif rec.get("_edit_intended_limit"):
        _final_gb = int(rec["_edit_intended_limit"] // 1073741824)
    else:
        _final_gb = int((rec.get("limit") or 0) // 1073741824)
    _edit_terms = _apply_edit_terms(
        server_id, name, new_name, "outline",
        months_param, actual_price, credit,
        _final_gb, rec.get("expiry") or 0,
        terms_changed=_terms_changed,
        dont_count_param=dont_count,
        channel_param=channel,
        extension_months=_extension_months,
        old_months=(_old_terms or {}).get("months"),
        suppress_new_sale=bool(data.get("from_check_keys"))
        or check_checked_contains(current_user()["username"], name))
    # v6.2.59 (item 2): an edit can move a sale between owners
    # (issuer) — the overview caches are patched in place instead of
    # cleared, so the next fetch shows the edit at once instead of
    # waiting for a full scan.
    refresh_overview_after_mutation()
    HEALTH_CACHE.pop(server_id, None)
    _audit("key_edited", "Key %s edited -> %s" % (name, new_name), target=new_name, server_id=server_id)
    resp = {"ok": True, "old_name": name, "name": new_name,
            "link": link,
            "expiry": rec.get("expiry") or 0,
            "expiry_h": (datetime.fromtimestamp(rec["expiry"], MM)
                         .strftime("%d %b %Y") if rec.get("expiry")
                         else "never"),
            "gb": int(_final_gb),
            "months": _edit_terms["months"],
            "price_ks": _edit_terms["price_ks"],
            "credit": _edit_terms["credit"],
            "dont_count": _edit_terms["dont_count"],
            "channel": _edit_terms["channel"],
            "extension_months":
                _edit_terms.get("extension_months") or 0,
            "extension_sale_recorded":
                bool(_edit_terms.get("extension_sale_recorded"))}
    if links:
        resp["links"] = links
    if server["type"] == "xui":
        resp["protocol"] = rec.get("protocol", "outline")
    return jsonify(resp)


def _name_from_fragment(frag):
    """Real key name from a link fragment. v6.2.97 fragments read
    Name_200GB_D_M_YYYY (item 10) — strip the GB segment and
    restore the Name__D_M_YYYY convention. Older fragments (the
    full real name, or 3X-UI's Outline-<name>-<GB>GB) pass
    through as before."""
    if not frag:
        return None
    m = re.match(r"^Outline-(.+)-\d+GB", frag)
    if m:
        return m.group(1)
    if "__" in frag:
        return frag  # old-style fragment: the real name verbatim
    m = re.match(r"^(.+?)_\d+GB_(\d{1,2})_(\d{1,2})_(\d{4})$",
                 frag)
    if m:
        return "%s__%s_%s_%s" % (m.group(1), m.group(2),
                                 m.group(3), m.group(4))
    m = re.match(r"^(.+?)_\d+GB$", frag)
    if m:
        return m.group(1)
    m = re.match(r"^(.+?)_(\d{1,2})_(\d{1,2})_(\d{4})$", frag)
    if m:
        return "%s__%s_%s_%s" % (m.group(1), m.group(2),
                                 m.group(3), m.group(4))
    return frag


def _parse_ss_link(q):
    """Parse a pasted ss:// key link -> (name, password); either may be None.
    Handles both fragment styles: this panel's own `#<name>` and the
    3X-UI panel's `#Outline-<name>-<GB>GB...` style. The password (from
    the base64 userinfo) identifies the key exactly; the name is the
    fallback. Returns (None, None) when q is not an ss:// link."""
    s = (q or "").strip()
    if not s.lower().startswith("ss://"):
        return None, None
    rest = s[5:]
    password = None
    if "@" in rest:
        userinfo = rest.split("@", 1)[0].split("?", 1)[0].split("#", 1)[0]
        try:
            padded = userinfo + "=" * (-len(userinfo) % 4)
            decoded = base64.b64decode(padded).decode("utf-8", "replace")
            if ":" in decoded:
                password = decoded.split(":", 1)[1] or None
        except Exception:  # noqa: BLE001 - malformed link: fall back to name
            password = None
    name = None
    if "#" in s:
        frag = urllib.parse.unquote(s.split("#", 1)[1].strip())
        name = _name_from_fragment(frag)
    return name, password


def _parse_vless_link(q):
    """Parse a pasted vless:// key link -> (name, uuid); either may be
    None. The UUID (userinfo) identifies the key exactly; the name is
    the fallback. Returns (None, None) when q is not a vless:// link."""
    s = (q or "").strip()
    if not s.lower().startswith("vless://"):
        return None, None
    rest = s[8:]
    uid = rest.split("@", 1)[0].split("?", 1)[0].split("#", 1)[0].strip()
    name = None
    if "#" in s:
        frag = urllib.parse.unquote(s.split("#", 1)[1].strip())
        name = _name_from_fragment(frag)
    return name, uid or None


# v6.2.80: one row per REAL key in search / expiring / credits.
# Several server entries can share one backend (TH157 entries
# 67/68/69/70), and the per-entry scan used to emit the same live
# key once per entry — the bot search showed one key 4 times, plus
# a stale moved-from copy on the old backend (5 rows for 1 key,
# user screenshot 2026-12-11 19:30). Dedupe by (backend, name),
# drop a moved-from backend's copy when the destination backend
# also has the key, and keep the row on the correct entry: latest
# move destination, then the issuer's entry, then the key owner's
# entry, then the actor's own entry. The overview lists already
# dedupe this way (_class_seen / _total_rows); this brings search,
# expiring and credits to the same rule so list counts agree.
def _backend_fingerprint(entry):
    """Opaque backend id for API rows (hash — never the raw
    base_url/panel_path, which can carry the secret panel path)."""
    return hashlib.sha256(
        repr(backend_key(entry)).encode("utf-8")).hexdigest()[:16]


def _dedupe_backend_rows(pairs, actor):
    """pairs: [(entry, row)] with row["name"] set. Returns deduped
    rows (one per backend+name, moved-from copies dropped), each
    stamped with the key's owner and backend fingerprint."""
    if not pairs:
        return []
    db = get_db()
    all_entries = {}
    for r in db.execute(
            "SELECT id, type, base_url, panel_path, owner, name, "
            "country FROM servers").fetchall():
        all_entries[r["id"]] = dict(r)
    for entry, _row in pairs:
        all_entries.setdefault(entry["id"], entry)
    # Latest move destination + every moved-from backend, per name.
    move_dest = {}
    move_from_bks = {}
    try:
        for r in db.execute(
                "SELECT key_name, from_server_id, to_server_id "
                "FROM panel_moves ORDER BY moved_at ASC, id ASC"
                ).fetchall():
            move_dest[r["key_name"]] = r["to_server_id"]
            src = all_entries.get(r["from_server_id"])
            if src is not None:
                move_from_bks.setdefault(
                    r["key_name"], set()).add(backend_key(src))
    except sqlite3.Error:
        pass
    # Entries carrying a recorded issuer row for the key.
    issuer_entries = {}
    try:
        for r in db.execute(
                "SELECT server_id, name FROM panel_keys "
                "WHERE source IN ('add', 'move') "
                "AND COALESCE(issuer, '') != ''").fetchall():
            issuer_entries.setdefault(r["name"], set()).add(
                r["server_id"])
    except sqlite3.Error:
        pass
    # Key owner per (backend, name) — the overview list rule.
    try:
        _issuer_map = dict(panel_issuers("add"))
        for _k, _v in panel_issuers("move").items():
            _issuer_map.setdefault(_k, _v)
        _all_ids = backend_entry_ids()
        _owners_map = backend_owners_map()
        _unassigned = unassigned_state_map()
        _proof = sales_record_proof_map()
        _credit = credit_owner_map()
    except Exception:  # noqa: BLE001 - owner is attribution polish
        _issuer_map = _all_ids = _owners_map = None
        _unassigned = _proof = _credit = None
    owner_cache = {}

    def key_owner(entry, name):
        ck = (backend_key(entry), name)
        if ck not in owner_cache:
            owner = None
            if _all_ids is not None:
                try:
                    owner = _list_key_owner(
                        name, entry, _issuer_map, _all_ids,
                        _owners_map, _unassigned, _proof, _credit)
                except Exception:  # noqa: BLE001
                    owner = None
            if not owner or owner == "unassigned":
                owner = entry.get("owner") or "admin"
            owner_cache[ck] = owner
        return owner_cache[ck]

    # Drop stale moved-from copies: the key's latest move
    # destination backend has it live, so a copy still readable on
    # a moved-from backend is the pre-move record, not a second key.
    hit_bks = {}
    for entry, row in pairs:
        hit_bks.setdefault(row["name"], set()).add(backend_key(entry))
    kept = []
    for entry, row in pairs:
        name = row["name"]
        dest = all_entries.get(move_dest.get(name))
        if dest is not None:
            dest_bk = backend_key(dest)
            if (dest_bk in hit_bks.get(name, ())
                    and backend_key(entry) != dest_bk
                    and backend_key(entry)
                    in move_from_bks.get(name, ())):
                continue
        kept.append((entry, row))

    best = {}
    order = []
    for idx, (entry, row) in enumerate(kept):
        name = row["name"]
        owner = key_owner(entry, name)
        if entry["id"] == move_dest.get(name):
            rank = 0
        elif entry["id"] in issuer_entries.get(name, ()):
            rank = 1
        elif entry.get("owner") == owner:
            rank = 2
        elif entry.get("owner") == actor:
            rank = 3
        else:
            rank = 4
        ck = (backend_key(entry), name)
        if ck not in best:
            order.append(ck)
            best[ck] = (rank, idx, entry, row, owner)
        elif (rank, idx) < (best[ck][0], best[ck][1]):
            best[ck] = (rank, idx, entry, row, owner)
    out = []
    for ck in order:
        _rank, _idx, entry, row, owner = best[ck]
        row = dict(row)
        row["owner"] = owner
        row["backend"] = _backend_fingerprint(entry)
        out.append(row)
    return out


@app.route("/api/search")
@key_api_auth
def api_search():
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    q_raw = (request.args.get("q") or "").strip()
    if len(q_raw) < 2:
        return jsonify({"ok": True, "results": []})
    # Pasted a whole key link? Match by its name or its password/UUID.
    link_name, link_pw = _parse_ss_link(q_raw)
    vless_name, vless_uuid = _parse_vless_link(q_raw)
    q = q_raw.lower()
    # v6.1.15: scan the visible servers in PARALLEL (was one by one:
    # 54 sequential panel round-trips took >30s and gunicorn's default
    # 30s worker timeout killed the worker mid-scan -> HTTP 500).
    # DB reads (server rows + created maps) happen here first — get_db
    # needs the request context, so only the network scans run in the
    # pool. Same result shape, sort order and cap as before.
    servers = [get_server(s["id"]) for s in list_servers()]
    created_maps = {s["id"]: created_map(s["id"]) for s in servers}
    meta_maps = {s["id"]: key_meta_map(s["id"]) for s in servers}
    # v6.2.22 (W2, item 2): the moved-key tag on search cards too.
    _grace_names = grace_backend_names()
    move_maps = {s["id"]: latest_move_for_server(s["id"])
                 for s in servers}
    # v6.2.57 (item 2): the TG/VB channel per server, for the
    # search cards' pills.
    channel_maps = {s["id"]: channel_map(s["id"]) for s in servers}
    _now = int(time.time())

    # v6.2.22 (W3, S1+S3+S2): scan each BACKEND once (several server
    # entries can share one panel — TH-XI/SBH-TH/WWW-TH/X-TH, ALL-JP2
    # x3, SBH-JP-PREMIUM x2 — and the old code scanned each entry
    # separately), read the per-backend client lists from SEARCH_CACHE
    # when fresh, and run the pool 25 wide instead of 10. The pool
    # fetches lists (+ the Online read, once per backend); matching
    # still runs per ENTRY afterwards with that entry's own created /
    # meta maps, so the result shape, sort order, 100-row cap and
    # pasted-link matching are exactly as before.
    by_backend = {}
    for _full in servers:
        by_backend.setdefault(backend_key(_full), []).append(_full)

    # v6.2.85: ?cached=1 — answer ONLY from lists already known
    # (SEARCH_CACHE, any age; mutations clear it, so it never
    # resurrects a just-deleted key). Uncached backends count as
    # pending; the frontend paints these hits at once and the
    # live search streams in behind. Scoping is unchanged:
    # list_servers() already limits entries to the caller.
    cached_only = request.args.get("cached") == "1"
    if cached_only:
        with _SEARCH_LOCK:
            pending_n = sum(1 for k in by_backend
                            if k not in SEARCH_CACHE)
    else:
        pending_n = 0

    def fetch(key):
        entries = by_backend[key]
        full0 = entries[0]
        if cached_only:
            with _SEARCH_LOCK:
                ent = SEARCH_CACHE.get(key)
            if not ent:
                return key, [], None
            online = None
            if full0["type"] == "xui":
                with _SEARCH_LOCK:
                    oent = SEARCH_ONLINE_CACHE.get(key)
                online = oent[1] if oent else None
            return key, ent[1], online
        try:
            clients, client = _search_backend_clients(full0)
        except Exception:  # noqa: BLE001 - one down server must not break search
            return key, [], None
        # v6.2.7: ONE client per backend for the list AND the onlines
        # read — the old code built a second fresh client just for
        # online_emails(), paying a whole second login per server.
        # The Online pill is stamped on hits only; a failure here
        # only omits the pill — the search itself never breaks.
        online = None
        if full0["type"] == "xui":
            online = _search_backend_online(full0, client)
        return key, clients, online

    fetched = {}
    with ThreadPoolExecutor(max_workers=25) as pool:
        for key, clients, online in pool.map(fetch, by_backend):
            fetched[key] = (clients, online)

    def scan(full):
        clients, online = fetched[backend_key(full)]
        created = created_maps[full["id"]]
        meta = meta_maps[full["id"]]
        moves = move_maps[full["id"]]
        channels = channel_maps[full["id"]]
        out = []
        for c in clients:
            if (backend_key(full), c["name"]) in _grace_names:
                continue  # v6.2.96: grace old key; target row shows
            if (link_name is not None or link_pw is not None
                    or vless_name is not None or vless_uuid is not None):
                hit = ((link_name and c["name"].lower() == link_name.lower())
                       or (link_pw and c.get("password")
                           and c["password"] == link_pw)
                       or (vless_uuid and c.get("uuid")
                           and c["uuid"] == vless_uuid)
                       or (vless_name and c["name"].lower()
                           == vless_name.lower()))
            else:
                hit = q in c["name"].lower()
            if hit:
                if online is not None:
                    # v6.2.22 (W3): stamp on a COPY — these dicts are
                    # the shared SEARCH_CACHE records now, and writing
                    # "online" into them would leak one search's pill
                    # state into the next.
                    c = dict(c)
                    c["online"] = c["name"] in online
                # v6.2.57 (item 4): the lifetime usage on search
                # cards too (carried + live, original limit).
                _ca = _with_carried(c, moves.get(c["name"]))
                pc = public_client(full["id"], _ca,
                                   created.get(c["name"]),
                                   _is_new_for(meta, c, _now),
                                   moves.get(c["name"]),
                                   channel=channels.get(c["name"]))
                pc["server_name"] = full["name"]
                pc["server_type"] = full["type"]
                out.append((full, pc))
        return out

    pairs = []
    for full in servers:
        pairs.extend(scan(full))
    # v6.2.80: one row per real key (shared-backend entries and
    # stale moved-from copies deduped) BEFORE the 100-row cap, so
    # the count the caller shows is the real key count.
    results = _dedupe_backend_rows(
        pairs, current_user()["username"])
    results.sort(key=lambda r: r["name"].lower())
    return jsonify({"ok": True, "results": results[:100],
                    # v6.2.85: cached pass says whether it covered
                    # every backend; live is always complete.
                    "complete": pending_n == 0,
                    "pending_backends": pending_n})


@app.route("/api/server/<int:server_id>/match-link", methods=["POST"])
@key_api_auth
def api_match_link(server_id):
    # v6.2.25 (item i): the server page's pasted-WHOLE-link search.
    # The browser payload (public_client) deliberately omits
    # passwords, so the match must happen HERE, by name OR
    # password/UUID — exactly like /api/search, but for ONE server
    # (no all-server scan). Returns the matched client name, or
    # null when the link matches nothing on this server. The
    # password/UUID itself never leaves the server.
    server, err = _owned_server(server_id)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    link = (data.get("link") or "").strip()
    link_name, link_pw = _parse_ss_link(link)
    vless_name, vless_uuid = _parse_vless_link(link)
    if (link_name is None and link_pw is None
            and vless_name is None and vless_uuid is None):
        return jsonify({"ok": True, "name": None})
    try:
        clients = server_all_clients(server)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    for c in clients:
        hit = ((link_name and c["name"].lower() == link_name.lower())
               or (link_pw and c.get("password")
                   and c["password"] == link_pw)
               or (vless_uuid and c.get("uuid")
                   and c["uuid"] == vless_uuid)
               or (vless_name and c["name"].lower()
                   == vless_name.lower()))
        if hit:
            return jsonify({"ok": True, "name": c["name"]})
    return jsonify({"ok": True, "name": None})


@app.route("/api/expiring")
@key_api_auth
def api_expiring():
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    days = int(request.args.get("days") or 7)
    now = time.time()
    # v6: the cache is per owner — a reseller must never see another
    # owner's cached expiring keys.
    cache = EXPIRING_CACHE.get(owner_key())
    if cache and now - cache[0] < 60:
        return jsonify({"ok": True, "results": cache[1][:100]})
    soon = now + days * 86400
    # v4.2: scan the visible servers in PARALLEL (was one by one: 12 x
    # 2-4s = 30-60s per call, blocking a gunicorn worker the whole time).
    # DB reads (server rows + created maps) happen here first — get_db
    # needs the request context, so only the network scans run in the pool.
    servers = [get_server(s["id"]) for s in list_servers()]
    created_maps = {s["id"]: created_map(s["id"]) for s in servers}
    meta_maps = {s["id"]: key_meta_map(s["id"]) for s in servers}
    move_maps = {s["id"]: latest_move_for_server(s["id"])
                 for s in servers}
    _grace_names = grace_backend_names()

    def scan(full):
        try:
            clients = server_all_clients(full)
        except Exception:  # noqa: BLE001
            return []
        created = created_maps[full["id"]]
        meta = meta_maps[full["id"]]
        out = []
        for c in clients:
            if (backend_key(full), c["name"]) in _grace_names:
                continue
            exp = c.get("expiry") or 0
            if exp and now <= exp <= soon:
                pc = public_client(
                    full["id"], c, created.get(c["name"]),
                    _is_new_for(meta, c, now),
                    moved=move_maps[full["id"]].get(c["name"]))
                pc["server_name"] = full["name"]
                pc["days_left"] = max(0, int((exp - now) // 86400))
                out.append((full, pc))
        return out

    pairs = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        for part in pool.map(scan, servers):
            pairs.extend(part)
    # v6.2.80: one row per real key, like search/overview.
    results = _dedupe_backend_rows(
        pairs, current_user()["username"])
    results.sort(key=lambda r: r["expiry"])
    EXPIRING_CACHE[owner_key()] = [now, results]
    return jsonify({"ok": True, "results": results[:100]})


# ---------------------------------------------------------------- v6.1 key overview
LOW_GB_BYTES = 10 * 1073741824  # 10 GB — keys at/below this remaining are "low GB"
OVERVIEW_LIST_CAP = 100
# v6.2.34 (W1, item 3): the overview payload carries only this many
# rows of each expiring / low_gb / expired list per owner and in
# `total` (the preview the dashboard shows); the full capped-100
# lists load on demand from /api/key-overview/lists. The TRUE totals
# (counts) are unchanged — they never come from the list length.
OVERVIEW_PREVIEW_ROWS = 5


# ---------------------------------------------------------------- v6.2.29 (W1, item 2): slim key-overview
# CONTRACT (frontend workers: read this):
#   GET /api/key-overview            -> main payload, TODAY only.
#     sold: today's day payload {date, buyers, summary, total}.
#     sold_history: {days: [today payload], index: [{date, total,
#       months} x up to 30], total30: TRUE 30-day total, slim: true}.
#       `index` is the Last-30-days list (counts only, no buyers);
#       `total30` is still the true 30-day total, only the buyer
#       rows moved out. Same shape for each sold_by_owner[owner]:
#       its own today payload + history {days, index, total30}.
#     today_money: today only (unchanged shape); its keys/months are
#       read off the same day payloads as the drill-in (item 8).
#     today_vs_yesterday: {today, yesterday, today_months,
#       yesterday_months} ints. v6.2.37 (item 1): the months sold
#       on each day ride the same object (same sources as the
#       key counts).
#     by_owner / total expiring/low_gb/expired lists: v6.2.34
#       (W1, item 3) — SLIMMED to the FIRST 5 rows of each list
#       (the preview the dashboard shows); the TRUE totals
#       (counts) are UNCHANGED and always come from the totals,
#       never from the list length. The full capped-100 lists load
#       on demand from GET /api/key-overview/lists (see that route):
#         ?which=expiring|low_gb|expired&owner=<username or empty>
#         -> {ok, which, owner, rows, total}; owner empty means the
#         merged `total` lists. Same sort orders as the overview,
#         same reseller scoping (a reseller never sees another
#         owner's rows; a reseller asking for another owner gets
#         403). v6.2.34 (fix): the main payload also carries
#         `expiring_by_server` — server_id -> count of expiring
#         keys on THAT server, counted from the FULL lists before
#         slimming (the per-server "N expiring" note on server
#         cards reads this, never the preview length); servers
#         with no expiring keys are absent (read as 0).
#         The v6.2.29 text above is superseded for the lists
#       only — the history slimming it describes is unchanged.
#   GET /api/key-overview?day=YYYY-MM-DD -> ONE day's sold data:
#     {ok, date, sold, sold_by_owner, partial}. sold_by_owner is
#     null for a reseller. Day must be within [today-29, today].
#     The numbers are the same ones the old full payload carried
#     for that day (same scan, same sold_payload). v6.2.30 (item 5):
#     also carries today_vs_yesterday {today, yesterday,
#     today_months, yesterday_months} relative to the REQUESTED
#     day — both read off the same history-day totals as the day
#     view, so a past day's Yesterday is the previous day's total
#     (never 0 while history exists). The months are read off the
#     same day payloads' summaries (v6.2.37, item 1). The
#     main payload's today_vs_yesterday is untouched. v6.2.31
#     (item 5): for a RESELLER caller it also carries day_money
#     {date, money} — the caller's own money (Ks) for the viewed
#     day, preset price x keys that day, same rule as today_money;
#     admin responses do NOT carry it (v6.2.30 shape unchanged).
#     v6.2.33 (item 1): for an ADMIN caller it also carries
#     day_money_by_owner {owner: money} + day_money_total — every
#     owner's money for the viewed day, same rule, off the same
#     day payloads the view renders; a pre-floor day carries no
#     money fields (v6.2.32 rule).
#   GET /api/key-overview?check=1 -> staleness probe, NO scan:
#     {ok, stale, checked_at, version, etag}. Lets the frontend
#     show its snapshot on entry and fetch the full payload only
#     when the server has newer data (item 2c: snapshot first,
#     slim background refresh only). etag is the sha256 of the
#     cached payload (first 16 hex); stale=true when nothing is
#     cached yet. check wins over day when both are given.
def _slim_history(history, today_payload):
    """One history bucket slimmed: today keeps its buyer rows, the
    other 29 days keep only their {date, total, months} index rows.
    total30 is preserved untouched (a count, not rows)."""
    days = (history or {}).get("days") or []
    index = [{"date": d["date"], "total": d["total"],
              "months": sum(s["months"] * s["count"]
                            for s in (d.get("summary") or []))}
             for d in days]
    return {"days": [today_payload], "index": index,
            "total30": (history or {}).get("total30", 0), "slim": True}


def _slim_overview_payload(payload):
    """Main payload, today only: the 30-day buyer rows (up to 200/day
    for the caller, plus each reseller's 30 days for admin) leave the
    payload; the day index + true totals stay. Every number identical
    — only transfer shrinks. v6.2.34 (item 3): the three key lists
    are slimmed the same way — only the FIRST 5 rows of each
    expiring / low_gb / expired list per owner and in `total` (the
    preview); the `totals` counts inside each bucket are copied
    untouched, so every count shown still comes from the TRUE total,
    never from the preview length. The full capped-100 lists live
    only behind /api/key-overview/lists. v6.2.34 (fix): the slimmed
    payload also carries `expiring_by_server` — server_id -> count
    of expiring keys on THAT server, counted from the FULL lists
    before slimming (see below); the per-server "N expiring" note
    reads this map, never the preview length."""
    slim = dict(payload)
    slim["sold_history"] = _slim_history(payload.get("sold_history"),
                                         payload["sold"])
    sbo = payload.get("sold_by_owner")
    if sbo:
        slim_sbo = {}
        for owner, d in sbo.items():
            dd = dict(d)
            dd["history"] = _slim_history(
                d.get("history"),
                {"date": d["date"], "buyers": d["buyers"],
                 "summary": d["summary"], "total": d["total"]})
            slim_sbo[owner] = dd
        slim["sold_by_owner"] = slim_sbo

    def _preview(bucket, _scope="total"):
        if not bucket:
            return bucket
        b = dict(bucket)
        # v6.2.91: reminder rows ride the slim payload (small:
        # one expiry day's names); the viewer's sent-marks are
        # read fresh here so a reload always shows true state.
        rem = b.get("reminder")
        if rem:
            rem = dict(rem)
            try:
                rem["marked"] = sorted(reminder_marked_names(
                    current_user()["username"], _scope,
                    rem.get("date") or ""))
            except Exception:
                rem["marked"] = []
            # v6.2.96: the REMINDER count shows UNSENT only (sent
            # rows stay in the list, marked). total stays the
            # full row count; unsent is the badge number.
            # v6.2.99: past groups carry their own sent-marks
            # (keyed by each group's expiry date = group date+1).
            for _pg in rem.get("past") or []:
                try:
                    _pdate = (datetime.strptime(_pg["date"], "%Y-%m-%d")
                              + timedelta(days=1)).strftime("%Y-%m-%d")
                    _pg["marked"] = sorted(reminder_marked_names(
                        current_user()["username"], _scope, _pdate))
                except Exception:
                    _pg["marked"] = []
            _marked = set(rem["marked"])
            rem["unsent"] = sum(
                1 for r in (rem.get("rows") or [])
                if r.get("name") not in _marked)
            b["reminder"] = rem
        for key in ("expiring", "low_gb", "expired"):
            b[key] = list(b.get(key) or [])[:OVERVIEW_PREVIEW_ROWS]
        return b

    slim["by_owner"] = {
        owner: _preview(b, owner)
        for owner, b in (payload.get("by_owner") or {}).items()}
    slim["total"] = _preview(payload.get("total"), "total")
    # v6.2.34 (fix): per-server expiring counts from the FULL lists,
    # BEFORE slimming — counting the 5-row preview rows undercounts
    # the per-server "N expiring" note on server cards (a preview
    # holds at most 5 rows per owner, so a server with 44 expiring
    # keys showed 3). One small int per server with expiring keys;
    # servers with none are absent (the client reads 0).
    # Reseller-scoped exactly like the rest of the payload:
    # by_owner only ever holds the caller's visible servers.
    # NOTE: the lists are capped at 100 rows per owner, so this
    # counts the capped lists — the same numbers v6.2.33 showed
    # (an owner over the cap still reports its TRUE total in
    # `totals`, never here).
    exp_by_server = {}
    for b in (payload.get("by_owner") or {}).values():
        for c in (b.get("expiring") or []):
            sid = str(c.get("server_id"))
            exp_by_server[sid] = exp_by_server.get(sid, 0) + 1
    slim["expiring_by_server"] = exp_by_server
    return slim


def _full_overview_payload():
    """v6.2.34 (item 3): the FULL (unslimmed) overview payload for
    one caller, sharing the main route's 60s scan: a fresh full
    cache hit returns it with no re-scan; otherwise it runs the
    same _compute_overview_payload() the main route runs (same
    counting, same sort orders, same reseller scoping — the scan
    itself only ever sees the caller's visible servers). Returns
    (payload, any_failed); only a successful scan is cached, so a
    partial scan never overwrites the last good full payload and
    the caller can fall back to it under the STALE_MAX_OVERVIEW
    rule, exactly like the main route does with its slim cache."""
    now = time.time()
    hit = _OVERVIEW_FULL_CACHE.get(owner_key())
    if hit and now - hit[0] < 60:
        # v6.2.59 (item 2): a cached full payload that lags the
        # mutation sequence is patched from the local DB (no scan)
        # before it is served — a stale payload must never overwrite
        # a newer mutation.
        seq = _overview_mutation_seq()
        if len(hit) >= 3 and hit[2] == seq:
            return hit[1], False
        state = _overview_patch_state()
        patched = _patch_overview_payload(
            hit[1], state, today_mm_date(), False, owner_key())
        _OVERVIEW_FULL_CACHE[owner_key()] = [hit[0], patched, seq]
        return patched, False
    payload, any_failed = _compute_overview_payload()
    if not any_failed:
        _OVERVIEW_FULL_CACHE[owner_key()] = [
            now, payload, _overview_mutation_seq()]
    return payload, any_failed


def _day_payload_from_full(payload, day, today):
    """The caller's day payload out of a FULL (unslimmed) payload:
    today -> payload['sold']; a past day -> its history day; a day
    with no sales -> an empty sold_payload for that date. v6.2.32
    (item 2): a day before SOLD_HISTORY_START is always empty —
    never stale or wrong numbers; Nov 28 itself returns its real
    rows."""
    if day < SOLD_HISTORY_START:
        return sold_payload([], day)
    if day == today:
        return payload["sold"]
    for d in (payload.get("sold_history") or {}).get("days") or []:
        if d["date"] == day.isoformat():
            return d
    return sold_payload([], day)


def _owner_day_payload(owner_day, day, today):
    """One reseller's day payload out of their FULL history bucket —
    same lookup as _day_payload_from_full, today stripped to the
    plain day shape (no owner/display/history keys). v6.2.32
    (item 2): a day before SOLD_HISTORY_START is always empty."""
    if day < SOLD_HISTORY_START:
        return sold_payload([], day)
    if day == today:
        return {"date": owner_day["date"], "buyers": owner_day["buyers"],
                "summary": owner_day["summary"],
                "total": owner_day["total"]}
    for d in (owner_day.get("history") or {}).get("days") or []:
        if d["date"] == day.isoformat():
            return d
    return sold_payload([], day)


def _day_totals(payload, day, today):
    """v6.2.30 (item 5): the total for one date exactly as the day
    view shows it — the caller's own day payload plus, for the
    admin, every reseller's day payload, all read off the same
    history-day totals the ?day= response carries (frozen ledger
    rows winning for their dates, same as _day_payload_from_full /
    _owner_day_payload). A reseller sees only their own day
    payload (their sold_by_owner is None)."""
    total = _day_payload_from_full(payload, day, today)["total"]
    sbo = payload.get("sold_by_owner")
    if sbo:
        for d in sbo.values():
            total += _owner_day_payload(d, day, today)["total"]
    return total


def _day_months(payload, day, today):
    """v6.2.37 (item 1): the months sold on one date, read off the
    SAME day payloads _day_totals reads — the caller's own day
    payload summary plus, for the admin, every reseller's day
    payload summary (summary buckets are months x count, so the
    months are sum(months * count)). A reseller sees only their
    own months (their sold_by_owner is None). A pre-floor day's
    payload is empty, so its months are 0 — never reconstructed
    (v6.2.32 rule)."""
    total = sum(s["months"] * s["count"]
                for s in (_day_payload_from_full(payload, day, today)
                          .get("summary") or []))
    sbo = payload.get("sold_by_owner")
    if sbo:
        for d in sbo.values():
            total += sum(s["months"] * s["count"]
                         for s in (_owner_day_payload(d, day, today)
                                   .get("summary") or []))
    return total


def _day_tvy(payload, day, today):
    """v6.2.30 (item 5): today_vs_yesterday for a ?day= view — the
    viewed day's total and the previous day's total, both read off
    the same history-day totals the day view itself renders, so
    the two numbers can never disagree. A day with no
    previous-day history reports 0, never blank (a date before
    the 30-day window simply has no history day). v6.2.37
    (item 1): also carries today_months / yesterday_months —
    the months sold on the viewed day and the previous day, read
    off the same day payloads (see _day_months)."""
    prev = day - timedelta(days=1)
    return {"today": _day_totals(payload, day, today),
            "yesterday": _day_totals(payload, prev, today),
            "today_months": _day_months(payload, day, today),
            "yesterday_months": _day_months(payload, prev, today)}


def _day_money(day_payload, owner):
    """v6.2.31 (item 5): the caller's money (Ks) for one viewed day —
    preset price x keys that day, read off the SAME day payload the
    day view renders. The summary counts are uncapped (only the
    buyers list caps at 200 — see sold_payload), so this equals
    summing _price_for_months over the raw rows, frozen ledger rows
    included: the money always agrees with the keys/months shown.
    A day with no sales -> 0, never blank. Admin callers never get
    this field (their ?day= response keeps the v6.2.30 shape).
    v6.2.40 (item 4): a day payload built by _compute_overview_payload
    carries "money" — the sum of _price_for_row over its raw rows
    (per-owner AND per-protocol, uncapped). Prefer it: it prices
    VLESS rows from the VLESS tiers. Payloads without it (old cached
    responses, empty fallbacks) fall back to the summary computation
    below, unchanged."""
    if isinstance((day_payload or {}).get("money"), int):
        return day_payload["money"]
    return sum(_price_for_months(owner, s["months"]) * s["count"]
               for s in (day_payload or {}).get("summary") or [])


def _admin_day_money(resp, day):
    """v6.2.33 (item 1): the ADMIN's per-owner money (Ks) for one
    viewed day — the same _day_money rule as the reseller's
    day_money, off the SAME day payloads the day view renders
    (the admin's own from resp["sold"], each reseller from their
    _owner_day_payload in resp["sold_by_owner"]). Keys are the
    owner usernames, exactly as today_money rows / sold_by_owner
    key them ("admin" for the admin's own); the owner set is the
    same fixed order today_money uses, plus any extra owner in
    the response, so a no-sales day still lists every owner at 0
    (never blank) and day_money_total is the sum. Returns None
    for a pre-floor day — the v6.2.32 rule: no money fields
    before 2026-11-28, never a reconstructed number."""
    if day < SOLD_HISTORY_START:
        return None
    by_owner = {}
    owners = ["admin", "sth28", "sbh04", "www93", "mk10", "xxx09",
              "mt95"]
    for owner in (resp.get("sold_by_owner") or {}):
        if owner not in owners:
            owners.append(owner)
    payloads = {"admin": resp.get("sold")}
    payloads.update(resp.get("sold_by_owner") or {})
    for owner in owners:
        by_owner[owner] = _day_money(payloads.get(owner), owner)
    return {"by_owner": by_owner, "total": sum(by_owner.values())}


# ---------------------------------------------------------------- v6.2.69: SBH sales behind WWW's blue tile
# WWW (www93) is SBH's (sbh04's) husband — the only spouse pair.
# The blue "Active keys" tile on WWW's dashboard opens SBH's day
# summary (summary only, never key names). The endpoint below serves
# it; the tile itself is wired in templates/dashboard.html +
# static/app.js with NO visual change (no TAP label, no lime frame).
# v6.2.72: WWW ONLY — the admin's own blue tile must NOT open the
# spouse view (user order 2026-12-11 02:44: "WWW အတွက်ပဲလေ"). The
# admin already sees every reseller's numbers in the channel boxes,
# so the admin needs no spouse view; the admin's tile behaves as it
# did before v6.2.69 (no tap action).
SPOUSE_OF = {"www93": "sbh04"}


def _spouse_day_summary(owner, day):
    """v6.2.69: one owner's day summary from the DB only — today
    reads sold_stage, a past day reads frozen sold_ledger. No scan:
    the overview scan is caller-scoped (a www93 scan never sees
    sbh04's servers), and a fresh scan per tap would be heavy. The
    rows are the same ones the dashboard's own day view renders, so
    a native key created moments ago reaches the stage on the next
    scan, exactly like every dashboard number. Money is the exact UI
    money rule: _price_for_row per row (actual price_ks wins, else
    the owner's own per-protocol preset). Returns
    (keys, months, money, summary) with summary = [{months, count}]
    ascending. A pre-floor day is empty zeros (v6.2.32 rule)."""
    if day < SOLD_HISTORY_START:
        return 0, 0, 0, []
    db = get_db()
    today = today_mm_date()
    table = "sold_stage" if day == today else "sold_ledger"
    rows = [dict(r) for r in db.execute(
        "SELECT months, protocol, gb, price_ks FROM %s "
        "WHERE sale_date=? AND owner=?" % table,
        (day.isoformat(), owner)).fetchall()]
    presets = get_user_presets(owner)
    money = sum(_price_for_row(owner, r, presets) for r in rows)
    buckets = {}
    months = 0
    for r in rows:
        m = r["months"]
        buckets[m] = buckets.get(m, 0) + 1
        months += m
    summary = [{"months": m, "count": buckets[m]}
               for m in sorted(buckets)]
    return len(rows), months, money, summary


@app.route("/api/spouse-day")
@login_required
def api_spouse_day():
    """v6.2.69: SBH's day summary for WWW's blue-tile tap — summary
    ONLY (keys / months / money / month buckets). Buyer names are
    never sent: the response carries no buyers list and no name.
    v6.2.72: WWW ONLY — caller must be www93 (spouse of sbh04), per
    the user's order 2026-12-11 02:44 ("WWW အတွက်ပဲလေ"). The admin
    gets 403 too: the admin's own blue tile must not open this view,
    and the admin already sees every reseller's numbers in the
    channel boxes. A ?owner= that differs from the caller's spouse
    is still 403. Date bounds match the ?day= contract: future or
    more than 29 days back -> 400."""
    u = current_user()
    spouse = SPOUSE_OF.get(u["username"])
    if not spouse:
        return jsonify({"ok": False, "error": "forbidden"}), 403
    owner = spouse
    _req_owner = (request.args.get("owner") or "").strip()
    if _req_owner and _req_owner != spouse:
        return jsonify({"ok": False, "error": "forbidden"}), 403
    raw_date = (request.args.get("date") or "").strip()
    today = today_mm_date()
    try:
        day = (datetime.strptime(raw_date, "%Y-%m-%d").date()
               if raw_date else today)
    except ValueError:
        return jsonify({"ok": False, "error": "bad date"}), 400
    if day > today or (today - day).days > 29:
        return jsonify({"ok": False,
                        "error": "date out of range"}), 400
    keys, months, money, summary = _spouse_day_summary(owner, day)
    return jsonify({"ok": True, "date": day.isoformat(), "owner": owner,
                    "keys": keys, "months": months, "money": money,
                    "summary": summary})


@app.route("/api/key-overview")
@key_api_auth
def api_key_overview():
    """Dashboard overview: TODAY-only main payload (see the v6.2.29
    contract above), one day on ?day=, or a no-scan staleness probe
    on ?check=1. The 60s cache + stale-on-failure rules from v6.2.12
    are unchanged; the scan itself lives in _compute_overview_payload."""
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    _maybe_cleanup_moved_grace_async()  # v6.2.96 grace expiry
    if request.args.get("check") == "1":
        ent = _overview_cache_entry()
        if not ent:
            return jsonify({"ok": True, "stale": True,
                            "version": APP_VERSION})
        etag = hashlib.sha256(
            json.dumps(ent[1], sort_keys=True,
                       ensure_ascii=False).encode()).hexdigest()[:16]
        return jsonify({"ok": True, "stale": False,
                        "checked_at": ent[0],
                        "version": APP_VERSION, "etag": etag})
    day_arg = request.args.get("day")
    if day_arg:
        try:
            day = datetime.fromisoformat(day_arg).date()
        except ValueError:
            return jsonify({"ok": False, "error": "bad day"}), 400
        today = today_mm_date()
        if day > today or (today - day).days > 29:
            return jsonify({"ok": False,
                            "error": "day out of range"}), 400
        now = time.time()
        key = (owner_key(), day_arg)
        hit = _SOLD_DAY_CACHE.get(key)
        if hit and now - hit[0] < 60:
            # v6.2.59 (item 2): a cached day response that lags the
            # mutation sequence is patched from the local DB (today
            # only — past days are never rewritten) before it is
            # served; a past-day response is only re-stamped.
            seq = _overview_mutation_seq()
            if len(hit) < 3 or hit[2] != seq:
                if day == today:
                    state = _overview_patch_state()
                    resp = _patch_day_response(
                        hit[1], state, today, owner_key())
                else:
                    resp = hit[1]
                _SOLD_DAY_CACHE[key] = [hit[0], resp, seq]
                return jsonify(resp)
            return jsonify(hit[1])
        if day == today:
            # Today rides the main payload's 60s cache when fresh —
            # a ‹ › tap back to today never re-scans the backends.
            # v6.2.59 (item 2): the entry helper patches a
            # mutation-lagging payload from the local DB first.
            ent = _overview_cache_entry()
            if ent:
                main = ent[1]
                resp = {"ok": True, "date": day_arg,
                        "sold": main["sold"],
                        "sold_by_owner": None, "partial": False,
                        # v6.2.30 (item 5): today rides the main
                        # payload, so its tvy rides along too — the
                        # main bar's Today/Yesterday, unchanged.
                        "today_vs_yesterday":
                            main.get("today_vs_yesterday")}
                if main.get("sold_by_owner"):
                    resp["sold_by_owner"] = {
                        o: {"date": d["date"], "buyers": d["buyers"],
                            "summary": d["summary"], "total": d["total"],
                            # v6.2.40 (item 4): the day payload's money
                            # rides along, so _admin_day_money prices
                            # today per-protocol too (d may predate the
                            # field — .get keeps old cached payloads
                            # working via the summary fallback).
                            "money": d.get("money")}
                        for o, d in main["sold_by_owner"].items()}
                # v6.2.31 (item 5): the caller's money for the viewed
                # day, off the SAME day payload the box renders
                # (reseller only — admin keeps the v6.2.30 shape,
                # no money on past days). v6.2.33 (item 1): the
                # admin gets per-owner money instead, off the same
                # payloads (their own from resp["sold"], each
                # reseller from resp["sold_by_owner"]).
                if current_user()["role"] != "admin":
                    resp["day_money"] = {
                        "date": day_arg,
                        "money": _day_money(
                            resp["sold"], current_user()["username"])}
                else:
                    _adm = _admin_day_money(resp, day)
                    if _adm is not None:
                        resp["day_money_by_owner"] = _adm["by_owner"]
                        resp["day_money_total"] = _adm["total"]
                _SOLD_DAY_CACHE[key] = [now, resp, ent[2]]
                return jsonify(resp)
        payload, any_failed = _compute_overview_payload()
        resp = {"ok": True, "date": day_arg,
                "sold": _day_payload_from_full(payload, day, today),
                "sold_by_owner": None, "partial": bool(any_failed),
                # v6.2.30 (item 5): the viewed day's Yesterday is
                # the previous day's total off the same history-day
                # totals as the day view itself (see _day_tvy).
                "today_vs_yesterday": _day_tvy(payload, day, today)}
        if payload.get("sold_by_owner"):
            resp["sold_by_owner"] = {
                o: _owner_day_payload(d, day, today)
                for o, d in payload["sold_by_owner"].items()}
        # v6.2.31 (item 5): the caller's money for the viewed day,
        # off the SAME day payload the box renders (reseller only —
        # admin keeps the v6.2.30 shape, no money on past days).
        # v6.2.33 (item 1): the admin gets per-owner money instead,
        # off the same payloads; a pre-floor day carries no money
        # fields (see _admin_day_money).
        if current_user()["role"] != "admin":
            resp["day_money"] = {
                "date": day_arg,
                "money": _day_money(
                    resp["sold"], current_user()["username"])}
        else:
            _adm = _admin_day_money(resp, day)
            if _adm is not None:
                resp["day_money_by_owner"] = _adm["by_owner"]
                resp["day_money_total"] = _adm["total"]
        _SOLD_DAY_CACHE[key] = [now, resp, _overview_mutation_seq()]
        return jsonify(resp)
    now = time.time()
    # v6.2.59 (item 2): the entry helper serves a fresh cached
    # payload — patched from the local DB when it lags a mutation —
    # with no backend scan at all.
    ent = _overview_cache_entry()
    if ent:
        _dash_last_known_save("overview", ent[1], ent[0])  # v6.2.84
        return jsonify(ent[1])
    # v6.2.34 (item 3): the scan is shared with the on-demand
    # /api/key-overview/lists endpoint — one scan per 60s serves
    # both, and the full payload is cached for the lists endpoint.
    payload, any_failed = _full_overview_payload()
    slim = _slim_overview_payload(payload)
    # v6.2.49 (item 12): the slim payload carries the scan's partial
    # flag, so the 23:58 recount can tell a partial scan from a
    # complete one (before, a stale-cache "ok" masked a missed
    # staging). The flag rides the cached payload too — it describes
    # the scan that produced it.
    slim["partial"] = bool(any_failed)
    # v6.2.12: stale-on-failure. A partial scan must never overwrite
    # the last good numbers: one slow backend used to swing Active
    # Keys 5,017 -> 4,409 and back on every refresh, because its four
    # entries (TH-XI / SBH-TH / WWW-TH / X-TH, one Marzban instance)
    # all counted 0 that round. Serve the previous payload instead;
    # only with no usable previous payload do we cache the fresh
    # partial.
    # v6.2.59 (item 2): the previous payload is patched to the
    # current mutation state first — a stale payload must never
    # overwrite a newer mutation.
    prev = OVERVIEW_CACHE.get(owner_key())
    if any_failed and prev and now - prev[0] <= STALE_MAX_OVERVIEW:
        seq = _overview_mutation_seq()
        state = _overview_patch_state()
        patched = _patch_overview_payload(
            prev[1], state, today_mm_date(), True, owner_key())
        OVERVIEW_CACHE[owner_key()] = [prev[0], patched, seq]
        _dash_last_known_save("overview", patched, prev[0])  # v6.2.84
        return jsonify(patched)
    OVERVIEW_CACHE[owner_key()] = [now, slim, _overview_mutation_seq()]
    _dash_last_known_save("overview", slim, now)  # v6.2.84
    return jsonify(slim)


@app.route("/api/key-overview/lists")
@key_api_auth
def api_key_overview_lists():
    """v6.2.34 (W1, item 3): the FULL capped-100 key lists, on
    demand — the frontend calls this when a section expands to
    "See all" OR before a bulk action (select-all / renew / delete)
    on that section, so "Select all" still means ALL keys, never
    just the 5 preview rows the slimmed main payload carries.
      GET /api/key-overview/lists?which=<expiring|low_gb|expired>
          &owner=<owner username, or empty/absent for the merged
          total lists>
      -> {ok, which, owner, rows, total}
      which: the list to return (bad value -> 400 bad which).
      owner: "" (or absent) = the merged `total` lists across all
        VISIBLE servers; a username = that owner's `by_owner`
        bucket (an unknown owner -> rows [], total 0). The owner
        echo in the response is the requested value ("" for total).
      rows: the FULL list, capped at OVERVIEW_LIST_CAP (100), in
        the SAME sort order as the overview — expiring soonest
        first, low_gb least remaining first, expired most recently
        expired first.
      total: the TRUE total count for that list (from the bucket's
        `totals`, never len(rows)) — it can exceed 100, and it can
        exceed len(rows) whenever the list is capped.
    Reseller scoping is exactly the overview's: the scan only ever
    sees the caller's visible servers, so a reseller's `total` is
    their own servers only, and asking for another owner's bucket
    is 403 (not your owner). A reseller asking for their own
    username gets their own bucket. The 60s full-payload cache is
    shared with the main route, so a tap within 60s of the
    dashboard load re-scans nothing; on a partial scan the last
    good full payload is served when it is within
    STALE_MAX_OVERVIEW, mirroring the main route's stale rule."""
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    which = request.args.get("which") or ""
    if which not in ("expiring", "low_gb", "expired"):
        return jsonify({"ok": False, "error": "bad which"}), 400
    owner = request.args.get("owner") or ""
    u = current_user()
    if u["role"] != "admin" and owner and owner != u["username"]:
        return jsonify({"ok": False, "error": "not your owner"}), 403
    now = time.time()
    payload, any_failed = _full_overview_payload()
    if any_failed:
        prev = _OVERVIEW_FULL_CACHE.get(owner_key())
        if prev and now - prev[0] <= STALE_MAX_OVERVIEW:
            # v6.2.59 (item 2): patch the stale full payload to the
            # current mutation state before serving it.
            seq = _overview_mutation_seq()
            state = _overview_patch_state()
            payload = _patch_overview_payload(
                prev[1], state, today_mm_date(), False, owner_key())
            _OVERVIEW_FULL_CACHE[owner_key()] = [
                prev[0], payload, seq]
    if owner:
        bucket = (payload.get("by_owner") or {}).get(owner)
        if not bucket:
            return jsonify({"ok": True, "which": which, "owner": owner,
                            "rows": [], "total": 0})
    else:
        bucket = payload.get("total") or {}
    total_key = {"expiring": "expiring_3d", "low_gb": "low_gb",
                 "expired": "expired"}[which]
    rows = list((bucket.get(which) or [])[:OVERVIEW_LIST_CAP])
    total = (bucket.get("totals") or {}).get(total_key, 0)
    return jsonify({"ok": True, "which": which, "owner": owner,
                    "rows": rows, "total": total})


def reminder_marked_names(username, owner_scope, expiry_date):
    """v6.2.91: names this user marked reminder-sent for one
    owner scope + expiry date."""
    try:
        rows = get_db().execute(
            "SELECT name FROM reminder_marks WHERE username=? "
            "AND owner_scope=? AND expiry_date=?",
            (username, owner_scope, expiry_date)).fetchall()
    except Exception:
        return set()
    return {r["name"] for r in rows}


def set_reminder_mark(username, owner_scope, name, expiry_date,
                      marked):
    db = get_db()
    if marked:
        db.execute(
            "INSERT OR REPLACE INTO reminder_marks "
            "(username, owner_scope, name, expiry_date, marked_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (username, owner_scope, name, expiry_date,
             int(time.time())))
    else:
        db.execute(
            "DELETE FROM reminder_marks WHERE username=? "
            "AND owner_scope=? AND name=? AND expiry_date=?",
            (username, owner_scope, name, expiry_date))
    db.commit()


@app.route("/api/reminder-mark", methods=["POST"])
@key_api_auth
def api_reminder_mark():
    """v6.2.91: mark/unmark 'reminder sent' for one key in the
    ဒီနေ့ Reminder ပို့ရန် list. Persisted per user + owner scope
    + key name + expiry date. A reseller may only mark their
    own scope; admin any scope (incl. "total")."""
    body = request.get_json(silent=True) or {}
    owner = str(body.get("owner") or "")
    name = str(body.get("name") or "").strip()
    expiry_date = str(body.get("expiry_date") or "")
    marked = bool(body.get("marked"))
    if not name or not re.fullmatch(r"\d{4}-\d{2}-\d{2}",
                                    expiry_date):
        return jsonify({"ok": False, "error": "bad body"}), 400
    u = current_user()
    if u["role"] != "admin" and owner != u["username"]:
        return jsonify({"ok": False, "error": "not your owner"}), 403
    set_reminder_mark(u["username"], owner, name, expiry_date,
                      marked)
    return jsonify({"ok": True, "owner": owner, "name": name,
                    "expiry_date": expiry_date, "marked": marked})


def _sold_proto_gb(server_type, client):
    """v6.2.40 (item 4): a live client's (protocol, gb) for sold-row
    pricing. 3X-UI merged records carry protocol "outline" / "vless" /
    "both" (see merge_xui_clients); a pure-VLESS row stores its GB
    (limit // 1 GiB) so the VLESS tier can match exactly. Marzban
    rows are Shadowsocks — protocol "outline", gb None (priced by the
    Outline months tier, the existing convention). A dual ("both")
    row prices as Outline, so its gb stays None."""
    proto = (client.get("protocol") or "outline") \
        if server_type == "xui" else "outline"
    gb = None
    if proto == "vless":
        limit = client.get("limit") or 0
        gb = int(limit // 1073741824) if limit else None
    return proto, gb


def _reminder_dedupe(rows_in):
    seen, rows = set(), []
    for r in sorted(rows_in or [],
                    key=lambda x: x["name"].lower()):
        _k = (r["name"], r.get("server_id"))
        if _k in seen:
            continue
        seen.add(_k)
        rows.append(r)
    return rows


def _reminder_bucket(rem, date_iso, tomorrow_iso, past_dates=()):
    """v6.2.99: one scope's reminder payload — today's rows
    (expiring today+1), tomorrow preview count (today+2), and
    the previous 5 days' reminder groups (expired keys kept
    while still on the server), newest first."""
    rem = rem or {"rows": [], "tomorrow": 0, "past": {}}
    rows = _reminder_dedupe(rem.get("rows"))
    past = []
    for _d in past_dates:
        _prows = _reminder_dedupe((rem.get("past") or {}).get(_d))
        past.append({"date": _d, "total": len(_prows),
                     "rows": _prows[:200]})
    return {"date": date_iso, "tomorrow_date": tomorrow_iso,
            "tomorrow": int(rem.get("tomorrow") or 0),
            "total": len(rows), "rows": rows[:200],
            "past": past}


def _compute_overview_payload():
    """v6.2.29 (W1, item 2): the scan behind /api/key-overview, split
    out of the route so the main payload, the on-demand ?day= fetch and
    the ?check=1 staleness probe share one counting path. Returns
    (payload, any_failed) — the FULL payload, 30-day histories included;
    the route slims it before caching/sending. One parallel scan of all
    visible servers computing the dashboard
    stats + the three key lists in a single pass (replaces the old
    7-day /api/expiring scan for the dashboard):
      stats: active keys, keys expiring within 3 days, expired keys
        (v6.2.58 item 2: ONLY the viewing owner's own keys — the
        admin's cards are KHP-only, not global — feeds the 4 stat
        cards), plus "online" (v6.1.3): keys connected right now,
        counted from the same scan (3X-UI onlines endpoint /
        Marzban online_at) — feeds the "Online now" strip. The
        TOTAL sections below stay global aggregates.
      by_owner: owner -> {totals, expiring, low_gb, expired} — the same
        three lists SCOPED to one owner (the Super Admin's own servers,
        or one reseller's servers). The dashboard renders the three
        sections inside each owner/channel group from its own bucket, so
        a section header count is that owner's TRUE total and agrees
        with the stat cards; each list is capped at 100 rows.
      per_server_online (v6.1.4): server_id -> keys connected right
        now on THAT server, counted from the same scan with the same
        per-client check as stats["online"]; null when that server's
        scan failed (down/unreachable) — the client never shows a
        fake number. A reseller's map covers only their own servers.
        (v6.2.58 item 2: the per-entry counts no longer sum to
        stats["online"] — stats is once-per-backend per owner, the
        per-server counts are per entry.)
      total (v6.1.2): the same three lists MERGED across all visible
        servers (the admin's 54; a reseller's own servers only), same
        sort orders, same 100-row cap; totals are the TRUE global
        counts (they agree with stats). The dashboard renders these as
        the TOTAL EXPIRING / TOTAL LOW GB / TOTAL EXPIRED sections
        below the MY SERVERS / OTHER groups (admin only). Built
        server-side so the client never sums per-owner lists (it would
        double-count the capped lists).
      expiring: not expired, expiry within 3 days (soonest first).
      low_gb: not expired, 0 < remaining <= 10 GB (least remaining first).
      expired: expiry passed OR used >= limit (most recently expired
        first); each row carries expired_reason "date" or "gb".
    Classification (per the user's rules):
      expired = (expiry and expiry <= now) OR (limit and used >= limit)
      active  = enable AND expiry in the future AND used < limit
    Lists are capped at 100 rows each; the stats/totals counts are the
    TRUE totals, not the capped lengths."""
    now = time.time()
    _visible = list_servers()
    servers = [get_server(s["id"]) for s in _visible]
    created_maps = {s["id"]: created_map(s["id"]) for s in servers}
    meta_maps = {s["id"]: key_meta_map(s["id"]) for s in servers}
    # v6.2.57 (item 2): the TG/VB channel per server, so the
    # overview rows can carry the pill; (item 4) the latest move
    # INTO each server per key, so a moved key's lifetime usage
    # (carried + live) drives its classification.
    channel_maps = {s["id"]: channel_map(s["id"]) for s in servers}
    latest_move_maps = {s["id"]: latest_move_for_server(s["id"])
                        for s in servers}
    # v6.2.96: moved-old grace keys (excluded from every total /
    # list / sale — the customer counts once, on the target) and
    # carried-usage records for the lifetime display.
    _grace_backend_names = grace_backend_names()
    carried_maps = {s["id"]: key_carried_map(s["id"])
                    for s in servers}
    # v6.2.19 (item 4): owner -> channel display name, for the
    # per-reseller sold payload (admin only, below).
    owner_display = {s["owner"]: (s.get("owner_display") or s["owner"])
                     for s in _visible}
    # v6.2.9: TODAY'S SOLD KEY — panel sales only (swaps excluded);
    # the box shows the CALLER's own servers only (admin: his own).
    # v6.2.10 (item 2): the same scan also feeds SOLD KEYS history —
    # every sale in the last 30 days, bucketed by Yangon date.
    today = today_mm_date()
    me = current_user()["username"]
    sold_maps = {s["id"]: sold_created_map(s["id"]) for s in servers}
    # v6.3.00: true-issue-time evidence for KEYS TO CHECK (a move
    # arrival / first-sight stamp is never a creation time).
    _orig_candidates = original_created_candidates()
    swap_maps = {s["id"]: swap_names(s["id"]) for s in servers}
    # v6.2.22 (W2): moves are never sales either (see move_names),
    # and moves OUT of a server carry the original sale's
    # attribution (see _move_sale_attribution) so it keeps counting
    # on the original server/day after the key is gone from there.
    move_maps = {s["id"]: move_names(s["id"]) for s in servers}
    # v6.2.49 (item 4): credit keys are never sales until paid
    # (see credit_names).
    credit_maps = {s["id"]: credit_names(s["id"]) for s in servers}
    # v6.2.49 (item 9): the ACTUAL price paid per panel-created key,
    # so a sold row prices at what the customer really paid instead
    # of the preset. One query for all scanned servers; the lookup
    # below tries the row's own entry first, then any entry on the
    # same backend (a tagged key's row may sit on the tag owner's
    # entry while the scan reads another entry of the backend).
    _price_map = {}
    if servers:
        _ph = ",".join("?" for _ in servers)
        for _r in get_db().execute(
                "SELECT server_id, name, actual_price_ks FROM panel_keys "
                "WHERE actual_price_ks > 0 AND server_id IN (%s)" % _ph,
                tuple(s["id"] for s in servers)).fetchall():
            _price_map[(_r["server_id"], _r["name"])] = _r["actual_price_ks"]
    move_out_maps = {s["id"]: moves_from_server(s["id"])
                     for s in servers}
    # v6.2.14: shared-backend attribution — which entry created each
    # panel sale (see panel_add_owners), and which entries share each
    # backend (see backend_entry_ids).
    add_owners = panel_add_owners()
    # v6.2.67 (item 3): names with a NON-STAMP panel_keys row
    # (move/credit/swap) on any entry, and names with ANY panel_keys
    # row at all — the live loop's sibling-stamp skip and the
    # refined no-guess rule below need both (see
    # panel_nonsale_owners / panel_row_owners).
    nonsale_owners = panel_nonsale_owners()
    row_owners = panel_row_owners()
    all_backend_ids = backend_entry_ids()
    # v6.2.53 (item 3): who issued / moved each panel key (see
    # panel_issuers) — the live loop and the move-out re-add below
    # both need it, so both maps are built once here.
    # v6.2.76: heal blank-issuer move/swap/credit rows BEFORE
    # the issuer maps are built, so a KoKyawHtet-shape key
    # buckets to its audit-proven actor on the FIRST scan and
    # never lands in the unassigned backfill.
    try:
        _rdb = get_db()
        if repair_blank_issuers(_rdb):
            _rdb.commit()
    except Exception as exc:  # noqa: BLE001
        print("v6.2.76 blank-issuer repair failed: %r" % (exc,),
              file=sys.stderr, flush=True)
    issuer_map = panel_issuers("add")
    move_issuer_map = panel_issuers("move")
    # v6.2.76: LIST bucketing sees move issuers too (the server
    # page already merges them) — a moved key whose issuer rode
    # to the destination row must show in its owner's expired /
    # expiring / low-GB lists, not vanish as uncertain.
    _list_issuer_map = dict(issuer_map)
    for _k, _v in move_issuer_map.items():
        _list_issuer_map.setdefault(_k, _v)
    for _k, _v in panel_issuers("moved_grace").items():
        _list_issuer_map.setdefault(_k, _v)
    # v6.2.51 (item 3): which names are PENDING panel credits, per
    # entry (see panel_credit_owners) — the live loop and the
    # move-out re-add below both need it, so it is built once here.
    credit_owners = panel_credit_owners()
    # v6.2.58 (item 4): which names are ticked "Don't count this key
    # as a sale", per entry (see dont_count_owners) — the live loop
    # and the move-out re-add below both need it, so it is built
    # once here.
    dc_owners = dont_count_owners()
    # v6.2.58 (item 8): the move path per key (see move_path_map) —
    # the live loop and the move-out re-add below both need it, so
    # it is built once here. latest_move_dest_map is the tap target
    # (the key's CURRENT server); _visible_ids/_visible_names keep
    # a reseller from being pointed at a server they cannot open.
    _move_paths = move_path_map()
    _latest_move_dest = latest_move_dest_map()
    _visible_ids = {s["id"] for s in servers}
    _visible_names = {s["id"]: s["name"] for s in servers}
    # v6.2.51 (item 3): server id -> backend key, for the re-add
    # guard (a moved credit's debt lives on the DESTINATION
    # backend, not the source's).
    _sid_to_backend = {sid: bk for bk, sids in all_backend_ids.items()
                       for sid in sids}
    sold_all = []
    # v6.2.19 (item 4): the same sold rows, bucketed by OWNER — the
    # admin's per-reseller TODAY'S SOLD KEY list. sold_all (the
    # caller's own rows, below) is derived from this after the loop,
    # so the caller's own box / history / ledger behave exactly as
    # before.
    sold_by_owner_rows = {}
    # v6.2.46: TAG-FIRST attribution. A tagged key is appended ONCE
    # per backend, to its TAG owner's bucket — never once per entry.
    # _sold_tagged_seen keys (backend, name); _backend_owner_entry
    # maps (backend, owner) -> that owner's entry on the backend, so
    # a row bucketed to the tag owner points at the tag owner's entry
    # (the buyer tap jumps to a server the owner can actually open).
    _sold_tagged_seen = set()
    # v6.2.75: backend owners (ALL entries) + unassigned state,
    # read once — the hard rule and the ask-the-admin list.
    _backend_owners = backend_owners_map()
    _unassigned_map = unassigned_state_map()
    # v6.2.76: sales-record proof, read once for the whole scan.
    _proof_map = sales_record_proof_map()
    _credit_map = credit_owner_map()
    # v6.2.76: one-time pre-existing-uncertain backfill — while
    # the flag is unset, the classification loop records EVERY
    # live uncertain key into unassigned_sales (cutoff bypassed);
    # the flag sets after the first complete ADMIN scan (admin
    # sees every backend; a reseller scan must not complete it).
    _backfill_pending = not get_db().execute(
        "SELECT value FROM meta WHERE "
        "key='unassigned_backfill_v6276'").fetchone()
    _unassigned_actions = []  # (kind, bk, row, reason, first_seen)
    _backend_owner_entry = {}
    for _s in servers:
        _backend_owner_entry.setdefault(
            (backend_key(_s), _s["owner"]), _s)

    def scan(full):
        # v6.2.12: this runs once per BACKEND (see backends below),
        # not once per server entry — TH-XI / SBH-TH / WWW-TH / X-TH
        # are one Marzban instance, so four identical /api/users
        # fetches used to hammer it every refresh.
        try:
            client = make_client(full)
            if full["type"] == "xui":
                # v6.1.5: ONE record per customer (email) — a dual
                # Outline+VLESS customer counts once in every total
                # below (total/active/expiring/expired/low/online).
                clients = client.list_merged_clients()
                try:
                    online = client.online_emails()
                except Exception:  # noqa: BLE001
                    online = None
                return clients, online, True
            return client.list_users(), None, True
        except Exception:  # noqa: BLE001
            return [], None, False

    def bucket(buckets, owner):
        return buckets.setdefault(
            owner, {"n_expiring": 0, "n_low": 0, "n_expired": 0,
                    "expiring": [], "low_gb": [], "expired": []})

    active = 0
    total = 0
    n_online = 0
    n_expiring = n_low = n_expired = 0
    # v6.2.58 (item 2): owner -> {total, active, online} — the top
    # stat cards count ONLY the viewing owner's own keys (admin's
    # cards are KHP-only, not global). Expiring / low-GB / expired
    # come from the per-owner buckets below (by_owner totals), so
    # the cards and the bottom bars can never disagree. The GLOBAL
    # counters above stay for the TOTAL sections (total_bucket).
    _owner_stats = {}
    # v6.2.57 (item 3): (backend, name) keys already classified —
    # the classification below counts and lists each key ONCE per
    # backend, bucketed by the KEY's owner (not the server entry's).
    # Before this, a shared-backend key landed in EVERY entry
    # owner's list (SBH's EXPIRED KEY list held X- and WW-tagged
    # keys) and was counted once per entry.
    _class_seen = set()
    # v6.2.25 (W4, q): keys over 90% GB used (admin only) — counted
    # in this same scan, never a second pass. A key counts once per
    # BACKEND (shared-backend entries share one client list, so the
    # (backend, name) key dedupes the 4 TH entries); expired keys
    # (used >= limit) are already out by the is_expired branch.
    over90_keys = []
    over90_seen = set()
    over90_count = 0
    # v6.2.49 (item 5): CHECK KEYS warnings, collected in the same
    # scan — one row per key per backend, bucketed by owner (see the
    # collection loop inside `if ok:` below).
    _check_by_owner = {}
    _check_seen = set()
    _check_presets = {}
    per_server_online = {}
    buckets = {}
    # v6.2.99: reminder collectors — keys expiring exactly
    # Yangon today+1 (today's reminder list), count for
    # today+2 (tomorrow preview), plus the previous 5 days'
    # reminder groups: reminder day D covered expiry D+1, so
    # past group dates are today-1..today-5 with expiry
    # today..today-4. Expired keys stay listed while still
    # on the server (forgotten-reminder review).
    _rem_today = today_mm_date()
    _rem_date = (_rem_today + timedelta(days=1)).isoformat()
    _rem_tomorrow = (_rem_today + timedelta(days=2)).isoformat()
    _rem_past_dates = [(_rem_today - timedelta(days=_i)).isoformat()
                       for _i in range(1, 6)]
    _rem_past_expiry = {
        (_rem_today + timedelta(days=1 - _i)).isoformat():
        _rem_past_dates[_i - 1] for _i in range(1, 6)}
    _rem_by_owner = {}
    _rem_total = {"rows": [], "tomorrow": 0, "past": {}}
    # v6.2.77: legacy backends (shared-sold before TH157-
    # OUTLINE) are all-visible in the dashboard lists again —
    # a legacy key's expired/expiring/low-GB/CHECK row goes to
    # EVERY backend owner's bucket, not only its bucket
    # owner's. Sales staging and owner stats are unchanged
    # (bucket owner only); _total_rows keeps the merged total
    # lists one-row-per-key exactly as before.
    _legacy_bks = legacy_backend_key_strs()
    _total_rows = {"expiring": [], "low_gb": [], "expired": []}
    # v6.2.12: fetch each backend ONCE and share the client list
    # across the entries on it (same 4x TH backend). The per-entry
    # loop below still buckets by each entry's own owner/country/
    # server id — only the network fetch is shared, and a backend
    # that fails fails the same way for all its entries (no more
    # two-of-four flapping). The shared list is only read here
    # (public_client copies), never mutated.
    backend_groups = {}
    for s in servers:
        backend_groups.setdefault(backend_key(s), []).append(s)
    backend_firsts = [g[0] for g in backend_groups.values()]
    scan_results = {}
    with ThreadPoolExecutor(max_workers=25) as pool:
        for full, res in zip(backend_firsts,
                             pool.map(scan, backend_firsts)):
            scan_results[backend_key(full)] = res
    # v6.2.85: the dashboard scan already paid for every backend
    # list — warm the search cache so global search answers from
    # known data first instead of re-scanning ~55 backends.
    for _full in backend_firsts:
        _cl, _on, _ok = scan_results[backend_key(_full)]
        if _ok:
            _warm_search_cache(_full, _cl, _on)
    # v6.2.87: auto-clear orphan credit records — a credit key
    # deleted outside the panel (native 3X-UI/Marzban) leaves its
    # debt row behind forever. Only backends that ANSWERED this
    # scan can prove a key gone; a down backend's credits stay.
    try:
        reconcile_orphan_credits(
            # v6.2.99: grace old key proves nothing live either
            {_bk: {c["name"] for c in _cl
                   if (_bk, c["name"]) not in _grace_backend_names}
             for _bk, (_cl, _on, _ok) in scan_results.items() if _ok},
            now=int(now))
    except Exception as exc:  # noqa: BLE001
        print("v6.2.87 credit reconcile failed: %r" % (exc,),
              file=sys.stderr, flush=True)
    # v6.2.78: per-server ACTIVE key counts for the bot's server
    # buttons (user 2026-12-11 17:32 — active only, never the
    # panel_keys total that includes expired/disabled). Active is
    # the web definition, counted in the classification loop
    # below: enabled AND not expired (expiry in the future or
    # none) AND used < limit. The count lands on the entry whose
    # key LIST shows the key: every entry on a legacy backend
    # (all-visible), the bucket owner's entry on TH157/future
    # (issuer-own), nowhere for an unassigned key. Entry lookup
    # is across ALL servers (a reseller scan still counts the
    # admin entry on their shared backend correctly); only
    # backends that ANSWERED get a count — a down backend keeps
    # its last stored count instead of a fake 0. The merged map
    # persists in meta (bot_active_counts_v6278) so
    # /api/bot/servers answers without a scan; the payload copy
    # below is restricted to the caller's visible servers.
    _entries_by_backend = {}
    _entry_by_backend_owner = {}
    for _r in get_db().execute(
            "SELECT id, type, base_url, panel_path, owner "
            "FROM servers").fetchall():
        _bk0 = backend_key(dict(_r))
        _entries_by_backend.setdefault(_bk0, []).append(_r["id"])
        _entry_by_backend_owner.setdefault(
            (_bk0, _r["owner"]), _r["id"])
    per_server_active = {}
    for _bk0, (_cl0, _on0, _ok0) in scan_results.items():
        if _ok0:
            for _sid0 in _entries_by_backend.get(_bk0, []):
                per_server_active[_sid0] = 0
    # v6.2.40 (item 4): (protocol, gb) for every live client, from the
    # already-fetched scan lists — NO extra server fetch. By server
    # (for the ledger backfill) and by name, first-wins (for move-out
    # re-adds: the key lives on its destination server now, so the
    # origin's re-add takes the protocol from the live copy).
    _scan_by_server = {}
    _scan_by_name = {}
    for _bk, (_cl, _on, _ok) in scan_results.items():
        if not _ok:
            continue
        _type = _bk[0]
        for _s in backend_groups.get(_bk, []):
            _per = _scan_by_server.setdefault(_s["id"], {})
            for _c in _cl:
                # v6.2.99: grace old key (20GB cap) must never
                # supply protocol/GB for a sale or ledger backfill.
                if (_bk, _c.get("name")) in _grace_backend_names:
                    continue
                _p, _g = _sold_proto_gb(_type, _c)
                _per[_c["name"]] = (_p, _g)
                _scan_by_name.setdefault(_c["name"], (_p, _g))
    # v6.2.58 (item 1, Su rule): every live client name on ANY
    # backend (FULL live names — the Aungw lesson), for the
    # move-out re-add below: a key on no live list anywhere was
    # deleted from its last server and must not be re-added from
    # its move record. Only meaningful when every backend answered
    # — a down backend's keys are unknown, never assumed gone.
    _all_live_names = set()
    _all_backends_ok = True
    for _bk, (_cl, _on, _ok) in scan_results.items():
        if not _ok:
            _all_backends_ok = False
            continue
        for _c in _cl:
            # v6.2.99: the grace old key is only a 24h continuity
            # placeholder — it must not keep a target-deleted
            # key's sale alive in any list (bbbbby lesson).
            if (_bk, _c.get("name")) in _grace_backend_names:
                continue
            _all_live_names.add(_c["name"])
    any_failed = False
    for full, (clients, online, ok) in (
            (s, scan_results[backend_key(s)]) for s in servers):
        if not ok:
            any_failed = True
        created = created_maps[full["id"]]
        meta = meta_maps[full["id"]]
        # v6.2.57 (item 3): the bucket line below stays — it makes
        # sure every visible entry's owner has a bucket even when
        # they have no keys in any list. The classification itself
        # buckets by the KEY's owner (see _rb), not the entry's.
        b = bucket(buckets, full["owner"])
        _bk = backend_key(full)
        _moves_here = latest_move_maps[full["id"]]
        n_server_online = 0
        for c in clients:
            # v6.2.96: a moved-old grace key counts nowhere here —
            # not total/active/online, no list, no reminder. The
            # same customer already counts on the target server.
            if (_bk, c.get("name")) in _grace_backend_names:
                continue
            # v6.2.57 (item 3): one count per key per backend. The
            # per-server online count stays per-entry (it is
            # per-server by design), but the GLOBAL online count
            # and every other total count a key once.
            _dk = (_bk, c.get("name"))
            _first = _dk not in _class_seen
            if _first:
                _class_seen.add(_dk)
            # v6.2.58 (item 2): the key's OWNER owns the row —
            # issuer first, then tag, then untagged-shared -> admin
            # (the same rule as the sold rows, see _list_key_owner).
            # Computed here, once per key, so the online / total /
            # active counters below can bucket by owner too.
            _owner = _list_key_owner(c["name"], full,
                                     _list_issuer_map,
                                     all_backend_ids,
                                     _backend_owners,
                                     _unassigned_map, _proof_map,
                                     _credit_map)
            _ost = _owner_stats.setdefault(
                _owner, {"total": 0, "active": 0, "online": 0})
            if c.get("online") is True or (
                    online is not None and c.get("name") in online):
                n_server_online += 1
                if _first:
                    n_online += 1
                    _ost["online"] += 1
            if not _first:
                continue
            # v6.2.76: every live key lands in exactly one
            # bucket — an owner's list, or the admin's
            # unassigned ask list. An uncertain key (no issuer /
            # tag / credit owner / sales-record proof) records
            # into unassigned_sales from THIS classification
            # pass, so keys the sold loop never sees (no expiry,
            # older than 30 days, personal keys like
            # KOHEIN_KOHEIN) still surface for the admin to
            # assign. While the one-time backfill flag is unset
            # the v6.2.75 first-seen cutoff is bypassed, so
            # PRE-EXISTING uncertain keys enter too; afterwards
            # only keys first seen since the cutoff enter. Only
            # keys present in this scan are recorded — long-dead
            # keys never flood the list. The Khin trio never
            # enters. months=0 (no expiry / Don't-count / swap /
            # move arrival / change- or credit-tagged / test)
            # means assign decides ownership only, books no
            # sale. A pending row whose key now buckets to a
            # proven owner auto-resolves (no double booking).
            _ust = _unassigned_map.get(
                (_backend_key_str(_bk), c["name"]))
            if _owner == "unassigned" \
                    and c["name"] not in KHIN_TRIO \
                    and not is_test_key(c["name"]):
                _c_created = (c.get("created_at")
                              or created.get(c["name"]) or 0)
                _c_exp = c.get("expiry") or 0
                _c_months = 0
                if _c_created and _c_exp and \
                        (_c_exp - _c_created) >= 15 * 86400 and \
                        not is_test_key(c["name"]) and \
                        not is_change_key(c["name"]) and \
                        not is_credit_tagged(c["name"]) and \
                        not dont_count_sids_on_backend(
                            c["name"],
                            all_backend_ids.get(_bk, ()),
                            dc_owners) and \
                        not nonsale_sids_on_backend(
                            c["name"],
                            all_backend_ids.get(_bk, ()),
                            nonsale_owners):
                    _c_months = months_for_duration(
                        _c_created, _c_exp) or 0
                _c_proto, _c_gb = _sold_proto_gb(
                    full["type"], c)
                _unassigned_actions.append((
                    "record", _bk, {
                        "server_id": full["id"],
                        "key": c["name"], "months": _c_months,
                        "country": full["country"],
                        "server": full["name"],
                        "created_at": _c_created,
                        "protocol": _c_proto, "gb": _c_gb,
                        "price_ks": 0},
                    "pre-existing uncertain (v6.2.76 backfill)"
                    if _backfill_pending else
                    "shared backend, no issuer/tag/proof",
                    _c_created, _backfill_pending))
            elif _ust and _ust[0] == "pending" \
                    and _owner != "unassigned":
                _unassigned_actions.append((
                    "resolve", _bk,
                    {"key": c["name"], "owner": _owner}, "", 0))
            total += 1
            _ost["total"] += 1
            # v6.2.57 (item 4): the lifetime usage (carried + live,
            # original limit) drives the classification, so a moved
            # key expires by GB exactly when its live use reaches
            # the remaining GB.
            _ca = _with_carried(
                c, effective_carried(
                    full["id"], c["name"],
                    _moves_here.get(c["name"]),
                    carried_maps.get(full["id"])))
            exp = _ca.get("expiry") or 0
            used = _ca.get("used") or 0
            limit = _ca.get("limit") or 0
            enable = _ca.get("enable", True)
            # v6.2.57 (item 3): the key's OWNER owns the row (see
            # the _owner computation at the top of this loop — the
            # same rule as the sold rows). The row points at the
            # owner's entry on the backend, so the tap opens a
            # server the owner can actually open.
            _row_entry = _backend_owner_entry.get((_bk, _owner)) or full
            _rb = bucket(buckets, _owner)
            _rcreated = created_maps[_row_entry["id"]]
            _rmeta = meta_maps[_row_entry["id"]]
            _rchannels = channel_maps[_row_entry["id"]]
            # v6.3.03: dashboard lists are TRUE-OWNER ONLY —
            # REMINDER / EXPIRING / UNDER 10GB / EXPIRED go to
            # the one true owner's bucket (issuer -> credit ->
            # tag rule; untagged shared = admin; MK/WWW backend
            # untagged = mk10), never legacy all-visible copies
            # to every backend owner (SBH-tag keys in WWW's
            # REMINDER). Server-page legacy visibility is
            # unchanged. The merged total keeps ONE row.
            _true_owner = dashboard_list_owner(
                c["name"], full, _owner,
                issuer=issuer_for_backend(
                    c["name"], all_backend_ids.get(_bk, ()),
                    _list_issuer_map),
                backend_owners=_backend_owners.get(_bk),
                credit_owner=_credit_map.get(
                    (_backend_key_str(_bk), c["name"])))
            _list_owners = [_true_owner] if _true_owner else []
            if _true_owner:
                _row_entry = _backend_owner_entry.get(
                    (_bk, _true_owner)) or _row_entry
                _rcreated = created_maps[_row_entry["id"]]
                _rmeta = meta_maps[_row_entry["id"]]
                _rchannels = channel_maps[_row_entry["id"]]

            def _append_list(which, nkey, extra):
                for _lo in _list_owners:
                    _le = _backend_owner_entry.get(
                        (_bk, _lo)) or full
                    _lb = bucket(buckets, _lo)
                    _lb[nkey] += 1
                    _lpc = public_client(
                        _le["id"], _ca,
                        created_maps.get(_le["id"], {}).get(
                            c["name"]),
                        _is_new_for(
                            meta_maps.get(_le["id"], {}), _ca,
                            now),
                        moved=(latest_move_maps.get(
                            _le["id"], {}).get(c["name"])
                            or _moves_here.get(c["name"])),
                        channel=channel_maps.get(
                            _le["id"], {}).get(c["name"]))
                    _lpc["server_name"] = _le["name"]
                    _lpc.update(extra)
                    _lb[which].append(_lpc)
                    _total_rows[which].append(_lpc)

            # v6.2.99: reminder collection runs BEFORE the
            # expired continue — past-5-days groups keep
            # expired keys while they still sit on the server.
            if exp:
                # v6.3.14 item 14: REMINDER date = last usable day.
                # Panel 3X-UI expiry is named+1 00:00, old native
                # 3X-UI calendar date expires end of previous day,
                # Marzban named date 23:59 — exp-1s gives the true
                # last day for all three (no off-by-one).
                _exp_iso = datetime.fromtimestamp(
                    exp - 1, MM).date().isoformat()
                _past_day = _rem_past_expiry.get(_exp_iso)
                if _exp_iso == _rem_date and now < exp or _past_day:
                    for _lo in _list_owners:
                        _le = _backend_owner_entry.get(
                            (_bk, _lo)) or full
                        _rrow = {"name": c["name"], "expiry": exp,
                                 "expiry_date": _exp_iso,
                                 "server_name": _le["name"],
                                 "server_id": _le["id"]}
                        _rbk = _rem_by_owner.setdefault(
                            _lo, {"rows": [], "tomorrow": 0,
                                  "past": {}})
                        if _past_day:
                            _rbk["past"].setdefault(
                                _past_day, []).append(_rrow)
                        else:
                            _rbk["rows"].append(_rrow)
                    if _list_owners:
                        _trow = {"name": c["name"], "expiry": exp,
                                 "expiry_date": _exp_iso,
                                 "server_name": _row_entry["name"],
                                 "server_id": _row_entry["id"]}
                        if _past_day:
                            _rem_total["past"].setdefault(
                                _past_day, []).append(_trow)
                        else:
                            _rem_total["rows"].append(_trow)
                elif _exp_iso == _rem_tomorrow and now < exp:
                    for _lo in _list_owners:
                        _rem_by_owner.setdefault(
                            _lo, {"rows": [], "tomorrow": 0,
                                  "past": {}})["tomorrow"] += 1
                    if _list_owners:
                        _rem_total["tomorrow"] += 1
            is_expired = bool((exp and exp <= now) or
                              (limit and used >= limit))
            if is_expired:
                n_expired += 1
                _append_list(
                    "expired", "n_expired",
                    {"expired_reason": (
                        "date" if exp and exp <= now else "gb")})
                continue
            if enable and (not exp or exp > now) and \
                    (not limit or used < limit):
                active += 1
                _ost["active"] += 1
                # v6.2.79: the active key counts on its OWNER's
                # entry only — even on a legacy all-visible
                # backend, a server button shows that entry
                # owner's active keys, never every owner's.
                _sid1 = _entry_by_backend_owner.get((_bk, _owner))
                if _sid1 in per_server_active:
                    per_server_active[_sid1] += 1
            # v6.2.25 (W4, q): 90%+ GB used, not expired — the amber
            # warning strip on the admin dashboard. pct comes from
            # public_client, so the strip and the list agree exactly.
            if limit and used * 100 >= 90 * limit:
                if _dk not in over90_seen:
                    over90_seen.add(_dk)
                    over90_count += 1
                    if len(over90_keys) < OVERVIEW_LIST_CAP:
                        _pc = public_client(
                            _row_entry["id"], _ca,
                            _rcreated.get(c["name"]),
                            _is_new_for(_rmeta, _ca, now),
                            moved=(latest_move_maps.get(
                                _row_entry["id"], {}).get(c["name"])
                                or _moves_here.get(c["name"])),
                            channel=_rchannels.get(c["name"]))
                        _pc["server_name"] = _row_entry["name"]
                        over90_keys.append(_pc)
            if exp and now < exp <= now + 3 * 86400:
                n_expiring += 1
                _append_list(
                    "expiring", "n_expiring",
                    {"days_left": max(
                        0, int((exp - now) // 86400))})
            if limit and 0 < (limit - used) <= LOW_GB_BYTES:
                n_low += 1
                _append_list(
                    "low_gb", "n_low",
                    {"remaining": limit - used,
                     "remaining_h": fmt_gb(limit - used)})
        # v6.1.4: per-server online count from the same scan; null
        # when the scan failed (server down) — never a fake number.
        per_server_online[full["id"]] = (
            n_server_online if ok else None)
        # v6.2.9: TODAY'S SOLD KEY — only when this scan succeeded
        # (a failed scan must never seed or stamp). A key counts as
        # sold today when its creation date (Yangon) is today: panel
        # sales from panel_keys (swaps excluded), Marzban's own
        # created_at, or the first-sight stamp for keys this panel
        # did not create. Keys with no expiry cannot be bucketed by
        # duration. v6.2.19 (item 4): collected for EVERY owner, not
        # just the caller — the caller keeps their own rows in
        # sold_all (derived after the loop); the admin additionally
        # gets one bucket per reseller for the per-reseller list.
        if ok:
            sold_map = sold_maps[full["id"]]
            swaps = swap_maps[full["id"]]
            moves = move_maps[full["id"]]
            credits = credit_maps[full["id"]]
            if full["type"] == "xui":
                seen = ensure_first_seen(
                    full["id"], [c["name"] for c in clients])
            else:
                seen = {}
            # v6.2.14: entries sharing one backend (the 4 TH entries).
            # From ALL servers, not the visible ones: a reseller's
            # overview only loads their own servers, so the visible
            # grouping made a shared backend look like one entry.
            same_backend_ids = all_backend_ids[backend_key(full)]
            # v6.2.49 (item 5): CHECK KEYS — one pass over every
            # live key on this backend, flagging name-date vs
            # expiry, term vs tier, missing expiry and missing GB
            # (see key_warnings). Deduped once per backend (shared
            # entries share one client list); a tagged key buckets
            # to its TAG owner, exactly like a sale; the row points
            # at the tag owner's entry on the backend, so the tap
            # opens a server the owner can actually open. Test keys
            # are skipped — they are transient, not customer keys.
            for c in clients:
                if is_test_key(c["name"]):
                    continue
                if (backend_key(full), c["name"]) in \
                        _grace_backend_names:
                    continue
                _ck = (backend_key(full), c["name"])
                if _ck in _check_seen:
                    continue
                _check_seen.add(_ck)
                # v6.3.00: judge the term from the TRUE issue
                # time. The old fallback chain dated a moved key
                # from its arrival (native created_at on the
                # target / first-sight stamp there), so a 31d key
                # moved on day 5 read as a 26d term and false-
                # flagged. Evidence first; a move/swap row with
                # no evidence is unknown = never flagged. The
                # first-sight stamp is never a creation time.
                _c_meta = None
                for _sid in same_backend_ids:
                    _c_meta = meta_maps.get(_sid, {}).get(c["name"])
                    if _c_meta:
                        break
                _c_source = (_c_meta or (0, "", 0))[1]
                if not _c_source and (
                        c["name"] in moves or c["name"] in swaps
                        or c["name"] in latest_move_maps[full["id"]]):
                    _c_source = "move"
                _c_created = warnings_created(
                    c["name"], sold_map.get(c["name"]) or 0,
                    _c_source, _orig_candidates,
                    native=c.get("created_at") or 0)
                # v6.2.57 (item 4): a moved key is judged on its
                # LIFETIME usage (carried + live, original limit),
                # so its remaining-GB tier matches the tier it was
                # sold at instead of flagging a false mismatch.
                _ca = _with_carried(
                    c, effective_carried(
                        full["id"], c["name"],
                        latest_move_maps[full["id"]].get(c["name"]),
                        carried_maps.get(full["id"])))
                _c_proto, _c_gb = _sold_proto_gb(full["type"], _ca)
                # v6.3.01: TRUE owner by issuer -> credit -> TAG
                # RULE -> untagged rule (shared untagged = admin,
                # MK/WWW backend untagged = mk10), judged with
                # that owner's presets and bucketed ONLY there.
                # The old _list_key_owner left shared untagged
                # keys 'unassigned' and legacy copies put the row
                # in every backend owner's list (WWW saw admin's
                # AungKhantKyaw 1500GB/93d as a WWW 6M error).
                _c_owner = warnings_owner_for_key(
                    c["name"], full,
                    issuer=issuer_for_backend(
                        c["name"], same_backend_ids,
                        _list_issuer_map),
                    backend_owners=_backend_owners.get(
                        backend_key(full)),
                    credit_owner=_credit_map.get(
                        (_backend_key_str(backend_key(full)),
                         c["name"])))
                _c_entry = _backend_owner_entry.get(
                    (backend_key(full), _c_owner)) or full
                _c_presets = _check_presets.get(_c_owner)
                if _c_presets is None:
                    _c_presets = get_user_presets(_c_owner)
                    _check_presets[_c_owner] = _c_presets
                _issues = check_key_issues(
                    c["name"], _c_created, c.get("expiry") or 0,
                    _ca.get("used") or 0, _ca.get("limit") or 0,
                    _c_proto, _c_gb, _c_owner, _c_presets)
                if _issues:
                    # v6.3.01: ONE row, in the TRUE owner's bucket
                    # only — no legacy all-visible copies, so a
                    # reseller's KEYS TO CHECK count holds only
                    # their own keys and TOTAL never duplicates.
                    _cbk = backend_key(full)
                    _check_owners = [_c_owner]
                    for _co in _check_owners:
                        _ce = _backend_owner_entry.get(
                            (_cbk, _co)) or full
                        _check_by_owner.setdefault(
                            _co, []).append({
                                # v6.2.99: full name, dates visible
                                "name": c["name"],
                                "key": c["name"],
                                "server": _ce["name"],
                                "server_id": _ce["id"],
                                "country": (
                                    _ce.get("country") or ""),
                                "owner": _co,
                                "from_server_name": (
                                    (latest_move_maps.get(
                                        _ce["id"], {}).get(c["name"])
                                     or {}).get("from_server_name")
                                    or None),
                                "moved_at": (
                                    (latest_move_maps.get(
                                        _ce["id"], {}).get(c["name"])
                                     or {}).get("moved_at") or None),
                                # v6.2.98: same from_* fields as
                                # the client payload.
                                "from_old_server_id": (
                                    (latest_move_maps.get(
                                        _ce["id"], {}).get(c["name"])
                                     or {}).get("from_old_server_id")),
                                "from_old_delete_at": (
                                    (latest_move_maps.get(
                                        _ce["id"], {}).get(c["name"])
                                     or {}).get("from_old_delete_at")),
                                "from_old_deleted_at": (
                                    (latest_move_maps.get(
                                        _ce["id"], {}).get(c["name"])
                                     or {}).get(
                                         "from_old_deleted_at")),
                                "issues": _issues})
            for c in clients:
                if (backend_key(full), c["name"]) in \
                        _grace_backend_names:
                    continue  # v6.2.96: grace old key, never a sale
                if c["name"] in swaps:
                    continue  # v6.2.9: a swap is never a sale
                if c["name"] in moves:
                    continue  # v6.2.22 (W2): a move is never a sale
                if c["name"] in credits:
                    # v6.2.49 (item 4): a credit key is not a sale
                    # until the customer pays — it counts on the
                    # PAYMENT day, never the issue day.
                    continue
                if is_change_key(c["name"]):
                    # v6.2.50 (item 1): a key change is NEVER a sale
                    # (user ruling 2026-12-06 ~04:41) — the name
                    # carries the change tag, so no date source
                    # can make it one.
                    continue
                if is_credit_tagged(c["name"]):
                    # v6.2.50 (item 2): a credit-tagged name is not
                    # a sale until the customer pays — same rule as
                    # a panel-created credit key, for reseller keys
                    # named in their native 3X-UI/Marzban.
                    continue
                if dont_count_sids_on_backend(
                        c["name"], same_backend_ids, dc_owners):
                    # v6.2.58 (item 4): a Don't-count key is never
                    # a sale — on ANY entry of this backend (the
                    # flag may sit on another entry's panel row).
                    continue
                # v6.2.14: shared-backend attribution (Hoddify rule).
                # This panel created this name on ANOTHER entry of
                # the same backend, and not on this entry — it is
                # that entry's owner's sale, not mine. Keys nobody
                # created through the panel (direct-Marzban
                # creations like 'AungWin') have no 'add' row
                # anywhere, so they still count for every entry on
                # the backend; the panel cannot tell whose they are.
                if c["name"] not in sold_map and any(
                        sid != full["id"] and sid in same_backend_ids
                        for sid in add_owners.get(c["name"]) or ()):
                    continue
                # v6.2.51 (item 3): the same rule for a PANEL-CREATED
                # CREDIT key. panel_add_owners is source='add' only,
                # so the Hoddify check above cannot see a credit key
                # — a credit created on one TH-XI entry was counted
                # as a sale on the OTHER entries (booked under admin
                # by the untagged-shared rule), in BOTH the credit
                # card AND today's sales. A credit is never a sale
                # until paid, on ANY entry of this backend.
                if c["name"] not in sold_map and credit_sids_on_backend(
                        c["name"], same_backend_ids, credit_owners):
                    continue
                # v6.2.67 (item 3): never stage from a sibling bare
                # stamp. The same name has a non-stamp panel_keys
                # row (add/move/credit/swap) on ANY entry of this
                # backend, so the panel already knows this key — a
                # move onto a sibling entry is not a fresh native
                # sale here (WarWarKhaing: move row on 65, bare
                # stamps on 34/64 — nothing stages on 64).
                # Backend-scoped: the same name on a different
                # backend is a different key.
                if c["name"] not in sold_map and nonsale_sids_on_backend(
                        c["name"], same_backend_ids, nonsale_owners):
                    continue
                created = (sold_map.get(c["name"])
                           or c.get("created_at")
                           or seen.get(c["name"]) or 0)
                exp = c.get("expiry") or 0
                if not created or not exp:
                    continue
                # v6.2.10 (item 2): keep every sale in the last
                # 30 days (Yangon dates), not just today's.
                # v6.2.32 (item 1): and never before the history
                # floor — Nov 27 and earlier have no record.
                cdate = datetime.fromtimestamp(created, MM).date()
                if (cdate > today or (today - cdate).days > 29
                        or cdate < SOLD_HISTORY_START):
                    continue
                months = months_for_duration(created, exp)
                if not months:
                    continue
                # v6.2.15 (item 2): test keys are never sales — a
                # TEST/TRIAL name segment, or a duration under 15
                # days. 29-day keys still count as 1M (user rule
                # 2026-11-30 14:15). Applies to today AND the 30-day
                # history (same loop) and to the ledger staging below.
                if is_test_key(c["name"]):
                    continue
                if (exp - created) < 15 * 86400:
                    continue
                # v6.2.40 (item 4): protocol + GB ride the row so the
                # day's money prices from the owner's OWN per-protocol
                # preset (see _price_for_row) — a VLESS row carries
                # its GB, an Outline / Marzban row carries none.
                # v6.2.53 (item 3): ISSUER FIRST. A panel-recorded
                # key's sale belongs ONLY to its issuer — the tag
                # rule below and the untagged-shared rule must never
                # override it. Universal scope: admin issues =
                # admin's, any reseller issues = theirs.
                # v6.2.46: TAG FIRST. A name carrying a seller's tag
                # belongs to that seller ONLY — once per backend, in
                # the tag owner's bucket. v6.2.75 HARD RULE: an
                # untagged native key is the entry/backend owner's
                # (a reseller's server -> that reseller, NEVER
                # admin; admin only on admin's own servers), and a
                # genuinely uncertain shared-backend key counts
                # for nobody and goes to the admin's unassigned
                # list to assign — never guessed, never dumped
                # into admin (see sale_bucket_owner).
                _proto, _gb = _sold_proto_gb(full["type"], c)
                _bk = backend_key(full)
                if (_bk, c["name"]) in _sold_tagged_seen:
                    continue
                _sold_tagged_seen.add((_bk, c["name"]))
                if c["name"] in KHIN_TRIO:
                    # Ordered out of every list — never staged,
                    # never unassigned (see KHIN_TRIO).
                    continue
                _issuer = issuer_for_backend(
                    c["name"], same_backend_ids, issuer_map)
                _tag_owner = tag_owner_for_name(
                    c["name"], th_xi=_is_th_xi_entry(full))
                _has_ns = bool(
                    nonsale_sids_on_backend(
                        c["name"], same_backend_ids,
                        nonsale_owners)
                    or [sid for sid in
                        add_owners.get(c["name"]) or ()
                        if sid in same_backend_ids])
                _proof_entries = _proof_map.get(
                    (_backend_key_str(_bk), c["name"]))
                _bucket_owner = sale_bucket_owner(
                    _issuer, _tag_owner, full["owner"],
                    _backend_owners.get(_bk, ()),
                    has_nonstamp_record=_has_ns,
                    sales_owner=proof_owner(_proof_entries))
                if _bucket_owner is None and _has_ns:
                    # Audit proof (YawYing pattern): the latest
                    # key_created / credit_paid event on the sale
                    # day names the owner even when the issuer
                    # was lost — that proof decides, no asking.
                    for _sid in same_backend_ids:
                        _proven = proven_owner_for_stage(
                            get_db(), _sid, c["name"], cdate)
                        if _proven:
                            _bucket_owner = _proven
                            break
                # v6.2.86: TEST-reseller keys bucket to nobody —
                # no sale row, and NEVER the unassigned ask list
                # either (his test keys must not mix into admin's
                # list or ask queue). Checked before the
                # unassigned-assigned override below.
                if _bucket_owner == TEST_RESELLER or \
                        _issuer == TEST_RESELLER:
                    continue
                _ustate = _unassigned_map.get(
                    (_backend_key_str(_bk), c["name"]))
                if _bucket_owner is None and _ustate and \
                        _ustate[0] in ("assigned", "resolved") \
                        and _ustate[1]:
                    _bucket_owner = _ustate[1]
                if _issuer is None and _tag_owner is None and \
                        _proof_entries and \
                        proof_latest_date(_proof_entries) \
                        < cdate.isoformat():
                    # v6.2.76: the sale is already booked on an
                    # earlier day (sales-record proof) — this
                    # sighting (e.g. a fresh first-sight stamp
                    # on an old native key) must not stage a
                    # second sale. The key still buckets to its
                    # proven owner in every list; only the sale
                    # row is suppressed. A pending unassigned
                    # row for it auto-resolves without booking.
                    if _ustate and _ustate[0] == "pending" and \
                            _bucket_owner:
                        _unassigned_actions.append((
                            "resolve", _bk,
                            {"key": c["name"],
                             "owner": _bucket_owner}, "", 0))
                    continue
                _row_entry = _backend_owner_entry.get(
                    (_bk, _bucket_owner)) or full
                _price = _price_map.get((_row_entry["id"], c["name"]))
                if _price is None:
                    for _sid in same_backend_ids:
                        _price = _price_map.get((_sid, c["name"]))
                        if _price is not None:
                            break
                if _bucket_owner is None:
                    # Genuinely uncertain — counts for NOBODY,
                    # surfaces in the admin's unassigned list.
                    _unassigned_actions.append((
                        "record", _bk, {
                            "server_id": full["id"],
                            "key": c["name"], "months": months,
                            "country": full["country"],
                            "server": full["name"],
                            "created_at": created,
                            "protocol": _proto, "gb": _gb,
                            "price_ks": _price or 0},
                        "shared backend, no issuer/tag",
                        seen.get(c["name"]) or 0))
                    continue
                if _ustate and _ustate[0] == "pending":
                    _unassigned_actions.append((
                        "resolve", _bk,
                        {"key": c["name"],
                         "owner": _bucket_owner}, "", 0))
                sold_by_owner_rows.setdefault(
                    _bucket_owner, []).append({
                    "name": strip_key_date(c["name"]),
                    "months": months,
                    # v6.2.58 (item 8): a moved key's row shows its
                    # move path ('SG->JP', 'SG->JP->TH') instead of
                    # the single country; an unmoved key keeps the
                    # single country, as before.
                    "country": _move_paths.get(c["name"])
                    or full["country"],
                    "server": _row_entry["name"],
                    # v6.2.10 (item 3): tapping a buyer jumps to
                    # their key — the box needs the server id and
                    # the FULL (unstripped) key name.
                    "server_id": _row_entry["id"],
                    "key": c["name"],
                    "created_at": created,
                    "protocol": _proto,
                    "gb": _gb,
                    "price_ks": _price or 0})
            # v6.2.22 (W2): a sale that moved AWAY still counts on
            # its original server/day — the key is gone from this
            # server's live list, so the scan above can no longer
            # see it. Re-add it from the move record, but only when
            # the move stored a sale attribution (a swap / test key
            # stores none), and only while no live key with the
            # same name sits on this server — a later re-issue of
            # the same name counts on its own, never twice. ONE row
            # per (server, key): a key moved away, moved back and
            # moved away again leaves several move rows for one
            # sale — the newest ATTRIBUTED row wins, the rest are
            # skipped (a later unattributed row must not hide the
            # earlier attributed one, so the key is only marked
            # kept once an attributed row is used).
            # v6.2.96: the grace old key is still LIVE on the
            # source, but it must not block the sale re-add below.
            live_names = {c["name"] for c in clients
                          if (backend_key(full), c["name"]) not in
                          _grace_backend_names}
            _sale_kept = set()
            for m in move_out_maps[full["id"]]:
                if m["key_name"] in live_names:
                    continue
                if m["key_name"] in _sale_kept:
                    continue
                if not m.get("orig_created_at") or not m.get("months"):
                    continue
                # v6.2.50 (items 1+2): a change / credit-tagged name
                # is never a sale — not even when it moved away
                # (its move record carries no sale attribution, but
                # an old attributed row must never re-add it).
                if (is_change_key(m["key_name"])
                        or is_credit_tagged(m["key_name"])):
                    continue
                # v6.2.51 (item 3): a PANEL CREDIT that moved away is
                # still a pending credit — its debt was re-recorded
                # on the destination server, so an old attributed
                # move row must never re-add it as a sale on the
                # source server. The credit lives on the DESTINATION
                # backend (the move's to_server_id), not the source's.
                if m.get("to_server_id"):
                    _dest_bk = _sid_to_backend.get(m["to_server_id"])
                    if _dest_bk and credit_sids_on_backend(
                            m["key_name"],
                            all_backend_ids.get(_dest_bk, ()),
                            credit_owners):
                        continue
                # v6.2.58 (item 1, Su rule): a key on NO live client
                # list on ANY backend was deleted from its last
                # server — do NOT re-add its sale from the move
                # record. Only when every backend answered: a down
                # backend's keys are unknown, never assumed gone.
                # Matched by FULL live name (the Aungw lesson).
                if (_all_backends_ok
                        and m["key_name"] not in _all_live_names):
                    continue
                # v6.2.58 (item 4): a Don't-count key never counts —
                # the flag rode along to the destination row on the
                # move, so check the destination backend (and the
                # source backend, for a key re-created there).
                if dont_count_sids_on_backend(
                        m["key_name"], same_backend_ids, dc_owners):
                    continue
                _dc_bk = _sid_to_backend.get(m.get("to_server_id") or 0)
                if _dc_bk and dont_count_sids_on_backend(
                        m["key_name"],
                        all_backend_ids.get(_dc_bk, ()),
                        dc_owners):
                    continue
                _sale_kept.add(m["key_name"])
                mdate = datetime.fromtimestamp(
                    m["orig_created_at"], MM).date()
                if (mdate > today or (today - mdate).days > 29
                        or mdate < SOLD_HISTORY_START):
                    continue
                # v6.2.40 (item 4): the moved key lives on its
                # destination server now — take its protocol/GB from
                # the live copy in _scan_by_name (best effort; a
                # missing entry prices by the months-only fallback).
                # v6.2.46: TAG FIRST here too — a moved tagged key
                # keeps counting for its tag owner (once per backend,
                # via _sold_tagged_seen, so two entries of one shared
                # backend can't book the same moved sale twice).
                # v6.2.50 (item 5): an untagged moved key on a
                # shared backend is admin's, once per backend —
                # same rule as the live loop above.
                _rproto, _rgb = _scan_by_name.get(
                    m["key_name"], ("", None))
                # v6.2.53 (item 3): ISSUER FIRST here too — a moved
                # panel-issued key keeps counting for its issuer
                # (the issuer rode along to the destination's
                # 'move' row). Once per backend, via
                # _sold_tagged_seen.
                _m_issuer = move_issuer_map.get(
                    (m.get("to_server_id"), m["key_name"]))
                _m_tag = tag_owner_for_name(
                    m["key_name"], th_xi=_is_th_xi_entry(full))
                _m_bk = backend_key(full)
                if (_m_bk, m["key_name"]) in _sold_tagged_seen:
                    continue
                _sold_tagged_seen.add((_m_bk, m["key_name"]))
                if m["key_name"] in KHIN_TRIO:
                    continue
                # v6.2.75 HARD RULE here too: a moved sale with
                # no issuer/tag follows sale_bucket_owner on the
                # SOURCE backend — never dumped into admin;
                # uncertain goes to the unassigned list. The
                # move record alone is not a conflicting signal
                # (an untagged MK/WWW-backend sale stays MK's
                # after a move, exactly as it was live).
                _m_bucket = sale_bucket_owner(
                    _m_issuer, _m_tag, full["owner"],
                    _backend_owners.get(_m_bk, ()),
                    has_nonstamp_record=False,
                    sales_owner=proof_owner(_proof_map.get(
                        (_backend_key_str(_m_bk),
                         m["key_name"]))))
                if _m_bucket is None:
                    for _sid in same_backend_ids:
                        _proven = proven_owner_for_stage(
                            get_db(), _sid, m["key_name"], mdate)
                        if _proven:
                            _m_bucket = _proven
                            break
                _m_ustate = _unassigned_map.get(
                    (_backend_key_str(_m_bk), m["key_name"]))
                if _m_bucket is None and _m_ustate and \
                        _m_ustate[0] in ("assigned", "resolved") \
                        and _m_ustate[1]:
                    _m_bucket = _m_ustate[1]
                _m_price = _price_map.get((full["id"], m["key_name"]))
                if _m_price is None:
                    for _sid in same_backend_ids:
                        _m_price = _price_map.get((_sid, m["key_name"]))
                        if _m_price is not None:
                            break
                if _m_bucket is None:
                    _unassigned_actions.append((
                        "record", _m_bk, {
                            "server_id": full["id"],
                            "key": m["key_name"],
                            "months": m["months"],
                            "country": full["country"],
                            "server": full["name"],
                            "created_at": m["orig_created_at"],
                            "protocol": _rproto, "gb": _rgb,
                            "price_ks": _m_price or 0},
                        "moved sale, shared backend, "
                        "no issuer/tag",
                        m.get("moved_at") or 0))
                    continue
                if _m_ustate and _m_ustate[0] == "pending":
                    _unassigned_actions.append((
                        "resolve", _m_bk,
                        {"key": m["key_name"],
                         "owner": _m_bucket}, "", 0))
                _m_proof = _proof_map.get(
                    (_backend_key_str(_m_bk), m["key_name"]))
                if _m_issuer is None and _m_tag is None and \
                        _m_proof and \
                        proof_latest_date(_m_proof) \
                        < mdate.isoformat():
                    # v6.2.76: already booked on an earlier day
                    # (sales-record proof) — never re-add a
                    # second sale for the same old key.
                    continue
                # v6.2.96 (item 7): bought + changed the SAME day
                # -> the sale counts that day under the TARGET
                # server/country; changed later -> the original
                # sale stays on its original day/server/country
                # and the Change books nothing new. (Country is
                # the short code only.)
                _sale_sid = move_sale_server_id(
                    m["orig_created_at"], m.get("moved_at"),
                    full["id"], m.get("to_server_id") or full["id"])
                if _sale_sid not in _visible_ids:
                    _sale_sid = full["id"]
                _sale_country = (
                    (m.get("to_country") or full["country"])
                    if _sale_sid == m.get("to_server_id")
                    and _sale_sid != full["id"]
                    else full["country"])
                sold_by_owner_rows.setdefault(
                    _m_bucket, []).append({
                    "name": strip_key_date(m["key_name"]),
                    "months": m["months"],
                    "country": _sale_country,
                    "server": _visible_names.get(_sale_sid,
                                                 full["name"]),
                    "server_id": _sale_sid,
                    "key": m["key_name"],
                    "created_at": m["orig_created_at"],
                    "protocol": _rproto,
                    "gb": _rgb,
                    "price_ks": _m_price or 0})
    # v6.2.96: Edit extension sales merge into the sold rows —
    # each counts on its EDIT day under its editor, beside (never
    # instead of) the original sale. Visible servers only, last
    # 30 days, and a key since ticked Don't-count / flipped to
    # credit drops out again, exactly like a live sale row.
    try:
        _ext_rows = get_db().execute(
            "SELECT * FROM extension_sales WHERE sale_date>=? "
            "AND sale_date<=? ORDER BY created_at ASC, id ASC",
            ((today - timedelta(days=29)).isoformat(),
             today.isoformat())).fetchall()
    except sqlite3.Error:
        _ext_rows = []
    _srv_by_id = {s["id"]: s for s in servers}
    for _er in _ext_rows:
        _esrv = _srv_by_id.get(_er["server_id"])
        if _esrv is None or _er["owner"] == TEST_RESELLER:
            continue
        _ebk = backend_key(_esrv)
        if dont_count_sids_on_backend(
                _er["name"], all_backend_ids.get(_ebk, ()),
                dc_owners):
            continue
        if credit_sids_on_backend(
                _er["name"], all_backend_ids.get(_ebk, ()),
                credit_owners):
            continue
        sold_by_owner_rows.setdefault(_er["owner"], []).append({
            "name": strip_key_date(_er["name"]),
            "months": _er["months"],
            "country": _esrv.get("country") or "",
            "server": _esrv["name"],
            "server_id": _er["server_id"],
            "key": _er["name"],
            "created_at": _er["created_at"],
            "protocol": _er["protocol"] or "",
            "gb": _er["gb"],
            "price_ks": _er["price_ks"] or 0,
            "extension": True})
    # v6.2.19 (item 4): the caller's own sold rows — exactly the
    # v6.2.9/10/15 set (own servers only), so staging, history and
    # the ledger below are unchanged.
    sold_all = sold_by_owner_rows.get(me, [])
    by_owner = {}
    for owner, b in buckets.items():
        b["expiring"].sort(key=lambda r: r["expiry"])
        b["low_gb"].sort(key=lambda r: r["remaining"])
        b["expired"].sort(key=lambda r: r["expiry"], reverse=True)
        by_owner[owner] = {
            "totals": {"expiring_3d": b["n_expiring"],
                       "low_gb": b["n_low"], "expired": b["n_expired"]},
            "expiring": b["expiring"][:OVERVIEW_LIST_CAP],
            "low_gb": b["low_gb"][:OVERVIEW_LIST_CAP],
            "expired": b["expired"][:OVERVIEW_LIST_CAP],
            "reminder": _reminder_bucket(
                _rem_by_owner.get(owner), _rem_date,
                _rem_tomorrow, _rem_past_dates)}
    # v6.1.2: the "total" aggregate — the same three lists merged
    # across ALL visible servers, same sort orders, same 100-row cap.
    # v6.2.77: sourced from _total_rows (one primary row per key)
    # instead of merging the owner buckets — legacy all-visible
    # copies would otherwise duplicate every legacy key here.
    # For non-legacy keys the row set is identical to before.
    total_bucket = {
        "totals": {"expiring_3d": n_expiring, "low_gb": n_low,
                   "expired": n_expired},
        "expiring": sorted(
            _total_rows["expiring"],
            key=lambda r: r["expiry"])[:OVERVIEW_LIST_CAP],
        "low_gb": sorted(
            _total_rows["low_gb"],
            key=lambda r: r["remaining"])[:OVERVIEW_LIST_CAP],
        "expired": sorted(
            _total_rows["expired"], key=lambda r: r["expiry"],
            reverse=True)[:OVERVIEW_LIST_CAP],
        "reminder": _reminder_bucket(
            _rem_total, _rem_date, _rem_tomorrow,
            _rem_past_dates)}
    # v6.2.15 (item 4): stage today's live list + freeze any earlier
    # staged day into the closing-total ledger. v6.2.49 (item 12):
    # staging is PER-SERVER now — the successful servers' rows are
    # staged even on a partial scan, so one slow/down server no
    # longer silently kills the whole night's staging; the FREEZE
    # half still needs a complete scan (a partially-frozen day
    # would drop the unfrozen servers' live rows from the day view).
    # TODAY's rows only: passing the whole 30-day sold_all would
    # stamp every past sale with today's date, and the midnight
    # freeze would then book all 30 days' sales into one ledger
    # day (total30 inflates).
    _ok_server_ids = {s["id"] for s in servers
                      if scan_results[backend_key(s)][2]}
    # v6.2.75: persist this scan's unassigned records / auto-
    # resolves BEFORE staging, so clean_misattributed_stage_rows
    # sees assigned rows as proven and pending rows as nobody's.
    if _unassigned_actions or (_backfill_pending
                                and not any_failed
                                and me == "admin"):
        _udb = get_db()
        for _act in _unassigned_actions:
            _kind, _bk, _row, _reason, _fs = _act[:5]
            # v6.2.77: legacy backends never ask and never
            # auto-resolve — a stray pending legacy row (the
            # one-time clear removes them) must not book a
            # sale through the resolve path either.
            if _backend_key_str(_bk) in _legacy_bks:
                continue
            if _kind == "record":
                record_unassigned_sale(
                    _udb, _bk, _row, _reason, first_seen_ts=_fs,
                    backfill=bool(len(_act) > 5 and _act[5]))
            else:
                resolve_unassigned_sale(_udb, _bk, _row["key"],
                                        _row["owner"])
        if _backfill_pending and not any_failed \
                and me == "admin":
            # v6.2.76: the backfill completes only on a complete
            # ADMIN scan — every backend answered, so every live
            # uncertain key was seen and recorded above. A
            # partial or reseller scan leaves the flag unset and
            # the next complete admin scan retries (records
            # dedupe on (backend, name)).
            _udb.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES"
                "('unassigned_backfill_v6276', ?)",
                (str(int(time.time())),))
        _udb.commit()
    stage_and_freeze_sold(
        [b for b in sold_all
         if datetime.fromtimestamp(b["created_at"], MM).date()
         == today],
        today,
        server_ids=_ok_server_ids,
        freeze=not any_failed)
    # v6.2.71: today's live-scan buyer dicts carry no paid_date —
    # attach it from today's staged rows so the drill-in note
    # renders (the patch dedupe below would otherwise drop the
    # staged copy as a duplicate of the live buyer). All owners'
    # buckets, so the admin's reseller boxes get it too.
    _attach_paid_dates(sold_by_owner_rows, today)
    # v6.2.40 (item 4): one-time protocol/gb backfill for pre-v6.2.40
    # ledger rows — admin scans only, from the already-fetched lists
    # (see _backfill_ledger_protocol). Deliberately NOT gated on a
    # complete scan: the backfill only writes facts it verified from
    # servers that answered, so a down server (its rows simply stay
    # unfilled) must not block the fill for the servers that did —
    # otherwise one dead server would stall the correction forever.
    # Runs BEFORE the history below reads the ledger, so the first
    # admin scan after deploy already shows the corrected money.
    if current_user()["role"] == "admin":
        _backfill_ledger_protocol(_scan_by_server, _scan_by_name)
    # v6.2.10 (item 2): bucket the 30-day sales by Yangon date —
    # newest day first, only days with sales; the 30-day total is the
    # TRUE count across those days (each day's payload caps its buyer
    # list at 200, its total stays true). v6.2.15 (item 4): frozen
    # ledger rows WIN for their dates (a key deleted after midnight
    # still counts); dates with no ledger rows fall back to the live
    # scan (before v6.2.15, or days with no scans).
    sold_by_date = {}
    for b in sold_all:
        sold_by_date.setdefault(
            datetime.fromtimestamp(b["created_at"], MM).date(),
            []).append(b)
    frozen = ledger_rows_for(
        me, max(SOLD_HISTORY_START, today - timedelta(days=29)),
        today)
    for d, rows in frozen.items():
        sold_by_date[d] = rows
    history_days = []
    total30 = 0
    for d in sorted(sold_by_date, reverse=True):
        # v6.2.32 (item 1): the floor drops earlier dates — a live
        # row or ledger row dated before Nov 28 never reaches the
        # history (or total30, which sums only these kept days).
        if d < SOLD_HISTORY_START:
            continue
        day_payload = sold_payload(sold_by_date[d], d, me)
        history_days.append(day_payload)
        total30 += day_payload["total"]
    # v6.2.19 (item 4): per-reseller TODAY'S SOLD KEY — admin only.
    # Same counting rules as the caller's own box (same loop above:
    # swaps excluded, test keys excluded, <15-day durations
    # excluded, shared-backend attribution), today only, one bucket
    # per owner with servers (the admin's own bucket is the main
    # `sold` box, so it is left out here). A reseller gets null —
    # their own box is already their `sold`, and no other owner's
    # numbers ever leave the server for them.
    # v6.2.20 (items a/c): each bucket also carries its 30-day
    # history (same shape as the caller's sold_history: days +
    # total30, frozen ledger rows winning for their dates) — the
    # channel TODAY'S SOLD KEYS boxes and the TOTAL box navigate
    # days exactly like the main box, so their ‹ › arrows are real.
    sold_by_owner = None
    if current_user()["role"] == "admin":
        sold_by_owner = {}
        for owner in sorted({s["owner"] for s in servers}):
            if owner == me:
                continue
            rows = sold_by_owner_rows.get(owner, [])
            today_rows = [b for b in rows
                          if datetime.fromtimestamp(
                              b["created_at"], MM).date() == today]
            d = {"owner": owner,
                 "display": owner_display.get(owner, owner)}
            d.update(sold_payload(today_rows, today, owner))
            owner_by_date = {}
            for b in rows:
                owner_by_date.setdefault(
                    datetime.fromtimestamp(b["created_at"], MM).date(),
                    []).append(b)
            owner_frozen = ledger_rows_for(
                owner, max(SOLD_HISTORY_START,
                           today - timedelta(days=29)), today)
            for fd, frows in owner_frozen.items():
                owner_by_date[fd] = frows
            owner_days = []
            owner_total30 = 0
            for od in sorted(owner_by_date, reverse=True):
                # v6.2.32 (item 1): same floor as the caller's
                # history — earlier dates never reach the history
                # (or owner_total30).
                if od < SOLD_HISTORY_START:
                    continue
                od_payload = sold_payload(owner_by_date[od], od, owner)
                owner_days.append(od_payload)
                owner_total30 += od_payload["total"]
            d["history"] = {"days": owner_days,
                            "total30": owner_total30}
            sold_by_owner[owner] = d
    # v6.2.29 (W1, item 8): ONE counting path for the row and the
    # drill-in. The violet bar's per-owner row (today_money, below)
    # and the SOLD-box / channel-box detail both read their
    # keys/months off THESE day payloads — the same sold_payload
    # objects the payload dict below sends as `sold` (caller) and
    # sold_by_owner[owner] (resellers). The 31-vs-29 gap the user
    # saw (drill-in 31 buyers / 73 mo, row 29 keys / 69 mo) cannot
    # come from one payload: both sides already filtered the same
    # sold_by_owner_rows list to today, so the two screenshots were
    # two different fetches (two 2M keys sold in between: +2 keys,
    # +4 mo) or two different viewed days. Deriving the row from
    # the day payload makes agreement structural instead of
    # coincidental. Money still sums from the raw rows (uncapped —
    # the buyers list caps at 200, money must not).
    _today_payloads = {me: sold_payload(sold_by_date.get(today, []),
                                        today, me)}
    if sold_by_owner:
        for _o, _d in sold_by_owner.items():
            _today_payloads[_o] = {
                "date": _d["date"], "buyers": _d["buyers"],
                "summary": _d["summary"], "total": _d["total"]}
    # v6.2.40 (item 1): ONE source of truth — today_vs_yesterday is
    # NO LONGER counted live from sold_by_owner_rows here. The live
    # recount drifted both ways (Dec 3 read 156 keys / 267 mo at
    # 20:44 and 141 / 245 twenty minutes later, while the frozen
    # ledger reads 134 / 235 all day — moves, renewals, late sales
    # and a down server all move it). It is computed AFTER the
    # payload dict below, from the SAME day payloads the ?day= view
    # reads (_day_totals / _day_months — frozen ledger rows winning
    # for past days), so the Dec 4 view's DEC 3 row and the Dec 3
    # view can never disagree again. Today is unchanged: today's day
    # payload IS the live `sold` payload. See the assignment just
    # before `return payload, any_failed`.
    _yesterday = today - timedelta(days=1)
    # Resellers online (q, admin only): presence clock, same 5-min
    # window as the thread Online pill (PRESENCE_ONLINE_SECS).
    resellers_online = None
    if current_user()["role"] == "admin":
        _presence = {r["username"]: r["last_seen"] for r in
                     get_db().execute(
                         "SELECT username, last_seen FROM user_presence"
                         ).fetchall()}
        _online_names = []
        _total_resellers = 0
        for _u in list_users():
            if _u["role"] != "reseller":
                continue
            _total_resellers += 1
            _last_seen = _presence.get(_u["username"]) or 0
            if _last_seen and now - _last_seen <= PRESENCE_ONLINE_SECS:
                _online_names.append(_u["display_name"] or _u["username"])
        resellers_online = {"online": _online_names,
                            "online_count": len(_online_names),
                            "total": _total_resellers}
    # TODAY'S MONEY (m, admin only): per reseller, keys + total
    # months + total money (Ks) from THEIR preset prices x keys
    # created today. CAVEAT — this is preset price x created, NOT
    # cash received: a credit key still counts at its preset price.
    # Order: KHP first, then the resellers in the dashboard's order;
    # any owner outside that order is appended by display name.
    today_money = None
    if current_user()["role"] == "admin":
        _money_order = ["admin", "sth28", "sbh04", "www93", "mk10",
                        "xxx09", "mt95"]
        _money_short = {"admin": "KHP", "sth28": "STH", "sbh04": "SBH",
                        "www93": "WWW", "mk10": "MK", "xxx09": "X",
                        "mt95": "MT"}
        _money_owners = list(_money_order)
        for _o in sorted(sold_by_owner_rows):
            if _o not in _money_owners:
                _money_owners.append(_o)
        _money_rows = []
        _gm_keys = _gm_months = _gm_money = 0
        for _owner in _money_owners:
            _trows = [b for b in sold_by_owner_rows.get(_owner, [])
                      if datetime.fromtimestamp(
                          b["created_at"], MM).date() == today]
            # v6.2.29 (W1, item 8): keys/months come from the day
            # payload (see _today_payloads above) — the same object
            # the drill-in renders — never a second count.
            _dp = _today_payloads.get(_owner)
            _keys = _dp["total"] if _dp else 0
            _months = sum(s["months"] * s["count"]
                          for s in (_dp["summary"] if _dp else []))
            # v6.2.40 (item 4): money prices each live row from the
            # owner's OWN per-protocol preset (see _price_for_row) —
            # a VLESS row takes its VLESS tier, never the Outline one.
            _money = sum(_price_for_row(_owner, b) for b in _trows)
            _gm_keys += _keys
            _gm_months += _months
            _gm_money += _money
            _money_rows.append({
                "owner": _owner,
                "short": _money_short.get(
                    _owner, owner_display.get(_owner, _owner)),
                "display": owner_display.get(_owner, _owner),
                "keys": _keys, "months": _months, "money": _money})
        today_money = {"date": today.isoformat(), "rows": _money_rows,
                       "total_keys": _gm_keys,
                       "total_months": _gm_months,
                       "total_money": _gm_money}
    else:
        # v6.2.29 (merge fix, item 11): a reseller gets their OWN
        # single-row today_money — keys/months off the same day
        # payload the drill-in renders, money from their own preset
        # prices x keys created today (same caveat as admin: preset
        # price x created, NOT cash received). Never another
        # reseller's or the admin's numbers.
        _dp = _today_payloads.get(me)
        _keys = _dp["total"] if _dp else 0
        _months = sum(s["months"] * s["count"]
                      for s in (_dp["summary"] if _dp else []))
        _trows = [b for b in sold_by_owner_rows.get(me, [])
                  if datetime.fromtimestamp(
                      b["created_at"], MM).date() == today]
        _money = sum(_price_for_row(me, b) for b in _trows)
        today_money = {"date": today.isoformat(),
                       "rows": [{"owner": me,
                                 "short": owner_display.get(me, me),
                                 "display": owner_display.get(me, me),
                                 "keys": _keys, "months": _months,
                                 "money": _money}],
                       "total_keys": _keys, "total_months": _months,
                       "total_money": _money}
    # v6.2.58 (item 2): the top stat cards count ONLY the viewing
    # owner's own keys — the caller's per-owner bucket (the admin's
    # cards are KHP-only, not global). Expiring / low-GB / expired
    # read straight off the bottom-bar totals, so the cards and the
    # bars agree by construction; total / active / online come from
    # the per-owner counters in the classification loop. The TOTAL
    # sections (payload["total"], built from the GLOBAL counters)
    # are untouched.
    _my_totals = (by_owner.get(me) or {}).get(
        "totals", {"expiring_3d": 0, "low_gb": 0, "expired": 0})
    _my_stats = _owner_stats.get(
        me, {"total": 0, "active": 0, "online": 0})
    payload = {"ok": True,
               "stats": {"total": _my_stats["total"],
                         "active": _my_stats["active"],
                         "expiring_3d": _my_totals.get("expiring_3d", 0),
                         "low_gb": _my_totals.get("low_gb", 0),
                         "expired": _my_totals.get("expired", 0),
                         "online": _my_stats["online"]},
               "per_server_online": {str(k): v
                                     for k, v in per_server_online.items()},
               # v6.2.78: active keys per VISIBLE server entry
               # (web definition; a down backend's entry is
               # absent, never 0). /api/bot/servers serves the
               # persisted merge of this map as active_key_count.
               "per_server_active": {
                   str(s["id"]): per_server_active[s["id"]]
                   for s in servers
                   if s["id"] in per_server_active},
               "by_owner": by_owner,
               "total": total_bucket,
               # v6.2.9: TODAY'S SOLD KEY — the caller's own servers
               # only, newest sale first; summary counts by duration
               # (only durations actually sold today); total is the
               # TRUE count even when the buyers list is capped.
               # v6.2.29 (W1, item 8): literally the same object the
               # today_money row reads (see _today_payloads above).
               "sold": _today_payloads[me],
               # v6.2.10 (item 2): SOLD KEYS history — last 30 days.
               "sold_history": {"days": history_days,
                                "total30": total30},
               "sold_by_owner": sold_by_owner,
               # v6.2.25 (W4, q/m): admin-only fields are None for a
               # reseller — their numbers never leave the server.
               "over90": ({"count": over90_count, "keys": over90_keys}
                          if current_user()["role"] == "admin" else None),
               "resellers_online": resellers_online,
               "today_money": today_money,
               # v6.2.49 (item 5): CHECK KEYS — the caller's own
               # warnings (count + list, capped at the same 100-row
               # cap as the other lists); the admin additionally
               # gets one bucket per owner, so the TOTAL bar and the
               # per-owner channel bars read the same rows.
               "check_keys": {
                   "count": len(_filter_checked(
                       _check_by_owner.get(me, []), me)),
                   "keys": _filter_checked(
                       _check_by_owner.get(me, []), me)[
                       :OVERVIEW_LIST_CAP]},
               "check_keys_by_owner": (
                   {o: {"count": len(_filter_checked(rows, me)),
                        "keys": _filter_checked(rows, me)[
                            :OVERVIEW_LIST_CAP]}
                    for o, rows in _check_by_owner.items()}
                   if current_user()["role"] == "admin" else None)}
    # v6.2.40 (item 1): today_vs_yesterday off the SAME day payloads
    # the ?day= view reads — _day_totals / _day_months, the exact
    # functions behind _day_tvy. For today the day payload is the
    # live `sold` payload, so today is unchanged; for yesterday the
    # payload is the frozen ledger (live rows dropped for that date),
    # so yesterday is the midnight record — FINAL (အသေ), the same at
    # any hour, and identical in the day view and the dashboard bar.
    # No new scan, no new query: the day payloads are already built
    # above. Admin sums every owner; a reseller reads only their own
    # day payload (their sold_by_owner is None).
    # v6.2.75: uncertain sales awaiting the admin's one-tap
    # assignment — admin only, in nobody's totals until assigned.
    _unassigned_rows = (pending_unassigned_sales()
                        if current_user()["role"] == "admin"
                        else [])
    payload["unassigned_sales"] = (
        {"count": len(_unassigned_rows), "rows": _unassigned_rows}
        if current_user()["role"] == "admin" else None)
    payload["today_vs_yesterday"] = {
        "today": _day_totals(payload, today, today),
        "yesterday": _day_totals(payload, _yesterday, today),
        "today_months": _day_months(payload, today, today),
        "yesterday_months": _day_months(payload, _yesterday, today)}
    # v6.2.78: persist the per-server active counts this scan
    # proved (answered backends only) for /api/bot/servers.
    # Best-effort: a meta failure never breaks the overview.
    try:
        _store_bot_active_counts(per_server_active)
    except Exception:  # noqa: BLE001
        pass
    # v6.2.12: stale-on-failure (see STALE_MAX_OVERVIEW above) is
    # applied by the ROUTE (api_key_overview), not here — the helper
    # only reports whether any backend failed, so the day fetch can
    # apply the same rule to its own cache.
    return payload, any_failed


@app.route("/api/server/<int:server_id>/clients/<path:name>/last-online")
@key_api_auth
def api_client_last_online(server_id, name):
    """v6.2.29 (W1, item 6): last time this key was online, on TAP
    only (never with the key list or the dashboard). 3X-UI: POST
    /panel/api/clients/lastOnline (email -> ms). Marzban: the
    driver's online_at. last_online is unix ms, or null when the
    panel never saw the key online / the lookup failed — the
    frontend shows 'Never seen online'. Never errors: a down
    server still answers ok:true with null."""
    server, err = _owned_server(server_id)
    if err:
        return err
    try:
        client = make_client(server)
        m = client.last_online_map()
        last = (m or {}).get(name)
    except Exception:  # noqa: BLE001 — unknown, never an error
        last = None
    return jsonify({"ok": True, "last_online": last,
                    "source": server["type"]})


@app.route("/api/server/<int:server_id>/test", methods=["POST"])
@key_api_auth
def api_test(server_id):
    server, err = _owned_server(server_id)
    if err:
        return err
    try:
        client = make_client(server)
        online, count, used, _limit = client.health()
        return jsonify({"ok": True, "online": True, "clients": count,
                        "used_h": fmt_gb(used)})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "online": False,
                        "error": str(exc)[:300]}), 502


@app.route("/api/server/<int:server_id>/clients/<path:name>/diagnose",
           methods=["POST"])
@key_api_auth
def api_diagnose_key(server_id, name):
    """v6.2.25 (item bb1) Key Doctor: one tap diagnoses a key, in
    order — (1) panel reachability for this server, (2) the client
    record (enabled, GB left, expiry), (3) test connection.
    v6.2.66: step 3 is now a REAL panel-side probe — ssprobe.py
    test-connects this key's own ss:// link from the panel VPS and
    reports latency and exit IP. Before v6.2.66 there was no
    server-side test-connect mechanism in this codebase, so step 3
    was not performed. Honest limit: the probe only proves THIS
    key's tunnel works from the panel — it never proves the
    customer's own network can reach the server.
    A plain TCP connect to the share host:port is included as an
    extra, clearly labelled server-side check — it proves the VPN
    port answers from the panel, never that the key itself works.
    Read-only: nothing is created, changed or deleted. A probe
    failure never fails the whole diagnose — the check reports it
    and the other checks still return."""
    server, err = _owned_server(server_id)
    if err:
        return err
    now = time.time()
    checks = []
    verdict = ""
    action = ""
    # (1) panel reachability — a live check, not the 60s cache.
    server_up = False
    server_err = ""
    try:
        h = server_health(server, force=True)
        # v6.2.83: stale = hysteresis grace, panel did NOT answer
        # this cycle — diagnose must report the live truth.
        server_up = bool(h.get("online")) and not h.get("stale")
        server_err = h.get("error") or ""
    except Exception as exc:  # noqa: BLE001
        server_err = str(exc)[:200]
    if server_up:
        checks.append({"key": "server", "label": "Server reachable",
                       "ok": True,
                       "detail": "%s panel answered" % server["name"]})
    else:
        checks.append({"key": "server", "label": "Server reachable",
                       "ok": False,
                       "detail": server_err or
                       "panel did not answer"})
    if not server_up:
        verdict = ("Server is down — this key cannot work until "
                   "the server is back.")
        action = ("Retry the server from the dashboard, then "
                  "diagnose again.")
    else:
        # Extra server-side check: the VPN port itself answers a
        # TCP connect from the panel. Inconclusive on failure (the
        # panel's network is not the customer's) — never a verdict.
        host = server.get("share_host") or ""
        port = int(server.get("share_port") or 1080)
        try:
            sock = socket.create_connection((host, port), timeout=3)
            sock.close()
            checks.append({"key": "port", "label": "VPN port open",
                           "ok": True,
                           "detail": "%s:%d answered" % (host, port)})
        except Exception:  # noqa: BLE001 - inconclusive, not fatal
            checks.append({"key": "port", "label": "VPN port open",
                           "ok": None,
                           "detail": "%s:%d not reachable from the "
                           "panel — inconclusive, try from the "
                           "customer's phone" % (host, port)})
        # (2) the client record.
        rec = None
        rec_err = ""
        try:
            client = make_client(server)
            if server["type"] == "xui":
                rec = client.get_merged_client(name)
            else:
                rec = client.get_user(name)
        except Exception as exc:  # noqa: BLE001
            rec_err = str(exc)[:200]
        if rec is None:
            checks.append({"key": "found", "label": "Key on server",
                           "ok": False,
                           "detail": rec_err or
                           "no key with this name on %s"
                           % server["name"]})
            verdict = ("Key not found on this server — it may have "
                       "been deleted or moved.")
            action = ("Check the other servers, or create a fresh "
                      "key.")
        else:
            checks.append({"key": "found", "label": "Key on server",
                           "ok": True,
                           "detail": "%s on %s"
                           % (rec.get("protocol", "outline")
                              if server["type"] == "xui" else "marzban",
                              server["name"])})
            enabled = bool(rec.get("enable", True))
            checks.append({"key": "enabled", "label": "Key enabled",
                           "ok": enabled,
                           "detail": "" if enabled else
                           "the key is disabled on the server"})
            used = rec.get("used") or 0
            limit = rec.get("limit") or 0
            if limit:
                left = limit - used
                gb_ok = left > 0
                checks.append({"key": "gb", "label": "GB left",
                               "ok": gb_ok,
                               "detail": "%s left of %s"
                               % (fmt_gb(max(left, 0)), fmt_gb(limit))})
            else:
                gb_ok = True
                checks.append({"key": "gb", "label": "GB left",
                               "ok": True, "detail": "no GB limit"})
            expiry = rec.get("expiry") or 0
            if expiry:
                exp_ok = expiry > now
                checks.append({"key": "expiry", "label": "Not expired",
                               "ok": exp_ok,
                               "detail": "expires %s"
                               % datetime.fromtimestamp(
                                   expiry, MM).strftime("%d %b %Y")})
            else:
                exp_ok = True
                checks.append({"key": "expiry", "label": "Not expired",
                               "ok": True, "detail": "no expiry date"})
            if not enabled:
                verdict = "Key is disabled — enable it or swap it."
                action = ("Tap Enable on the key card, or Swap it "
                          "for a fresh link.")
            elif not exp_ok:
                verdict = ("Key expired on %s — renew it."
                           % datetime.fromtimestamp(
                               expiry, MM).strftime("%d %b %Y"))
                action = "Tap Renew on the key card."
            elif not gb_ok:
                verdict = ("Key used up all its GB — top it up or "
                           "swap it.")
                action = ("Tap Edit to raise the GB, or Swap it for "
                          "a fresh key.")
            else:
                verdict = ("Key is fine — customer's network problem.")
                action = ("Ask the customer to reconnect in Outline, "
                          "try mobile data or another Wi-Fi, and load "
                          "a page.")
    # (3) test connection — v6.2.66: a REAL panel-side probe. The
    # link is built exactly the way api_link builds it (make_client,
    # then get_client/get_user for the name, then build_link), and
    # ssprobe.probe_ss_link test-connects it from the panel VPS.
    # Any failure here degrades to one check — never the diagnose.
    probe_check = {"key": "test_connect",
                   "label": "Test connection", "ok": False,
                   "detail": "key not found"}
    probe_failed = False
    if server_up:
        link = None
        try:
            pclient = make_client(server)
            if server["type"] == "xui":
                pclient_rec = pclient.get_client(name)
            else:
                pclient_rec = pclient.get_user(name)
            if pclient_rec:
                link = pclient.build_link(pclient_rec)
        except Exception:  # noqa: BLE001 — link failure is one check
            link = None
        if link:
            try:
                if ssprobe is None:
                    raise ImportError("ssprobe module not available")
                result = ssprobe.probe_ss_link(link, timeout=15)
            except Exception as exc:  # noqa: BLE001 — never fatal
                probe_check = {"key": "test_connect",
                               "label": "Test connection", "ok": False,
                               "detail": "probe unavailable (%s)"
                               % type(exc).__name__}
            else:
                if result.get("ok"):
                    lat = result.get("latency_ms")
                    detail = "OK" + (" in %d ms" % lat
                                     if lat is not None else "")
                    if result.get("exit_ip"):
                        detail += ", exit %s" % result.get("exit_ip")
                    probe_check = {"key": "test_connect",
                                   "label": "Test connection",
                                   "ok": True, "detail": detail}
                else:
                    probe_failed = True
                    probe_check = {"key": "test_connect",
                                   "label": "Test connection",
                                   "ok": False,
                                   "detail": "Failed: %s"
                                   % str(result.get("error")
                                         or "probe failed")[:200]}
    else:
        probe_check = {"key": "test_connect",
                       "label": "Test connection", "ok": None,
                       "detail": "not tested — server is down"}
    checks.append(probe_check)
    if probe_failed and verdict.startswith("Key is fine"):
        # Every record check passed but the key itself did not
        # connect from the panel — the "customer's network" verdict
        # would contradict the probe, so say so plainly.
        verdict = ("Test connection failed from the panel — the key "
                   "did not connect.")
        action = "Try Swap for a fresh key, or check the server."
    return jsonify({"ok": True, "name": name,
                    "server": server["name"], "checks": checks,
                    "verdict": verdict, "action": action})


@app.route("/api/servers", methods=["POST"])
@login_required
@require_admin
def api_add_server():
    data = request.get_json(force=True, silent=True) or {}
    for field in ("name", "type", "base_url", "share_host"):
        if not (data.get(field) or "").strip():
            return jsonify({"ok": False, "error": "%s is required" % field}), 400
    if data["type"] not in ("xui", "marzban"):
        return jsonify({"ok": False, "error": "type must be xui or marzban"}), 400
    owner = (data.get("owner") or "admin").strip()
    if owner != "admin" and not get_user(owner):
        return jsonify({"ok": False,
                        "error": "owner is not a known user"}), 400
    db = get_db()
    plain_pw = data.get("admin_pw") or ""
    cur = db.execute(
        """INSERT INTO servers (name, country, type, base_url, panel_path,
           admin_user, admin_pw_enc, share_host, share_port, is_free,
           is_sales, sort_order, created_at, owner, identity)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (data["name"].strip(), (data.get("country") or "").strip(),
         data["type"], data["base_url"].strip().rstrip("/"),
         (data.get("panel_path") or "").strip(),
         (data.get("admin_user") or "kohein").strip(),
         encrypt_pw(plain_pw),
         data["share_host"].strip(), int(data.get("share_port") or 1080),
         1 if data.get("is_free") else 0, 1 if data.get("is_sales") else 0,
         int(data.get("sort_order") or 0), int(time.time()), owner,
         server_identity_for(data["type"],
                             (data.get("admin_user") or "kohein").strip(),
                             plain_pw)))
    new_id = cur.lastrowid
    db.commit()
    # v6.2.15 (item 1): a re-added backend adopts its orphaned
    # history (same identity, deleted earlier). v6.2.15 (item 5):
    # auto-create entries for the other sellers on this backend.
    # Both are best-effort — the add itself already succeeded.
    try:
        adopt_orphaned_rows(
            db, new_id, owner,
            server_identity_for(
                data["type"],
                (data.get("admin_user") or "kohein").strip(), plain_pw))
        auto_add_peer_entries(new_id)
        db.commit()
    except Exception:  # noqa: BLE001
        pass
    _audit("server_added", "Server %s added (%s)" % (data.get("name"), data.get("base_url")), target=data.get("name") or "")
    return jsonify({"ok": True, "id": new_id})


@app.route("/api/servers/<int:server_id>", methods=["PUT"])
@login_required
@require_admin
def api_edit_server(server_id):
    if not get_server(server_id):
        return jsonify({"ok": False, "error": "server not found"}), 404
    data = request.get_json(force=True, silent=True) or {}
    if "owner" in data:
        owner = (data.get("owner") or "admin").strip()
        if owner != "admin" and not get_user(owner):
            return jsonify({"ok": False,
                            "error": "owner is not a known user"}), 400
        data["owner"] = owner
    db = get_db()
    fields, values = [], []
    for col in ("name", "country", "type", "base_url", "panel_path",
                "admin_user", "share_host", "share_port", "is_free",
                "is_sales", "sort_order", "owner"):
        if col in data:
            fields.append("%s=?" % col)
            values.append(data[col])
    if "admin_pw" in data and data["admin_pw"]:
        fields.append("admin_pw_enc=?")
        values.append(encrypt_pw(data["admin_pw"]))
    if not fields:
        return jsonify({"ok": False, "error": "nothing to update"}), 400
    values.append(server_id)
    db.execute("UPDATE servers SET %s WHERE id=?" % ", ".join(fields), values)
    db.commit()
    HEALTH_CACHE.pop(server_id, None)
    _audit("server_edited", "Server %s edited" % server["name"], target=server["name"], server_id=server_id)
    return jsonify({"ok": True})


@app.route("/api/servers/<int:server_id>", methods=["DELETE"])
@login_required
@require_admin
def api_delete_server(server_id):
    db = get_db()
    # v6.2.15 (item 1): tombstone the identity BEFORE deleting — the
    # panel_keys / key_first_seen rows stay orphaned (never deleted
    # with the entry), so a later re-add of the same backend can
    # adopt them back.
    server = get_server(server_id)
    if server:
        record_server_tombstone(db, server_id, server_identity(server))
    db.execute("DELETE FROM servers WHERE id=?", (server_id,))
    db.commit()
    HEALTH_CACHE.pop(server_id, None)
    _audit("server_deleted", "Server %s deleted" % server["name"], target=server["name"], server_id=server_id)
    return jsonify({"ok": True})


# ---------------------------------------------------------------- VLESS (v6, 3X-UI only)
@app.route("/api/server/<int:server_id>/vless-clients")
@key_api_auth
def api_vless_clients(server_id):
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    server, err = _owned_server(server_id)
    if err:
        return err
    if server["type"] != "xui":
        return jsonify({"ok": True, "server": server["name"], "clients": []})
    try:
        client = make_client(server)
        clients = client.list_vless_clients()
        # v6.1: VLESS clients are matched by email, same as Outline.
        online = client.online_emails()
        if online is not None:
            for c in clients:
                c["online"] = c["name"] in online
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    created = created_map(server_id)
    meta = key_meta_map(server_id)
    _now = int(time.time())
    _moves = latest_move_for_server(server_id)
    _carried = key_carried_map(server_id)
    _grace = grace_map_for_server(server)
    return jsonify({"ok": True, "server": server["name"],
                    "clients": [
                        public_client(
                            server_id,
                            _with_carried(
                                c, effective_carried(
                                    server_id, c["name"],
                                    _moves.get(c["name"]), _carried)),
                            created.get(c["name"]),
                            _is_new_for(meta, c, _now),
                            moved=_moves.get(c["name"]),
                            moved_old=_grace.get(c["name"]))
                        for c in clients]})


@app.route("/api/server/<int:server_id>/vless-link/<path:name>")
@key_api_auth
def api_vless_link(server_id, name):
    server, err = _owned_server(server_id)
    if err:
        return err
    if server["type"] != "xui":
        return jsonify({"ok": False, "error": "VLESS is 3X-UI only"}), 400
    try:
        client = make_client(server)
        c = client.get_vless_client(name)
        if not c:
            return jsonify({"ok": False, "error": "client not found"}), 404
        _prev = effective_carried(
            server_id, name,
            latest_move_for_server(server_id).get(name),
            key_carried_map(server_id)) or {}
        c = _annotate_intended(c, _prev.get("orig_limit_bytes"))
        links = client.build_vless_links(c)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    return jsonify({"ok": True, "name": name, "links": links,
                    "link": links["primary"]})


@app.route("/api/server/<int:server_id>/subscription-link/<path:name>")
@key_api_auth
def api_subscription_link(server_id, name):
    """v6.2.6: the client's SUBSCRIPTION link — what 3xui shows in its
    Sub-info dialog — not the ss:///vless:// key links, which already
    have their own copy buttons on the key card. 3X-UI: the panel's own
    subURI + the client's subId; Marzban: server origin + the user's
    subscription_url. Returns {"ok": True, "url": ...} or 404 when the
    server has no subscription link for this key (never a guessed link)."""
    server, err = _owned_server(server_id)
    if err:
        return err
    try:
        client = make_client(server)
        url = client.subscription_link(name)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    if not url:
        return jsonify({"ok": False,
                        "error": "No subscription link for this key"}), 404
    return jsonify({"ok": True, "name": name, "url": url})


@app.route("/api/server/<int:server_id>/add-vless-key", methods=["POST"])
@key_api_auth
def api_add_vless_key(server_id):
    """Create a VLESS key: the SAME UUID on every vless inbound.
    Same name/GB/date rules as the Outline add-key route."""
    server, err = _owned_server(server_id)
    if err:
        return err
    if server["type"] != "xui":
        return jsonify({"ok": False, "error": "VLESS is 3X-UI only"}), 400
    data = request.get_json(force=True, silent=True) or {}
    custom_gb = None
    if data.get("gb") is not None:
        try:
            custom_gb = float(data.get("gb"))
        except (TypeError, ValueError):
            custom_gb = 0
        if not custom_gb or custom_gb <= 0 or custom_gb > 100000:
            return jsonify({"ok": False,
                            "error": "gb must be a positive number"}), 400
    custom_date = None
    if data.get("expiry_date"):
        try:
            custom_date = datetime.strptime(
                str(data["expiry_date"]).strip(), "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"ok": False,
                            "error": "expiry_date must be YYYY-MM-DD"}), 400
    # v6.2.5: an exact hour applies ONLY with a custom date (manual
    # create) — a preset key keeps the midnight default.
    custom_time, terr = _parse_expiry_time(data)
    if terr:
        return jsonify({"ok": False, "error": terr}), 400
    if custom_time is not None and custom_date is None:
        custom_time = None
    try:
        months = int(data.get("months") or 1)
    except (TypeError, ValueError):
        months = 0
    if not 1 <= months <= 12:
        return jsonify({"ok": False, "error": "months must be 1..12"}), 400
    # v6.2.49 (item 9): the ACTUAL price the customer paid — same
    # rule as the Outline route (see api_add_key).
    actual_price = None
    if data.get("actual_price") is not None:
        try:
            actual_price = int(float(data.get("actual_price")))
        except (TypeError, ValueError):
            actual_price = 0
        if not actual_price or actual_price <= 0 \
                or actual_price > 100000000:
            return jsonify({"ok": False,
                            "error": "actual_price must be a positive "
                                     "number of Ks"}), 400
    # v6.2.49 (item 4): credit — created on the server, recorded as
    # credit, NOT staged as a sale.
    is_credit = bool(data.get("credit"))
    # v6.2.57 (item 2): channel — where the customer came from
    # ('' = Facebook, 'tg', 'viber'). Same rule as the Outline
    # route (see api_add_key).
    channel = (data.get("channel") or "").strip().lower()
    if channel not in ("", "tg", "viber"):
        return jsonify({"ok": False,
                        "error": "channel must be '', 'tg' or "
                                 "'viber'"}), 400
    # v6.2.58 (item 4): Don't count this key as a sale — same rule
    # as the Outline route (see api_add_key).
    dont_count = bool(data.get("dont_count"))
    # v6.1.6 (v6.2.45): GB from the SERVER OWNER's VLESS preset tier
    # (see resolve_preset_gb) — not the caller's own tier, so an admin
    # creating on a reseller's server gets the reseller's GB; a GB
    # matching no tier is a custom GB.
    gb, is_preset = resolve_preset_gb(server.get("owner") or "admin",
                                      "vless", months, custom_gb)
    if gb is None:
        return jsonify({"ok": False,
                        "error": "months is not one of the server "
                                 "owner's presets — pick a preset tier "
                                 "or enter a custom GB"}), 400
    total_bytes = (GB_BYTES[int(gb)] if float(gb).is_integer()
                   and int(gb) in GB_BYTES else int(gb * 1073741824))
    full_name = (data.get("client_name") or "").strip()
    if full_name:
        name = full_name
        if custom_date:
            exp_date = custom_date
        else:
            exp_date, _suffix = expiry_for(months)
    else:
        raw = (data.get("name") or "").strip()
        raw = "".join(ch for ch in raw if ch.isalnum() or ch in "_-")
        if not raw:
            return jsonify({"ok": False, "error": "customer name needed"}), 400
        if custom_date:
            exp_date = custom_date
            suffix = "%d_%d_%d" % (exp_date.day, exp_date.month,
                                   exp_date.year)
        else:
            exp_date, suffix = expiry_for(months)
        name = "%s__%s" % (raw, suffix)
    try:
        client = make_client(server)
        exp_ms = xui_expiry_ms(exp_date, custom_time)
        created = client.create_vless_client(name, total_bytes, exp_ms)
        links = client.build_vless_links(created)
        exp_ts = exp_ms // 1000
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    note_key_created(server_id, name,
                     source="credit" if is_credit else "add",
                     # v6.2.53 (item 3, universal scope): issuer = the
                     # person who issued the key (see api_add_key).
                     issuer=current_user()["username"],
                     # v6.2.57 (item 2): the channel rides on the
                     # panel row ('' = Facebook).
                     channel=channel,
                     # v6.2.58 (item 4): Don't-count rides on the
                     # panel row too (see api_add_key).
                     dont_count=dont_count)
    # v6.2.49 (items 4 + 9): actual price + credit — same rule as
    # the Outline route (see api_add_key).
    _price = actual_price
    if _price is None:
        _price = _price_for_row(server.get("owner") or "admin",
                                {"months": months, "protocol": "vless",
                                 "gb": gb})
    if actual_price:
        get_db().execute(
            "UPDATE panel_keys SET actual_price_ks=? "
            "WHERE server_id=? AND name=?",
            (actual_price, server_id, name))
        get_db().commit()
    if is_credit:
        # v6.2.53 (item 3, universal scope): the credit belongs to
        # the ISSUER, not the server owner (see api_add_key).
        note_credit_created(server_id, name,
                            current_user()["username"], months, gb,
                            _price, "vless",
                            current_user()["username"])
    HEALTH_CACHE.pop(server_id, None)
    gb_disp = str(int(gb)) if float(gb).is_integer() else str(gb)
    if is_preset and custom_date is None:
        summary = "VLESS • %dM • %s GB • exp %s" % (
            months, gb_disp, exp_date.isoformat())
    else:
        summary = "VLESS • %s GB • exp %s" % (gb_disp,
                                              exp_date.isoformat())
    _audit("key_created", "VLESS key %s created (%dM)%s" % (
        name, months, " — credit" if is_credit else ""),
        target=name, server_id=server_id)
    # v6.2.59 (item 2): stage a fresh sale dated today at once (the
    # scan's own guards, as in the Outline route) and refresh the
    # overview caches in place — the next fetch shows the key
    # without a full scan.
    _now = int(time.time())
    _scan_months = months_for_duration(_now, exp_ts) if exp_ts else 0
    if (not is_credit and not dont_count and exp_ts and _scan_months
            and (exp_ts - _now) >= 15 * 86400
            and not is_test_key(name)):
        _stage_sale_today(server_id, name,
                          current_user()["username"], _scan_months,
                          _now, "vless", int(gb), actual_price or 0)
    refresh_overview_after_mutation()
    return jsonify({"ok": True, "name": name, "links": links,
                    "link": links["primary"],
                    "expiry": exp_date.isoformat(), "expiry_ts": exp_ts,
                    "expiry_h": exp_date.strftime("%d %b %Y"),
                    "gb": gb, "months": months,
                    "limit": total_bytes, "created_at": int(time.time()),
                    "custom": bool(not is_preset
                                  or custom_date is not None),
                    "summary": summary,
                    "credit": is_credit, "price_ks": _price,
                    "channel": channel, "dont_count": dont_count})


# ---------------------------------------------------------------- v6.1 bulk keys
@app.route("/api/server/<int:server_id>/bulk-add-key", methods=["POST"])
@key_api_auth
def api_bulk_add_key(server_id):
    """Create N keys at once: {base}-{i}___DD_MM_YYYY, i = 1..N.
    The GB comes from the SERVER OWNER's preset tier for the chosen
    protocol and months (v6.1.6, v6.2.45); custom gb / expiry_date
    override the preset. protocol "vless" (3X-UI only) gives each key
    the same-UUID-on-all-VLESS-inbounds treatment as a single VLESS
    create. Creates stop at the first failure and the response lists
    what was already made."""
    server, err = _owned_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    protocol = (data.get("protocol") or "outline").strip().lower()
    if protocol not in ("outline", "vless"):
        return jsonify({"ok": False,
                        "error": "protocol must be outline or vless"}), 400
    if protocol == "vless" and server["type"] != "xui":
        return jsonify({"ok": False,
                        "error": "VLESS is 3X-UI only"}), 400
    base = (data.get("base_name") or data.get("name") or "").strip()
    base = "".join(ch for ch in base if ch.isalnum() or ch in "_-")
    if not base:
        return jsonify({"ok": False, "error": "base name needed"}), 400
    try:
        count = int(data.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    if count < 1 or count > 50:
        return jsonify({"ok": False,
                        "error": "count must be 1..50"}), 400
    custom_gb = None
    if data.get("gb") is not None:
        try:
            custom_gb = float(data.get("gb"))
        except (TypeError, ValueError):
            custom_gb = 0
        if not custom_gb or custom_gb <= 0 or custom_gb > 100000:
            return jsonify({"ok": False,
                            "error": "gb must be a positive number"}), 400
    custom_date = None
    if data.get("expiry_date"):
        try:
            custom_date = datetime.strptime(
                str(data["expiry_date"]).strip(), "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"ok": False,
                            "error": "expiry_date must be YYYY-MM-DD"}), 400
    # v6.2.5: an exact hour applies ONLY with a custom date (manual
    # create) — a preset key keeps the midnight default.
    custom_time, terr = _parse_expiry_time(data)
    if terr:
        return jsonify({"ok": False, "error": terr}), 400
    if custom_time is not None and custom_date is None:
        custom_time = None
    try:
        months = int(data.get("months") or 1)
    except (TypeError, ValueError):
        months = 0
    if not 1 <= months <= 12:
        return jsonify({"ok": False, "error": "months must be 1..12"}), 400
    # v6.1.6 (v6.2.45): GB from the SERVER OWNER's preset tier for
    # this protocol — not the caller's own tier.
    gb, is_preset = resolve_preset_gb(server.get("owner") or "admin",
                                      protocol, months, custom_gb)
    if gb is None:
        return jsonify({"ok": False,
                        "error": "months is not one of the server "
                                 "owner's presets — pick a preset tier "
                                 "or enter a custom GB"}), 400
    total_bytes = (GB_BYTES[int(gb)] if float(gb).is_integer()
                   and int(gb) in GB_BYTES else int(gb * 1073741824))
    if custom_date:
        exp_date = custom_date
        suffix = "%d_%d_%d" % (exp_date.day, exp_date.month, exp_date.year)
    else:
        exp_date, suffix = expiry_for(months)
    try:
        client = make_client(server)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    created_keys = []
    for i in range(1, count + 1):
        name = "%s-%d__%s" % (base, i, suffix)
        try:
            if server["type"] == "xui":
                exp_ms = xui_expiry_ms(exp_date, custom_time)
                if protocol == "vless":
                    rec = client.create_vless_client(name, total_bytes,
                                                     exp_ms)
                    links = client.build_vless_links(rec)
                    link = links["primary"]
                else:
                    rec = client.create_client(name, total_bytes, exp_ms)
                    link = client.build_link(rec)
            else:
                exp_s = marzban_expiry_s(exp_date, custom_time)
                rec = client.create_user(name, total_bytes, exp_s)
                link = client.build_link(rec)
        except Exception as exc:  # noqa: BLE001 - stop at first failure
            HEALTH_CACHE.pop(server_id, None)
            return jsonify({"ok": False, "error": str(exc)[:300],
                            "created": created_keys,
                            "created_count": len(created_keys)}), 502
        # v6.2.53 (item 3, universal scope): issuer = the person who
        # issued the key (see api_add_key).
        note_key_created(server_id, name,
                         issuer=current_user()["username"])
        created_keys.append({"name": name, "link": link,
                             "protocol": protocol})
    HEALTH_CACHE.pop(server_id, None)
    _audit("key_created", "Bulk create: %d keys on %s: %s" % (len(created_keys), server["name"], ", ".join(k["name"] for k in created_keys)), server_id=server_id)
    return jsonify({"ok": True, "created": created_keys,
                    "created_count": len(created_keys),
                    "expiry": exp_date.isoformat(),
                    "expiry_h": exp_date.strftime("%d %b %Y"),
                    "gb": gb, "months": months,
                    "limit": total_bytes})


def _bulk_delete_present(client, server_type, proto, name):
    """True if the key is still on the panel (the side being deleted),
    False if it is gone, None if the lookup itself failed (unknown —
    the caller then trusts the delete call, which raises on failure).
    v6.2.62 (W2, item 8): the bulk delete VERIFIES every key instead
    of trusting a silent panel call."""
    try:
        if server_type == "marzban":
            return client.get_user(name) is not None
        if proto == "vless":
            return client.get_vless_client(name) is not None
        if proto == "both":
            return client.get_merged_client(name) is not None
        return client.get_client(name) is not None
    except Exception:
        return None


def _bulk_delete_exact_name(client, server_type, name):
    """The panel's exact stored spelling of `name` (case-insensitive
    match), or `name` unchanged. v6.2.62 (W2, item 8): a Marzban
    delete used to fail outright on a name-case mismatch while the
    key survived — deleting under the panel's own spelling fixes it.
    Only called when the exact lookup missed, so the common path
    pays no extra list fetch."""
    try:
        if server_type == "marzban":
            names = [u.get("name") for u in client.list_users()]
        else:
            names = [c.get("name")
                     for c in client.list_merged_clients()]
    except Exception:
        return name
    for n in names or []:
        if n and n.lower() == name.lower():
            return n
    return name


@app.route("/api/server/<int:server_id>/bulk-delete-key", methods=["POST"])
@key_api_auth
def api_bulk_delete_key(server_id):
    """Delete several keys at once. Body: {"items": [{"name": ...,
    "protocol": "outline"|"vless"|"both"}]} (protocol defaults to
    outline; Marzban servers ignore it). v6.1.5: protocol "both"
    deletes BOTH sides of a dual customer. The UI always asks for
    confirmation with the count before calling this. Per-key failures
    are reported in "failed" — the rest still delete."""
    server, err = _owned_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    items = data.get("items") or data.get("names") or []
    if not isinstance(items, list) or not items or len(items) > 100:
        return jsonify({"ok": False,
                        "error": "items must be a list of 1..100 keys"}), 400
    try:
        client = make_client(server)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    deleted, failed = [], []
    for it in items:
        if isinstance(it, dict):
            name = (it.get("name") or "").strip()
            proto = (it.get("protocol") or "outline").strip().lower()
        else:
            name, proto = str(it).strip(), "outline"
        if not name:
            failed.append({"name": name, "error": "empty name"})
            continue

        def _do_delete(nm):
            if server["type"] == "marzban":
                client.delete_user(nm)
            elif proto == "vless":
                client.delete_vless_client(nm)
            elif proto == "both":
                client.delete_merged_client(nm)
            else:
                client.delete_client(nm)

        try:
            # v6.2.62 (W2, item 8): verify, don't trust. A key that
            # is already gone (deleted elsewhere, or a panel that
            # 404s the name) counts as deleted — unless it is there
            # under a different spelling (Marzban name mismatch),
            # in which case delete under the panel's own spelling.
            exact = name
            if _bulk_delete_present(client, server["type"], proto,
                                    name) is False:
                exact = _bulk_delete_exact_name(client, server["type"],
                                                name)
                if exact == name:
                    note_key_deleted(
                        server_id, name,
                        remove_sale=name not in
                        grace_map_for_server(server))
                    deleted.append(name)
                    continue
            _do_delete(exact)
            # The delete call returned without raising — check the
            # key is REALLY gone. A silent panel no-op used to be
            # reported as deleted, and the row then resurrected on
            # the next scan. One retry, then an honest failure
            # naming the key.
            still = _bulk_delete_present(client, server["type"], proto,
                                         exact)
            if still is True:
                try:
                    _do_delete(exact)
                except Exception:
                    pass
                still = _bulk_delete_present(client, server["type"],
                                             proto, exact)
            if still is True:
                failed.append({"name": name,
                               "error": "still on panel after delete"})
                continue
            note_key_deleted(
                server_id, exact,
                remove_sale=exact not in
                grace_map_for_server(server))
            deleted.append(name)
        except Exception as exc:  # noqa: BLE001
            failed.append({"name": name, "error": str(exc)[:120]})
    HEALTH_CACHE.pop(server_id, None)
    invalidate_overview()  # v6.1.2: keep dashboard sections from resurrecting deleted rows
    _audit("key_deleted", "Bulk delete on %s: %d deleted [%s], %d failed [%s]" % (server["name"], len(deleted), ", ".join(deleted), len(failed), ", ".join(f["name"] for f in failed)), server_id=server_id)
    return jsonify({"ok": True, "deleted": deleted, "failed": failed})


@app.route("/api/server/<int:server_id>/bulk-renew-key", methods=["POST"])
@key_api_auth
def api_bulk_renew_key(server_id):
    """v6.1.3: renew several EXPIRING keys at once. Body:
    {"items": [{"name": ..., "protocol": "outline"|"vless"|"both"}],
    "months": 1..6}. v6.1.5: protocol "both" renews BOTH sides of a
    dual customer. Reuses the single-renew semantics per key (new
    expiry = old + 30..180 days, key RENAMED to the new date, GB
    unchanged; Marzban renew = DELETE+RECREATE). The UI asks for
    confirmation with the count + months before calling this.
    Per-key failures are reported in "failed" — the rest still renew.
    Returns {"renewed": [{old_name, name, expiry, expiry_h, gb,
    months}], "failed": [{name, error}]}."""
    server, err = _owned_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    try:
        months = int(data.get("months") or 1)
    except (TypeError, ValueError):
        months = 0
    if not 1 <= months <= 6:
        return jsonify({"ok": False, "error": "months must be 1..6"}), 400
    items = data.get("items") or data.get("names") or []
    if not isinstance(items, list) or not items or len(items) > 100:
        return jsonify({"ok": False,
                        "error": "items must be a list of 1..100 keys"}), 400
    try:
        client = make_client(server)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    renewed, failed = [], []
    for it in items:
        if isinstance(it, dict):
            name = (it.get("name") or "").strip()
            proto = (it.get("protocol") or "outline").strip().lower()
        else:
            name, proto = str(it).strip(), "outline"
        if not name:
            failed.append({"name": name, "error": "empty name"})
            continue
        try:
            if server["type"] == "marzban":
                rec, new_name = client.renew_user(name, months)
            elif proto == "vless":
                rec, new_name = client.renew_vless_client(name, months)
            elif proto == "both":
                rec, new_name = client.renew_merged_client(name, months)
            else:
                rec, new_name = client.renew_client(name, months)
            if new_name != name:
                note_key_renamed(server_id, name, new_name)
            # v6.2.18 (item 1): bulk renewal stamps renewed_at too.
            note_key_renewed(server_id, new_name)
            renewed.append({
                "old_name": name, "name": new_name,
                "expiry": rec.get("expiry") or 0,
                "expiry_h": (datetime.fromtimestamp(rec["expiry"], MM)
                             .strftime("%d %b %Y") if rec.get("expiry")
                             else "never"),
                "gb": int((rec.get("limit") or 0) // 1073741824),
                "months": months})
        except Exception as exc:  # noqa: BLE001
            failed.append({"name": name, "error": str(exc)[:120]})
    HEALTH_CACHE.pop(server_id, None)
    invalidate_overview()  # renewed keys leave the expiring lists
    _audit("key_renewed", "Bulk renew on %s: %d renewed [%s], %d failed [%s]" % (server["name"], len(renewed), ", ".join("%s->%s" % (r["old_name"], r["name"]) for r in renewed), len(failed), ", ".join(f["name"] for f in failed)), server_id=server_id)
    return jsonify({"ok": True, "renewed": renewed, "failed": failed})


@app.route("/api/server/<int:server_id>/export")
@key_api_auth
def api_export_server(server_id):
    """v6.1.3: download ALL keys on one server as CSV (backup).
    Columns: name, link, vless_link, expiry, gb_limit, used_gb,
    status. v6.1.5: one row per customer (dual customers used to
    appear twice); their VLESS link goes in the vless_link column so
    the backup loses no key. UTF-8 with BOM so Excel opens it
    correctly. Ownership is enforced by _owned_server (admin: any
    server; reseller: own servers only). A row whose link cannot be
    built (no password on record) is still listed, with an empty
    link."""
    server, err = _owned_server(server_id)
    if err:
        return err
    try:
        client = make_client(server)
        clients = server_all_clients(server)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    _moves = latest_move_for_server(server_id)
    _carried = key_carried_map(server_id)
    rows = []
    for c in clients:
        # v6.2.97: lifetime figures + intended-GB link fragments
        # for moved / Edit-renamed keys (backend limit alone is
        # only the remainder).
        _prev = effective_carried(server_id, c["name"],
                                  _moves.get(c["name"]),
                                  _carried) or {}
        c = _annotate_intended(c, _prev.get("orig_limit_bytes"))
        _ca = _with_carried(c, _prev)
        link, vlink = "", ""
        try:
            if c.get("protocol") == "vless":
                links = client.build_vless_links(c)
                link = links.get("primary") or links.get("ws") or ""
            else:
                link = client.build_link(c)
                if c.get("vless"):
                    vlinks = client.build_vless_links(c["vless"])
                    vlink = vlinks.get("primary") or vlinks.get("ws") or ""
        except Exception:  # noqa: BLE001
            pass
        exp = c.get("expiry") or 0
        rows.append([
            c.get("name", ""),
            link,
            vlink,
            (datetime.fromtimestamp(exp, MM).strftime("%Y-%m-%d")
             if exp else "never"),
            str(int((_ca.get("limit") or 0) // 1073741824)),
            "%.2f" % ((_ca.get("used") or 0) / 1073741824),
            c.get("status") or "",
        ])
    buf = io.StringIO()
    buf.write("\ufeff")  # BOM — Excel needs it to read UTF-8
    w = csv.writer(buf)
    w.writerow(["name", "link", "vless_link", "expiry", "gb_limit",
                "used_gb", "status"])
    w.writerows(rows)
    safe = "".join(ch for ch in server["name"]
                   if ch.isalnum() or ch in "_-") or "server"
    resp = Response(buf.getvalue(), mimetype="text/csv; charset=utf-8")
    resp.headers["Content-Disposition"] = (
        'attachment; filename="%s-keys.csv"' % safe)
    return resp


@app.route("/api/server/<int:server_id>/delete-vless-key", methods=["POST"])
@key_api_auth
def api_delete_vless_key(server_id):
    server, err = _owned_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "client name needed"}), 400
    try:
        client = make_client(server)
        client.delete_vless_client(name)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    _is_grace = name in grace_map_for_server(server)
    note_key_deleted(server_id, name, remove_sale=not _is_grace)
    _audit("key_deleted", "VLESS key %s deleted from %s" % (name, server["name"]), target=name, server_id=server_id)
    HEALTH_CACHE.pop(server_id, None)
    invalidate_overview()  # v6.1.2: keep dashboard sections from resurrecting this row
    return jsonify({"ok": True, "name": name, "gone": True})


def _vless_action_response(name, rec, links):
    return {"ok": True, "name": name, "links": links,
            "link": links["primary"],
            "expiry": rec.get("expiry") or 0,
            "expiry_h": (datetime.fromtimestamp(rec["expiry"], MM)
                         .strftime("%d %b %Y") if rec.get("expiry")
                         else "never"),
            "gb": int((rec.get("limit") or 0) // 1073741824),
            "limit": rec.get("limit") or 0,
            "enable": rec.get("enable"),
            "status": rec.get("status")}


@app.route("/api/server/<int:server_id>/vless-clients/<path:name>/renew",
           methods=["POST"])
@key_api_auth
def api_renew_vless_key(server_id, name):
    server, err = _owned_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    try:
        months = int(data.get("months") or 1)
    except (TypeError, ValueError):
        months = 0
    if not 1 <= months <= 6:
        return jsonify({"ok": False, "error": "months must be 1..6"}), 400
    try:
        client = make_client(server)
        rec, new_name = client.renew_vless_client(name, months)
        links = client.build_vless_links(rec)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    if new_name != name:
        note_key_renamed(server_id, name, new_name)
    HEALTH_CACHE.pop(server_id, None)
    resp = _vless_action_response(new_name, rec, links)
    resp["old_name"] = name
    resp["months"] = months
    _audit("key_renewed", "VLESS key %s renewed +%dM -> %s" % (name, months, new_name), target=new_name, server_id=server_id)
    return jsonify(resp)


@app.route("/api/server/<int:server_id>/vless-clients/<path:name>/swap",
           methods=["POST"])
@key_api_auth
def api_swap_vless_key(server_id, name):
    server, err = _owned_server(server_id)
    if err:
        return err
    try:
        client = make_client(server)
        rec = client.swap_vless_client(name)
        links = client.build_vless_links(rec)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    # v6.2.9: source='swap' — a swap is a replacement, not a sale.
    note_key_created(
        server_id, name, source="swap",
        issuer=_issuer_or_actor(
            server_id, name, current_user()["username"]))
    _audit("key_swapped", "VLESS key %s swapped (new UUID)" % name, target=name, server_id=server_id)
    HEALTH_CACHE.pop(server_id, None)
    invalidate_overview()  # v6.2.9: see api_swap_key — a swap changes
    # the sold-key box, so the cached overview must drop at once.
    resp = _vless_action_response(name, rec, links)
    resp["created_at"] = int(time.time())
    return jsonify(resp)


@app.route("/api/server/<int:server_id>/vless-clients/<path:name>/toggle",
           methods=["POST"])
@key_api_auth
def api_toggle_vless_key(server_id, name):
    server, err = _owned_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    enable = bool(data.get("enable"))
    try:
        client = make_client(server)
        rec = client.toggle_vless_client(name, enable)
        links = client.build_vless_links(rec)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    HEALTH_CACHE.pop(server_id, None)
    _audit("key_toggled", "VLESS key %s %s" % (name, "enabled" if enable else "disabled"), target=name, server_id=server_id)
    return jsonify(_vless_action_response(name, rec, links))


@app.route("/api/server/<int:server_id>/vless-clients/<path:name>/gb",
           methods=["POST"])
@key_api_auth
def api_gb_vless_key(server_id, name):
    server, err = _owned_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    try:
        gb = int(data.get("gb") or 0)
    except (TypeError, ValueError):
        gb = 0
    if gb not in GB_BYTES:
        return jsonify({"ok": False,
                        "error": "gb must be one of 400, 500, 1000, 1500"}), 400
    _backend, _carried_before, _had_carried = gb_change_backend(
        server_id, name, GB_BYTES[gb])
    try:
        client = make_client(server)
        rec = client.set_gb_vless_client(name, _backend)
        if _had_carried:
            rec = dict(rec, _intended_limit=GB_BYTES[gb])
        links = client.build_vless_links(rec)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    if _had_carried:
        record_key_carried(server_id, name, _carried_before,
                           GB_BYTES[gb])
    HEALTH_CACHE.pop(server_id, None)
    resp = _vless_action_response(name, rec, links)
    resp["gb"] = gb
    _audit("key_gb_changed", "VLESS key %s GB limit set to %d GB" % (name, gb), target=name, server_id=server_id)
    return jsonify(resp)


@app.route(
    "/api/server/<int:server_id>/vless-clients/<path:name>/gb-reset",
    methods=["POST"])
@key_api_auth
def api_gb_reset_vless_key(server_id, name):
    """v6.2.96: GB Reset for a VLESS key (see api_gb_reset_key)."""
    server, err = _owned_server(server_id)
    if err:
        return err
    if server["type"] != "xui":
        return jsonify({"ok": False,
                        "error": "VLESS keys live on 3X-UI "
                                 "servers only"}), 400
    try:
        client = make_client(server)
        rec = client.reset_traffic_vless_client(name)
        links = client.build_vless_links(rec)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    clear_carried(server_id, name)
    HEALTH_CACHE.pop(server_id, None)
    invalidate_overview()
    _audit("key_gb_reset", "VLESS key %s GB usage reset to 0" % name,
           target=name, server_id=server_id)
    resp = _vless_action_response(name, rec, links)
    resp["used"] = 0
    return jsonify(resp)

@app.route("/api/server/<int:server_id>/vless-clients/<path:name>/edit",
           methods=["POST"])
@key_api_auth
def api_edit_vless_key(server_id, name):
    server, err = _owned_server(server_id)
    if err:
        return err
    data = request.get_json(force=True, silent=True) or {}
    gb = None
    if data.get("gb") is not None:
        try:
            gb = float(data.get("gb"))
        except (TypeError, ValueError):
            gb = 0
        if not gb or gb <= 0 or gb > 100000:
            return jsonify({"ok": False,
                            "error": "gb must be a positive number of GB"}), 400
    new_date = None
    if data.get("expiry_date"):
        try:
            new_date = datetime.strptime(
                str(data["expiry_date"]).strip(), "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"ok": False,
                            "error": "expiry_date must be YYYY-MM-DD"}), 400
    # v6.2.5: an exact hour (HH:MM) — a time-only change moves the
    # expiry without renaming.
    new_time, terr = _parse_expiry_time(data)
    if terr:
        return jsonify({"ok": False, "error": terr}), 400
    # v6.2.4: optional customer-name change (same rule as the Outline
    # edit endpoint — a base name different from the current one).
    new_name_base = None
    if data.get("name") is not None:
        raw = "".join(ch for ch in str(data.get("name")).strip()
                      if ch.isalnum() or ch in "_-")
        if not raw:
            return jsonify({"ok": False,
                            "error": "customer name needed"}), 400
        if raw != parse_name_date(name)[0]:
            new_name_base = raw
    # v6.2.5 (item 7): the Edit box holds the FULL name — the typed
    # name wins verbatim; its date suffix, if any, wins over the
    # expiry field.
    new_full_name = None
    if data.get("full_name") is not None:
        raw_full = "".join(ch for ch in str(data.get("full_name")).strip()
                           if ch.isalnum() or ch in "_-")
        if not raw_full:
            return jsonify({"ok": False,
                            "error": "customer name needed"}), 400
        if raw_full != name:
            new_full_name = raw_full
            _fb, _fd = parse_name_date(raw_full)
            if _fd is not None:
                new_date = _fd
    # v6.2.53 (items 1+2): the Edit dialog's Preset / Actual Price /
    # Credit fields (same rule as the Outline edit endpoint).
    months_param = None
    if data.get("months") is not None:
        try:
            months_param = int(data.get("months"))
        except (TypeError, ValueError):
            months_param = None
        if months_param is not None and not 1 <= months_param <= 12:
            return jsonify({"ok": False,
                            "error": "months must be 1..12"}), 400
    actual_price = None
    if data.get("actual_price") is not None:
        try:
            actual_price = int(data.get("actual_price"))
        except (TypeError, ValueError):
            actual_price = None
        if actual_price is not None and actual_price <= 0:
            return jsonify({"ok": False,
                            "error": "actual_price must be positive"}), 400
    credit = None
    if "credit" in data:
        credit = bool(data.get("credit"))
    # v6.2.58 (item 4): Don't count this key as a sale — True/False
    # when sent, None when the caller did not send it (leave it).
    dont_count = None
    if "dont_count" in data:
        dont_count = bool(data.get("dont_count"))
    # v6.2.59 (item 1): channel — TG/VIBER boxes in the Edit dialog,
    # same rule as Add Key ('' = Facebook, 'tg', 'viber'). None when
    # the caller did not send it (leave it).
    channel = None
    if "channel" in data:
        channel = (data.get("channel") or "").strip().lower()
        if channel not in ("", "tg", "viber"):
            return jsonify({"ok": False,
                            "error": "channel must be '', 'tg' or "
                                     "'viber'"}), 400
    if (gb is None and new_date is None and new_name_base is None
            and new_time is None and new_full_name is None
            and months_param is None and actual_price is None
            and credit is None and dont_count is None
            and channel is None
            and data.get("extend_months") is None
            and not data.get("preset_extend")):
        return jsonify({"ok": False, "error": "nothing to change"}), 400
    _extension_months = 0
    try:
        client = make_client(server)
        # v6.2.58 (item 3, rule 5): the key's state BEFORE the edit
        # (see _edit_old_terms) — same rule as the Outline edit
        # endpoint above.
        _old_rec = None
        try:
            _old_rec = client.get_vless_client(name)
        except Exception:  # noqa: BLE001 - old state unknown
            _old_rec = None
        _old_terms = _edit_old_terms(server_id, name, _old_rec,
                                     "vless")
        # v6.2.60 (item 5): same Preset-date rule as the Outline
        # edit endpoint above — a picked tier that differs from the
        # key's current term months moves the expiry to the Preset
        # date (edit day + preset months) and renames the key's
        # date to match; a typed full name or an explicit custom
        # date wins, and an unreadable old state never moves the
        # expiry on a guess.
        # v6.2.96: same extension plan as the Outline edit above.
        _extension_months, new_date = _edit_extension_plan(
            data, months_param, new_date, new_full_name,
            _old_terms, name, server["type"])
        gb_bytes = int(gb * 1073741824) if gb is not None else None
        # v6.2.97 (item 3): carried-usage inputs, same as the
        # Outline edit — a VLESS rename orphans clientStats too.
        _prev_carried = effective_carried(
            server_id, name,
            latest_move_for_server(server_id).get(name),
            key_carried_map(server_id)) or {}
        _carried_before = int(
            _prev_carried.get("carried_used_bytes") or 0)
        _intended = gb_bytes if gb_bytes is not None else int(
            _prev_carried.get("orig_limit_bytes") or 0) or None
        rec, new_name = client.edit_vless_client(
            name, gb_bytes, new_date, new_name_base, new_time,
            new_full_name, carried_before_bytes=_carried_before,
            intended_limit_bytes=_intended)
        links = client.build_vless_links(rec)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 502
    # v6.2.58 (item 3, rule 5): did the term, GB or price ACTUALLY
    # change? A rename-only edit carries the first-sight stamp to
    # the new name (no re-date) and keeps the recorded issuer.
    _terms_changed = _edit_terms_changed(
        _old_terms, gb, months_param, actual_price,
        rec.get("expiry") or 0) or bool(_extension_months)
    if new_name != name:
        note_key_renamed(server_id, name, new_name,
                         carry_first_seen=not _terms_changed or bool(data.get("from_check_keys")) or check_checked_contains(current_user()["username"], name))
    # v6.2.97 (item 3): lifetime carry record (see Outline edit).
    record_edit_carried(server_id, new_name, rec, gb is not None)
    if _extension_months:
        note_key_renewed(server_id, new_name)
    # v6.2.53 (item 2): refresh the panel record to the FINAL edited
    # state under the EDITOR (see _apply_edit_terms). v6.2.58
    # (item 3, rule 5): a no-change edit refreshes nothing except a
    # dont_count toggle — the issuer and price stay as recorded.
    if gb is not None:
        _final_gb = gb
    elif rec.get("_edit_intended_limit"):
        _final_gb = int(rec["_edit_intended_limit"] // 1073741824)
    else:
        _final_gb = int((rec.get("limit") or 0) // 1073741824)
    _edit_terms = _apply_edit_terms(
        server_id, name, new_name, "vless",
        months_param, actual_price, credit,
        _final_gb, rec.get("expiry") or 0,
        terms_changed=_terms_changed,
        dont_count_param=dont_count,
        channel_param=channel,
        extension_months=_extension_months,
        old_months=(_old_terms or {}).get("months"),
        suppress_new_sale=bool(data.get("from_check_keys"))
        or check_checked_contains(current_user()["username"], name))
    # v6.2.59 (item 2): an edit can move a sale between owners
    # (issuer) — the overview caches are patched in place instead of
    # cleared, so the next fetch shows the edit at once instead of
    # waiting for a full scan.
    refresh_overview_after_mutation()
    HEALTH_CACHE.pop(server_id, None)
    resp = _vless_action_response(new_name, rec, links)
    resp["old_name"] = name
    resp["months"] = _edit_terms["months"]
    resp["price_ks"] = _edit_terms["price_ks"]
    resp["credit"] = _edit_terms["credit"]
    resp["dont_count"] = _edit_terms["dont_count"]
    resp["channel"] = _edit_terms["channel"]
    resp["extension_months"] = _edit_terms.get(
        "extension_months") or 0
    resp["extension_sale_recorded"] = bool(
        _edit_terms.get("extension_sale_recorded"))
    _audit("key_edited", "VLESS key %s edited -> %s" % (name, new_name), target=new_name, server_id=server_id)
    return jsonify(resp)


# ---------------------------------------------------------------- users (v6, Super Admin only)
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,31}$")


@app.route("/api/users")
@login_required
@require_admin
def api_users():
    # Never returns hashes — username / role / display name only.
    return jsonify({"ok": True, "users": list_users()})


# ---------------------------------------------------------------- v6.1.6: presets API
@app.route("/api/presets")
@key_api_auth
def api_my_presets():
    """The logged-in user's own presets (both protocols) — what the
    Add Key / Bulk Create forms render. A user only ever sees their
    own tiers."""
    _as_err = _apply_as_owner()  # v6.2.97 item 11
    if _as_err:
        return _as_err
    return jsonify({"ok": True,
                    "presets": get_user_presets(current_user()["username"])})


@app.route("/api/users/<username>/presets")
@login_required
@require_admin
def api_get_user_presets(username):
    if not get_user(username):
        return jsonify({"ok": False, "error": "user not found"}), 404
    return jsonify({"ok": True, "username": username,
                    "presets": get_user_presets(username)})


@app.route("/api/users/<username>/presets", methods=["PUT"])
@login_required
@require_admin
def api_set_user_presets(username):
    if not get_user(username):
        return jsonify({"ok": False, "error": "user not found"}), 404
    data = request.get_json(force=True, silent=True) or {}
    # {outline: [...], vless: [...]} or {presets: {outline, vless}}.
    body = data.get("presets") if isinstance(data.get("presets"),
                                             dict) else data
    if "outline" not in body and "vless" not in body:
        return jsonify({"ok": False,
                        "error": "outline and/or vless tiers needed"}), 400
    try:
        set_user_presets(username, body.get("outline"),
                         body.get("vless"))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    _audit("presets_changed", "Presets changed for %s" % username, target=username)
    return jsonify({"ok": True, "username": username,
                    "presets": get_user_presets(username)})


@app.route("/api/users", methods=["POST"])
@login_required
@require_admin
def api_add_user():
    data = request.get_json(force=True, silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    display = (data.get("display_name") or "").strip()
    if not USERNAME_RE.match(username):
        return jsonify({"ok": False,
                        "error": "username must be 3-32 chars: letters, "
                                 "digits, _ or -"}), 400
    if len(password) < 6:
        return jsonify({"ok": False,
                        "error": "password must be at least 6 characters"}), 400
    if not display:
        return jsonify({"ok": False, "error": "display name needed"}), 400
    if get_user(username):
        return jsonify({"ok": False,
                        "error": "username already exists"}), 400
    # Role is ALWAYS reseller here — only the setup flow creates an admin.
    create_user(username, password, "reseller", display)
    _audit("user_added", "Reseller %s added (%s)" % (username, display))
    return jsonify({"ok": True, "username": username})


@app.route("/api/users/<username>", methods=["PUT"])
@login_required
@require_admin
def api_edit_user(username):
    if not get_user(username):
        return jsonify({"ok": False, "error": "user not found"}), 404
    data = request.get_json(force=True, silent=True) or {}
    changed = False
    if data.get("password"):
        if len(data["password"]) < 6:
            return jsonify({"ok": False,
                            "error": "password must be at least 6 characters"}), 400
        set_user_password(username, data["password"])
        changed = True
    if (data.get("display_name") or "").strip():
        set_user_display_name(username, data["display_name"].strip())
        changed = True
    if not changed:
        return jsonify({"ok": False, "error": "nothing to change"}), 400
    _audit("user_edited", "User %s edited (password/display name)" % username, target=username)
    return jsonify({"ok": True})


@app.route("/api/users/<username>", methods=["DELETE"])
@login_required
@require_admin
def api_delete_user(username):
    me = current_user()["username"]
    if username == "admin" or username == me:
        return jsonify({"ok": False,
                        "error": "cannot delete the admin or yourself"}), 400
    if not get_user(username):
        return jsonify({"ok": False, "error": "user not found"}), 404
    delete_user(username)
    _audit("user_deleted", "User %s deleted" % username, target=username)
    return jsonify({"ok": True})


# ---------------------------------------------------------------- v6.2.25 (W3): TFA / sessions / login history / audit log / My password
# All endpoints below are NEW in 6.2.25. TFA is per-account opt-in:
# without it, password-only login works exactly as before.
# --- W3-SECURITY-START ---


def _tfa_status_payload(username):
    t = get_tfa(username)
    db = get_db()
    left = 0
    if t and t["enabled"]:
        left = db.execute(
            "SELECT COUNT(*) FROM tfa_recovery_codes WHERE username=? "
            "AND used=0", (username,)).fetchone()[0]
    return {"ok": True, "username": username,
            "enabled": bool(t and t["enabled"]),
            "setup_started": bool(t and not t["enabled"]),
            "recovery_codes_left": left}


@app.route("/api/me/tfa/status")
@login_required
def api_my_tfa_status():
    return jsonify(_tfa_status_payload(current_user()["username"]))


@app.route("/api/me/tfa/setup", methods=["POST"])
@login_required
def api_my_tfa_setup():
    """Step 1 of enrolment: generate a fresh secret (replaces any
    unfinished setup) and return it + the otpauth:// URL for manual
    entry in an Authenticator app. Nothing is enabled yet — the
    secret only takes effect after /enable verifies a code from it.
    No QR image is generated (no qrcode dependency); the app accepts
    the secret typed by hand, or the otpauth URL pasted."""
    me = current_user()["username"]
    secret = _totp_secret_new()
    now = int(time.time())
    db = get_db()
    db.execute(
        "INSERT INTO user_tfa(username, secret_enc, enabled, "
        "last_counter, created_at, updated_at) VALUES(?, ?, 0, 0, ?, ?)"
        " ON CONFLICT(username) DO UPDATE SET secret_enc=excluded."
        "secret_enc, enabled=0, last_counter=0, updated_at=excluded."
        "updated_at",
        (me, FERNET.encrypt(secret.encode()).decode(), now, now))
    db.execute("DELETE FROM tfa_recovery_codes WHERE username=?", (me,))
    db.commit()
    issuer = "KHP Panel"
    url = ("otpauth://totp/%s:%s?secret=%s&issuer=%s&period=30&digits=6"
           % (urllib.parse.quote(issuer), urllib.parse.quote(me),
              secret, urllib.parse.quote(issuer)))
    return jsonify({"ok": True, "secret": secret, "otpauth_url": url})


@app.route("/api/me/tfa/enable", methods=["POST"])
@login_required
def api_my_tfa_enable():
    """Step 2: verify a code from the pending secret, then enable
    TFA and issue 8 single-use recovery codes (shown ONCE)."""
    me = current_user()["username"]
    data = request.get_json(force=True, silent=True) or {}
    t = get_tfa(me)
    if not t:
        return jsonify({"ok": False,
                        "error": "set up two-factor first"}), 400
    if t["enabled"]:
        return jsonify({"ok": False,
                        "error": "two-factor is already on"}), 400
    secret = FERNET.decrypt(t["secret_enc"].encode()).decode()
    counter = _totp_verify(secret, data.get("code"), t["last_counter"])
    if counter is None:
        return jsonify({"ok": False,
                        "error": "wrong code — check the app and "
                                 "try again"}), 400
    db = get_db()
    db.execute("UPDATE user_tfa SET enabled=1, last_counter=?, "
               "updated_at=? WHERE username=?",
               (counter, int(time.time()), me))
    db.commit()
    codes = _new_recovery_codes(me)
    _audit("tfa_enabled", "Two-factor auth turned on", target=me)
    return jsonify({"ok": True, "enabled": True,
                    "recovery_codes": codes})


@app.route("/api/me/tfa/disable", methods=["POST"])
@login_required
def api_my_tfa_disable():
    """Turn your own TFA off — requires your current password (the
    phone may be lost, so a code cannot be the only proof)."""
    me = current_user()["username"]
    data = request.get_json(force=True, silent=True) or {}
    if not user_check(me, data.get("password") or ""):
        return jsonify({"ok": False,
                        "error": "wrong password"}), 400
    db = get_db()
    db.execute("DELETE FROM user_tfa WHERE username=?", (me,))
    db.execute("DELETE FROM tfa_recovery_codes WHERE username=?", (me,))
    db.commit()
    _audit("tfa_disabled", "Two-factor auth turned off", target=me)
    return jsonify({"ok": True, "enabled": False})


@app.route("/api/me/tfa/recovery-codes", methods=["POST"])
@login_required
def api_my_tfa_recovery_codes():
    """Regenerate recovery codes (old ones stop working) — requires
    your current password. Only when TFA is on."""
    me = current_user()["username"]
    data = request.get_json(force=True, silent=True) or {}
    if not _tfa_enabled(me):
        return jsonify({"ok": False,
                        "error": "two-factor is not on"}), 400
    if not user_check(me, data.get("password") or ""):
        return jsonify({"ok": False,
                        "error": "wrong password"}), 400
    codes = _new_recovery_codes(me)
    _audit("tfa_recovery_regenerated", "Recovery codes regenerated",
           target=me)
    return jsonify({"ok": True, "recovery_codes": codes})


@app.route("/api/me/password", methods=["POST"])
@login_required
def api_my_password():
    """v6.2.25 (W3, item s): the Super Admin changes his OWN
    password — the panel had no way to do this before (reseller
    rows have a New password field, the admin row did not). The
    current password must verify first. Admin-only: reseller
    passwords stay under admin control (v6.2.15 decision)."""
    if current_user()["role"] != "admin":
        return jsonify({"ok": False, "error": "admin only"}), 403
    data = request.get_json(force=True, silent=True) or {}
    current = data.get("current_password") or ""
    new = data.get("new_password") or ""
    if not user_check("admin", current):
        return jsonify({"ok": False,
                        "error": "current password is wrong"}), 400
    if len(new) < 6:
        return jsonify({"ok": False,
                        "error": "new password must be at least "
                                 "6 characters"}), 400
    set_user_password("admin", new)
    _audit("password_changed", "Admin changed his own password")
    return jsonify({"ok": True})


@app.route("/api/users/<username>/tfa/reset", methods=["POST"])
@login_required
@require_admin
def api_admin_reset_tfa(username):
    """Admin resets/disables a RESELLER's 2FA (e.g. phone lost) —
    the secret + recovery codes are deleted, so the reseller logs
    in with password only until they set TFA up again. The admin
    account itself is separate: use your own Security section to
    turn your own TFA off."""
    if username == "admin":
        return jsonify({"ok": False,
                        "error": "use your own Security section to "
                                 "turn off your two-factor"}), 400
    if not get_user(username):
        return jsonify({"ok": False, "error": "user not found"}), 404
    db = get_db()
    db.execute("DELETE FROM user_tfa WHERE username=?", (username,))
    db.execute("DELETE FROM tfa_recovery_codes WHERE username=?",
               (username,))
    db.commit()
    _audit("tfa_reset", "Admin reset two-factor auth for %s" % username,
           target=username)
    return jsonify({"ok": True, "username": username})


@app.route("/api/users/<username>/tfa/status")
@login_required
@require_admin
def api_admin_tfa_status(username):
    if not get_user(username):
        return jsonify({"ok": False, "error": "user not found"}), 404
    return jsonify(_tfa_status_payload(username))


@app.route("/api/sessions")
@login_required
def api_sessions():
    """Active sessions: admin sees every user, a reseller sees only
    their own. `current` marks this browser's session (it cannot
    be kicked from here)."""
    u = current_user()
    db = get_db()
    if u["role"] == "admin":
        rows = db.execute(
            "SELECT token, username, created_at, last_seen, ip, "
            "user_agent, revoked, revoked_at FROM panel_sessions "
            "ORDER BY last_seen DESC LIMIT 200").fetchall()
    else:
        rows = db.execute(
            "SELECT token, username, created_at, last_seen, ip, "
            "user_agent, revoked, revoked_at FROM panel_sessions "
            "WHERE username=? ORDER BY last_seen DESC LIMIT 200",
            (u["username"],)).fetchall()
    me_tok = session.get("session_token")
    out = []
    for r in rows:
        d = dict(r)
        d["current"] = (d["token"] == me_tok)
        d["token"] = d["token"][:8]  # never hand the full token out
        out.append(d)
    return jsonify({"ok": True, "sessions": out})


@app.route("/api/sessions/<token>/kick", methods=["POST"])
@login_required
def api_kick_session(token):
    """Revoke one session (kick). Admin may kick any session; a
    reseller only their own. The current session cannot be kicked
    (use Logout for that). The kicked browser is rejected on its
    next request by login_required."""
    u = current_user()
    db = get_db()
    row = db.execute(
        "SELECT token, username, revoked FROM panel_sessions "
        "WHERE token LIKE ?", (token + "%",)).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "session not found"}), 404
    full = row["token"]
    if full == session.get("session_token"):
        return jsonify({"ok": False,
                        "error": "cannot kick your current session — "
                                 "use Logout"}), 400
    if u["role"] != "admin" and row["username"] != u["username"]:
        return jsonify({"ok": False, "error": "not your session"}), 403
    if row["revoked"]:
        return jsonify({"ok": True, "already_revoked": True})
    _revoke_panel_session(full)
    _audit("session_kicked", "Kicked session of %s" % row["username"],
           target=row["username"])
    return jsonify({"ok": True, "username": row["username"]})


@app.route("/api/login-history")
@login_required
def api_login_history():
    """Who logged in when / from where. Admin sees everyone
    (optional ?username= filter); a reseller sees only their own."""
    u = current_user()
    who = (request.args.get("username") or "").strip()
    db = get_db()
    if u["role"] == "admin":
        if who:
            rows = db.execute(
                "SELECT * FROM login_history WHERE username=? "
                "ORDER BY created_at DESC, id DESC LIMIT 200",
                (who,)).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM login_history ORDER BY created_at DESC, "
                "id DESC LIMIT 200").fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM login_history WHERE username=? "
            "ORDER BY created_at DESC, id DESC LIMIT 200",
            (u["username"],)).fetchall()
    return jsonify({"ok": True,
                    "logins": [dict(r) for r in rows]})


@app.route("/api/audit-log")
@key_api_auth
@require_admin
def api_audit_log():
    """Admin-only audit log (item aa): every recorded action, newest
    first. Kept forever, like panel_moves."""
    db = get_db()
    # v6.2.89: ?q= searches target/username/action/detail (key name,
    # who, what). LIKE wildcards in q are escaped so % and _ typed by
    # the admin match literally; the pattern is a bound parameter.
    q = (request.args.get("q") or "").strip()
    try:
        limit = int(request.args.get("limit") or (200 if q else 100))
    except (TypeError, ValueError):
        limit = 200 if q else 100
    limit = max(1, min(limit, 200))
    if q:
        pat = "%" + q.replace("\\", "\\\\").replace(
            "%", "\\%").replace("_", "\\_") + "%"
        rows = db.execute(
            "SELECT * FROM audit_log WHERE target LIKE ? ESCAPE '\\' "
            "OR username LIKE ? ESCAPE '\\' "
            "OR action LIKE ? ESCAPE '\\' "
            "OR detail LIKE ? ESCAPE '\\' "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (pat, pat, pat, pat, limit)).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM audit_log ORDER BY created_at DESC, id DESC "
            "LIMIT ?", (limit,)).fetchall()
    return jsonify({"ok": True, "audit": [dict(r) for r in rows]})


# --- W3-SECURITY-END ---


# ---------------------------------------------------------------- v6.2.15 (items 12-14): reseller self-service + messages
# Reseller-to-reseller messaging is ONLY among SBH + WWW + Dolly
# (user decision 2026-11-30 15:53) — STH, X and MT message the admin
# only. The admin sees every thread (read access, user correction
# 2026-11-30 15:54 "ငါမြင်ခွင့်မရှိဘူးလား") but can only write in
# threads he belongs to.
CHAT_GROUP = {"sbh04", "www93", "mk10"}


# v6.2.16 (item 6): photo/video attachments on messages. Files live
# on disk next to the DB (never in the repo — git pull must not
# touch them), under random names, and are served ONLY through the
# authenticated /api/messages/file/<id> route below — never a public
# static path. MIME is sniffed from magic bytes, never the filename.
MSG_UPLOAD_DIR = os.path.join(BASE_DIR, "uploads", "messages")
MSG_PHOTO_MAX = 10 * 1024 * 1024
MSG_VIDEO_MAX = 50 * 1024 * 1024
# v6.2.20 (item g): voice/audio notes + generic files from the
# composer's + menu. Audio is sniffed like photo/video; anything
# else rides as "file" (size-capped, stored under a random name +
# a sanitised original extension — the extension is never trusted
# for the kind, only for the served MIME).
MSG_AUDIO_MAX = 20 * 1024 * 1024
MSG_FILE_MAX = 20 * 1024 * 1024
MSG_BACKUP_MAX = 100 * 1024 * 1024


def _sniff_media(head):
    """(kind, ext) for image/video/audio magic bytes, else None.
    JPEG, PNG, GIF, WebP, WebM, MP4, MOV, MP3, OGG, WAV, M4A,
    AAC, WebM audio (Opus/Vorbis). A renamed .exe/.zip/text file
    fails — the extension is never trusted."""
    if head[:3] == b"\xff\xd8\xff":
        return ("photo", "jpg")
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ("photo", "png")
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ("photo", "gif")
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ("photo", "webp")
    if head[:4] == b"\x1a\x45\xdf\xa3":
        # v6.2.21 (item 5): Chrome's MediaRecorder records voice
        # notes as EBML/WebM too (Opus audio) — the SAME 4 magic
        # bytes as a WebM video. Tell them apart by the codec
        # string in the header. Video codecs are checked FIRST:
        # a real video can carry an Opus audio track too. No
        # codec string in the head keeps the old video answer.
        if (b"V_VP8" in head or b"V_VP9" in head or b"V_AV1" in head
                or b"V_MPEG" in head):
            return ("video", "webm")
        if (b"A_OPUS" in head or b"A_VORBIS" in head
                or b"A_AAC" in head):
            return ("audio", "webm")
        return ("video", "webm")
    if len(head) >= 12 and head[4:8] == b"ftyp":
        if head[8:12] in (b"isom", b"iso2", b"mp41", b"mp42",
                          b"avc1", b"dash"):
            return ("video", "mp4")
        if head[8:12] == b"qt  ":
            return ("video", "mov")
        if head[8:12] in (b"M4A ", b"M4B "):
            return ("audio", "m4a")
    # v6.2.20 (item g): audio — MP3 (ID3 tag or frame sync), OGG
    # (Opus/Vorbis share the OggS header), WAV, AAC (ADTS sync).
    # ADTS is checked before the generic MP3 frame sync: 0xF1/0xF9
    # would also pass the sync mask.
    if head[:3] == b"ID3":
        return ("audio", "mp3")
    if len(head) >= 2 and head[0] == 0xFF and head[1] in (0xF1, 0xF9):
        return ("audio", "aac")
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return ("audio", "mp3")
    if head[:4] == b"OggS":
        return ("audio", "ogg")
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return ("audio", "wav")
    return None


def _sniff_file_ext(filename):
    """Sanitised original extension for a generic "file" upload:
    lowercase alphanumerics only, max 10 chars — anything else
    falls back to "bin". Used ONLY for the served MIME, never as
    a path or a kind."""
    ext = (os.path.splitext(filename or "")[1].lstrip(".").lower()
           or "bin")
    ext = "".join(c for c in ext if c.isalnum())[:10] or "bin"
    return ext


_MSG_MIME = {("photo", "jpg"): "image/jpeg",
             ("photo", "png"): "image/png",
             ("photo", "gif"): "image/gif",
             ("photo", "webp"): "image/webp",
             ("video", "mp4"): "video/mp4",
             ("video", "webm"): "video/webm",
             ("video", "mov"): "video/quicktime",
             ("audio", "mp3"): "audio/mpeg",
             ("audio", "ogg"): "audio/ogg",
             ("audio", "wav"): "audio/wav",
             ("audio", "m4a"): "audio/mp4",
             ("audio", "webm"): "audio/webm",
             ("audio", "aac"): "audio/aac"}


def _msg_preview(body, attach_kind, attach_name=None, msg_kind=None):
    """Thread-list preview: the caption when there is one, else the
    attachment type (a photo-only message previews as 'Photo').
    A file-only message previews with its filename. A missed call
    (v6.2.24 item 11) previews as '📞 Missed voice call' — the
    stored body ('Missed voice call') never shows bare."""
    if msg_kind == "missed_call":
        return "📞 Missed voice call"
    if (body or "").strip():
        return body.strip()
    if attach_kind == "photo":
        return "Photo"
    if attach_kind == "video":
        return "Video"
    if attach_kind == "audio":
        return "Audio"
    if attach_kind == "file":
        return attach_name or "File"
    return ""


def _msg_row_json(r, me=None, reactions_by_id=None, reply_by_id=None):
    """One panel_messages row -> the JSON a thread renders. attach_url
    is present only when the row carries an attachment. v6.2.24
    (items 10-11): msg_kind ('text' | 'missed_call'), the reply
    quote (reply_to, from reply_by_id) and the reaction chips
    (reactions, from reactions_by_id — [{emoji, count, mine}]) ride
    along when the caller passes the pre-fetched maps."""
    d = {"id": r["id"], "sender": r["sender"],
         "sender_name": _display_of(r["sender"]),
         "body": r["body"] or "", "created_at": r["created_at"]}
    d["msg_kind"] = (r["msg_kind"] if "msg_kind" in r.keys()
                     and r["msg_kind"] else "text")
    if "reply_to_id" in r.keys() and r["reply_to_id"]:
        tgt = (reply_by_id or {}).get(r["reply_to_id"])
        if tgt:
            d["reply_to"] = {
                "id": tgt["id"], "sender_name": _display_of(tgt["sender"]),
                "body": (tgt["body"] or "")[:100]}
    if reactions_by_id is not None and me is not None:
        d["reactions"] = reactions_by_id.get(r["id"], [])
    kind = r["attach_kind"] if "attach_kind" in r.keys() else None
    if kind in ("photo", "video", "audio", "file"):
        d["attach_kind"] = kind
        d["attach_url"] = "/api/messages/file/%d" % r["id"]
        # v6.2.20 (item g): the file chip needs the original name.
        if "attach_name" in r.keys() and r["attach_name"]:
            d["attach_name"] = r["attach_name"]
    return d


def _msg_reactions_replies(db, rows, me_username):
    """v6.2.25 (item u): the reaction + reply-quote maps a thread
    fetch pre-loads for its rows, factored out of
    api_messages_thread so the thread search serves the same
    JSON shape. Returns (reactions_by_id, reply_by_id)."""
    # v6.2.24 (item 10): reactions for the served rows, one query
    # (count per emoji + whether I reacted with it). ORDER BY
    # rowid, not the (message_id, username) PK index — the chips
    # show in first-reaction-first order, not username order.
    reactions_by_id = {}
    if rows:
        ids = [r["id"] for r in rows]
        for rr in db.execute(
                "SELECT message_id, emoji, username FROM "
                "message_reactions WHERE message_id IN (%s) "
                "ORDER BY rowid" %
                ",".join("?" * len(ids)), ids).fetchall():
            lst = reactions_by_id.setdefault(rr["message_id"], [])
            hit = next((x for x in lst if x["emoji"] == rr["emoji"]),
                       None)
            if hit is None:
                hit = {"emoji": rr["emoji"], "count": 0, "mine": False}
                lst.append(hit)
            hit["count"] += 1
            if rr["username"] == me_username:
                hit["mine"] = True
    # v6.2.24 (item 10): the quoted messages, one query.
    reply_by_id = {}
    rt_ids = sorted({r["reply_to_id"] for r in rows
                     if "reply_to_id" in r.keys() and r["reply_to_id"]})
    if rt_ids:
        for rr in db.execute(
                "SELECT id, sender, body FROM panel_messages "
                "WHERE id IN (%s)" % ",".join("?" * len(rt_ids)),
                rt_ids).fetchall():
            reply_by_id[rr["id"]] = rr
    return reactions_by_id, reply_by_id


def thread_key_for(a, b):
    return "|".join(sorted([a, b]))


def can_message(sender, peer):
    """May sender open/send in a 1:1 thread with peer? Admin <-> any
    user; resellers only inside CHAT_GROUP. Never to oneself."""
    if sender == peer:
        return False
    if sender == "admin" or peer == "admin":
        return True
    return sender in CHAT_GROUP and peer in CHAT_GROUP


def _display_of(username):
    if username == "admin":
        return "KHP"
    u = get_user(username)
    return (u or {}).get("display_name") or username


def _thread_unread(db, key, username):
    row = db.execute(
        "SELECT last_read_id FROM message_reads "
        "WHERE thread_key=? AND username=?", (key, username)).fetchone()
    last = row["last_read_id"] if row else 0
    # v6.2.24 (item 10): a message hidden for me (delete-for-me)
    # is not unread for me either.
    return db.execute(
        "SELECT COUNT(*) c FROM panel_messages WHERE thread_key=? "
        "AND id>? AND sender<>? "
        "AND id NOT IN (SELECT message_id FROM message_hidden "
        "WHERE thread_key=? AND username=?)",
        (key, last, username, key, username)).fetchone()["c"]


def _mark_thread_read(db, key, username):
    last = db.execute(
        "SELECT MAX(id) m FROM panel_messages WHERE thread_key=?",
        (key,)).fetchone()["m"]
    if last:
        db.execute(
            "INSERT INTO message_reads(thread_key, username, "
            "last_read_id) VALUES(?, ?, ?) "
            "ON CONFLICT(thread_key, username) DO UPDATE SET "
            "last_read_id=MAX(last_read_id, excluded.last_read_id)",
            (key, username, last))
    # v6.2.17 (item 2): the same explicit open also stamps the
    # Seen clock — WHEN this user last opened the thread. The
    # stamp is the wall-clock time, so the peer's client can show
    # Seen under a message iff it was created before this stamp.
    _record_thread_read(db, key, username)


# ---------------------------------------------------------------- v6.2.17 (items 2-3): Seen + presence
PRESENCE_ONLINE_SECS = 300      # active within the last 5 minutes
PRESENCE_TOUCH_SECS = 60        # at most one DB write per user/min
_PRESENCE_TOUCHED = {}          # username -> epoch of last DB write


def _resolve_thread_key(key, me_username):
    """The synthetic 'admin|KHP' key (a reseller's fresh KHP thread,
    before any message exists) is not a real thread key — KHP is a
    display name, not a username. Resolve it to the real sorted key
    before recording a read, or the read would land on a thread
    that can never exist."""
    if key == "admin|KHP":
        return thread_key_for(me_username, "admin")
    return key


def _record_thread_read(db, key, username, now=None):
    """Stamp thread_reads: username opened thread key at now.
    Monotonic — an older stamp never overwrites a newer one."""
    now = int(now if now is not None else time.time())
    db.execute(
        "CREATE TABLE IF NOT EXISTS thread_reads ("
        "thread_key TEXT NOT NULL, username TEXT NOT NULL, "
        "last_read_at INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY (thread_key, username))")
    db.execute(
        "INSERT INTO thread_reads(thread_key, username, "
        "last_read_at) VALUES(?, ?, ?) "
        "ON CONFLICT(thread_key, username) DO UPDATE SET "
        "last_read_at=MAX(last_read_at, excluded.last_read_at)",
        (key, username, now))


def _peer_last_read_at(db, key, username):
    row = db.execute(
        "SELECT last_read_at FROM thread_reads "
        "WHERE thread_key=? AND username=?",
        (key, username)).fetchone()
    return row["last_read_at"] if row else 0


def _thread_seen(db, key, peer_username):
    """The created_at of the peer's latest read, for the Seen flag:
    the caller's own latest message counts as Seen iff the peer
    opened the thread at or after that message was created. 0 when
    the peer never opened the thread — never show Seen then."""
    return _peer_last_read_at(db, key, peer_username)


# ---------------------------------------------------------------- v6.2.21 (item 8): Delivered watermark
def _mark_thread_delivered(db, key, username, max_id=None):
    """Stamp delivery for username in thread key: the newest message
    id the server has served to them in a thread fetch. Monotonic —
    the watermark only ever moves forward, and it is PER USER: the
    sender's own fetch advances only the sender's row, never the
    peer's, so a message counts as delivered to the peer only when
    the peer's own client fetched the thread."""
    if max_id is None:
        max_id = db.execute(
            "SELECT MAX(id) m FROM panel_messages WHERE thread_key=?",
            (key,)).fetchone()["m"]
    if not max_id:
        return
    db.execute(
        "CREATE TABLE IF NOT EXISTS message_delivered ("
        "thread_key TEXT NOT NULL, username TEXT NOT NULL, "
        "last_delivered_id INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY (thread_key, username))")
    db.execute(
        "INSERT INTO message_delivered(thread_key, username, "
        "last_delivered_id) VALUES(?, ?, ?) "
        "ON CONFLICT(thread_key, username) DO UPDATE SET "
        "last_delivered_id=MAX(last_delivered_id, "
        "excluded.last_delivered_id)",
        (key, username, max_id))


def _peer_last_delivered_id(db, key, peer_username):
    """The newest message id served to the peer in a thread fetch.
    0 when the peer's client never fetched the thread — never show
    Delivered then."""
    row = db.execute(
        "SELECT last_delivered_id FROM message_delivered "
        "WHERE thread_key=? AND username=?",
        (key, peer_username)).fetchone()
    return row["last_delivered_id"] if row else 0


def _peer_last_delivered_at(db, key, peer_username):
    """created_at of the peer's delivered watermark (0 when the peer
    never fetched). Carried in the thread response alongside the id
    so the client can also reason in wall-clock terms."""
    did = _peer_last_delivered_id(db, key, peer_username)
    if not did:
        return 0
    row = db.execute(
        "SELECT created_at FROM panel_messages WHERE id=?",
        (did,)).fetchone()
    return row["created_at"] if row else 0


def presence_label(last_seen, now=None):
    """(online, label) for a last_seen epoch. Online within 5 min;
    otherwise 'Offline • N min/hr/day ago' (<60 min -> min,
    <24 hr -> hr, else day/days). Never seen -> plain 'Offline'."""
    now = int(now if now is not None else time.time())
    if not last_seen:
        return (False, "Offline")
    age = now - int(last_seen)
    if age <= PRESENCE_ONLINE_SECS:
        return (True, "Online")
    if age < 3600:
        return (False, "Offline • %d min ago" % max(1, age // 60))
    if age < 86400:
        return (False, "Offline • %d hr ago" % (age // 3600))
    days = age // 86400
    return (False, "Offline • %d day%s ago" % (
        days, "" if days == 1 else "s"))


def _ensure_user_presence_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS user_presence (
                      username TEXT NOT NULL PRIMARY KEY,
                      last_seen INTEGER NOT NULL DEFAULT 0)""")


def _touch_presence(db, username, now=None):
    """Stamp the caller's last_seen on authenticated API activity,
    throttled to one DB write per user per ~60s so the 30s thread
    poll does not hammer the DB. The in-memory throttle is per
    process; a restart just writes once more, which is harmless."""
    now = int(now if now is not None else time.time())
    last = _PRESENCE_TOUCHED.get(username, 0)
    if now - last < PRESENCE_TOUCH_SECS:
        return
    _PRESENCE_TOUCHED[username] = now
    _ensure_user_presence_table(db)
    db.execute(
        "INSERT INTO user_presence(username, last_seen) "
        "VALUES(?, ?) ON CONFLICT(username) DO UPDATE SET "
        "last_seen=excluded.last_seen", (username, now))
    db.commit()


def peer_presence(db, username, now=None):
    """The presence dict a peer list / thread fetch carries:
    username, online bool, last_seen epoch (None when never
    seen), and the display label."""
    _ensure_user_presence_table(db)
    row = db.execute(
        "SELECT last_seen FROM user_presence WHERE username=?",
        (username,)).fetchone()
    last = row["last_seen"] if row else 0
    online, label = presence_label(last, now)
    return {"username": username, "online": online,
            "last_seen": last or None, "label": label}


TYPING_EXPIRY_SECS = 5  # a typing stamp older than this reads as idle
TYPING_PING_MIN_SECS = 2  # server ignores pings closer than this


def _stamp_typing(db, key, username, now=None):
    """v6.2.18 (item 7): record that username is typing in thread
    key right now. Throttled server-side too (a stamp <2s after the
    last one is a no-op) so a chatty client cannot hammer the DB."""
    now = int(now if now is not None else time.time())
    db.execute(
        "CREATE TABLE IF NOT EXISTS thread_typing ("
        "thread_key TEXT NOT NULL, username TEXT NOT NULL, "
        "updated_at INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY (thread_key, username))")
    row = db.execute(
        "SELECT updated_at FROM thread_typing "
        "WHERE thread_key=? AND username=?",
        (key, username)).fetchone()
    if row and now - row["updated_at"] < TYPING_PING_MIN_SECS:
        return False
    db.execute(
        "INSERT INTO thread_typing(thread_key, username, updated_at) "
        "VALUES(?, ?, ?) ON CONFLICT(thread_key, username) DO UPDATE "
        "SET updated_at=excluded.updated_at",
        (key, username, now))
    return True


def _peer_typing(db, key, peer_username, now=None):
    """Is the peer typing in this thread right now (stamp <5s old)?"""
    now = int(now if now is not None else time.time())
    row = db.execute(
        "SELECT updated_at FROM thread_typing "
        "WHERE thread_key=? AND username=?",
        (key, peer_username)).fetchone()
    return bool(row and now - row["updated_at"] < TYPING_EXPIRY_SECS)


def _clear_typing(db, key, username):
    """Typing stops the moment a message is sent — drop the stamp
    so the peer never sees 'typing...' after the message landed."""
    db.execute("DELETE FROM thread_typing "
               "WHERE thread_key=? AND username=?", (key, username))


@app.route("/api/me")
@login_required
def api_me():
    u = current_user()
    # v6.2.48: auto-lock is removed — no idle_timeout_minutes here.
    return jsonify({"ok": True, "username": u["username"],
                    "role": u["role"],
                    "display_name": _display_of(u["username"])})


@app.route("/api/me/display-name", methods=["PUT"])
@login_required
def api_my_display_name():
    """v6.2.15 (item 12): a reseller edits ONLY their own channel
    name. Server-side: the username always comes from the session —
    no field in the body can point it at anyone else."""
    data = request.get_json(force=True, silent=True) or {}
    name = (data.get("display_name") or "").strip()
    if not name:
        return jsonify({"ok": False,
                        "error": "display name needed"}), 400
    if len(name) > 64:
        return jsonify({"ok": False,
                        "error": "display name too long"}), 400
    set_user_display_name(current_user()["username"], name)
    _audit("display_name_changed", "Channel name changed to %s" % name)
    return jsonify({"ok": True, "display_name": name})


@app.route("/api/me/presets", methods=["PUT"])
@login_required
def api_my_presets_put():
    """v6.2.15 (item 12): a reseller edits ONLY their own presets
    (prices/GB/months). Same validation as the admin path; the
    username always comes from the session."""
    data = request.get_json(force=True, silent=True) or {}
    body = data.get("presets") if isinstance(data.get("presets"),
                                             dict) else data
    if "outline" not in body and "vless" not in body:
        return jsonify({"ok": False,
                        "error": "outline and/or vless tiers needed"}), 400
    try:
        set_user_presets(current_user()["username"],
                         body.get("outline"), body.get("vless"))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    _audit("presets_changed", "Own presets changed")
    return jsonify({"ok": True,
                    "presets": get_user_presets(
                        current_user()["username"])})


# ---------------------------------------------------------------- v6.2.25 (W4, k/w/x/r)
@app.route("/api/me/labels")
@login_required
def api_my_labels():
    """The caller's own per-user labels (k): their channel label and
    their server labels. Canonical names are never in this payload."""
    return jsonify({"ok": True,
                    "labels": get_user_labels(
                        current_user()["username"])})


@app.route("/api/me/labels", methods=["PUT"])
@login_required
def api_my_labels_put():
    """Save the caller's own labels. {channel: str, servers: {id:
    label}} — either key may be omitted; an empty string clears
    that label (back to the canonical name). A server id the caller
    cannot see is rejected, so a reseller can never label (or probe)
    another owner's servers."""
    me = current_user()["username"]
    data = request.get_json(force=True, silent=True) or {}
    channel = data.get("channel")
    servers = data.get("servers")
    if channel is not None:
        if not isinstance(channel, str) or len(channel.strip()) > 64:
            return jsonify({"ok": False,
                            "error": "channel name too long"}), 400
        channel = channel.strip()
    if servers is not None:
        if not isinstance(servers, dict):
            return jsonify({"ok": False,
                            "error": "servers must be an object"}), 400
        visible = {s["id"] for s in list_servers()}
        clean = {}
        for sid, label in servers.items():
            try:
                sid = int(sid)
            except (TypeError, ValueError):
                return jsonify({"ok": False,
                                "error": "bad server id"}), 400
            if sid not in visible:
                return jsonify({"ok": False,
                                "error": "not your server"}), 403
            if not isinstance(label, str) or len(label.strip()) > 64:
                return jsonify({"ok": False,
                                "error": "server name too long"}), 400
            clean[sid] = label.strip()
        servers = clean
    set_user_labels(me, channel=channel, servers=servers)
    return jsonify({"ok": True, "labels": get_user_labels(me)})


@app.route("/api/me/server-notes")
@login_required
def api_my_server_notes():
    """The caller's own server notes (w): {server_id: note}."""
    return jsonify({"ok": True,
                    "notes": get_user_notes(current_user()["username"])})


@app.route("/api/me/server-notes", methods=["PUT"])
@login_required
def api_my_server_notes_put():
    """Save one note: {server_id, note}. An empty note clears it.
    The server must be visible to the caller (resellers: own only);
    admin may note any server — the note stays theirs alone."""
    me = current_user()["username"]
    data = request.get_json(force=True, silent=True) or {}
    try:
        sid = int(data.get("server_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "server_id needed"}), 400
    note = data.get("note")
    if not isinstance(note, str):
        return jsonify({"ok": False, "error": "note must be text"}), 400
    note = note.strip()
    if len(note) > 500:
        return jsonify({"ok": False, "error": "note too long"}), 400
    if not visible_server(sid):
        return jsonify({"ok": False, "error": "not your server"}), 403
    set_user_note(me, sid, note)
    return jsonify({"ok": True, "server_id": sid, "note": note})


# v6.2.48: the PUT /api/me/auto-lock endpoint is REMOVED with
# auto-lock (user order 2026-12-06) — the route is gone, so the
# old client call now 404s instead of changing a setting that no
# longer exists.

@app.route("/api/notice")
@key_api_auth
def api_notice():
    """KHP notice (r): the admin notice AS POSTED — but only to a
    caller entitled to see it (the writer, a listed recipient, or
    everyone when recipients is all/legacy). A reseller the admin
    did not pick gets an empty notice, never the text."""
    me = current_user()
    notices = [n for n in admin_notices_get()
               if _notice_visible_to(n, "admin", me["username"])]
    n = notices[0] if notices else {"text": "", "updated_at": 0,
                                    "posted_by": ""}
    return jsonify({"ok": True, "notice": n, "notices": notices})


@app.route("/api/notice", methods=["PUT"])
@login_required
@require_admin
def api_notice_put():
    """Admin posts / edits / clears the notice. {text, recipients} —
    empty text clears it. Max 500 characters. recipients is "all"
    (default — every reseller) or a list of reseller usernames;
    anything else is rejected. The existing notice keeps working
    as recipients=all by default."""
    data = request.get_json(force=True, silent=True) or {}
    if isinstance(data.get("notices"), list):
        for n in data["notices"]:
            if not isinstance(n, dict) or not isinstance(n.get("text", ""), str):
                return jsonify({"ok": False, "error": "text must be text"}), 400
            if len((n.get("text") or "").strip()) > 500:
                return jsonify({"ok": False, "error": "notice too long"}), 400
        saved = admin_notices_set(data["notices"])
        return jsonify({"ok": True, "notices": saved,
                        "notice": saved[0] if saved else {"text": ""}})
    text = data.get("text")
    if not isinstance(text, str):
        return jsonify({"ok": False, "error": "text must be text"}), 400
    if len(text.strip()) > 500:
        return jsonify({"ok": False, "error": "notice too long"}), 400
    recipients = data.get("recipients", "all")
    if (recipients is not None and recipients != "all"
            and not isinstance(recipients, list)):
        return jsonify({"ok": False,
                        "error": "recipients must be 'all' or a list"}), 400
    saved = admin_notices_set(
        [{"text": text, "recipients": recipients}] if text.strip() else [])
    return jsonify({"ok": True, "notices": saved,
                    "notice": saved[0] if saved else {"text": ""}})


@app.route("/api/notices")
@key_api_auth
def api_notices():
    """v6.2.26 (W5, item 18): every notice the CALLER may see — the
    admin notice (when addressed to them) plus reseller notices
    addressed to them. Server-enforced from the session: a caller
    only ever receives notices they wrote, or that list them."""
    me = current_user()
    return jsonify({"ok": True,
                    "notices": visible_notices_for(me["username"])})


@app.route("/api/me/notice", methods=["PUT"])
@login_required
def api_my_notice_put():
    """v6.2.26 (W5, item 18): the caller saves their OWN notice.
    {text, recipients: "all" | [usernames]} — empty text clears it.
    Max 500 characters. Recipients are validated server-side
    against the caller's can_message contacts; nobody else's notice
    can be touched (the username always comes from the session)."""
    me = current_user()
    data = request.get_json(force=True, silent=True) or {}
    text = data.get("text")
    if not isinstance(text, str):
        return jsonify({"ok": False, "error": "text must be text"}), 400
    if len(text.strip()) > 500:
        return jsonify({"ok": False, "error": "notice too long"}), 400
    recipients = data.get("recipients", "all")
    if (recipients is not None and recipients != "all"
            and not isinstance(recipients, list)):
        return jsonify({"ok": False,
                        "error": "recipients must be 'all' or a list"}), 400
    return jsonify({"ok": True,
                    "notice": notice_set_for(
                        me["username"], text, me["username"], recipients)})


@app.route("/api/messages/unread")
@login_required
def api_messages_unread():
    """Unread total for the badge. v6.2.86: also the LATEST
    unread message's sender (display name) + thread key, for the
    dashboard-top message bar ("✉ WWW က စာအသစ် ပို့ထားတယ်") —
    same visibility as the count (admin: every thread, reseller:
    own threads), same hidden-for-me exclusion as _thread_unread.
    latest_* are null when nothing is unread."""
    me = current_user()
    db = get_db()
    keys = [r[0] for r in db.execute(
        "SELECT DISTINCT thread_key FROM panel_messages").fetchall()]
    total = 0
    latest = None  # (message_id, sender, thread_key)
    for k in keys:
        if len(k.split("|")) != 2:
            continue  # v6.2.16: same malformed-key guard as threads
        if me["role"] == "admin" or me["username"] in k.split("|"):
            n = _thread_unread(db, k, me["username"])
            total += n
            if n:
                row = db.execute(
                    "SELECT last_read_id FROM message_reads "
                    "WHERE thread_key=? AND username=?",
                    (k, me["username"])).fetchone()
                last = row["last_read_id"] if row else 0
                m = db.execute(
                    "SELECT id, sender FROM panel_messages "
                    "WHERE thread_key=? AND id>? AND sender<>? "
                    "AND id NOT IN (SELECT message_id FROM "
                    "message_hidden WHERE thread_key=? AND "
                    "username=?) ORDER BY id DESC LIMIT 1",
                    (k, last, me["username"], k,
                     me["username"])).fetchone()
                if m and (latest is None or m["id"] > latest[0]):
                    latest = (m["id"], m["sender"], k)
    return jsonify({
        "ok": True, "unread": total,
        "latest_sender": (_display_of(latest[1])
                          if latest else None),
        "latest_thread_key": latest[2] if latest else None})


@app.route("/api/messages/peers")
@login_required
def api_messages_peers():
    """v6.2.16 (item 5): users the caller may START a 1:1 thread with.
    Admin: every reseller. Reseller: KHP + their CHAT_GROUP peers
    (STH/X/MT see KHP only). can_message() is the only gate — the
    username always comes from the users table, never the request."""
    me = current_user()
    out = []
    for u in list_users():
        if u["username"] == me["username"]:
            continue
        if not can_message(me["username"], u["username"]):
            continue
        out.append({"username": u["username"],
                    "display_name": _display_of(u["username"]),
                    "role": u["role"],
                    # v6.2.17 (item 3): peer presence for the list.
                    "presence": peer_presence(get_db(), u["username"])})
    out.sort(key=lambda p: p["display_name"].lower())
    return jsonify({"ok": True, "peers": out})


@app.route("/api/messages/threads")
@login_required
def api_messages_threads():
    """Visible threads for the caller, newest message first. Admin:
    every thread (own + reseller-to-reseller, read access). Reseller:
    only threads they belong to. Each row carries the title, the
    last message preview, and the caller's unread count."""
    me = current_user()
    db = get_db()
    keys = [r[0] for r in db.execute(
        "SELECT DISTINCT thread_key FROM panel_messages").fetchall()]
    out = []
    for k in keys:
        parts = k.split("|")
        if len(parts) != 2:
            continue
        if me["role"] != "admin" and me["username"] not in parts:
            continue
        # v6.2.25 (item g): a thread I deleted-for-me stays out of
        # MY list (the other side still sees it). A new message
        # in the thread clears the hide (see api_messages_send).
        hid = db.execute(
            "SELECT 1 FROM thread_hidden "
            "WHERE thread_key=? AND username=?",
            (k, me["username"])).fetchone()
        if hid:
            continue
        pinned = db.execute(
            "SELECT 1 FROM thread_pins "
            "WHERE thread_key=? AND username=?",
            (k, me["username"])).fetchone() is not None
        # v6.2.24 (item 10): the last VISIBLE message for the
        # caller — a delete-for-me message is not the preview and
        # must not set last_at either.
        last = db.execute(
            "SELECT id, sender, body, created_at, attach_kind, "
            "attach_name, msg_kind "
            "FROM panel_messages "
            "WHERE thread_key=? "
            "AND id NOT IN (SELECT message_id FROM message_hidden "
            "WHERE thread_key=? AND username=?) "
            "ORDER BY id DESC LIMIT 1",
            (k, k, me["username"])).fetchone()
        if not last:
            continue
        if me["username"] in parts:
            peer = parts[1] if parts[0] == me["username"] else parts[0]
            title = _display_of(peer)
            writable = True
        else:
            # admin reading a reseller-to-reseller thread: read-only.
            title = "%s ↔ %s" % (_display_of(parts[0]),
                                 _display_of(parts[1]))
            writable = False
        out.append({"key": k, "title": title,
                    "last_body": _msg_preview(last["body"],
                                             last["attach_kind"],
                                             last["attach_name"]
                                             if "attach_name" in last.keys()
                                             else None,
                                             last["msg_kind"]
                                             if "msg_kind" in last.keys()
                                             else None),
                    "last_at": last["created_at"],
                    "last_sender": _display_of(last["sender"]),
                    "unread": _thread_unread(db, k, me["username"]),
                    "pinned": pinned,
                    "writable": writable})
    # v6.2.25 (item g): pinned threads stay on TOP of the list;
    # each group is newest-message-first, as before.
    out.sort(key=lambda t: (0 if t["pinned"] else 1, -t["last_at"]))
    return jsonify({"ok": True, "threads": out})


@app.route("/api/messages/thread/<path:key>")
@login_required
def api_messages_thread(key):
    """One thread's messages (oldest first). Resellers may only open
    their own threads; the admin may open any thread (read access).
    v6.2.17 (item 2): fetching does NOT mark the thread read — the
    30s background poll fetches this same route, and polling must
    never count as reading. Only an EXPLICIT open marks it read:
    pass ?read=1 (openMsgThread) or POST /api/messages/read.
    The response carries the peer's Seen clock (peer_last_read_at)
    and presence, so the client can render Seen + Online/Offline
    without a second call.
    v6.2.21 (item 8): fetching DOES stamp delivery — serving the
    thread to a participant advances THEIR delivered watermark to
    the newest message served, so the sender can show Delivered
    under their latest message once the peer's client fetched it.
    The stamp is per-user (the sender's own fetch never advances
    the peer's watermark), participants only (the admin reading a
    reseller-to-reseller thread stamps nothing), and only on this
    route — the threads-list fetch carries previews only and never
    stamps. The 30s/3s polls fetch this same route, so they stamp
    delivery too; Seen still needs the explicit open only."""
    me = current_user()
    key = _resolve_thread_key(key, me["username"])
    parts = key.split("|")
    if len(parts) != 2:
        return jsonify({"ok": False, "error": "bad thread"}), 400
    if me["role"] != "admin" and me["username"] not in parts:
        return jsonify({"ok": False, "error": "not your thread"}), 403
    db = get_db()
    _ensure_message_v6224(db)
    # v6.2.24 (item 10): messages hidden for the caller
    # (delete-for-me) are not served to them at all.
    rows = db.execute(
        "SELECT id, sender, body, created_at, attach_kind, attach_path, "
        "attach_name, reply_to_id, msg_kind "
        "FROM panel_messages "
        "WHERE thread_key=? "
        "AND id NOT IN (SELECT message_id FROM message_hidden "
        "WHERE thread_key=? AND username=?) "
        "ORDER BY id ASC LIMIT 500",
        (key, key, me["username"])).fetchall()
    reactions_by_id, reply_by_id = _msg_reactions_replies(
        db, rows, me["username"])
    # v6.2.24 (item 10): the thread's ONE pinned message, if any.
    pinned = None
    pin = db.execute(
        "SELECT message_id FROM message_pins WHERE thread_key=?",
        (key,)).fetchone()
    if pin:
        pr = db.execute(
            "SELECT id, sender, body FROM panel_messages WHERE id=?",
            (pin["message_id"],)).fetchone()
        if pr:
            pinned = {"id": pr["id"],
                      "sender_name": _display_of(pr["sender"]),
                      "body": (pr["body"] or "")[:100]}
    if request.args.get("read") == "1":
        _mark_thread_read(db, key, me["username"])
        db.commit()
    writable = me["username"] in parts
    peer = None
    peer_last_read_at = 0
    peer_last_delivered_id = 0
    peer_last_delivered_at = 0
    peer_presence_out = None
    peer_typing_out = False
    if writable:
        peer = parts[1] if parts[0] == me["username"] else parts[0]
        peer_last_read_at = _thread_seen(db, key, peer)
        peer_last_delivered_id = _peer_last_delivered_id(db, key, peer)
        peer_last_delivered_at = _peer_last_delivered_at(db, key, peer)
        peer_presence_out = peer_presence(db, peer)
        # v6.2.18 (item 7): is the peer typing right now (<5s stamp)?
        peer_typing_out = _peer_typing(db, key, peer)
        # v6.2.21 (item 8): this fetch served the thread to the
        # caller — stamp THEIR delivered watermark (see docstring).
        _mark_thread_delivered(db, key, me["username"])
        db.commit()
    return jsonify({"ok": True, "key": key, "writable": writable,
                    "peer": peer,
                    "peer_last_read_at": peer_last_read_at,
                    "peer_last_delivered_id": peer_last_delivered_id,
                    "peer_last_delivered_at": peer_last_delivered_at,
                    "peer_presence": peer_presence_out,
                    "peer_typing": peer_typing_out,
                    "pinned": pinned,
                    "messages": [_msg_row_json(r, me["username"],
                                               reactions_by_id,
                                               reply_by_id)
                                 for r in rows]})


@app.route("/api/messages/thread/<path:key>/search")
@login_required
def api_messages_thread_search(key):
    """v6.2.25 (item u): search old messages INSIDE one thread.
    ?q=<substring> — case-insensitive, matches the message body
    or an attachment filename. Same membership rule as the thread
    fetch (resellers only their own threads; admin any thread,
    read access). Only messages visible to the caller are
    matched (delete-for-me hides stay hidden). Oldest first,
    max 100. The client FILTERS the list to these matches —
    no inline highlight."""
    me = current_user()
    key = _resolve_thread_key(key, me["username"])
    parts = key.split("|")
    if len(parts) != 2:
        return jsonify({"ok": False, "error": "bad thread"}), 400
    if me["role"] != "admin" and me["username"] not in parts:
        return jsonify({"ok": False, "error": "not your thread"}), 403
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"ok": False, "error": "q needed"}), 400
    if len(q) > 200:
        return jsonify({"ok": False, "error": "q too long"}), 400
    db = get_db()
    _ensure_message_v6224(db)
    # LIKE wildcards in the query are literal text, never
    # patterns — escape \, % and _ before wrapping in %...%.
    esc_q = q.replace("\\", "\\\\").replace("%", "\\%").replace(
        "_", "\\_")
    like = "%" + esc_q + "%"
    rows = db.execute(
        "SELECT id, sender, body, created_at, attach_kind, attach_path, "
        "attach_name, reply_to_id, msg_kind "
        "FROM panel_messages "
        "WHERE thread_key=? "
        "AND (body LIKE ? ESCAPE '\\' COLLATE NOCASE "
        "OR attach_name LIKE ? ESCAPE '\\' COLLATE NOCASE) "
        "AND id NOT IN (SELECT message_id FROM message_hidden "
        "WHERE thread_key=? AND username=?) "
        "ORDER BY id ASC LIMIT 100",
        (key, like, like, key, me["username"])).fetchall()
    reactions_by_id, reply_by_id = _msg_reactions_replies(
        db, rows, me["username"])
    return jsonify({"ok": True, "key": key, "q": q,
                    "count": len(rows),
                    "messages": [_msg_row_json(r, me["username"],
                                               reactions_by_id,
                                               reply_by_id)
                                 for r in rows]})


@app.route("/api/messages/read", methods=["POST"])
@login_required
def api_messages_read():
    """v6.2.17 (item 2): EXPLICIT open — mark a thread read for the
    caller (unread count + Seen clock). Body: {key}. The background
    poll never calls this; only openMsgThread / openNewThread do,
    so Seen is only ever stamped when the peer actually opened the
    thread. The synthetic 'admin|KHP' key resolves to the real
    sorted key before anything is recorded."""
    me = current_user()
    data = request.get_json(force=True, silent=True) or {}
    key = _resolve_thread_key((data.get("key") or "").strip(),
                              me["username"])
    parts = key.split("|")
    if len(parts) != 2:
        return jsonify({"ok": False, "error": "bad thread"}), 400
    if me["role"] != "admin" and me["username"] not in parts:
        return jsonify({"ok": False, "error": "not your thread"}), 403
    db = get_db()
    _mark_thread_read(db, key, me["username"])
    db.commit()
    return jsonify({"ok": True, "key": key})


@app.route("/api/messages/send", methods=["POST"])
@login_required
def api_messages_send():
    """Send one message. Body: {peer, body}. The thread is derived
    from sender + peer — a reseller cannot address a thread they do
    not belong to, and cannot open a thread with someone outside the
    allowed pairs (admin <-> anyone; SBH/WWW/Dolly among themselves).
    The admin cannot write in a reseller-to-reseller thread (he is
    not a participant there — read-only)."""
    me = current_user()
    data = request.get_json(force=True, silent=True) or {}
    peer = (data.get("peer") or "").strip()
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"ok": False, "error": "message needed"}), 400
    if len(body) > 2000:
        return jsonify({"ok": False,
                        "error": "message too long"}), 400
    if peer != "admin" and not get_user(peer):
        return jsonify({"ok": False, "error": "unknown user"}), 400
    if not can_message(me["username"], peer):
        return jsonify({"ok": False,
                        "error": "cannot message this user"}), 403
    key = thread_key_for(me["username"], peer)
    db = get_db()
    _ensure_message_v6224(db)
    # v6.2.24 (item 10): an optional reply quote — the quoted
    # message must exist IN THIS thread, else 400 (no quoting
    # across threads, no quoting a deleted message).
    reply_to = data.get("reply_to")
    reply_to_id = None
    if reply_to is not None:
        try:
            reply_to_id = int(reply_to)
        except (TypeError, ValueError):
            return jsonify({"ok": False,
                            "error": "bad reply_to"}), 400
        tgt = db.execute(
            "SELECT id FROM panel_messages WHERE id=? AND thread_key=?",
            (reply_to_id, key)).fetchone()
        if not tgt:
            return jsonify({"ok": False,
                            "error": "reply target not in this thread"}), 400
    cur = db.execute(
        "INSERT INTO panel_messages(thread_key, sender, recipient, "
        "body, created_at, is_read, reply_to_id, msg_kind) "
        "VALUES(?, ?, ?, ?, ?, 0, ?, 'text')",
        (key, me["username"], peer, body, int(time.time()), reply_to_id))
    # v6.2.25 (item g): a new message restores a thread deleted
    # for me — for the sender AND the recipient — so a hidden
    # chat reappears when either side writes in it again.
    db.execute("DELETE FROM thread_hidden WHERE thread_key=?", (key,))
    # v6.2.21 (item 10): sending in a thread proves you read it —
    # stamp the thread read here, before commit, or the sender's
    # own unread badge keeps counting every message sent before
    # their last reply (STH: 17 shown, 8 correct).
    _mark_thread_read(db, key, me["username"])
    # v6.2.18 (item 7): sending ends my typing — clear the stamp.
    _clear_typing(db, key, me["username"])
    db.commit()
    return jsonify({"ok": True, "id": cur.lastrowid, "key": key})


def _msg_action_row(db, mid, me):
    """Fetch a panel_messages row for a react/pin/delete action,
    enforcing the same membership rule as the thread fetch. Returns
    (row, None) on success, or (None, (status, error)) — the admin
    is read-only in a reseller-to-reseller thread (he is not a
    participant there), so his react/pin/delete there is 403."""
    r = db.execute("SELECT * FROM panel_messages WHERE id=?",
                   (mid,)).fetchone()
    if not r:
        return None, (404, "not found")
    parts = r["thread_key"].split("|")
    if me["role"] != "admin" and me["username"] not in parts:
        return None, (403, "not your thread")
    if me["username"] not in parts:
        return None, (403, "read-only thread")
    return r, None


@app.route("/api/messages/<int:mid>/react", methods=["POST"])
@login_required
def api_messages_react(mid):
    """v6.2.24 (item 10): react to one message. Body: {emoji} —
    one of the six allowed emojis. The same emoji again toggles
    the reaction OFF; a different emoji replaces it. One reaction
    per user per message."""
    me = current_user()
    data = request.get_json(force=True, silent=True) or {}
    emoji = data.get("emoji")
    if emoji not in MSG_REACT_EMOJIS:
        return jsonify({"ok": False, "error": "bad emoji"}), 400
    db = get_db()
    _ensure_message_v6224(db)
    r, err = _msg_action_row(db, mid, me)
    if err:
        return jsonify({"ok": False, "error": err[1]}), err[0]
    cur = db.execute(
        "SELECT emoji FROM message_reactions "
        "WHERE message_id=? AND username=?",
        (mid, me["username"])).fetchone()
    if cur and cur["emoji"] == emoji:
        db.execute("DELETE FROM message_reactions "
                   "WHERE message_id=? AND username=?",
                   (mid, me["username"]))
        reacted = None
    else:
        db.execute(
            "INSERT INTO message_reactions(message_id, username, emoji) "
            "VALUES(?, ?, ?) ON CONFLICT(message_id, username) "
            "DO UPDATE SET emoji=excluded.emoji",
            (mid, me["username"], emoji))
        reacted = emoji
    db.commit()
    return jsonify({"ok": True, "id": mid, "reacted": reacted})


@app.route("/api/messages/<int:mid>/pin", methods=["POST"])
@login_required
def api_messages_pin(mid):
    """v6.2.24 (item 10): pin / unpin one message. Body:
    {pin: bool}. ONE pin per thread — pinning replaces whatever
    was pinned there before."""
    me = current_user()
    data = request.get_json(force=True, silent=True) or {}
    pin = data.get("pin")
    if not isinstance(pin, bool):
        return jsonify({"ok": False, "error": "pin must be bool"}), 400
    db = get_db()
    _ensure_message_v6224(db)
    r, err = _msg_action_row(db, mid, me)
    if err:
        return jsonify({"ok": False, "error": err[1]}), err[0]
    key = r["thread_key"]
    if pin:
        db.execute("DELETE FROM message_pins WHERE thread_key=?",
                   (key,))
        db.execute(
            "INSERT INTO message_pins(thread_key, message_id, "
            "pinned_by, pinned_at) VALUES(?, ?, ?, ?)",
            (key, mid, me["username"], int(time.time())))
    else:
        db.execute("DELETE FROM message_pins "
                   "WHERE thread_key=? AND message_id=?", (key, mid))
    db.commit()
    return jsonify({"ok": True, "id": mid, "pinned": pin})


@app.route("/api/messages/<int:mid>/delete", methods=["POST"])
@login_required
def api_messages_delete(mid):
    """v6.2.24 (item 10): delete one message. Body:
    {scope: 'me' | 'everyone'}. 'me' hides it for the caller only
    (idempotent). 'everyone' is SENDER ONLY — it deletes the row
    for both sides, its attachment file from disk, and its
    reactions / pins / hidden rows."""
    me = current_user()
    data = request.get_json(force=True, silent=True) or {}
    scope = data.get("scope")
    if scope not in ("me", "everyone"):
        return jsonify({"ok": False, "error": "bad scope"}), 400
    db = get_db()
    _ensure_message_v6224(db)
    r, err = _msg_action_row(db, mid, me)
    if err:
        return jsonify({"ok": False, "error": err[1]}), err[0]
    if scope == "me":
        db.execute(
            "INSERT OR IGNORE INTO message_hidden(thread_key, "
            "message_id, username) VALUES(?, ?, ?)",
            (r["thread_key"], mid, me["username"]))
        db.commit()
        return jsonify({"ok": True, "id": mid, "scope": "me"})
    if r["sender"] != me["username"]:
        return jsonify({"ok": False,
                        "error": "only the sender can delete for "
                                 "everyone"}), 403
    attach_path = r["attach_path"] if "attach_path" in r.keys() else None
    if attach_path and "/" not in attach_path \
            and "\\" not in attach_path:
        try:
            os.remove(os.path.join(MSG_UPLOAD_DIR, attach_path))
        except OSError:
            pass
    db.execute("DELETE FROM message_reactions WHERE message_id=?",
               (mid,))
    db.execute("DELETE FROM message_pins WHERE message_id=?", (mid,))
    db.execute("DELETE FROM message_hidden WHERE message_id=?", (mid,))
    db.execute("DELETE FROM panel_messages WHERE id=?", (mid,))
    db.commit()
    return jsonify({"ok": True, "id": mid, "scope": "everyone"})


def _thread_visible_key(key, me):
    """v6.2.25 (item g): resolve + visibility-check a thread key
    for the pin / hide endpoints. The admin sees every thread;
    a reseller only threads they belong to (read-only r2r
    threads are visible to the admin, so he may pin/hide them
    in HIS list). Returns (key, None) or (None, (status, err))."""
    key = _resolve_thread_key(key, me["username"])
    parts = key.split("|")
    if len(parts) != 2:
        return None, (400, "bad thread")
    if me["role"] != "admin" and me["username"] not in parts:
        return None, (403, "not your thread")
    return key, None


@app.route("/api/messages/thread/pin", methods=["POST"])
@login_required
def api_messages_thread_pin():
    """v6.2.25 (item g): pin / unpin a whole CONVERSATION for the
    caller. Body: {key, pin: bool}. Per-user (thread_pins) — the
    other side's list is untouched, and this is NOT the message
    pin (/api/messages/<id>/pin). A pinned thread sorts to the
    top of the caller's chat list."""
    me = current_user()
    data = request.get_json(force=True, silent=True) or {}
    pin = data.get("pin")
    if not isinstance(pin, bool):
        return jsonify({"ok": False, "error": "pin must be bool"}), 400
    key, err = _thread_visible_key((data.get("key") or "").strip(),
                                   me)
    if err:
        return jsonify({"ok": False, "error": err[1]}), err[0]
    db = get_db()
    _ensure_message_v6224(db)
    if pin:
        db.execute(
            "INSERT INTO thread_pins(thread_key, username, pinned_at) "
            "VALUES(?, ?, ?) "
            "ON CONFLICT(thread_key, username) DO UPDATE SET "
            "pinned_at=excluded.pinned_at",
            (key, me["username"], int(time.time())))
    else:
        db.execute("DELETE FROM thread_pins "
                   "WHERE thread_key=? AND username=?",
                   (key, me["username"]))
    db.commit()
    return jsonify({"ok": True, "key": key, "pinned": pin})


@app.route("/api/messages/thread/hide", methods=["POST"])
@login_required
def api_messages_thread_hide():
    """v6.2.25 (item g): delete a conversation FOR ME ONLY.
    Body: {key}. The thread leaves the caller's chat list (and
    drops its pin); the other side keeps it, and the messages
    themselves are NOT deleted. A new message in the thread
    restores it for both sides (see api_messages_send). NO
    delete-for-everyone in this version."""
    me = current_user()
    data = request.get_json(force=True, silent=True) or {}
    key, err = _thread_visible_key((data.get("key") or "").strip(),
                                   me)
    if err:
        return jsonify({"ok": False, "error": err[1]}), err[0]
    db = get_db()
    _ensure_message_v6224(db)
    db.execute(
        "INSERT OR IGNORE INTO thread_hidden(thread_key, username) "
        "VALUES(?, ?)", (key, me["username"]))
    db.execute("DELETE FROM thread_pins "
               "WHERE thread_key=? AND username=?",
               (key, me["username"]))
    db.commit()
    return jsonify({"ok": True, "key": key, "hidden": True})


@app.route("/api/messages/typing", methods=["POST"])
@login_required
def api_messages_typing():
    """v6.2.18 (item 7): 'I am typing in this thread'. Body: {key}.
    Stamps thread_typing (throttled server-side to 1 ping / 2s);
    the peer reads it on the thread poll (peer_typing in the thread
    fetch) and the stamp expires after 5s, so a stopped typist
    disappears on its own. Same membership rule as the thread
    fetch — a reseller cannot type in a thread they do not belong
    to (403), and the admin cannot type in a reseller-to-reseller
    thread (he is not a participant)."""
    me = current_user()
    data = request.get_json(force=True, silent=True) or {}
    key = _resolve_thread_key((data.get("key") or "").strip(),
                              me["username"])
    parts = key.split("|")
    if len(parts) != 2:
        return jsonify({"ok": False, "error": "bad thread"}), 400
    if me["role"] != "admin" and me["username"] not in parts:
        return jsonify({"ok": False, "error": "not your thread"}), 403
    if me["username"] not in parts:
        return jsonify({"ok": False, "error": "not your thread"}), 403
    db = get_db()
    _stamp_typing(db, key, me["username"])
    db.commit()
    return jsonify({"ok": True, "key": key})


@app.route("/api/messages/upload", methods=["POST"])
@login_required
def api_messages_upload():
    """v6.2.16 (item 6): send a photo/video with an optional caption.
    v6.2.20 (item g): audio notes + generic files too (the composer's
    + menu). Multipart form: peer, caption (optional), file
    (required). Same can_message() pairs as text; the file is sniffed
    by magic bytes (never the extension), size-capped per kind, and
    stored under a random name — the caller's filename is kept only
    as a display label, never used as a path. A file no sniff
    recognises rides as kind "file" with its sanitised original
    extension (for the served MIME only)."""
    me = current_user()
    peer = (request.form.get("peer") or "").strip()
    caption = (request.form.get("caption") or "").strip()
    if len(caption) > 2000:
        return jsonify({"ok": False,
                        "error": "caption too long"}), 400
    if peer != "admin" and not get_user(peer):
        return jsonify({"ok": False, "error": "unknown user"}), 400
    if not can_message(me["username"], peer):
        return jsonify({"ok": False,
                        "error": "cannot message this user"}), 403
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify({"ok": False, "error": "no file"}), 400
    # v6.2.21 (item 5): 2048 bytes, not 16 — the EBML codec
    # strings (A_OPUS / V_VP9) that tell a voice note apart from
    # a WebM video sit past the 16-byte magic.
    head = f.read(2048)
    sniffed = _sniff_media(head)
    if sniffed is None:
        # v6.2.20 (item g): generic file — no magic bytes match, so
        # the kind is "file" and only the sanitised extension rides
        # along (MIME only; the stored name stays random).
        kind, ext = "file", _sniff_file_ext(f.filename)
        cap = MSG_FILE_MAX
    else:
        kind, ext = sniffed
        cap = (MSG_PHOTO_MAX if kind == "photo" else
               MSG_VIDEO_MAX if kind == "video" else MSG_AUDIO_MAX)
    os.makedirs(MSG_UPLOAD_DIR, exist_ok=True)
    name = secrets.token_hex(16) + "." + ext
    path = os.path.join(MSG_UPLOAD_DIR, name)
    total = 0
    try:
        with open(path, "wb") as out:
            out.write(head)
            total += len(head)
            # v6.2.21 (item 5): the head is 2048 bytes now, so a
            # small file can fit in it entirely — the cap must be
            # checked here too, not only after the next chunk
            # (otherwise a file just over a shrunk cap would slip
            # through with no chunk left to read).
            if total > cap:
                raise ValueError("file too large")
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    raise ValueError("file too large")
                out.write(chunk)
    except ValueError:
        try:
            os.remove(path)
        except OSError:
            pass
        return jsonify({"ok": False, "error": "file too large"}), 413
    except Exception:  # noqa: BLE001
        try:
            os.remove(path)
        except OSError:
            pass
        return jsonify({"ok": False, "error": "upload failed"}), 500
    label = os.path.basename(f.filename or "")[:100]
    key = thread_key_for(me["username"], peer)
    db = get_db()
    cur = db.execute(
        "INSERT INTO panel_messages(thread_key, sender, recipient, "
        "body, created_at, is_read, attach_kind, attach_path, "
        "attach_name) VALUES(?, ?, ?, ?, ?, 0, ?, ?, ?)",
        (key, me["username"], peer, caption, int(time.time()),
         kind, name, label))
    # v6.2.25 (item g): same as text send — a new message restores
    # a thread deleted for me (see api_messages_send).
    db.execute("DELETE FROM thread_hidden WHERE thread_key=?", (key,))
    # v6.2.21 (item 10): same as text send — sending proves you
    # read the thread (see api_messages_send).
    _mark_thread_read(db, key, me["username"])
    # v6.2.18 (item 7): sending ends my typing — clear the stamp.
    _clear_typing(db, key, me["username"])
    db.commit()
    return jsonify({"ok": True, "id": cur.lastrowid, "key": key,
                    "attach_url": "/api/messages/file/%d" % cur.lastrowid})


@app.route("/api/messages/file/<int:mid>")
@login_required
def api_messages_file(mid):
    """v6.2.16 (item 6): serve one attachment inline. Login required;
    the caller must belong to the thread (or be the admin). The stored
    path is a bare random filename we wrote — any separator in it is
    rejected, so no traversal is possible. Never a public static path."""
    me = current_user()
    db = get_db()
    r = db.execute(
        "SELECT id, thread_key, attach_kind, attach_path, attach_name "
        "FROM panel_messages WHERE id=?", (mid,)).fetchone()
    if not r or not r["attach_path"]:
        return jsonify({"ok": False, "error": "not found"}), 404
    parts = r["thread_key"].split("|")
    if me["role"] != "admin" and me["username"] not in parts:
        return jsonify({"ok": False, "error": "not your file"}), 403
    if "/" in r["attach_path"] or "\\" in r["attach_path"]:
        return jsonify({"ok": False, "error": "not found"}), 404
    path = os.path.join(MSG_UPLOAD_DIR, r["attach_path"])
    if not os.path.isfile(path):
        return jsonify({"ok": False, "error": "file gone"}), 404
    ext = os.path.splitext(r["attach_path"])[1].lstrip(".").lower()
    mtype = _MSG_MIME.get((r["attach_kind"], ext))
    if mtype is None and r["attach_kind"] == "file":
        # v6.2.20 (item g): generic file — the stored extension is
        # sanitised at upload, so guessing the MIME from it is safe.
        import mimetypes
        mtype = mimetypes.guess_type(path)[0] or \
            "application/octet-stream"
    if mtype is None:
        mtype = "application/octet-stream"
    resp = send_file(path, mimetype=mtype, as_attachment=False,
                     download_name=r["attach_name"] or "file")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


# ---------------------------------------------------------------- v6.2.22 (W1): in-panel voice calls
# WebRTC voice calls like FB Messenger — NOT SIM/dialer calls. The
# panel stores NO phone numbers anywhere (users has username /
# pw_hash / display_name / presets only); a call is always between
# two panel usernames. Signalling is REST polling (same 3s pattern
# as the message-thread poll): the caller POSTs an SDP offer, the
# callee answers, both sides exchange ICE candidates through
# call_signals, and the poll carries state changes (accepted /
# declined / ended). WebRTC itself is peer-to-peer with the public
# Google STUN server only — there is NO TURN server, so a call
# between two symmetric-NAT peers may fail to connect; the common
# case (reseller on mobile data <-> admin) should work.
# Permission gate: a user may call ONLY a peer they can message —
# can_message() (admin <-> any reseller; resellers only inside
# CHAT_GROUP). The server enforces it on start AND on every
# per-call action (only caller/callee may touch a call) — the
# client is never trusted. No call history beyond the call record
# itself; no recording; signals are plain SDP/ICE JSON, capped at
# 64KB each. Stale calls self-heal: ringing older than 60s, or an
# accepted call with no poll heartbeat for 180s, reads as ended.
CALL_RING_SECS = 60
CALL_ALIVE_SECS = 180
CALL_SIGNAL_MAX_BYTES = 65536
CALL_SIGNAL_KINDS = ("offer", "answer", "ice", "end")


def _ensure_call_tables(db):
    """CREATE the call tables on old DBs (same self-heal shape as
    _mark_thread_delivered's message_delivered create)."""
    db.execute("""CREATE TABLE IF NOT EXISTS panel_calls (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      caller TEXT NOT NULL,
                      callee TEXT NOT NULL,
                      state TEXT NOT NULL DEFAULT 'ringing',
                      created_at INTEGER NOT NULL,
                      updated_at INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS call_signals (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      call_id INTEGER NOT NULL,
                      sender TEXT NOT NULL,
                      kind TEXT NOT NULL,
                      payload TEXT NOT NULL DEFAULT '{}',
                      created_at INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_call_signals_call "
               "ON call_signals(call_id, id)")


def _call_dict(row):
    return {"id": row["id"], "caller": row["caller"],
            "callee": row["callee"], "state": row["state"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"]}


def _record_missed_call(db, call_row, now=None):
    """v6.2.24 (item 11): one 'Missed voice call' row in the shared
    thread, so BOTH sides see it (the callee gets an unread bump,
    like Messenger). The row is a normal panel_messages row with
    msg_kind='missed_call' — callers must ensure exactly one insert
    per call (every transition below fires only from 'ringing')."""
    _ensure_message_v6224(db)
    now = int(now if now is not None else time.time())
    db.execute(
        "INSERT INTO panel_messages(thread_key, sender, recipient, "
        "body, created_at, is_read, msg_kind) "
        "VALUES(?, ?, ?, 'Missed voice call', ?, 0, 'missed_call')",
        (thread_key_for(call_row["caller"], call_row["callee"]),
         call_row["caller"], call_row["callee"], now))


def _call_cleanup(db, now=None):
    """End stale calls: ringing unanswered for >60s (missed call),
    or an accepted call whose heartbeat stopped >180s ago (a
    browser that closed mid-call). Runs on start + poll."""
    now = int(now if now is not None else time.time())
    # v6.2.24 (item 11): SELECT the stale ringing calls BEFORE the
    # UPDATE — each one leaves exactly one missed-call row in the
    # thread (a second cleanup finds no ringing rows, so no dup).
    stale = db.execute(
        "SELECT * FROM panel_calls WHERE state='ringing' "
        "AND created_at<?", (now - CALL_RING_SECS,)).fetchall()
    for r in stale:
        _record_missed_call(db, r, now)
    db.execute("UPDATE panel_calls SET state='ended', updated_at=? "
               "WHERE state='ringing' AND created_at<?",
               (now, now - CALL_RING_SECS))
    db.execute("UPDATE panel_calls SET state='ended', updated_at=? "
               "WHERE state='accepted' AND updated_at<?",
               (now, now - CALL_ALIVE_SECS))


def _my_active_call(db, username):
    """The caller's one live call (ringing or accepted), if any."""
    return db.execute(
        "SELECT * FROM panel_calls WHERE state IN ('ringing', 'accepted') "
        "AND (caller=? OR callee=?) ORDER BY id DESC LIMIT 1",
        (username, username)).fetchone()


@app.route("/api/calls/start", methods=["POST"])
@login_required
def api_calls_start():
    """Ring a peer. Body: {peer}. One live call per user — a second
    start while ringing/in a call is 409, and so is calling a peer
    who is already in a call. The can_message() gate is the same
    rule as /api/messages/peers."""
    me = current_user()
    data = request.get_json(force=True, silent=True) or {}
    peer = (data.get("peer") or "").strip()
    if not peer:
        return jsonify({"ok": False, "error": "peer needed"}), 400
    if peer == me["username"]:
        return jsonify({"ok": False, "error": "cannot call yourself"}), 400
    if not get_user(peer):
        return jsonify({"ok": False, "error": "unknown peer"}), 400
    if not can_message(me["username"], peer):
        return jsonify({"ok": False,
                        "error": "cannot call this user"}), 403
    db = get_db()
    _ensure_call_tables(db)
    _call_cleanup(db)
    if _my_active_call(db, me["username"]):
        return jsonify({"ok": False, "error": "already in a call"}), 409
    if _my_active_call(db, peer):
        return jsonify({"ok": False, "error": "peer is busy"}), 409
    now = int(time.time())
    # v6.2.25 (item j): the callee is NOT online (a last_seen
    # exists but is older than PRESENCE_ONLINE_SECS) — NO call
    # row, NO missed-call row. The caller just sees "Not online".
    # Missed call stays ONLY for: rang 60s + no answer, or
    # Decline (those paths still record it). Presence unknown
    # (never seen — last_seen None) rings normally: fail-open,
    # never a false missed call.
    pres = peer_presence(db, peer, now)
    if pres["last_seen"] is not None and not pres["online"]:
        # _call_cleanup above may have ended a stale call — commit
        # that, but insert nothing for this call.
        db.commit()
        return jsonify({"ok": True, "not_online": True, "peer": peer})
    cur = db.execute(
        "INSERT INTO panel_calls(caller, callee, state, created_at, "
        "updated_at) VALUES(?, ?, 'ringing', ?, ?)",
        (me["username"], peer, now, now))
    db.commit()
    row = db.execute("SELECT * FROM panel_calls WHERE id=?",
                     (cur.lastrowid,)).fetchone()
    return jsonify({"ok": True, "call": _call_dict(row)})


@app.route("/api/calls/poll")
@login_required
def api_calls_poll():
    """One poll serves both sides: ?call_id=<id>&since=<last signal
    id>. Returns incoming ringing calls for me, the named call (if
    I am a party — its state, plus new signals since `since`), and
    nothing about anyone else's calls. Polling a live call IS the
    heartbeat: it refreshes updated_at, so a closed browser stops
    the clock and _call_cleanup ends the call. GET, like the thread
    poll — the client runs it every 3s while the dashboard is open,
    and with call_id while a call UI is open."""
    me = current_user()
    db = get_db()
    _ensure_call_tables(db)
    _call_cleanup(db)
    # The cleanup above mutates rows — commit it even when this poll
    # names no call (otherwise the teardown closes the connection
    # and the stale-call update rolls back: ringing would stick).
    db.commit()
    now = int(time.time())
    call_id = request.args.get("call_id", type=int)
    try:
        since = int(request.args.get("since") or 0)
    except ValueError:
        since = 0
    incoming = []
    for r in db.execute(
            "SELECT * FROM panel_calls WHERE callee=? AND state='ringing' "
            "ORDER BY id ASC", (me["username"],)).fetchall():
        d = _call_dict(r)
        d["caller_name"] = _display_of(r["caller"])
        incoming.append(d)
    call = None
    signals = []
    if call_id:
        row = db.execute("SELECT * FROM panel_calls WHERE id=?",
                         (call_id,)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "unknown call"}), 404
        if me["username"] not in (row["caller"], row["callee"]):
            return jsonify({"ok": False, "error": "not your call"}), 403
        if row["state"] in ("ringing", "accepted"):
            db.execute("UPDATE panel_calls SET updated_at=? WHERE id=?",
                       (now, call_id))
            db.commit()
            row = db.execute("SELECT * FROM panel_calls WHERE id=?",
                             (call_id,)).fetchone()
        call = _call_dict(row)
        call["peer"] = (row["callee"] if row["caller"] == me["username"]
                        else row["caller"])
        call["peer_name"] = _display_of(call["peer"])
        for s in db.execute(
                "SELECT * FROM call_signals WHERE call_id=? AND id>? "
                "AND sender<>? ORDER BY id ASC", (call_id, since,
                                                  me["username"])).fetchall():
            try:
                payload = json.loads(s["payload"])
            except ValueError:
                payload = {}
            signals.append({"id": s["id"], "sender": s["sender"],
                            "kind": s["kind"], "payload": payload})
    return jsonify({"ok": True, "incoming": incoming, "call": call,
                    "signals": signals})


@app.route("/api/calls/<int:call_id>/signal", methods=["POST"])
@login_required
def api_calls_signal(call_id):
    """Post one signalling message: {kind, payload}. kind offer
    (caller only) / answer (callee only — also flips ringing to
    accepted when the explicit accept has not) / ice (either party)
    / end (either party — ends the call). Payload must be a JSON
    object (SDP or ICE candidate), <= 64KB. Only a party may signal,
    and only while the call is ringing or accepted."""
    me = current_user()
    data = request.get_json(force=True, silent=True) or {}
    kind = data.get("kind")
    if kind not in CALL_SIGNAL_KINDS:
        return jsonify({"ok": False, "error": "bad signal kind"}), 400
    payload = data.get("payload")
    if not isinstance(payload, dict):
        return jsonify({"ok": False,
                        "error": "payload must be an object"}), 400
    raw = json.dumps(payload)
    if len(raw.encode()) > CALL_SIGNAL_MAX_BYTES:
        return jsonify({"ok": False, "error": "signal too large"}), 413
    db = get_db()
    _ensure_call_tables(db)
    row = db.execute("SELECT * FROM panel_calls WHERE id=?",
                     (call_id,)).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "unknown call"}), 404
    if me["username"] not in (row["caller"], row["callee"]):
        return jsonify({"ok": False, "error": "not your call"}), 403
    if row["state"] not in ("ringing", "accepted"):
        return jsonify({"ok": False, "error": "call is over"}), 409
    if kind == "offer" and me["username"] != row["caller"]:
        return jsonify({"ok": False,
                        "error": "only the caller offers"}), 403
    if kind == "answer" and me["username"] != row["callee"]:
        return jsonify({"ok": False,
                        "error": "only the callee answers"}), 403
    now = int(time.time())
    cur = db.execute(
        "INSERT INTO call_signals(call_id, sender, kind, payload, "
        "created_at) VALUES(?, ?, ?, ?, ?)",
        (call_id, me["username"], kind, raw, now))
    # v6.2.24 (item 11): an 'end' while the call was still ringing
    # (never accepted) is a missed call — one row, in the thread.
    prev_state = row["state"]
    if kind == "end":
        db.execute("UPDATE panel_calls SET state='ended', updated_at=? "
                   "WHERE id=?", (now, call_id))
        if prev_state == "ringing":
            _record_missed_call(db, row, now)
    elif kind == "answer":
        db.execute("UPDATE panel_calls SET state='accepted', updated_at=? "
                   "WHERE id=? AND state='ringing'", (now, call_id))
    db.commit()
    return jsonify({"ok": True, "signal_id": cur.lastrowid})


@app.route("/api/calls/<int:call_id>/accept", methods=["POST"])
@login_required
def api_calls_accept(call_id):
    """Callee only: ringing -> accepted. The caller's poll sees the
    state change and the in-call screen appears on both sides."""
    me = current_user()
    db = get_db()
    _ensure_call_tables(db)
    row = db.execute("SELECT * FROM panel_calls WHERE id=?",
                     (call_id,)).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "unknown call"}), 404
    if me["username"] != row["callee"]:
        return jsonify({"ok": False,
                        "error": "only the callee can accept"}), 403
    if row["state"] != "ringing":
        return jsonify({"ok": False,
                        "error": "call is not ringing"}), 409
    now = int(time.time())
    db.execute("UPDATE panel_calls SET state='accepted', updated_at=? "
               "WHERE id=?", (now, call_id))
    db.commit()
    row = db.execute("SELECT * FROM panel_calls WHERE id=?",
                     (call_id,)).fetchone()
    return jsonify({"ok": True, "call": _call_dict(row)})


@app.route("/api/calls/<int:call_id>/decline", methods=["POST"])
@login_required
def api_calls_decline(call_id):
    """Callee only: ringing -> declined. The caller's poll sees it
    and shows 'declined'."""
    me = current_user()
    db = get_db()
    _ensure_call_tables(db)
    row = db.execute("SELECT * FROM panel_calls WHERE id=?",
                     (call_id,)).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "unknown call"}), 404
    if me["username"] != row["callee"]:
        return jsonify({"ok": False,
                        "error": "only the callee can decline"}), 403
    if row["state"] != "ringing":
        return jsonify({"ok": False,
                        "error": "call is not ringing"}), 409
    now = int(time.time())
    db.execute("UPDATE panel_calls SET state='declined', updated_at=? "
               "WHERE id=?", (now, call_id))
    # v6.2.24 (item 11): a decline is a missed call — one row.
    _record_missed_call(db, row, now)
    db.commit()
    row = db.execute("SELECT * FROM panel_calls WHERE id=?",
                     (call_id,)).fetchone()
    return jsonify({"ok": True, "call": _call_dict(row)})


@app.route("/api/calls/<int:call_id>/end", methods=["POST"])
@login_required
def api_calls_end(call_id):
    """Either party: ringing/accepted -> ended. Ending twice (both
    sides hang up at once) is a no-op success — the second end
    reads the already-ended row and still returns ok."""
    me = current_user()
    db = get_db()
    _ensure_call_tables(db)
    row = db.execute("SELECT * FROM panel_calls WHERE id=?",
                     (call_id,)).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "unknown call"}), 404
    if me["username"] not in (row["caller"], row["callee"]):
        return jsonify({"ok": False, "error": "not your call"}), 403
    if row["state"] in ("ringing", "accepted"):
        # v6.2.24 (item 11): hanging up while it was still ringing
        # (never accepted) is a missed call — one row. Ending an
        # accepted call leaves no missed row.
        was_ringing = row["state"] == "ringing"
        db.execute("UPDATE panel_calls SET state='ended', updated_at=? "
                   "WHERE id=?", (int(time.time()), call_id))
        if was_ringing:
            _record_missed_call(db, row)
        db.commit()
        row = db.execute("SELECT * FROM panel_calls WHERE id=?",
                         (call_id,)).fetchone()
    return jsonify({"ok": True, "call": _call_dict(row)})


# ---------------------------------------------------------------- bulk server import (v6, Super Admin only)
@app.route("/api/servers/import", methods=["POST"])
@login_required
@require_admin
def api_import_servers():
    """Import many servers at once. Body: a JSON array (or
    {"servers": [...]}) of server objects — same fields as one server.
    Duplicates (same base_url + panel_path) are skipped, never
    overwritten. Returns {added, skipped, errors[]}. Passwords are
    NEVER echoed back."""
    data = request.get_json(force=True, silent=True) or {}
    items = data if isinstance(data, list) else data.get("servers")
    if not isinstance(items, list) or not items:
        return jsonify({"ok": False,
                        "error": "send a JSON array of servers"}), 400
    db = get_db()
    existing = {(r["base_url"].rstrip("/"), r["panel_path"])
                for r in db.execute("SELECT base_url, panel_path "
                                    "FROM servers")}
    added, skipped, errors = 0, 0, []
    seen = set()
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append({"index": i, "error": "not an object"})
            continue
        name = (item.get("name") or "").strip()
        stype = (item.get("type") or "").strip()
        base = (item.get("base_url") or "").strip().rstrip("/")
        path = (item.get("panel_path") or "").strip()
        host = (item.get("share_host") or "").strip()
        if not name or stype not in ("xui", "marzban") or not base or not host:
            errors.append({"index": i, "name": name or None,
                           "error": "name, type (xui/marzban), base_url "
                                    "and share_host are required"})
            continue
        key = (base, path)
        if key in existing or key in seen:
            skipped += 1
            continue
        owner = (item.get("owner") or "admin").strip()
        if owner != "admin" and not get_user(owner):
            errors.append({"index": i, "name": name,
                           "error": "owner is not a known user"})
            continue
        try:
            db.execute(
                """INSERT INTO servers (name, country, type, base_url,
                   panel_path, admin_user, admin_pw_enc, share_host,
                   share_port, is_free, is_sales, sort_order, created_at,
                   owner) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (name, (item.get("country") or "").strip(), stype, base,
                 path, (item.get("admin_user") or "kohein").strip(),
                 encrypt_pw(item.get("admin_pw") or ""),
                 host, int(item.get("share_port") or 1080),
                 1 if item.get("is_free") else 0,
                 1 if item.get("is_sales") else 0,
                 int(item.get("sort_order") or 0), int(time.time()), owner))
            seen.add(key)
            added += 1
        except Exception as exc:  # noqa: BLE001
            errors.append({"index": i, "name": name,
                           "error": str(exc)[:200]})
    db.commit()
    _audit("servers_imported", "Bulk import: %d added, %d skipped" % (added, skipped))
    return jsonify({"ok": True, "added": added, "skipped": skipped,
                    "errors": errors})


# ---------------------------------------------------------------- v6.2.0 backup & cleanup
# #4 (user picked 2026-11-28, ordered 2026-11-29): every night the
# panel backs itself up, then deletes keys expired >=10 days.
#
# How it runs: the VPS cron (install.sh) runs backup_cli.py at 03:00
# Myanmar time — create a backup, then (ONLY if the backup succeeded)
# run the cleanup. A separate daily job on Muse's side downloads the
# latest backup from /api/backup/download and uploads it to the user's
# Google Drive ("KHP Panel Backups", last 7 kept) — the panel VPS has
# no Google credentials, so the off-site copy is Muse's job.
#
# Restore (VPS dies): fresh VPS + install one-liner, then copy
# khp_panel.db + secret.key out of the latest Drive backup zip into
# /opt/khp-panel/ (same names, www-data owned) and restart the
# service. Servers, users, presets and the (Fernet-encrypted) panel
# passwords all come back, because secret.key decrypts them.
BACKUP_DIR = os.path.join(BASE_DIR, "backups")
BACKUP_KEEP = 7
BACKUP_NAME_RE = re.compile(r"^khp-panel-backup-\d{8}-\d{6}\.zip$")
CLEANUP_MIN_DAYS = 10  # v6.3.32: his order — Exp key auto-delete after 10 days
CLEANUP_BACKUP_MAX_AGE = 26 * 3600  # cleanup needs a good backup <26h old

# v6.2.25 (item p): in-panel update — the installer one-liner the
# Update button runs, detached, AFTER create_backup() succeeds.
# The installer ONLY replaces code (git pull + venv rebuild +
# service restart): the SQLite DB and secret.key are untracked
# (see .gitignore), so a pull never touches them — verified from
# install.sh, which deletes nothing but the .venv it rebuilds.
# REPO_URL is the same repo as the install one-liner in the SPEC.
PANEL_REPO_URL = os.environ.get(
    "KHP_PANEL_REPO_URL",
    "https://github.com/ahssoe93-wq/khp-panel.git")
PANEL_INSTALL_SH = os.environ.get(
    "KHP_PANEL_INSTALL_SH", "/opt/khp-panel/install.sh")
CADDYFILE_PATH = os.environ.get(
    "KHP_PANEL_CADDYFILE", "/etc/caddy/Caddyfile")
# Fallback when the live Caddyfile cannot be read: the three live
# domains (SPEC). The live file's first line is the DOMAIN list the
# installer wrote ("d1 d2 d3 {"), so parsing it keeps every domain
# the panel already serves.
PANEL_DOMAINS_FALLBACK = ["khp25-servers.cyou", "khp25.com",
                          "khp25-outline.com"]


def panel_update_domains(caddyfile=CADDYFILE_PATH):
    """Domains the panel currently serves, read from the first
    non-comment line of the live Caddyfile ("d1 d2 d3 {") — the
    update must pass ALL of them back to the installer, or the
    ones left out drop off HTTPS. Falls back to the three known
    domains when the file cannot be read or has no domains."""
    try:
        with open(caddyfile) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                line = line.rstrip("{").strip()
                domains = [p for p in line.split() if "." in p]
                if domains:
                    return domains
                return list(PANEL_DOMAINS_FALLBACK)
    except OSError:
        pass
    return list(PANEL_DOMAINS_FALLBACK)


def _backup_token():
    return meta_get("backup_token") or ""


def backup_auth(fn):
    """v6.2.0: backup endpoints accept a logged-in Super Admin session
    OR the backup token (Authorization: Bearer <token>). NOTE:
    current_user() defaults to admin with NO session, so the session
    branch must check session['logged_in'] explicitly — a bare
    current_user() check would let anyone in."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if session.get("logged_in") and \
                session.get("role") == "admin":
            return fn(*args, **kwargs)
        auth = (request.headers.get("Authorization") or "")
        token = auth[7:].strip() if auth.startswith("Bearer ") else ""
        want = _backup_token()
        if want and token and hmac.compare_digest(token, want):
            return fn(*args, **kwargs)
        return jsonify({"ok": False, "error": "admin only"}), 403
    return wrapper


def create_backup():
    """v6.2.0: snapshot the live DB (sqlite3 backup API — a consistent
    copy while the app runs) + secret.key + manifest into a zip in
    backups/, keep the last 7, record the result in meta. Returns a
    dict; on failure records the error in meta and returns ok False.
    The zip is a FULL restore: the DB holds servers/users/presets and
    the Fernet-encrypted panel passwords; secret.key decrypts them."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    now = time.time()
    stamp = datetime.fromtimestamp(now, MM).strftime("%Y%m%d-%H%M%S")
    name = "khp-panel-backup-%s.zip" % stamp
    tmp_db = os.path.join(BACKUP_DIR, ".tmp-%s.db" % stamp)
    path = os.path.join(BACKUP_DIR, name)
    try:
        src = sqlite3.connect(DB_PATH)
        dst = sqlite3.connect(tmp_db)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        db = get_db()
        servers = db.execute("SELECT COUNT(*) FROM servers").fetchone()[0]
        users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        with open(tmp_db, "rb") as f:
            db_sha = hashlib.sha256(f.read()).hexdigest()
        manifest = {"app": "KHP Panel", "version": APP_VERSION,
                    "created_at": int(now),
                    "created_at_mm": datetime.fromtimestamp(
                        now, MM).strftime("%Y-%m-%d %H:%M:%S"),
                    "servers": servers, "users": users,
                    "db_sha256": db_sha}
        # v6.2.16 (item 6): message photo/video attachments live on
        # disk next to the DB — include them when they are small
        # (<= 100MB total). Over that, the zip stays a DB-only restore
        # and the manifest says so (uploads must then be copied back
        # by hand).
        up_files, up_bytes = [], 0
        if os.path.isdir(MSG_UPLOAD_DIR):
            for fn in sorted(os.listdir(MSG_UPLOAD_DIR)):
                fp = os.path.join(MSG_UPLOAD_DIR, fn)
                if os.path.isfile(fp):
                    up_files.append(fn)
                    up_bytes += os.path.getsize(fp)
        manifest["uploads_included"] = up_bytes <= MSG_BACKUP_MAX
        manifest["uploads_files"] = len(up_files)
        manifest["uploads_bytes"] = up_bytes
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(tmp_db, "khp_panel.db")
            z.write(SECRET_KEY_PATH, "secret.key")
            z.writestr("manifest.json", json.dumps(manifest, indent=2))
            if manifest["uploads_included"]:
                for fn in up_files:
                    z.write(os.path.join(MSG_UPLOAD_DIR, fn),
                            "uploads/messages/" + fn)
        os.remove(tmp_db)
        keep = sorted(f for f in os.listdir(BACKUP_DIR)
                      if BACKUP_NAME_RE.match(f))
        for old in keep[:-BACKUP_KEEP]:
            try:
                os.remove(os.path.join(BACKUP_DIR, old))
            except OSError:
                pass
        meta_set("backup_last_at", str(int(now)))
        meta_set("backup_last_file", name)
        meta_set("backup_last_ok", "1")
        meta_set("backup_last_error", "")
        return {"ok": True, "file": name,
                "size": os.path.getsize(path),
                "servers": servers, "users": users,
                "created_at": int(now)}
    except Exception as exc:  # noqa: BLE001
        try:
            os.remove(tmp_db)
        except OSError:
            pass
        try:
            meta_set("backup_last_ok", "0")
            meta_set("backup_last_error", str(exc)[:200])
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "error": str(exc)[:300]}


def backup_status():
    """v6.2.0: last backup + last cleanup + local backup list + recent
    cleanup log, for the Settings page and the Drive-upload job."""
    db = get_db()
    last_at = meta_get("backup_last_at")
    local = []
    if os.path.isdir(BACKUP_DIR):
        for f in sorted((f for f in os.listdir(BACKUP_DIR)
                         if BACKUP_NAME_RE.match(f)), reverse=True):
            p = os.path.join(BACKUP_DIR, f)
            local.append({"file": f, "size": os.path.getsize(p),
                          "mtime": int(os.path.getmtime(p))})
    log = db.execute("SELECT * FROM cleanup_log "
                     "ORDER BY id DESC LIMIT 20").fetchall()
    return {
        "ok": True,
        "last_backup_at": int(last_at) if last_at else 0,
        "last_backup_file": meta_get("backup_last_file") or "",
        "last_backup_ok": meta_get("backup_last_ok") == "1",
        "last_backup_error": meta_get("backup_last_error") or "",
        "backups": local,
        "token": _backup_token(),
        "cleanup_running": meta_get("cleanup_running") == "1",
        "cleanup_last_at": int(meta_get("cleanup_last_at") or 0),
        "cleanup_last_checked": int(meta_get("cleanup_last_checked") or 0),
        "cleanup_last_deleted": int(meta_get("cleanup_last_deleted") or 0),
        "cleanup_last_failed": int(meta_get("cleanup_last_failed") or 0),
        "cleanup_last_error": meta_get("cleanup_last_error") or "",
        "cleanup_log": [dict(r) for r in log],
    }


def select_cleanup_candidates(clients, now=None):
    """v6.2.0 (pure — unit-tested): from one server's merged client
    list, the keys the nightly cleanup may delete: date-expired 10
    days ago or more. NEVER: active keys, keys with no expiry
    (unlimited), keys expired <10 days, or keys that only hit their
    GB limit while the expiry date is still in the future — only the
    DATE decides. Returns (candidates, stats)."""
    now = now or time.time()
    cutoff = now - CLEANUP_MIN_DAYS * 86400
    cands = []
    stats = {"active": 0, "no_expiry": 0, "expired_recent": 0,
             "gb_only": 0}
    for c in clients:
        exp = c.get("expiry") or 0
        if not exp:
            stats["no_expiry"] += 1
            continue
        if exp > now:
            if c.get("limit") and (c.get("used") or 0) >= c["limit"]:
                stats["gb_only"] += 1
            else:
                stats["active"] += 1
            continue
        if exp > cutoff:
            # expired within the last 10 days — kept. Exactly
            # 10 days ago (exp == cutoff) IS deleted (v6.3.32).
            stats["expired_recent"] += 1
            continue
        # exp <= cutoff: date-expired 10 days ago or more.
        cands.append(c)
    return cands, stats


def _all_servers_admin():
    """All servers, Super Admin scope (no per-user filter — the
    nightly job is an admin job). Mirrors get_server's decryption."""
    rows = get_db().execute(
        "SELECT * FROM servers ORDER BY sort_order, name").fetchall()
    out = []
    for row in rows:
        d = dict(row)
        d["admin_pw"] = decrypt_pw(d["admin_pw_enc"]) \
            if d["admin_pw_enc"] else ""
        out.append(d)
    return out


def _acquire_cleanup_lock():
    """Atomic across gunicorn workers: the UPDATE only succeeds when
    the flag is '0'. Returns True when this process owns the run."""
    db = get_db()
    db.execute("INSERT OR IGNORE INTO meta(key, value) "
               "VALUES('cleanup_running', '0')")
    cur = db.execute("UPDATE meta SET value='1' "
                     "WHERE key='cleanup_running' AND value='0'")
    db.commit()
    return cur.rowcount == 1


def _release_cleanup_lock():
    db = get_db()
    db.execute("UPDATE meta SET value='0' WHERE key='cleanup_running'")
    db.commit()


def run_cleanup(dry_run=False):
    """v6.2.0: scan ALL servers, delete keys date-expired >=10 days.
    Runs ONLY after a good backup <26h old (dry runs skip the gate —
    they delete nothing). Each deletion uses the SAME delete path as
    the UI (delete_merged_client / delete_user, which verify the key
    is gone) and is logged in cleanup_log. A down/unreachable server
    is SKIPPED — nothing is ever deleted from a server we could not
    read. Synchronous — the HTTP route runs it in a thread, the
    nightly CLI runs it inline. Returns a summary dict."""
    now = time.time()
    if not dry_run:
        last_at = meta_get("backup_last_at")
        last_ok = meta_get("backup_last_ok") == "1"
        if not (last_ok and last_at and
                now - int(last_at) < CLEANUP_BACKUP_MAX_AGE):
            return {"ok": False,
                    "error": "cleanup refused: no good backup in the "
                             "last 26 hours — run a backup first"}
    if not _acquire_cleanup_lock():
        return {"ok": False, "error": "cleanup already running"}
    try:
        servers = _all_servers_admin()
        run_at = int(now)

        def scan(full):
            try:
                return full, server_all_clients(full)
            except Exception:  # noqa: BLE001
                return full, None

        with ThreadPoolExecutor(max_workers=10) as pool:
            scans = list(pool.map(scan, servers))
        checked = deleted = failed = 0
        log_rows = []
        deleted_keys = []
        for full, clients in scans:
            if clients is None:
                continue  # server down — skipped, never deleted from
            checked += len(clients)
            cands, _stats = select_cleanup_candidates(clients, now)
            for c in cands:
                name = c["name"]
                exp = c.get("expiry") or 0
                if dry_run:
                    deleted_keys.append(
                        {"server": full["name"], "name": name,
                         "expiry": exp})
                    continue
                try:
                    client = make_client(full)
                    if full["type"] == "xui":
                        client.delete_merged_client(name)
                    else:
                        client.delete_user(name)
                    note_key_deleted(full["id"], name)
                    HEALTH_CACHE.pop(full["id"], None)
                    status, detail = "deleted", ""
                    deleted += 1
                    deleted_keys.append(
                        {"server": full["name"], "name": name,
                         "expiry": exp})
                except Exception as exc:  # noqa: BLE001
                    status, detail = "failed", str(exc)[:200]
                    failed += 1
                log_rows.append((run_at, full["id"], full["name"],
                                 name, exp, status, detail))
        if not dry_run:
            db = get_db()
            if log_rows:
                db.executemany(
                    "INSERT INTO cleanup_log(run_at, server_id, "
                    "server_name, key_name, expiry, status, detail) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?)", log_rows)
                db.commit()
            invalidate_overview()
            meta_set("cleanup_last_at", str(run_at))
            meta_set("cleanup_last_checked", str(checked))
            meta_set("cleanup_last_deleted", str(deleted))
            meta_set("cleanup_last_failed", str(failed))
            meta_set("cleanup_last_error", "")
        return {"ok": True, "dry_run": dry_run,
                "servers": len(servers), "checked": checked,
                "deleted": 0 if dry_run else deleted,
                "would_delete": len(deleted_keys) if dry_run else 0,
                "failed": failed, "deleted_keys": deleted_keys}
    except Exception as exc:  # noqa: BLE001
        if not dry_run:
            try:
                meta_set("cleanup_last_error", str(exc)[:200])
            except Exception:  # noqa: BLE001
                pass
        return {"ok": False, "error": str(exc)[:300]}
    finally:
        _release_cleanup_lock()


def _cleanup_thread():
    with app.app_context():
        run_cleanup(dry_run=False)


@app.route("/api/backup/status")
@backup_auth
def api_backup_status():
    return jsonify(backup_status())


@app.route("/api/backup/run", methods=["POST"])
@backup_auth
def api_backup_run():
    return jsonify(create_backup())


@app.route("/api/backup/download/<path:name>")
@backup_auth
def api_backup_download(name):
    # v6.2.0: the name must be exactly one of our backup files — no
    # separators, no traversal, no other file on the box.
    if not BACKUP_NAME_RE.match(name):
        abort(404)
    path = os.path.join(BACKUP_DIR, name)
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=name,
                     mimetype="application/zip")


@app.route("/api/backup/cleanup", methods=["POST"])
@backup_auth
def api_backup_cleanup():
    data = request.get_json(force=True, silent=True) or {}
    if data.get("dry_run"):
        # Preview only: scan + select, delete nothing (~one scan).
        return jsonify(run_cleanup(dry_run=True))
    if meta_get("cleanup_running") == "1":
        return jsonify({"ok": False,
                        "error": "cleanup already running"}), 409
    threading.Thread(target=_cleanup_thread, daemon=True).start()
    return jsonify({"ok": True, "started": True})


@app.route("/api/backup/regenerate-token", methods=["POST"])
@login_required
@require_admin
def api_backup_regenerate_token():
    # Session admin only (never token auth — a token must not rotate
    # itself out from under the nightly job by accident).
    token = secrets.token_hex(24)
    meta_set("backup_token", token)
    return jsonify({"ok": True, "token": token})


@app.route("/api/api-token")
@login_required
@require_admin
def api_api_token():
    # v6.2.62 (item 4): the current panel API token, for the
    # Settings page. Session admin ONLY — never token auth, and
    # never via the backup endpoints, so neither the backup token
    # nor the API token itself can read it back.
    return jsonify({"ok": True, "token": _api_token()})


@app.route("/api/api-token/regenerate", methods=["POST"])
@login_required
@require_admin
def api_api_token_regenerate():
    # v6.2.62 (item 4): rotate the panel API token. Session admin
    # only (never token auth — a token must not rotate itself out
    # from under the sales loop by accident). The old token stops
    # working at once; the new one is returned here and shown in
    # Settings — copy it to the headless job that uses it.
    token = secrets.token_urlsafe(32)
    meta_set("api_token", token)
    return jsonify({"ok": True, "token": token})


# ---------------------------------------------------------------- telegram bot (v6.2.74)
def _store_bot_active_counts(per_server_active):
    """v6.2.78: merge one overview scan's per-server active counts
    into meta bot_active_counts_v6278 ({counts: {server_id: n},
    checked_at: ts}). Only entries the scan proved (answered
    backends) are overwritten — a down backend keeps its last
    count. An empty map writes nothing."""
    if not per_server_active:
        return
    db = get_db()
    row = db.execute(
        "SELECT value FROM meta WHERE "
        "key='bot_active_counts_v6278'").fetchone()
    counts = {}
    if row:
        try:
            counts = dict(
                (json.loads(row[0] or "{}") or {}).get("counts")
                or {})
        except (TypeError, ValueError):
            counts = {}
    for sid, n in per_server_active.items():
        counts[str(sid)] = int(n)
    db.execute(
        "INSERT INTO meta(key, value) VALUES"
        "('bot_active_counts_v6278', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (json.dumps({"counts": counts,
                     "checked_at": int(time.time())}),))
    db.commit()


def _bot_active_counts():
    """(counts {server_id str: int}, checked_at or None) from the
    persisted overview merge — ({}, None) before any scan."""
    row = get_db().execute(
        "SELECT value FROM meta WHERE "
        "key='bot_active_counts_v6278'").fetchone()
    if not row:
        return {}, None
    try:
        data = json.loads(row[0] or "{}") or {}
        return (dict(data.get("counts") or {}),
                data.get("checked_at"))
    except (TypeError, ValueError):
        return {}, None


@app.route("/api/bot/servers")
@key_api_auth
def api_bot_servers():
    """v6.2.74: the server list for the Telegram Admin Bot, scoped
    to the acting user by list_servers() (all for admin, owner-only
    for a reseller). v6.2.79: online is a REAL bool from
    _health_for_servers() (one parallel check per backend,
    HEALTH_TTL-cached) — before this it read HEALTH_CACHE only,
    which is empty after a panel restart until the web dashboard
    calls /api/health, so the bot showed every server unknown.
    key_count is the panel-recorded
    panel_keys count for that server entry, NOT a live count and
    NOT active (it includes expired/disabled rows) — kept for
    compatibility only; the bot must not label it active.
    v6.2.78: active_key_count is the ACTIVE count (enabled + not
    expired + used < limit, the web definition) from the last
    overview scan that reached that backend, persisted in meta;
    null when no scan has proved it yet (never a fake 0).
    active_checked_at is that merge's timestamp (null likewise).
    A key mutation shows here after the next overview scan."""
    counts = {}
    for r in get_db().execute(
            "SELECT server_id, COUNT(*) AS c FROM panel_keys "
            "GROUP BY server_id").fetchall():
        counts[r["server_id"]] = r["c"]
    active_counts, active_checked_at = _bot_active_counts()
    visible = list_servers()
    health = _health_for_servers(
        [get_server(s["id"]) for s in visible])
    out = []
    for s in visible:
        out.append({"id": s["id"], "name": s["name"],
                    "country": s.get("country") or "",
                    "owner": s.get("owner") or "admin",
                    "owner_display": s.get("owner_display") or "",
                    "is_sales": bool(s.get("is_sales")),
                    "online": bool(
                        (health.get(s["id"]) or {}).get("online")),
                    "key_count": counts.get(s["id"], 0),
                    "active_key_count": active_counts.get(
                        str(s["id"])),
                    "active_checked_at": active_checked_at})
    return jsonify({"ok": True, "servers": out,
                    "panel_version": APP_VERSION,
                    "active_checked_at": active_checked_at})


@app.route("/api/bot/sales")
@key_api_auth
def api_bot_sales():
    """v6.2.78: one day's sales for the bot's sales screens,
    actor-scoped. GET /api/bot/sales?day=YYYY-MM-DD (default
    today, Yangon) ->
      {ok, day, mine: [item], mine_keys, mine_months,
       mine_amount_ks,
       resellers: [{owner, display, keys, months, amount_ks,
                    items: [item]}]}
      item = {name, key, months, server_id, server_name, country,
              price_ks, created_at, paid_date}
    name is the display name (date suffix stripped, as the web
    sold box shows); key is the full key name. price_ks is the
    web money rule per row (_price_for_row: actual price wins,
    else the owner's own per-protocol preset). Admin: mine is the
    admin's own list and resellers carries EVERY reseller user
    (zero-sale resellers included, khp77777 among them), ordered
    by display name. Reseller: mine is only their own list and
    resellers is [] — another owner's sales never leave here.
    DB-only, no backend scan (the _spouse_day_summary pattern):
    today reads sold_stage, a past day reads the frozen
    sold_ledger plus any not-yet-frozen sold_stage rows for that
    date (the midnight gap; ledger wins a duplicate). A native
    key sold today therefore appears after the next overview
    scan stages it — panel/bot-issued keys stage at once. Days
    before SOLD_HISTORY_START answer empty lists (the v6.2.32
    floor); a future day is 400."""
    u = current_user()
    today = today_mm_date()
    raw_day = (request.args.get("day") or "").strip()
    try:
        day = (datetime.strptime(raw_day, "%Y-%m-%d").date()
               if raw_day else today)
    except ValueError:
        return jsonify({"ok": False,
                        "error": "day must be YYYY-MM-DD"}), 400
    if day > today:
        return jsonify({"ok": False,
                        "error": "day is in the future"}), 400
    me = u["username"]
    display = {r["username"]: (r["display_name"] or r["username"])
               for r in get_db().execute(
                   "SELECT username, display_name FROM users"
                   ).fetchall()}
    reseller_users = []
    if u["role"] == "admin":
        reseller_users = [r["username"] for r in get_db().execute(
            "SELECT username FROM users WHERE role='reseller'"
            ).fetchall()]
    owners = [me] + [o for o in reseller_users if o != me]
    rows_by_owner = {o: [] for o in owners}
    if day >= SOLD_HISTORY_START:
        db = get_db()
        seen = set()
        tables = (("sold_stage",) if day == today
                  else ("sold_ledger", "sold_stage"))
        for table in tables:
            for r in db.execute(
                    "SELECT owner, server_id, name, months, "
                    "country, server_name, created_at, protocol, "
                    "gb, price_ks, paid_date FROM %s "
                    "WHERE sale_date=?" % table,
                    (day.isoformat(),)).fetchall():
                if r["owner"] not in rows_by_owner:
                    continue
                dedupe = (r["owner"], r["server_id"], r["name"])
                if dedupe in seen:
                    continue
                seen.add(dedupe)
                rows_by_owner[r["owner"]].append(dict(r))

    def _items(owner):
        presets = get_user_presets(owner)
        rows = sorted(rows_by_owner.get(owner, []),
                      key=lambda r: (-(r["created_at"] or 0),
                                     r["name"]))
        return [{"name": strip_key_date(r["name"]),
                 "key": r["name"],
                 "months": r["months"],
                 "server_id": r["server_id"],
                 "server_name": r["server_name"] or "",
                 "country": r["country"] or "",
                 "price_ks": _price_for_row(owner, r, presets),
                 "created_at": r["created_at"],
                 "paid_date": r["paid_date"] or None}
                for r in rows]

    mine = _items(me)
    resellers = []
    if u["role"] == "admin":
        for owner in sorted(reseller_users,
                            key=lambda o: display.get(o, o).lower()):
            items = _items(owner)
            resellers.append({
                "owner": owner,
                "display": display.get(owner, owner),
                "keys": len(items),
                "months": sum(i["months"] for i in items),
                "amount_ks": sum(i["price_ks"] for i in items),
                "items": items})
    return jsonify({
        "ok": True, "day": day.isoformat(), "mine": mine,
        "mine_keys": len(mine),
        "mine_months": sum(i["months"] for i in mine),
        "mine_amount_ks": sum(i["price_ks"] for i in mine),
        "resellers": resellers})


@app.route("/api/bot/mapping/propose", methods=["POST"])
@bot_token_auth
def api_bot_mapping_propose():
    """v6.2.74: a Telegram user asks to be linked — the /start flow.
    Body {telegram_id, telegram_username}. Creates a pending row
    when none exists for that id/username; never overwrites an
    active row; never creates duplicates (a lost race re-reads the
    row that won). A pending row that still lacks a telegram_id
    gets it backfilled from the request."""
    data = request.get_json(silent=True) or {}
    tid = _parse_telegram_id(data.get("telegram_id"))
    uname = (str(data.get("telegram_username") or "").strip()
             .lstrip("@").lower() or None)
    if not tid and not uname:
        return jsonify({"ok": False, "error":
                        "telegram_id or telegram_username "
                        "required"}), 400
    db = get_db()
    row = None
    if tid:
        row = db.execute("SELECT * FROM telegram_mapping WHERE "
                         "telegram_id=?", (tid,)).fetchone()
    if row is None and uname:
        row = db.execute("SELECT * FROM telegram_mapping WHERE "
                         "telegram_username=?", (uname,)).fetchone()
    if row is not None:
        if row["status"] == "active":
            return jsonify({"ok": True, "status": "active",
                            "panel_username": row["panel_username"]})
        if tid and not row["telegram_id"]:
            try:
                db.execute("UPDATE telegram_mapping SET telegram_id=?, "
                           "updated_at=? WHERE id=?",
                           (tid, int(time.time()), row["id"]))
                db.commit()
            except sqlite3.IntegrityError:
                db.rollback()
        return jsonify({"ok": True, "status": "pending",
                        "panel_username": row["panel_username"]})
    now = int(time.time())
    try:
        db.execute(
            "INSERT INTO telegram_mapping(telegram_id, "
            "telegram_username, panel_username, status, created_at, "
            "updated_at) VALUES(?, ?, NULL, 'pending', ?, ?)",
            (tid, uname, now, now))
        db.commit()
    except sqlite3.IntegrityError:
        # Lost a race with another propose — re-read the row that won.
        db.rollback()
        row = None
        if tid:
            row = db.execute("SELECT * FROM telegram_mapping WHERE "
                             "telegram_id=?", (tid,)).fetchone()
        if row is None and uname:
            row = db.execute("SELECT * FROM telegram_mapping WHERE "
                             "telegram_username=?", (uname,)).fetchone()
        if row is not None:
            return jsonify({"ok": True, "status": row["status"],
                            "panel_username": row["panel_username"]})
        return jsonify({"ok": False,
                        "error": "could not create proposal"}), 500
    return jsonify({"ok": True, "status": "pending",
                    "panel_username": None})


@app.route("/api/bot/mapping/status")
@bot_token_auth
def api_bot_mapping_status():
    """v6.2.74: is this Telegram user linked yet?
    ?telegram_id=<id> (or ?telegram_username=<name>). mapped is
    true only for an ACTIVE row with a panel user — a pending row
    is not mapped yet."""
    tid = _parse_telegram_id(request.args.get("telegram_id"))
    uname = (request.args.get("telegram_username") or "").strip() \
        .lstrip("@").lower() or None
    if not tid and not uname:
        return jsonify({"ok": False, "error":
                        "telegram_id or telegram_username "
                        "required"}), 400
    db = get_db()
    row = None
    if tid:
        row = db.execute("SELECT * FROM telegram_mapping WHERE "
                         "telegram_id=?", (tid,)).fetchone()
    if row is None and uname:
        row = db.execute("SELECT * FROM telegram_mapping WHERE "
                         "telegram_username=?", (uname,)).fetchone()
    if row is None:
        return jsonify({"ok": True, "mapped": False, "status": "none",
                        "panel_username": None})
    return jsonify({"ok": True,
                    "mapped": row["status"] == "active"
                    and bool(row["panel_username"]),
                    "status": row["status"],
                    "panel_username": row["panel_username"]})


@app.route("/api/settings/bot-token")
@login_required
@require_admin
def api_settings_bot_token():
    """v6.2.74: the current Telegram bot token, for the Settings
    page. Session admin ONLY — never token auth, so neither the
    panel API token nor the bot token itself can read it back."""
    return jsonify({"ok": True, "bot_token": _bot_token()})


@app.route("/api/settings/bot-token/regenerate", methods=["POST"])
@login_required
@require_admin
def api_settings_bot_token_regenerate():
    """v6.2.74: rotate the Telegram bot token. Session admin only
    (never token auth — a token must not rotate itself out from
    under the bot). The old token stops working at once; the new
    one is returned here and shown in Settings — copy it to the
    bot's .env."""
    token = secrets.token_urlsafe(32)
    meta_set("bot_token", token)
    return jsonify({"ok": True, "bot_token": token})


@app.route("/api/settings/telegram-mapping")
@login_required
@require_admin
def api_settings_telegram_mapping_list():
    """v6.2.74: every Telegram -> panel mapping row, for Settings.
    Session admin only."""
    rows = get_db().execute(
        "SELECT * FROM telegram_mapping ORDER BY id").fetchall()
    return jsonify({"ok": True,
                    "mapping": [_telegram_mapping_out(r) for r in rows]})


@app.route("/api/settings/telegram-mapping", methods=["POST"])
@login_required
@require_admin
def api_settings_telegram_mapping_create():
    """v6.2.74: create a mapping row. panel_username must be an
    existing panel user; telegram_username is stored lowercase;
    duplicates (same telegram_id or telegram_username) are a clear
    400. Session admin only."""
    data = request.get_json(silent=True) or {}
    panel_user = (data.get("panel_username") or "").strip()
    if not panel_user or not get_user(panel_user):
        return jsonify({"ok": False, "error":
                        "panel_username must be an existing panel "
                        "user"}), 400
    tid = _parse_telegram_id(data.get("telegram_id"))
    uname = (str(data.get("telegram_username") or "").strip()
             .lstrip("@").lower() or None)
    status = (data.get("status") or "active").strip().lower()
    if status not in ("active", "pending"):
        return jsonify({"ok": False, "error":
                        "status must be 'active' or 'pending'"}), 400
    if not tid and not uname:
        return jsonify({"ok": False, "error":
                        "telegram_id or telegram_username "
                        "required"}), 400
    db = get_db()
    if tid and db.execute("SELECT id FROM telegram_mapping WHERE "
                          "telegram_id=?", (tid,)).fetchone():
        return jsonify({"ok": False,
                        "error": "telegram_id is already mapped"}), 400
    if uname and db.execute("SELECT id FROM telegram_mapping WHERE "
                            "telegram_username=?",
                            (uname,)).fetchone():
        return jsonify({"ok": False, "error":
                        "telegram_username is already mapped"}), 400
    now = int(time.time())
    cur = db.execute(
        "INSERT INTO telegram_mapping(telegram_id, "
        "telegram_username, panel_username, status, created_at, "
        "updated_at) VALUES(?, ?, ?, ?, ?, ?)",
        (tid, uname, panel_user, status, now, now))
    db.commit()
    row = db.execute("SELECT * FROM telegram_mapping WHERE id=?",
                     (cur.lastrowid,)).fetchone()
    return jsonify({"ok": True, "row": _telegram_mapping_out(row)})


@app.route("/api/settings/telegram-mapping/<int:row_id>",
           methods=["PUT"])
@login_required
@require_admin
def api_settings_telegram_mapping_update(row_id):
    """v6.2.74: edit a mapping row (assign a panel user, set
    active/pending, fix an id/username). Only the fields sent are
    changed. An active row always needs a panel user. Session
    admin only."""
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM telegram_mapping WHERE id=?",
                     (row_id,)).fetchone()
    if not row:
        return jsonify({"ok": False,
                        "error": "mapping not found"}), 404
    tid = row["telegram_id"]
    uname = row["telegram_username"]
    panel_user = row["panel_username"]
    status = row["status"]
    if "telegram_id" in data:
        tid = _parse_telegram_id(data.get("telegram_id"))
    if "telegram_username" in data:
        uname = (str(data.get("telegram_username") or "").strip()
                 .lstrip("@").lower() or None)
    if "panel_username" in data:
        panel_user = (data.get("panel_username") or "").strip() or None
        if panel_user and not get_user(panel_user):
            return jsonify({"ok": False, "error":
                            "panel_username must be an existing "
                            "panel user"}), 400
    if "status" in data:
        status = (data.get("status") or "").strip().lower()
        if status not in ("active", "pending"):
            return jsonify({"ok": False, "error":
                            "status must be 'active' or "
                            "'pending'"}), 400
    if status == "active" and not panel_user:
        return jsonify({"ok": False, "error":
                        "an active mapping needs a panel user"}), 400
    if tid and db.execute("SELECT id FROM telegram_mapping WHERE "
                          "telegram_id=? AND id!=?",
                          (tid, row_id)).fetchone():
        return jsonify({"ok": False,
                        "error": "telegram_id is already mapped"}), 400
    if uname and db.execute("SELECT id FROM telegram_mapping WHERE "
                            "telegram_username=? AND id!=?",
                            (uname, row_id)).fetchone():
        return jsonify({"ok": False, "error":
                        "telegram_username is already mapped"}), 400
    db.execute("UPDATE telegram_mapping SET telegram_id=?, "
               "telegram_username=?, panel_username=?, status=?, "
               "updated_at=? WHERE id=?",
               (tid, uname, panel_user, status, int(time.time()),
                row_id))
    db.commit()
    row = db.execute("SELECT * FROM telegram_mapping WHERE id=?",
                     (row_id,)).fetchone()
    return jsonify({"ok": True, "row": _telegram_mapping_out(row)})


@app.route("/api/settings/telegram-mapping/<int:row_id>",
           methods=["DELETE"])
@login_required
@require_admin
def api_settings_telegram_mapping_delete(row_id):
    """v6.2.74: delete a mapping row (reject a pending proposal).
    Session admin only."""
    db = get_db()
    row = db.execute("SELECT id FROM telegram_mapping WHERE id=?",
                     (row_id,)).fetchone()
    if not row:
        return jsonify({"ok": False,
                        "error": "mapping not found"}), 404
    db.execute("DELETE FROM telegram_mapping WHERE id=?", (row_id,))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/version")
@key_api_auth
def api_version():
    """v6.2.25 (item p): the running version, for the Update button
    to poll — it reloads once this changes after an update."""
    return jsonify({"ok": True, "version": APP_VERSION})


# v6.2.86: new-version banner. The repo root VERSION file is the
# release marker (pushed with every version, same repo Settings ->
# Update git-pulls). The panel reads it from raw.githubusercontent,
# caches it in meta for 30 minutes, refreshes in a background
# thread, and fails silently offline — the dashboard never waits
# on it. The banner shows to EVERY user (admin + resellers) while
# latest > running and disappears once updated.
LATEST_VERSION_URL = ("https://raw.githubusercontent.com/"
                      "ahssoe93-wq/khp-panel/main/VERSION")
LATEST_VERSION_TTL = 1800
_LATEST_VERSION_LOCK = threading.Lock()
_LATEST_VERSION_FETCHING = [False]


def _version_tuple(v):
    try:
        return tuple(int(x) for x in str(v).strip().split("."))
    except (TypeError, ValueError):
        return ()


def _fetch_latest_version():
    """Background refresh of the cached latest version. Any
    failure (offline, 404, garbage) leaves the cache untouched."""
    try:
        import urllib.request
        req = urllib.request.Request(
            LATEST_VERSION_URL,
            headers={"User-Agent": "KHP-Panel/" + APP_VERSION})
        with urllib.request.urlopen(req, timeout=5) as resp:
            text = resp.read(64).decode("utf-8", "ignore").strip()
        if _version_tuple(text):
            meta_set("latest_version_cache",
                     json.dumps({"version": text,
                                 "ts": int(time.time())}))
    except Exception:  # noqa: BLE001 - silent by design
        pass
    finally:
        with _LATEST_VERSION_LOCK:
            _LATEST_VERSION_FETCHING[0] = False


def latest_known_version():
    """Cached latest version string or None; kicks a background
    refresh when the cache is stale. Never blocks on network."""
    cached, ts = None, 0
    try:
        raw = meta_get("latest_version_cache")
        if raw:
            data = json.loads(raw)
            cached = data.get("version")
            ts = int(data.get("ts") or 0)
    except Exception:  # noqa: BLE001 - cache is best-effort
        cached, ts = None, 0
    if time.time() - ts >= LATEST_VERSION_TTL:
        with _LATEST_VERSION_LOCK:
            if not _LATEST_VERSION_FETCHING[0]:
                _LATEST_VERSION_FETCHING[0] = True
                threading.Thread(target=_fetch_latest_version,
                                 daemon=True).start()
    return cached


@app.route("/api/version/latest")
@login_required
def api_version_latest():
    latest = latest_known_version()
    return jsonify({
        "ok": True, "current": APP_VERSION, "latest": latest,
        "update_available": bool(
            latest and _version_tuple(latest)
            > _version_tuple(APP_VERSION))})


UPDATE_HELPER_PATH = "/usr/local/bin/khp-panel-update.sh"
UPDATE_SETUP_ERROR = (
    "Update helper not installed yet — run the one-time setup "
    "commands on the server first (see SPEC-v6271.md).")


def _find_sudo():
    """v6.2.73: locate sudo by ABSOLUTE path. The panel service runs
    with PATH=/opt/khp-panel/.venv/bin ONLY (see the v6.2.71 design
    note in api_panel_update), so shutil.which() — a PATH lookup —
    can never find /usr/bin/sudo. v6.2.71 used which() and wrongly
    reported 'sudo is not installed' on the live server at 03:00
    even though the one-time setup was correct (the user's Termius
    shell has a normal PATH, so `command -v sudo` worked there).
    Absolute candidates first, PATH lookup only as a fallback."""
    for _cand in ("/usr/bin/sudo", "/bin/sudo"):
        if os.path.isfile(_cand) and os.access(_cand, os.X_OK):
            return _cand
    return shutil.which("sudo")


def _update_helper_ready():
    """v6.2.71: pre-flight for the in-panel update — the helper must
    exist + be executable, sudo must exist, and `sudo -n <helper>
    --check` must succeed (proves the sudoers entry allows this
    exact command without a password). Returns (True, None) or
    (False, error-message). v6.2.73: sudo is located by _find_sudo()
    (absolute path), never by PATH lookup alone."""
    _sudo = _find_sudo()
    if _sudo is None:
        return False, ("sudo is not installed on the server — run "
                       "the one-time setup first.")
    if not (os.path.exists(UPDATE_HELPER_PATH)
            and os.access(UPDATE_HELPER_PATH, os.X_OK)):
        return False, UPDATE_SETUP_ERROR
    try:
        _probe = subprocess.run(
            [_sudo, "-n", UPDATE_HELPER_PATH, "--check"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False, ("Update helper check failed — run the "
                       "one-time setup first.")
    if _probe.returncode != 0:
        return False, ("Panel update is not permitted yet — the "
                       "one-time server setup has not been run.")
    return True, None


@app.route("/api/panel/update", methods=["POST"])
@login_required
@require_admin
def api_panel_update():
    """v6.2.71 (replaces the v6.2.25 nohup design): in-panel update —
    BACKUP FIRST, then the updater runs DETACHED so this response
    is never killed by its own restart. The old design spawned
    ["nohup", "bash", "-c", <install.sh>] — it 500ed on the live
    server twice over: the service PATH is only
    /opt/khp-panel/.venv/bin (no nohup there, so Popen raised
    FileNotFoundError), and install.sh refuses non-root while the
    service runs as www-data. The new design runs the small
    update.sh as ROOT via a sudoers entry for that one file only
    (installed once by the admin — see SPEC-v6271.md): git pull
    --ff-only + pip install + systemctl restart, logging to
    backups/panel-update.log. No nohup anywhere (start_new_session
    already detaches the child). Returns at once; the frontend
    polls /api/version until the version changes, then reloads.
    The updater only replaces code — the DB and secret.key are
    untracked, so a git pull never touches them."""
    backup = create_backup()
    if not backup.get("ok"):
        return jsonify({"ok": False,
                        "error": "backup failed: %s"
                                 % backup.get("error", "")}), 502
    domains = panel_update_domains()
    meta_set("panel_update_started_at", str(int(time.time())))
    meta_set("panel_update_from_version", APP_VERSION)
    meta_set("panel_update_domains", " ".join(domains))
    meta_set("panel_update_backup_file", backup.get("file", ""))
    ready, err = _update_helper_ready()
    if not ready:
        return jsonify({"ok": False, "error": err}), 503
    # v6.2.73: spawn via the absolute sudo path from _find_sudo() —
    # the worker PATH cannot resolve a bare "sudo" (see above).
    _sudo = _find_sudo()
    subprocess.Popen([_sudo, "-n", UPDATE_HELPER_PATH],
                     stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL,
                     stdin=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)
    return jsonify({"ok": True, "backup": backup.get("file"),
                    "domains": domains,
                    "from_version": APP_VERSION,
                    "log": "panel-update.log"})


# v6.2.97 (item 7): moved-grace expiry runs from app startup —
# gunicorn imports this module in every worker; the per-round
# flock inside the loop elects one worker to delete due keys.
start_grace_cleanup_thread()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
