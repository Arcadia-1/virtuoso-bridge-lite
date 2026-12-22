#!/usr/bin/env python
"""RAMIC Bridge Daemon - Virtuoso Skill Bridge Service.

Runs on Python 3 and on Python 2.7, which many Cadence hosts still provide.
Keep the file ASCII-only: Python 2.7 rejects other bytes without a coding
cookie. Protocol data is bytes throughout; use _to_bytes() on text.
"""

import sys
import socket
import os
import json
import threading
import time
import errno
import hashlib
import hmac as _hmac
import binascii
import tempfile
import traceback

try:
    from ramic_owner import OwnerProcess, start_pipe_monitor
except ImportError:
    from virtuoso_bridge.virtuoso.basic.resources.ramic_owner import OwnerProcess, start_pipe_monitor

try:
    from ramic_request_recovery import (
        DeferredFiles,
        ExecutionUncertain,
        REPLY_TAG_PREFIX,
        RecoverableRequestManager,
        RequestNotStarted,
        frame_tag,
        new_reply_tag,
        read_response_frame,
        resynchronize,
        strip_reply_tag,
        valid_request_id,
    )
except ImportError:
    from virtuoso_bridge.virtuoso.basic.resources.ramic_request_recovery import (
        DeferredFiles,
        ExecutionUncertain,
        REPLY_TAG_PREFIX,
        RecoverableRequestManager,
        RequestNotStarted,
        frame_tag,
        new_reply_tag,
        read_response_frame,
        resynchronize,
        strip_reply_tag,
        valid_request_id,
    )

try:
    text_type = unicode
    string_types = (str, unicode)
except NameError:
    text_type = str
    string_types = (str,)

# All one class on Python 3; Python 2 raises them separately.
_OS_ERRORS = (OSError, IOError, socket.error)
_JSON_ERROR = getattr(json, "JSONDecodeError", ValueError)


def _to_bytes(value):
    """UTF-8 for text, the same content for bytes, str() for anything else."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if not isinstance(value, text_type):
        value = str(value)
    return value if isinstance(value, bytes) else value.encode("utf-8")


def _exception_text(exc):
    """The message as a native str, even for non-ASCII text on Python 2."""
    try:
        return str(exc)
    except UnicodeError:
        try:
            return text_type(exc).encode("utf-8")
        except Exception:
            return repr(exc)


def _error_reply(*parts):
    return b"\x15" + b"".join(_to_bytes(part) for part in parts)


def _binary(stream):
    """The byte stream under a Python 3 text stream; Python 2 streams are bytes."""
    return getattr(stream, "buffer", stream)


# ---------------------------------------------------------------------------
# Bridge token authentication (wire protocol v1).
#
# The daemon port is host-global: any local user can end up bound to it (or
# deliberately squat it).  A token shared with legitimate clients via an
# atomic 0600 file (~/.virtuoso-bridge/bridge_token, or RB_TOKEN_PATH) gates
# every request:
#   - Requests need HMAC(token, canonical frame of the COMPLETE request:
#     proto, nonce, timeout, skill) -- no field can be swapped in flight.
#   - Responses carry HMAC(token, frame(nonce, marker, body)) so clients can
#     detect a squatter even on error replies.
#   - Server-side replay protection: request nonces are remembered for a TTL
#     exceeding any request timeout; duplicates are rejected.
#   - "hello" handshake (op=hello, no skill field) returns signed capabilities
#     without touching Virtuoso, so clients discover protocol/auth mismatch
#     before any SKILL executes.
# The token never crosses the TCP wire.  Running without a token requires the
# explicit RB_ALLOW_UNAUTHENTICATED=1 opt-in; by default an unusable token
# file is fatal.
# ---------------------------------------------------------------------------
TOKEN_PATH_ENV = "RB_TOKEN_PATH"
ALLOW_UNAUTH_ENV = "RB_ALLOW_UNAUTHENTICATED"
_PROTO = 1
_REQ_DOMAIN = "vb1-request"
_RESP_DOMAIN = "vb1-response"
_HELLO_DOMAIN = "vb1-hello"
_RECOVERABLE_DOMAIN = "vb1-recoverable"
_HEX_DIGITS = set("0123456789abcdefABCDEF")
_TRUTHY = ("1", "true", "yes", "on")
_MAX_REQUEST_BYTES = 8 * 1024 * 1024
_CONNECTION_TIMEOUT = 5.0
_RESPONSE_WRITE_TIMEOUT = 5.0
_MAX_CONNECTIONS = 8
_LISTEN_BACKLOG = 64
_BUSY_REJECT_TIMEOUT = 0.5
_MAX_BUSY_REJECTORS = 32
_BUSY_LIMIT_REPLY = b"\x15BusyError: daemon connection limit reached"
_TRANSIENT_ACCEPT_ERRNOS = frozenset(
    err for err in (
        getattr(errno, "EINTR", None),
        getattr(errno, "ECONNABORTED", None),
        getattr(errno, "ECONNRESET", None),
        getattr(errno, "EAGAIN", None),
        getattr(errno, "EWOULDBLOCK", None),
        getattr(errno, "EPROTO", None),
    ) if err is not None
)
_RESOURCE_ACCEPT_ERRNOS = frozenset(
    err for err in (
        getattr(errno, "EMFILE", None),
        getattr(errno, "ENFILE", None),
    ) if err is not None
)
_ACCEPT_STOP = object()


def _frame(*parts):
    """Length-prefixed canonical byte frame (mirrors daemon_auth.py)."""
    out = []
    for part in parts:
        part = _to_bytes(part)
        out.append(_to_bytes(len(part)) + b":" + part)
    return b"".join(out)


def _mac_hex(*parts):
    return _hmac.new(
        _to_bytes(BRIDGE_TOKEN), _frame(*parts), hashlib.sha256
    ).hexdigest()


try:
    _compare_digest = _hmac.compare_digest
except AttributeError:  # Python 2.7.0 - 2.7.6: constant-time fallback
    def _compare_digest(a, b):
        if len(a) != len(b):
            return False
        diff = 0
        for x, y in zip(bytearray(a), bytearray(b)):
            diff |= x ^ y
        return diff == 0


def _is_hex_token(text, min_len, max_len):
    return (
        isinstance(text, string_types)
        and min_len <= len(text) <= max_len
        and all(c in _HEX_DIGITS for c in text)
    )


def _opted_out_of_auth():
    return os.environ.get(ALLOW_UNAUTH_ENV, "").strip().lower() in _TRUTHY


def _harden_perms(path, dir_mode=None, file_mode=None):
    try:
        if dir_mode is not None:
            os.chmod(path, dir_mode)
        elif file_mode is not None:
            os.chmod(path, file_mode)
    except _OS_ERRORS:
        pass


def _token_file_path():
    override = os.environ.get(TOKEN_PATH_ENV, "").strip()
    if override:
        return override
    return os.path.join(os.path.expanduser("~"), ".virtuoso-bridge", "bridge_token")


def _load_or_create_token():
    """Read the token file, provisioning it atomically (0600, dir 0700).

    Unusable token files are FATAL unless RB_ALLOW_UNAUTHENTICATED=1 was
    explicitly set: an auth-less daemon silently accepting anyone else's
    SKILL is exactly the incident this daemon exists to prevent.
    """
    path = _token_file_path()
    try:
        with open(path, "r") as handle:
            token = handle.read().strip()
        if len(token) >= 32 and all(c in "0123456789abcdefABCDEF" for c in token):
            _harden_perms(os.path.dirname(path) or ".", dir_mode=0o700)
            _harden_perms(path, file_mode=0o600)
            return token.lower()
    except _OS_ERRORS:
        pass
    token = str(binascii.hexlify(os.urandom(32)).decode("ascii"))
    try:
        parent = os.path.dirname(path) or "."
        if not os.path.isdir(parent):
            try:
                os.makedirs(parent)
            except _OS_ERRORS as exc:
                if getattr(exc, "errno", None) != errno.EEXIST or not os.path.isdir(parent):
                    raise
        _harden_perms(parent, dir_mode=0o700)
        fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".bridge_token.", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
        except _OS_ERRORS + (AttributeError,):
            pass
        with os.fdopen(fd, "wb") as handle:
            handle.write(_to_bytes(token + "\n"))
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp_path, path)  # create-if-absent: under a first-time
            created = True           # creation race the winner's complete
        except _OS_ERRORS as exc:       # file is always the one on disk
            if getattr(exc, "errno", None) == errno.EEXIST:
                created = False
            else:
                raise
        try:
            os.unlink(tmp_path)
        except _OS_ERRORS:
            pass
        _harden_perms(path, file_mode=0o600)
        # Adopt the on-disk token so all racers converge on one secret.
        try:
            with open(path, "r") as handle:
                disk = handle.read().strip()
            if len(disk) >= 32 and all(c in "0123456789abcdefABCDEF" for c in disk):
                return disk.lower()
        except _OS_ERRORS:
            pass
        if not created:
            raise OSError("lost token creation race and winner's file unreadable")
    except _OS_ERRORS as exc:
        if _opted_out_of_auth():
            sys.stderr.write(
                "[RB-auth] WARNING: cannot read or create token file %s (%s); "
                "daemon runs UNAUTHENTICATED (explicit opt-in)\n" % (path, exc)
            )
            return None
        sys.stderr.write(
            "[RB-auth] FATAL: cannot read or create token file %s (%s).\n"
            "[RB-auth] Refusing to serve unauthenticated SKILL; set %s=1 to "
            "explicitly opt into insecure legacy mode.\n"
            % (path, exc, ALLOW_UNAUTH_ENV)
        )
        sys.exit(1)
    return token


BRIDGE_TOKEN = _load_or_create_token()

# Server-side replay protection: nonce -> expiry, protected across handlers.
_NONCE_MARK = {}
_NONCE_LOCK = threading.Lock()


def _nonce_cache_max():
    raw = os.environ.get("RB_NONCE_CACHE_MAX", "4096")
    try:
        limit = int(raw)
    except ValueError:
        limit = 0
    if limit <= 0:
        raise ValueError("RB_NONCE_CACHE_MAX must be a positive integer")
    return limit


_NONCE_MARK_MAX = _nonce_cache_max()


def _consume_nonce(nonce, ttl_seconds):
    """Mark *nonce* as used.  Returns "ok", "replay", or "full".

    Fail-closed at capacity: when the cache is full even after expiring old
    entries, NEW requests are rejected ("full") -- live entries are never
    dropped, so no replay window can be opened by memory pressure.
    """
    now = time.time()
    expiry = _NONCE_MARK.get(nonce)
    if expiry is not None and expiry > now:
        return "replay"
    if len(_NONCE_MARK) >= _NONCE_MARK_MAX:
        for key in [k for k, v in _NONCE_MARK.items() if v <= now]:
            del _NONCE_MARK[key]
        if len(_NONCE_MARK) >= _NONCE_MARK_MAX:
            return "full"
    _NONCE_MARK[nonce] = now + max(900.0, 2.0 * float(ttl_seconds or 0) + 60.0)
    return "ok"


def _auth_error(request_data, kind, consume_nonce=True):
    """Return an error string for unauthenticated/invalid requests, else None.

    *kind* selects the MAC domain: "hello" (capability handshake) or "req"
    (regular SKILL execution).  The MAC covers the complete request for its
    kind, so no field can be tampered with in flight.
    """
    if kind == "req" and _INSTANCE_LEASE is not None:
        return "AuthError: registered daemon requires instance-bound execution; update the client"
    if not BRIDGE_TOKEN:
        if kind in ("recoverable", "bound"):
            return "AuthError: recoverable requests require bridge token authentication"
        return None
    nonce = request_data.get("nonce")
    mac = request_data.get("mac")
    if not nonce or not mac:
        return (
            "AuthError: bridge token required - this daemon rejects "
            "unauthenticated SKILL (client too old, or unauthorized)"
        )
    nonce = str(nonce)
    if not _is_hex_token(nonce, 16, 128):
        return "AuthError: invalid nonce"
    try:
        proto = int(request_data.get("proto") or 0)
    except (TypeError, ValueError):
        return "AuthError: invalid protocol field"
    if kind == "hello":
        expected = _mac_hex(_HELLO_DOMAIN, str(proto), nonce)
        ttl = 300.0
    elif kind == "recoverable":
        op = request_data.get("op")
        request_id = request_data.get("request_id")
        daemon_instance = request_data.get("daemon_instance")
        if op not in ("submit", "receipt"):
            return "AuthError: invalid recoverable operation"
        if not isinstance(request_id, string_types):
            return "AuthError: invalid request_id field"
        if not isinstance(daemon_instance, string_types):
            return "AuthError: invalid daemon_instance field"
        skill = request_data.get("skill", "")
        if op == "receipt":
            if skill not in (None, ""):
                return "AuthError: receipt skill field must be empty"
            skill = ""
        elif not isinstance(skill, string_types):
            return "AuthError: invalid skill field"
        expected = _mac_hex(
            _RECOVERABLE_DOMAIN,
            str(proto),
            nonce,
            op,
            request_id,
            daemon_instance,
            skill,
        )
        ttl = 300.0
    else:
        try:
            timeout = float(request_data.get("timeout"))
        except (TypeError, ValueError):
            return "AuthError: invalid timeout field"
        skill = request_data.get("skill")
        if not isinstance(skill, string_types):
            return "AuthError: invalid skill field"
        if kind == "bound":
            instance = request_data.get("daemon_instance")
            if not isinstance(instance, string_types) or not _is_hex_token(instance, 32, 32):
                return "AuthError: invalid daemon_instance field"
            expected = _mac_hex(
                "vb1-execute", str(proto), nonce, instance, "%.6f" % timeout, skill
            )
        else:
            expected = _mac_hex(
                _REQ_DOMAIN, str(proto), nonce, "%.6f" % timeout, skill
            )
        ttl = timeout
    if not _compare_digest(expected, str(mac).lower()):
        return (
            "AuthError: bridge token mismatch - the daemon on this port "
            "belongs to a different user (or the token was rotated); verify "
            "the intended account and endpoint before changing credentials or restarting"
        )
    if kind == "bound" and request_data["daemon_instance"] != _RECOVERY.instance_id:
        return "AuthError: daemon_instance mismatch; request was not executed"
    if consume_nonce:
        with _NONCE_LOCK:
            verdict = _consume_nonce(nonce, ttl)
        if verdict == "replay":
            return (
                "AuthError: replayed request nonce - rejected by server-side "
                "replay protection"
            )
        if verdict == "full":
            return (
                "AuthError: nonce cache at capacity - request rejected "
                "(fail-closed; retry shortly)"
            )
    if proto != _PROTO:
        return "AuthError: protocol version mismatch (daemon speaks v1)"
    return None


def _capabilities_body():
    """Side-effect-free handshake payload describing this daemon."""
    return json.dumps(
        {
            "proto": _PROTO,
            "auth": "on" if BRIDGE_TOKEN else "off",
            "daemon": "ramic-bridge",
            "build": "instance-discovery-3",
            "virtuoso_pid": virtuoso_pid,
            "instance_record": _INSTANCE_LEASE.metadata if _INSTANCE_LEASE else None,
            "recoverable_requests": 1 if BRIDGE_TOKEN else 0,
            "instance_bound_requests": 1 if BRIDGE_TOKEN else 0,
            "reply_tags": 1 if _REPLY_TAGS else 0,
            "daemon_instance": _RECOVERY.instance_id,
            "server_time_ms": int(time.time() * 1000),
            "lane": _RECOVERY.lane_state(),
        }
    )


# Counters surfaced to the SKILL monitor via stderr [RB-stat] lines.
# Throttled to ~1 Hz so heavy traffic doesn't flood stderr.
_RB_START_T = time.time()
_RB_CALLS = 0
_RB_ERRORS = 0
_RB_LAST_STAT_T = 0.0


def _emit_stat(force=False):
    global _RB_LAST_STAT_T
    now = time.time()
    if not force and now - _RB_LAST_STAT_T < 1.0:
        return
    _RB_LAST_STAT_T = now
    try:
        sys.stderr.write(
            "[RB-stat] count={c} errors={e} uptime={u}\n".format(
                c=_RB_CALLS, e=_RB_ERRORS, u=int(now - _RB_START_T),
            )
        )
        sys.stderr.flush()
    except Exception:
        pass


try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None

_fcntl_fn = getattr(_fcntl, "fcntl", None)
_f_getfl = getattr(_fcntl, "F_GETFL", 3)
_f_setfl = getattr(_fcntl, "F_SETFL", 4)
_o_nonblock = int(getattr(os, "O_NONBLOCK", 0))


def _fcntl_or_die(*args):
    if _fcntl_fn is None:
        raise RuntimeError("fcntl is unavailable on this platform")
    return _fcntl_fn(*args)

HOST = sys.argv[1]
PORT = int(sys.argv[2])
_INSTANCE_LEASE = None

# Get Virtuoso's PID (grandparent: virtuoso -> sh -> this daemon).
# /proc is Linux-only and psutil is optional, so degrade gracefully: the
# Legacy PID inference is diagnostic only; signals require verified ownership.
# The daemon must still boot on kernels without /proc (e.g. macOS).
def _resolve_virtuoso_pid():
    owner = os.environ.get("RB_VIRTUOSO_PID")
    if owner is not None:
        pid = int(owner)
        if pid <= 1:
            raise ValueError("RB_VIRTUOSO_PID must identify a Virtuoso process")
        return pid, "explicit"
    try:
        import psutil

        parent = psutil.Process().parent()
        if parent is not None:
            grandparent = parent.parent()
            if grandparent is not None:
                return grandparent.pid, "psutil"
    except Exception:
        pass
    try:
        with open("/proc/self/stat", "r") as f:
            parent_pid = int(f.read().split()[3])
        with open("/proc/%d/stat" % parent_pid, "r") as f:
            return int(f.read().split()[3]), "proc"
    except Exception:
        pass
    return os.getppid(), "getppid"


virtuoso_pid, _pid_source = _resolve_virtuoso_pid()
_owner = (OwnerProcess(virtuoso_pid, os.environ.get("RB_VIRTUOSO_BOOT_ID"))
          if _pid_source == "explicit" else None)
if _pid_source == "getppid":
    sys.stderr.write(
        "[RB-pid] WARNING: no /proc and no psutil; diagnostic PID falls back to "
        "the direct parent PID %d; unverified timeout signals are disabled\n"
        % virtuoso_pid
    )
    sys.stderr.flush()

# Set stdin to non-blocking, keep stdout blocking.
stdin_fd = sys.stdin.fileno()
stdin_fl = _fcntl_or_die(stdin_fd, _f_getfl)
_fcntl_or_die(stdin_fd, _f_setfl, stdin_fl | _o_nonblock)

stdout_fd = sys.stdout.fileno()
stdout_fl = _fcntl_or_die(stdout_fd, _f_getfl)
_fcntl_or_die(stdout_fd, _f_setfl, stdout_fl & ~_o_nonblock)

_RECOVERY = RecoverableRequestManager()
# Set by a CIW handler that echoes reply tags (ramic_bridge.il); a daemon
# started by an older handler keeps untagged, in-order replies.
_REPLY_TAGS = os.environ.get("RB_REPLY_TAGS") == "1"


def _safe_sendall(conn, data):
    try:
        conn.settimeout(_RESPONSE_WRITE_TIMEOUT)
        conn.sendall(data)
    except _OS_ERRORS:
        pass


def _safe_close_connection(conn):
    try:
        conn.shutdown(socket.SHUT_RDWR)
    except _OS_ERRORS:
        pass
    try:
        conn.close()
    except _OS_ERRORS:
        pass

def watchdog_callback(expired, finished, completion_lock):
    # Timer.cancel() cannot stop a callback that already started. Keep the
    # decision inside the same lock used before releasing the lane. The
    # request is not interrupted: SIGINT cannot dismiss a modal dialog and
    # only made the lane unusable. The reader gives up instead, the lane is
    # poisoned and resynchronized once Virtuoso answers again.
    with completion_lock:
        if finished.is_set() or expired.is_set():
            return
        expired.set()

def _recv_request(conn, timeout=None):
    clock = getattr(time, "monotonic", time.time)
    budget = _CONNECTION_TIMEOUT if timeout is None else float(timeout)
    deadline = clock() + budget
    chunks = []
    total = 0
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise socket.timeout("request read budget exhausted")
        conn.settimeout(remaining)
        chunk = conn.recv(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_REQUEST_BYTES:
            raise ValueError("request exceeds the size limit")
        chunks.append(chunk)
    if not chunks:
        raise ValueError("empty request")
    return b"".join(chunks)


def _signed_response(request_nonce, raw):
    if BRIDGE_TOKEN and request_nonce:
        resp_mac = _mac_hex(
            _RESP_DOMAIN, str(request_nonce), raw[:1], raw[1:]
        )
        return raw[:1] + _to_bytes(resp_mac) + raw[1:]
    return raw


def _send_recovery_reply(conn, request_nonce, payload):
    body = _to_bytes(json.dumps(payload, separators=(",", ":")))
    _safe_sendall(conn, _signed_response(request_nonce, b"\x02" + body))


# Multi-line, comment-bearing, CR-containing, or long (>2048-byte) code is
# loaded from a temp file because the IPC channel is line-buffered, inline
# progn(...) wrapping cannot safely enclose trailing ';' SKILL comments, and
# single-line payloads above cdsServIpc's chunk size split mid-expression.
# An error raised inside a loaded file reaches the caller only as load's own
# "error while loading file ... at line N"; the real message is printed to
# the CIW alone. So the file runs the code under errset, and the command
# re-raises the captured error after load() returns, outside the file.
# errset returning nil is what marks a failure. errset.errset only holds the
# message, and cleanup code (dbClose() in an unwindProtect) may have reset it.
_INLINE_SKILL_MAX_BYTES = 2048
_MULTILINE_PREFIX = "_vb_eval_ok = errset(progn(\n"
_MULTILINE_SUFFIX = "\n) t)\n_vb_eval_err = unless(_vb_eval_ok errset.errset)\n"
_MULTILINE_RESULT = (
    'if(_vb_eval_ok then car(_vb_eval_ok) else let((m) m = nth(4 _vb_eval_err) '
    'error("%s" if(and(m stringp(car(m))) '
    'strcat(if(substring(car(m) 1 8) == "*Error* " substring(car(m) 9) car(m)) '
    'if(cdr(m) strcat(" - " buildString(mapcar(lambda((x) sprintf(nil "%L" x)) cdr(m)) " ")) "")) '
    'if(_vb_eval_err sprintf(nil "%L" _vb_eval_err) '
    '"SKILL error; cleanup code cleared its message, see the CIW")))))'
)


def _prepare_skill(skill_code, tag=None):
    tmp_il_path = None
    try:
        skill = _to_bytes(skill_code)
        if (
            any(mark in skill for mark in (b"\n", b"\r", b";"))
            or len(skill) > _INLINE_SKILL_MAX_BYTES
        ):
            fd, tmp_il_path = tempfile.mkstemp(suffix=".il", prefix="vb_eval_")
            with os.fdopen(fd, "wb") as handle:
                handle.write(_to_bytes(_MULTILINE_PREFIX) + skill + _to_bytes(_MULTILINE_SUFFIX))
            command = _to_bytes(
                '_vb_eval_ok = _vb_eval_err = nil load("%s") hiFlush() %s\n'
                % (tmp_il_path.replace("\\", "/"), _MULTILINE_RESULT)
            )
        else:
            command = b"let(((__vb_r progn(" + skill + b"))) hiFlush() __vb_r)\n"
        if tag is not None:
            command = _to_bytes(REPLY_TAG_PREFIX + str(tag) + " ") + command
        return command, tmp_il_path
    except Exception as exc:
        if tmp_il_path:
            try:
                os.unlink(tmp_il_path)
            except _OS_ERRORS:
                pass
        raise RequestNotStarted("could not prepare SKILL request: %s" % _exception_text(exc))


# Temp files of requests whose reply was never read; Virtuoso may still
# load() them once the CIW is unblocked.
_DEFERRED_FILES = DeferredFiles()


def _transmit_and_read(skill_code, watchdog_seconds=None):
    tag = new_reply_tag() if _REPLY_TAGS else None
    send_bytes, tmp_il_path = _prepare_skill(skill_code, tag)
    timer = None
    expired = None
    finished = None
    completion_lock = None
    transmitted = False
    answered = False
    try:
        try:
            written = _binary(sys.stdout).write(send_bytes)
            if written is not None and written != len(send_bytes):
                if written == 0:
                    raise RequestNotStarted("SKILL request was not transmitted")
                raise ExecutionUncertain("SKILL request was only partially transmitted")
            _binary(sys.stdout).flush()
        except RequestNotStarted:
            raise
        except ExecutionUncertain:
            raise
        except Exception as exc:
            raise ExecutionUncertain("SKILL transmission failed: %s" % _exception_text(exc))
        transmitted = True

        if watchdog_seconds is not None:
            expired = threading.Event()
            finished = threading.Event()
            completion_lock = threading.Lock()
            timer = threading.Timer(
                float(watchdog_seconds), watchdog_callback,
                args=(expired, finished, completion_lock)
            )
            timer.daemon = True
            timer.start()

        def read_one():
            if expired is not None and expired.is_set():
                raise ExecutionUncertain(
                    "SKILL did not answer within the request timeout"
                )
            return _binary(sys.stdin).read(1)

        while True:
            response = read_response_frame(read_one)
            if tag is None:
                break
            untagged = strip_reply_tag(response, tag)
            if untagged is not None:
                response = untagged
                break
            # The late reply of an earlier request that was given up on.
            _DEFERRED_FILES.release(frame_tag(response))
        answered = True
        if completion_lock is not None:
            with completion_lock:
                finished.set()
                if expired.is_set():
                    raise ExecutionUncertain(
                        "SKILL answered just as the request timed out"
                    )
        return response
    finally:
        if completion_lock is not None:
            with completion_lock:
                finished.set()
        if timer is not None:
            timer.cancel()
        if tmp_il_path and transmitted and not answered:
            _DEFERRED_FILES.add(tmp_il_path, tag)
        elif tmp_il_path:
            try:
                os.unlink(tmp_il_path)
            except _OS_ERRORS:
                pass


def _send_resync_probe(probe):
    send_bytes, _tmp_il_path = _prepare_skill(
        probe, new_reply_tag() if _REPLY_TAGS else None)
    _binary(sys.stdout).write(send_bytes)
    _binary(sys.stdout).flush()


def _resync_lane():
    def read_one():
        chunk = _binary(sys.stdin).read(1)
        if chunk:
            _DEFERRED_FILES.observe(chunk)
        return chunk

    try:
        return resynchronize(_send_resync_probe, read_one)
    finally:
        # Untagged replies stay in order: the probe is answered after
        # every earlier load().
        _DEFERRED_FILES.release_untagged()


_RECOVERY.set_resync(_resync_lane)


def _execute_recoverable(skill_code):
    global _RB_CALLS, _RB_ERRORS
    success = False
    try:
        raw = _transmit_and_read(skill_code)
        try:
            result = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ExecutionUncertain("Virtuoso response is not valid UTF-8: %s" % exc)
        success = raw[:1] == b"\x02"
        return result
    finally:
        _RB_CALLS += 1
        if not success:
            _RB_ERRORS += 1
        _emit_stat()

def handle_external_connection(conn, addr):
    try:
        data = _recv_request(conn)
        request_data = json.loads(data.decode("utf-8"))
        request_nonce = request_data.get("nonce")

        # Capability handshake: describe this daemon WITHOUT executing
        # anything (the request carries no "skill" field, so even a
        # pre-token daemon cannot act on it -- it fails with a NAK and
        # the client learns the skew before its first real command).
        if request_data.get("op") == "hello":
            auth_error = _auth_error(request_data, "hello")
            if BRIDGE_TOKEN and auth_error:
                _safe_sendall(conn, _error_reply(auth_error))
                return
            # Without a token the reply goes out unsigned.
            _safe_sendall(conn, _signed_response(
                request_nonce, b"\x02" + _to_bytes(_capabilities_body())))
            return

        if request_data.get("op") in ("submit", "receipt"):
            auth_error = _auth_error(request_data, "recoverable")
            if auth_error:
                _safe_sendall(conn, _error_reply(auth_error))
                return
            request_id = request_data.get("request_id")
            if not valid_request_id(request_id):
                reply = {
                    "request_id": request_id if isinstance(request_id, string_types) else "",
                    "daemon_instance": _RECOVERY.instance_id,
                    "state": "rejected",
                    "diagnostic": "request_id must be exactly 32 lowercase hex characters",
                }
            elif request_data.get("daemon_instance") != _RECOVERY.instance_id:
                reply = {
                    "request_id": request_id,
                    "daemon_instance": _RECOVERY.instance_id,
                    "state": "rejected",
                    "diagnostic": "daemon_instance mismatch; request was not executed",
                }
            elif request_data["op"] == "receipt":
                reply = _RECOVERY.receipt(request_id)
            else:
                reply = _RECOVERY.submit(
                    request_id, request_data["skill"], _execute_recoverable
                )
                # A client may let the reply wait briefly for a quick result.
                wait_ms = request_data.get("wait_ms")
                if (reply.get("state") == "running" and isinstance(wait_ms, int)
                        and not isinstance(wait_ms, bool) and wait_ms > 0):
                    reply = _RECOVERY.wait(request_id, wait_ms / 1000.0)
            _send_recovery_reply(conn, request_nonce, reply)
            return

        auth_error = _auth_error(request_data, "bound" if request_data.get("op") == "execute" else "req")
        if auth_error:
            # Unauthenticated or foreign client: refuse without executing.
            _safe_sendall(conn, _error_reply(auth_error))
            return

        acquired, diagnostic = _RECOVERY.try_begin_legacy()
        if not acquired:
            _safe_sendall(conn, _signed_response(
                request_nonce, _error_reply("BusyError: ", diagnostic)))
            return

        poison = None
        try:
            return_data = _transmit_and_read(
                request_data["skill"], request_data["timeout"]
            )
        except RequestNotStarted as exc:
            return_data = _error_reply(_exception_text(exc))
        except ExecutionUncertain as exc:
            poison = _exception_text(exc) or "legacy execution outcome is unknown"
            return_data = _error_reply(poison)
        except Exception as exc:
            poison = "unexpected legacy failure after possible transmission: " + _exception_text(exc)
            return_data = _error_reply(poison)
        finally:
            _RECOVERY.finish_legacy(poison)

        _safe_sendall(conn, _signed_response(request_nonce, return_data))

        # Stats: count this call and tag as error if SKILL sent NAK
        # (0x15) or the response is empty/malformed.  Throttled emit
        # below pushes the totals to SKILL via stderr.
        global _RB_CALLS, _RB_ERRORS
        _RB_CALLS += 1
        if not return_data or return_data[:1] != b"\x02":
            _RB_ERRORS += 1
        _emit_stat()

    except _JSON_ERROR as exc:
        _safe_sendall(conn, _error_reply("JSONDecodeError: ", _exception_text(exc)))
    except socket.timeout:
        _safe_sendall(conn, b"\x15TimeoutError: incomplete request")
    except Exception as exc:
        traceback.print_exc()
        _safe_sendall(conn, _error_reply(_exception_text(exc)))
    finally:
        _safe_close_connection(conn)


def _request_auth_kind(request_data):
    op = request_data.get("op")
    if op == "hello":
        return "hello"
    if op in ("submit", "receipt"):
        return "recoverable"
    if op == "execute":
        return "bound"
    return "req"


def _reject_connection_limit(conn, reject_slots):
    """Reply to overflow connections without consuming a worker slot or nonce.

    Under token auth, read the request with a short bounded timeout and sign
    the BusyError only after verifying the client's request MAC so legitimate
    clients retry instead of hitting DaemonAuthError while unauthorized peers
    never receive a signed frame.
    """
    try:
        try:
            data = _recv_request(conn, timeout=_BUSY_REJECT_TIMEOUT)
            request_data = json.loads(data.decode("utf-8"))
        except Exception:
            if not BRIDGE_TOKEN:
                _safe_sendall(conn, _BUSY_LIMIT_REPLY)
            return
        if not BRIDGE_TOKEN:
            _safe_sendall(conn, _BUSY_LIMIT_REPLY)
            return
        if not isinstance(request_data, dict):
            return
        kind = _request_auth_kind(request_data)
        auth_error = _auth_error(request_data, kind, consume_nonce=False)
        if auth_error:
            _safe_sendall(conn, _error_reply(auth_error))
            return
        request_nonce = request_data.get("nonce")
        _safe_sendall(conn, _signed_response(request_nonce, _BUSY_LIMIT_REPLY))
    finally:
        _safe_close_connection(conn)
        reject_slots.release()


def _dispatch_overflow_connection(conn, reject_slots):
    """Handle a connection accepted while all worker slots are occupied."""
    if reject_slots.acquire(False):
        rejector = threading.Thread(
            target=_reject_connection_limit,
            args=(conn, reject_slots),
            name="ramic-busy-reject",
        )
        rejector.daemon = True
        try:
            rejector.start()
            return
        except Exception:
            reject_slots.release()
    if not BRIDGE_TOKEN:
        _safe_sendall(conn, _BUSY_LIMIT_REPLY)
    _safe_close_connection(conn)


def _accept_next(server_sock):
    """Accept one client socket, surviving transient errors without crashing."""
    try:
        return server_sock.accept()
    except _OS_ERRORS as exc:
        err = getattr(exc, "errno", None)
        if err is None and exc.args and isinstance(exc.args[0], int):
            err = exc.args[0]
        if err in _TRANSIENT_ACCEPT_ERRNOS:
            try:
                sys.stderr.write("[RB-accept] transient accept error (%s); continuing\n" % (exc,))
                sys.stderr.flush()
            except Exception:
                pass
            return None
        if err in _RESOURCE_ACCEPT_ERRNOS:
            try:
                sys.stderr.write("[RB-accept] fd limit reached (%s); backing off\n" % (exc,))
                sys.stderr.flush()
            except Exception:
                pass
            time.sleep(0.05)
            return None
        try:
            sys.stderr.write("[RB-accept] fatal accept error (%s); stopping listener\n" % (exc,))
            sys.stderr.flush()
        except Exception:
            pass
        return _ACCEPT_STOP


def _connection_thread(conn, addr, slots):
    try:
        handle_external_connection(conn, addr)
    finally:
        slots.release()

def start_server():
    global PORT, _INSTANCE_LEASE
    # Python 2 sockets are not context managers.
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if PORT == 0 or os.environ.get("RB_AUTO_PORT") == "1":
            try:
                from ramic_registry import bind_instance
            except ImportError:
                from virtuoso_bridge.virtuoso.basic.resources.ramic_registry import bind_instance
            try:
                _INSTANCE_LEASE = bind_instance(
                    s, HOST, PORT, pid=virtuoso_pid, backlog=_LISTEN_BACKLOG,
                    work_dir=os.environ.get("RB_VIRTUOSO_WORK_DIR") or os.getcwd())
            except _OS_ERRORS as exc:
                if getattr(exc, "errno", None) == errno.EADDRINUSE:
                    sys.stderr.write("ERROR: Requested port is already in use; clear the explicit fixed-port request or choose a free port.\n")
                    raise SystemExit(1)
                raise
            PORT = _INSTANCE_LEASE.metadata["port"]
        else:
            try:
                s.bind((HOST, PORT))
            except socket.error as exc:
                if getattr(exc, "errno", None) == errno.EADDRINUSE:
                    sys.stderr.write("ERROR: Port %s is already in use. Leave the existing session running; load the automatic bootstrap or use RBSetPort(port).\n" % PORT)
                    raise SystemExit(1)
                raise
            s.listen(_LISTEN_BACKLOG)
        # Banner -- SKILL side parses this from stderr to populate
        # RBLastPid / RBLastBind / RBLastHost / RBLastIP for the monitor
        # display.  Format is frozen:
        #   "[RB-banner] pid=N bind=H:P host=NAME ip=A.B.C.D"
        try:
            _hn = socket.gethostname() or "unknown"
        except Exception:
            _hn = "unknown"
        # Best-effort outward-facing IPv4: ask the kernel which source
        # IP it would pick for outbound traffic.  UDP connect() sends
        # nothing on the wire, it just runs the route lookup so that
        # getsockname() returns the chosen local address.  Bypasses
        # /etc/hosts entries that map hostname to 127.0.0.1.
        _ip = ""
        try:
            _probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                _probe.connect(("8.8.8.8", 80))
                _ip = _probe.getsockname()[0]
            finally:
                _probe.close()
        except Exception:
            try:
                _ip = socket.gethostbyname(socket.gethostname())
            except Exception:
                _ip = ""
        sys.stderr.write(
            "[RB-banner] pid={pid} bind={host}:{port} host={hn} ip={ip} auth={auth}\n".format(
                pid=os.getpid(), host=HOST, port=PORT, hn=_hn, ip=(_ip or "unknown"),
                auth=("on" if BRIDGE_TOKEN else "off"),
            )
        )
        sys.stderr.flush()
        start_pipe_monitor(stdin_fd)
        slots = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        reject_slots = threading.BoundedSemaphore(_MAX_BUSY_REJECTORS)
        while True:
            accepted = _accept_next(s)
            if accepted is None:
                continue
            if accepted is _ACCEPT_STOP:
                break
            conn, addr = accepted
            try:
                conn.settimeout(_CONNECTION_TIMEOUT)
            except _OS_ERRORS:
                _safe_close_connection(conn)
                continue
            if not slots.acquire(False):
                _dispatch_overflow_connection(conn, reject_slots)
                continue
            worker = threading.Thread(
                target=_connection_thread, args=(conn, addr, slots),
                name="ramic-connection",
            )
            worker.daemon = True
            try:
                worker.start()
            except Exception:
                slots.release()
                _safe_close_connection(conn)
    finally:
        s.close()


if __name__ == "__main__":
    if _owner is not None:
        _owner.start_monitor()
    start_server()
