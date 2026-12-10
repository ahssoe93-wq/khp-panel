#!/usr/bin/env python3
"""Shadowsocks AEAD probe for the KHP Family Panel (v6.2.66).

The panel VPS runs this module to test-connect an Outline (Shadowsocks)
key the way a real client would: TCP-connect to the server, send one
AEAD-encrypted chunk carrying a target address header plus a small HTTP
request, and check that a valid HTTP 200 comes back through the tunnel.
If that passes, a second fresh connection fetches the exit IP on a
best-effort basis.

Pure Python, stdlib + ``cryptography`` only. No SQL, no Flask, no panel
imports, no temp files, and no credentials are ever logged, returned,
or put into an exception message.

Protocol notes (Shadowsocks AEAD, SIP004 / SIP007):
- Master key: the password is first turned into a key with OpenSSL
  EVP_BytesToKey (MD5, no salt, count 1) -- the raw password is NOT
  the key. Salt: random bytes, 32 for chacha20-ietf-poly1305 and for
  aes-256-gcm.
- Subkey = HKDF-SHA1(master key, salt, info=b"ss-subkey").
- Each AEAD chunk is two encryptions sharing one incrementing 12-byte
  nonce: first the 2-byte big-endian plaintext length, then the
  plaintext itself; each carries a 16-byte tag. The nonce is a
  LITTLE-endian counter starting at zero, incremented after every
  encryption/decryption (so the length block uses nonce 0, the
  payload block nonce 1, the next chunk nonce 2 and 3, ...).
  Each direction has its own salt, subkey and nonce counter: the
  server's reply starts with its own salt, from which the reply
  subkey is derived, and its nonce counter restarts at zero.
- The first chunk payload is the target address header (ATYP 3 domain)
  followed by the HTTP request bytes.

Error-category rule (deterministic, by design):
- A Shadowsocks server silently drops the connection when the password
  is wrong, which looks exactly like a stall from the client side. So
  once the TCP connection is up and the first chunk has been sent, ANY
  failure to receive a valid decryptable response -- EOF with no bytes,
  a decrypt/tag failure, or the deadline expiring while still waiting
  with no valid bytes -- is reported as "auth failed".
- "timeout" is reported only when the overall deadline expires before
  the first chunk was sent (i.e. during TCP connect / DNS), because
  there the failure cannot be an authentication problem.
"""

import base64
import binascii
import hashlib
import ipaddress
import os
import re
import socket
import time
from typing import Dict, Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes

# method -> (salt length in bytes, key length in bytes)
_METHODS = {
    "chacha20-ietf-poly1305": (32, 32),
    "aes-256-gcm": (32, 32),
}

_IP_RE = re.compile(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$")


# ------------------------------------------------------------------ parsing

def _b64decode_nopad(data):
    # type: (str) -> bytes
    """Base64 decode tolerating missing '=' padding and URL-safe chars."""
    s = data.strip().replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s)


def parse_ss_link(link):
    # type: (str) -> Dict[str, object]
    """Parse an ss:// link into method/password/host/port.

    Accepts the panel's own form (base64 of ``method:password`` with no
    '=' padding, ``ss://<b64>@host:port?type=tcp#name``) and also a
    plain ``method:password@host:port`` userinfo. Raises ValueError on
    malformed input.
    """
    if not isinstance(link, str) or not link.startswith("ss://"):
        raise ValueError("not an ss:// link")
    rest = link[len("ss://"):]
    # Fragment (#name) and query (?type=tcp ...) carry no connection data.
    rest = rest.split("#", 1)[0]
    rest = rest.split("?", 1)[0]
    if "@" not in rest:
        raise ValueError("ss link has no userinfo")
    userinfo, hostport = rest.rsplit("@", 1)
    if not userinfo or not hostport:
        raise ValueError("ss link missing userinfo or host")
    # Host may be an IPv6 literal in brackets: [::1]:8388
    if hostport.startswith("["):
        end = hostport.find("]")
        if end == -1 or len(hostport) <= end + 1 or hostport[end + 1] != ":":
            raise ValueError("bad IPv6 host in ss link")
        host = hostport[1:end]
        port_s = hostport[end + 2:]
    else:
        if ":" not in hostport:
            raise ValueError("ss link host has no port")
        host, port_s = hostport.rsplit(":", 1)
    if not host:
        raise ValueError("ss link has empty host")
    try:
        port = int(port_s)
    except ValueError:
        raise ValueError("ss link has a non-numeric port")
    if not (1 <= port <= 65535):
        raise ValueError("ss link port out of range")
    # Userinfo: base64(method:password) first, plain method:password
    # as a fallback.
    method = None
    password = None
    try:
        decoded = _b64decode_nopad(userinfo).decode("utf-8")
        if ":" in decoded:
            method, password = decoded.split(":", 1)
    except (binascii.Error, ValueError, UnicodeDecodeError):
        method = None
    if method is None:
        if ":" in userinfo:
            method, password = userinfo.split(":", 1)
        else:
            raise ValueError("ss link userinfo is not method:password")
    if not method or password is None or password == "":
        raise ValueError("ss link has empty method or password")
    return {"method": method, "password": password, "host": host,
            "port": port}


# ------------------------------------------------------------------ crypto

def _evp_bytes_to_key(password, key_len):
    # type: (str, int) -> bytes
    """OpenSSL EVP_BytesToKey (MD5, no salt, count 1): turns the
    password into the master key. D1 = MD5(password),
    D2 = MD5(D1 + password), ... concatenated to key_len bytes."""
    pw = password.encode("utf-8")
    out = b""
    prev = b""
    while len(out) < key_len:
        prev = hashlib.md5(prev + pw).digest()
        out += prev
    return out[:key_len]


def _derive_subkey(master_key, salt, key_len):
    # type: (bytes, bytes, int) -> bytes
    hkdf = HKDF(algorithm=hashes.SHA1(), length=key_len, salt=salt,
                info=b"ss-subkey")
    return hkdf.derive(master_key)


def _make_aead(method, subkey):
    # type: (str, bytes) -> object
    if method == "chacha20-ietf-poly1305":
        return ChaCha20Poly1305(subkey)
    return AESGCM(subkey)


class _SSConn(object):
    """One AEAD-encrypted Shadowsocks TCP stream (client side).

    Each direction has its own salt, subkey and nonce counter, all
    starting at zero: the client encrypts with the subkey derived
    from its own salt, and decrypts the server's reply with the
    subkey derived from the salt the server sends first.
    """

    def __init__(self, method, password, sock):
        # type: (str, str, socket.socket) -> None
        self.method = method
        self.sock = sock
        salt_len, key_len = _METHODS[method]
        self._salt_len = salt_len
        self._key_len = key_len
        self.salt = os.urandom(salt_len)
        self._master_key = _evp_bytes_to_key(password, key_len)
        self.aead = _make_aead(method, _derive_subkey(self._master_key,
                                                      self.salt, key_len))
        self._nonce = 0
        self._dec_aead = None
        self._dec_nonce = 0
        self._buf = b""
        self.sent_first_chunk = False

    def _next_nonce(self):
        # type: () -> bytes
        # 12-byte LITTLE-endian counter, starting at zero.
        nonce = self._nonce.to_bytes(12, "little")
        self._nonce += 1
        return nonce

    def _next_dec_nonce(self):
        # type: () -> bytes
        nonce = self._dec_nonce.to_bytes(12, "little")
        self._dec_nonce += 1
        return nonce

    def send_chunk(self, payload):
        # type: (bytes) -> None
        """Send one AEAD chunk: encrypted length, then encrypted payload."""
        length = len(payload).to_bytes(2, "big")
        enc_len = self.aead.encrypt(self._next_nonce(), length, None)
        enc_payload = self.aead.encrypt(self._next_nonce(), payload, None)
        # Salt goes on the wire once, ahead of the very first chunk.
        if not self.sent_first_chunk:
            self.sock.sendall(self.salt + enc_len + enc_payload)
            self.sent_first_chunk = True
        else:
            self.sock.sendall(enc_len + enc_payload)

    def _read_exact(self, n, deadline):
        # type: (int, float) -> bytes
        """Read exactly n bytes, or raise _SSReadError('eof'/'timeout')."""
        while len(self._buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _SSReadError("timeout")
            self.sock.settimeout(remaining)
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                raise _SSReadError("timeout")
            except OSError:
                raise _SSReadError("eof")
            if not data:
                raise _SSReadError("eof")
            self._buf += data
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def recv_chunk(self, deadline):
        # type: (float) -> bytes
        """Read and decrypt one AEAD chunk from the server. The
        server's reply starts with its own salt, from which the
        reply subkey is derived; its nonce counter starts at zero,
        independent of the send direction."""
        if self._dec_aead is None:
            server_salt = self._read_exact(self._salt_len, deadline)
            self._dec_aead = _make_aead(
                self.method,
                _derive_subkey(self._master_key, server_salt,
                               self._key_len))
        enc_len = self._read_exact(2 + 16, deadline)
        try:
            raw_len = self._dec_aead.decrypt(self._next_dec_nonce(),
                                             enc_len, None)
        except InvalidTag:
            raise _SSReadError("bad decrypt")
        length = int.from_bytes(raw_len, "big")
        enc_payload = self._read_exact(length + 16, deadline)
        try:
            return self._dec_aead.decrypt(self._next_dec_nonce(),
                                          enc_payload, None)
        except InvalidTag:
            raise _SSReadError("bad decrypt")


class _SSReadError(Exception):
    def __init__(self, kind):
        # type: (str) -> None
        super(_SSReadError, self).__init__(kind)
        self.kind = kind


# ------------------------------------------------------------------ fetching

def _addr_header(host, port):
    # type: (str, int) -> bytes
    """SOCKS-style address header, ATYP 3 (domain name)."""
    encoded = host.encode("utf-8")
    if len(encoded) > 255:
        raise ValueError("target host too long")
    return b"\x03" + bytes([len(encoded)]) + encoded + port.to_bytes(2, "big")


def _fetch_via_ss(method, password, host, port, target_host, target_port,
                  request, deadline):
    # type: (str, str, str, int, str, int, bytes, float) -> Tuple[bool, Optional[bytes], Optional[str]]
    """One HTTP request through a fresh SS connection.

    Returns (http_200_seen, full_response_bytes_or_None, error_category).
    ``error_category`` is one of "timeout", "connection refused",
    "dns failed", "auth failed", "bad response", or None on success.
    """
    sock = None
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, None, "timeout"
        try:
            sock = socket.create_connection((host, port), timeout=remaining)
        except socket.timeout:
            return False, None, "timeout"
        except socket.gaierror:
            return False, None, "dns failed"
        except ConnectionRefusedError:
            return False, None, "connection refused"
        except OSError:
            return False, None, "connection refused"
        conn = _SSConn(method, password, sock)
        payload = _addr_header(target_host, target_port) + request
        try:
            conn.send_chunk(payload)
        except (OSError, socket.timeout):
            # Send failed after connect: the peer is gone.
            return False, None, "auth failed"
        response = b""
        try:
            while True:
                if time.monotonic() >= deadline:
                    # No valid response before the deadline: see the
                    # module docstring -- indistinguishable from a
                    # server that silently dropped a bad password.
                    return False, None, "auth failed"
                chunk = conn.recv_chunk(deadline)
                response += chunk
                if b"\r\n\r\n" in response:
                    break
                if len(response) > 65536:
                    break
        except _SSReadError as exc:
            if exc.kind in ("eof", "bad decrypt"):
                return False, None, "auth failed"
            # Deadline expired while waiting for the first response.
            return False, None, "auth failed"
        except (OSError, socket.timeout):
            return False, None, "auth failed"
        if not response.startswith(b"HTTP/1.0 ") and \
                not response.startswith(b"HTTP/1.1 "):
            return False, None, "bad response"
        status_line = response.split(b"\r\n", 1)[0]
        if b" 200" not in status_line:
            return False, None, "bad response"
        return True, response, None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _extract_ip(response):
    # type: (bytes) -> Optional[str]
    """Pull a dotted-quad IP out of an HTTP response body, if present."""
    if b"\r\n\r\n" not in response:
        return None
    body = response.split(b"\r\n\r\n", 1)[1].strip()
    text = body.decode("utf-8", "ignore").strip()
    if _IP_RE.match(text):
        try:
            ipaddress.ip_address(text)
        except ValueError:
            return None
        return text
    return None


# ------------------------------------------------------------------ public API

def probe(method, password, host, port, timeout=15):
    # type: (str, str, str, int, float) -> Dict[str, object]
    """Probe a Shadowsocks server: True when an HTTP 200 comes back
    through the tunnel. Never includes the password in the result."""
    deadline = time.monotonic() + float(timeout)
    started = time.monotonic()
    if method not in _METHODS:
        return {"ok": False, "latency_ms": None, "exit_ip": None,
                "error": "unsupported method"}
    if not host or not (1 <= int(port) <= 65535):
        return {"ok": False, "latency_ms": None, "exit_ip": None,
                "error": "bad response"}
    request = (b"GET / HTTP/1.0\r\n"
               b"Host: example.com\r\n"
               b"\r\n")
    ok, _resp, err = _fetch_via_ss(method, password, host, int(port),
                                   "example.com", 80, request, deadline)
    if not ok:
        return {"ok": False, "latency_ms": None, "exit_ip": None,
                "error": err or "bad response"}
    latency_ms = int((time.monotonic() - started) * 1000)
    # Best effort exit-IP fetch on a second fresh connection. Any
    # failure here leaves ok True with exit_ip None.
    exit_ip = None
    if time.monotonic() < deadline:
        ip_request = (b"GET / HTTP/1.0\r\n"
                      b"Host: checkip.amazonaws.com\r\n"
                      b"\r\n")
        ok2, resp2, _err2 = _fetch_via_ss(
            method, password, host, int(port),
            "checkip.amazonaws.com", 80, ip_request, deadline)
        if ok2 and resp2 is not None:
            exit_ip = _extract_ip(resp2)
    return {"ok": True, "latency_ms": latency_ms, "exit_ip": exit_ip,
            "error": None}


def probe_ss_link(link, timeout=15):
    # type: (str, float) -> Dict[str, object]
    """Parse an ss:// link, then probe it. Raises ValueError on a
    malformed link (from parse_ss_link); probe failures are returned
    as dicts, never raised."""
    parsed = parse_ss_link(link)
    return probe(parsed["method"], parsed["password"], parsed["host"],
                 parsed["port"], timeout=timeout)
