#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Self-contained outbound Relay Agent for Linux IC/EDA servers (Python 2.7 & 3.6+).

Zero third-party dependencies. Can be run either as part of an installed
``virtuoso-bridge-lite`` package (``virtuoso-bridge relay-agent ...``) OR copied
as a single standalone file onto restricted CentOS 7 / RHEL / Rocky Linux EDA
servers with no root, no SSH, no inbound ports, and no pip/venv:

    python relay_agent.py --config ~/.virtuoso-bridge/relay_agent.json

Wire-compatible with both ``virtuoso-bridge relay-server`` and VBR Relay (v0.2.0).
"""

from __future__ import print_function

import argparse
import base64
import errno
import hashlib
import json
import os
import posixpath
import select
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

try:
    import fcntl
    import pty
    import termios
except ImportError:
    fcntl = None  # type: ignore
    pty = None  # type: ignore
    termios = None  # type: ignore

try:
    from urllib.parse import urlparse
except ImportError:
    from urlparse import urlparse  # type: ignore

PY2 = sys.version_info[0] == 2
if PY2:
    text_type = unicode  # type: ignore  # noqa: F821
    binary_type = str
else:
    text_type = str
    binary_type = bytes

PROTOCOL_VERSION = "0.2.0"

# Multiplexed binary frame types (identical to VBR protocol v0.2.0)
FRAME_RPC_REQ = 1
FRAME_RPC_RESP = 2
FRAME_HEARTBEAT = 3
FRAME_STREAM_OPEN = 4
FRAME_STREAM_DATA = 5
FRAME_STREAM_CLOSE = 6
FRAME_STREAM_ACK = 7
FRAME_REGISTER = 8
FRAME_REGISTER_ACK = 9
FRAME_ERROR = 10
FRAME_STREAM_HALF_CLOSE = 11
FRAME_PTY_OPEN = 12
FRAME_PTY_DATA = 13
FRAME_PTY_RESIZE = 14
FRAME_PTY_CLOSE = 15
FRAME_PTY_ACK = 16


def _to_bytes(val):
    if isinstance(val, binary_type):
        return val
    return val.encode("utf-8")


def _to_text(val):
    if isinstance(val, text_type):
        return val
    return val.decode("utf-8", "replace")


def _json_bytes(obj):
    return _to_bytes(json.dumps(obj, ensure_ascii=False))


def _encode_frame(ftype, sid, payload):
    return struct.pack("!BI", ftype, sid) + _to_bytes(payload)


def _decode_frame(raw):
    if len(raw) < 5:
        return 0, 0, b""
    ftype, sid = struct.unpack("!BI", raw[:5])
    return ftype, sid, raw[5:]


def _mask_bytes(data, mask):
    if PY2:
        m0, m1, m2, m3 = ord(mask[0]), ord(mask[1]), ord(mask[2]), ord(mask[3])
        ms = (m0, m1, m2, m3)
        return "".join(chr(ord(b) ^ ms[i & 3]) for i, b in enumerate(data))
    out = bytearray(len(data))
    m0, m1, m2, m3 = mask[0], mask[1], mask[2], mask[3]
    ms = (m0, m1, m2, m3)
    for i, b in enumerate(data):
        out[i] = b ^ ms[i & 3]
    return bytes(out)


def _recv_exact(sock, n):
    chunks = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise EOFError("websocket closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _ws_send(sock, lock, opcode, payload):
    payload = _to_bytes(payload)
    mask = os.urandom(4)
    plen = len(payload)
    b0 = 0x80 | (opcode & 0x0F)
    if plen < 126:
        header = struct.pack("!BB", b0, 0x80 | plen)
    elif plen <= 0xFFFF:
        header = struct.pack("!BBH", b0, 0x80 | 126, plen)
    else:
        header = struct.pack("!BBQ", b0, 0x80 | 127, plen)
    frame = header + mask + _mask_bytes(payload, mask)
    with lock:
        sock.sendall(frame)


def _ws_read(sock, send_lock):
    while True:
        hdr = _recv_exact(sock, 2)
        b0 = ord(hdr[0]) if PY2 else hdr[0]
        b1 = ord(hdr[1]) if PY2 else hdr[1]
        op = b0 & 0x0F
        masked = (b1 & 0x80) != 0
        plen = b1 & 0x7F
        if plen == 126:
            plen = struct.unpack("!H", _recv_exact(sock, 2))[0]
        elif plen == 127:
            plen = struct.unpack("!Q", _recv_exact(sock, 8))[0]
        mask = _recv_exact(sock, 4) if masked else b""
        payload = _recv_exact(sock, plen) if plen else b""
        if masked:
            payload = _mask_bytes(payload, mask)
        if op == 0x9:  # WebSocket Ping -> Pong
            try:
                _ws_send(sock, send_lock, 0xA, payload)
            except Exception:
                pass
            continue
        if op == 0xA:  # WebSocket Pong
            continue
        if op == 0x8:  # WebSocket Close
            raise EOFError("websocket close frame received")
        return op, payload


def _normalize_fp(fp):
    s = (fp or "").strip().lower()
    if s.startswith("sha256:"):
        s = s[7:]
    return s.replace(":", "").replace(" ", "")


def _wrap_tls(raw_sock, host, tls_fingerprint, tls_ca_file, insecure_skip_verify):
    expected_fp = _normalize_fp(tls_fingerprint)
    use_unverified = bool(expected_fp or insecure_skip_verify)
    if hasattr(ssl, "SSLContext"):
        proto = getattr(ssl, "PROTOCOL_TLS_CLIENT", getattr(ssl, "PROTOCOL_TLSv1_2", ssl.PROTOCOL_SSLv23))
        ctx = ssl.SSLContext(proto)
        if hasattr(ssl, "OP_NO_SSLv2"):
            ctx.options |= ssl.OP_NO_SSLv2
        if hasattr(ssl, "OP_NO_SSLv3"):
            ctx.options |= ssl.OP_NO_SSLv3
        if use_unverified:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        else:
            ctx.verify_mode = ssl.CERT_REQUIRED
            if tls_ca_file:
                ctx.load_verify_locations(cafile=tls_ca_file)
            elif hasattr(ctx, "load_default_certs"):
                ctx.load_default_certs()
        try:
            wrapped = ctx.wrap_socket(raw_sock, server_hostname=host)
        except TypeError:
            wrapped = ctx.wrap_socket(raw_sock)
    else:
        # Fallback for ancient Python 2.7 builds without SSLContext
        cert_reqs = ssl.CERT_NONE if use_unverified else ssl.CERT_REQUIRED
        wrapped = ssl.wrap_socket(
            raw_sock,
            ca_certs=(tls_ca_file or None),
            cert_reqs=cert_reqs,
            ssl_version=getattr(ssl, "PROTOCOL_TLSv1_2", ssl.PROTOCOL_SSLv23),
        )
    if expected_fp:
        der = wrapped.getpeercert(binary_form=True)
        if not der:
            wrapped.close()
            raise RuntimeError("Relay presented no TLS certificate")
        actual_fp = hashlib.sha256(der).hexdigest().lower()
        if actual_fp != expected_fp:
            wrapped.close()
            raise RuntimeError(
                "Relay TLS fingerprint mismatch: expected sha256:%s, got sha256:%s"
                % (expected_fp, actual_fp)
            )
    return wrapped


def _log(msg):
    ts = time.strftime("%Y/%m/%d %H:%M:%S", time.gmtime())
    sys.stderr.write("[relay-agent] %s %s\n" % (ts, msg))
    sys.stderr.flush()


def _detect_spectre(configured_bin):
    candidates = []
    if configured_bin:
        candidates.append(configured_bin)
    for p in os.environ.get("PATH", "").split(os.pathsep):
        if p:
            candidates.append(os.path.join(p, "spectre"))
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return configured_bin or ""


def _discover_virtuoso_instances(default_port):
    """Passive scan of loopback listening RAMIC daemon ports via /proc/net/tcp (no intrusive connect)."""
    instances = []
    seen = set()
    try:
        with open("/proc/net/tcp", "r") as fh:
            for line in fh.readlines()[1:]:
                parts = line.split()
                if len(parts) < 4 or parts[3] != "0A":  # TCP_LISTEN
                    continue
                addr_hex, port_hex = parts[1].split(":")
                port = int(port_hex, 16)
                is_loop = addr_hex in ("0100007F", "00000000")
                if is_loop and (port == int(default_port or 0) or 65400 <= port <= 65500):
                    if port not in seen:
                        seen.add(port)
                        instances.append({
                            "port": port,
                            "host": "127.0.0.1",
                            "reachable": True,
                        })
    except Exception:
        pass
    return instances


class WorkspaceFS(object):
    """Path-sandboxed file manager compatible with VBR fs.* RPCs."""

    def __init__(self, roots):
        resolved = []
        for r in (roots or [os.path.expanduser("~"), "/tmp"]):
            if not r:
                continue
            rp = os.path.realpath(os.path.expanduser(r))
            if rp not in resolved:
                resolved.append(rp)
        self.roots = resolved

    def resolve(self, target):
        if not target:
            raise ValueError("path is required")
        expanded = os.path.expanduser(target)
        if not os.path.isabs(expanded):
            expanded = os.path.join(self.roots[0], expanded)
        # Resolve parent if leaf does not exist yet
        if os.path.exists(expanded):
            real = os.path.realpath(expanded)
        else:
            parent = os.path.realpath(os.path.dirname(expanded))
            real = os.path.join(parent, os.path.basename(expanded))
        for root in self.roots:
            sep = os.sep
            if real == root or real.startswith(root.rstrip(sep) + sep):
                return real
        raise OSError(errno.EACCES, "path %r is outside allowed workspace_roots %r" % (target, self.roots))

    def _file_sha256(self, path):
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            while True:
                buf = fh.read(65536)
                if not buf:
                    break
                h.update(buf)
        return h.hexdigest()

    def stat(self, path, with_sha256=False):
        real = self.resolve(path)
        st = os.stat(real)
        is_dir = os.path.isdir(real)
        res = {
            "path": real,
            "name": os.path.basename(real),
            "size": st.st_size,
            "is_dir": is_dir,
            "mode": oct(st.st_mode & 0o777),
            "mtime": int(st.st_mtime),
        }
        if with_sha256 and not is_dir:
            res["sha256"] = self._file_sha256(real)
        return res

    def list_dir(self, path):
        real = self.resolve(path)
        entries = []
        for name in sorted(os.listdir(real)):
            full = os.path.join(real, name)
            try:
                st = os.lstat(full)
                entries.append({
                    "name": name,
                    "path": full,
                    "size": st.st_size,
                    "is_dir": os.path.isdir(full),
                    "mtime": int(st.st_mtime),
                })
            except OSError:
                continue
        return {"path": real, "entries": entries, "count": len(entries)}

    def mkdir(self, path):
        real = self.resolve(path)
        if not os.path.isdir(real):
            os.makedirs(real)
        return {"path": real, "ok": True}

    def delete(self, path, recursive=False):
        real = self.resolve(path)
        if real in self.roots:
            raise OSError(errno.EACCES, "refusing to delete workspace root: %s" % real)
        if os.path.isdir(real) and not os.path.islink(real):
            if recursive:
                shutil.rmtree(real)
            else:
                os.rmdir(real)
        elif os.path.lexists(real):
            os.remove(real)
        return {"path": real, "deleted": True}

    def read(self, path, offset=0, limit=2097152, encoding="utf-8"):
        real = self.resolve(path)
        if os.path.isdir(real):
            raise ValueError("%s is a directory" % real)
        size = os.path.getsize(real)
        offset = max(0, int(offset or 0))
        limit = int(limit or 2097152)
        if limit <= 0 or limit > 8 * 1024 * 1024:
            limit = 2 * 1024 * 1024
        with open(real, "rb") as fh:
            if offset:
                fh.seek(offset)
            data = fh.read(limit)
        sha = hashlib.sha256(data).hexdigest()
        out = {
            "path": real,
            "size": size,
            "offset": offset,
            "read_bytes": len(data),
            "eof": (offset + len(data)) >= size,
            "chunk_sha256": sha,
        }
        if str(encoding).lower() == "base64":
            out["encoding"] = "base64"
            out["content"] = _to_text(base64.b64encode(data))
        else:
            out["encoding"] = "utf-8"
            out["content"] = _to_text(data)
        return out

    def write(self, path, content, encoding="utf-8", offset=0, truncate=False, create_dirs=True, expected_sha256=""):
        real = self.resolve(path)
        if str(encoding).lower() == "base64":
            data = base64.b64decode(_to_bytes(content))
        else:
            data = _to_bytes(content)
        actual_sha = hashlib.sha256(data).hexdigest()
        if expected_sha256 and actual_sha.lower() != expected_sha256.lower():
            raise ValueError("sha256 mismatch: expected %s, got %s" % (expected_sha256, actual_sha))
        if create_dirs:
            parent = os.path.dirname(real)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent)
        offset = int(offset or 0)
        if offset == 0 and (truncate or not os.path.exists(real)):
            with open(real, "wb") as fh:
                fh.write(data)
        else:
            mode = "r+b" if os.path.exists(real) else "wb"
            with open(real, mode) as fh:
                if truncate:
                    fh.truncate(0)
                if offset:
                    fh.seek(offset)
                fh.write(data)
        return {
            "path": real,
            "written_bytes": len(data),
            "size": os.path.getsize(real),
            "sha256": actual_sha,
        }

    def pack_targz(self, source_path):
        real = self.resolve(source_path)
        tmp_dir = "/tmp" if os.path.isdir("/tmp") else tempfile.gettempdir()
        fd, out_path = tempfile.mkstemp(prefix="vb-relay-pack-", suffix=".tar.gz", dir=tmp_dir)
        os.close(fd)
        file_count = 0
        try:
            with tarfile.open(out_path, "w:gz") as tf:
                if os.path.isdir(real):
                    for dirpath, dirnames, filenames in os.walk(real):
                        for name in sorted(dirnames) + sorted(filenames):
                            full = os.path.join(dirpath, name)
                            rel = os.path.relpath(full, real).replace("\\", "/")
                            tf.add(full, arcname=rel, recursive=False)
                            if os.path.isfile(full):
                                file_count += 1
                else:
                    tf.add(real, arcname=os.path.basename(real), recursive=False)
                    file_count = 1
        except Exception:
            try:
                os.remove(out_path)
            except OSError:
                pass
            raise
        return {
            "archive_path": out_path,
            "source_path": real,
            "file_count": file_count,
            "size": os.path.getsize(out_path),
            "sha256": self._file_sha256(out_path),
        }

    def unpack_targz(self, archive_path, target_dir, remove_archive=False):
        arch = self.resolve(archive_path)
        target = self.resolve(target_dir)
        if not os.path.isdir(target):
            os.makedirs(target)
        extracted = 0
        with tarfile.open(arch, "r:gz") as tf:
            for member in tf.getmembers():
                # Reject path traversal
                norm = posixpath.normpath(member.name.lstrip("/"))
                if norm.startswith("..") or "/../" in norm:
                    raise OSError(errno.EACCES, "unsafe tar path: %s" % member.name)
                dest = os.path.realpath(os.path.join(target, norm))
                sep = os.sep
                if not (dest == target or dest.startswith(target.rstrip(sep) + sep)):
                    raise OSError(errno.EACCES, "tar entry escapes target dir: %s" % member.name)
                tf.extract(member, target)
                if member.isfile():
                    extracted += 1
        if remove_archive:
            try:
                os.remove(arch)
            except OSError:
                pass
        return {"target_dir": target, "extracted_files": extracted}


class RelayAgent(object):
    """Outbound WebSocket agent connecting a Linux IC server to a Relay server."""

    def __init__(self, cfg):
        self.relay_url = cfg["relay_url"].rstrip("/")
        self.worker_token = cfg["worker_token"]
        self.device_id = cfg["device_id"]
        self.tags = cfg.get("tags") or ["linux", "python-agent"]
        self.tls_fingerprint = cfg.get("tls_fingerprint", "")
        self.tls_ca_file = cfg.get("tls_ca_file", "")
        self.insecure_skip_verify = bool(cfg.get("insecure_skip_verify", False))
        self.default_virtuoso_port = int(cfg.get("default_virtuoso_port") or 65432)
        self.cadence_cshrc = cfg.get("cadence_cshrc", "")
        self.cadence_env_shell = cfg.get("cadence_env_shell", "sh") or "sh"
        self.spectre_bin = cfg.get("spectre_bin", "")
        self.allow_terminal = bool(cfg.get("allow_terminal", True))
        self.heartbeat_sec = max(3, int(cfg.get("heartbeat_sec") or 10))
        self.fs = WorkspaceFS(cfg.get("workspace_roots") or [os.path.expanduser("~"), "/tmp"])

        self._stop = threading.Event()
        self._state_lock = threading.Lock()
        self._streams = {}  # sid -> socket
        self._ptys = {}     # sid -> (master_fd, pid)

    def stop(self):
        self._stop.set()

    def _connect_ws(self):
        parsed = urlparse(self.relay_url)
        host = parsed.hostname or ""
        is_tls = parsed.scheme in ("https", "wss")
        port = parsed.port or (443 if is_tls else 80)
        raw = socket.create_connection((host, port), timeout=15)
        raw.settimeout(None)
        if is_tls:
            sock = _wrap_tls(
                raw, host, self.tls_fingerprint, self.tls_ca_file, self.insecure_skip_verify
            )
        else:
            sock = raw

        ws_key = _to_text(base64.b64encode(os.urandom(16)))
        base_path = parsed.path.rstrip("/")
        ws_path = base_path + "/ws/worker"
        req = (
            "GET %s HTTP/1.1\r\n"
            "Host: %s:%d\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Authorization: Bearer %s\r\n\r\n"
            % (ws_path, host, port, ws_key, self.worker_token)
        )
        sock.sendall(_to_bytes(req))

        hdr = b""
        while b"\r\n\r\n" not in hdr:
            ch = sock.recv(1)
            if not ch:
                sock.close()
                raise RuntimeError("Relay closed connection during WebSocket handshake")
            hdr += ch
        status_line = _to_text(hdr.split(b"\r\n", 1)[0])
        if " 101 " not in status_line:
            sock.close()
            raise RuntimeError("WebSocket upgrade failed: %s" % status_line)
        return sock

    def _build_register_payload(self):
        return {
            "device_id": self.device_id,
            "username": os.environ.get("USER") or os.environ.get("LOGNAME") or "unknown",
            "hostname": socket.gethostname(),
            "os": "linux",
            "arch": os.uname()[4] if hasattr(os, "uname") else "x86_64",
            "worker_version": PROTOCOL_VERSION + "-py",
            "tags": self.tags,
            "workspace_roots": list(self.fs.roots),
            "instances": _discover_virtuoso_instances(self.default_virtuoso_port),
            "spectre_bin": _detect_spectre(self.spectre_bin),
            "allow_terminal": self.allow_terminal,
            "capabilities": ["tcp_tunnel", "terminal", "pty", "fs", "python_agent"],
        }

    def run_forever(self):
        backoff = 1.0
        while not self._stop.is_set():
            try:
                _log("connecting to %s as device=%s..." % (self.relay_url, self.device_id))
                sock = self._connect_ws()
                backoff = 1.0
                self._serve_session(sock)
            except Exception as exc:
                if self._stop.is_set():
                    break
                _log("connection error: %s; reconnecting in %.1fs..." % (exc, backoff))
                self._stop.wait(backoff)
                backoff = min(30.0, backoff * 1.8)

    def _serve_session(self, sock):
        send_lock = threading.Lock()
        session_done = threading.Event()

        # Register worker with Relay
        reg = self._build_register_payload()
        _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_REGISTER, 0, _json_bytes(reg)))

        # Wait for REGISTER_ACK
        _, ack_raw = _ws_read(sock, send_lock)
        ftype, _, ack_body = _decode_frame(ack_raw)
        if ftype != FRAME_REGISTER_ACK:
            sock.close()
            raise RuntimeError("expected FRAME_REGISTER_ACK, got %d" % ftype)
        ack = json.loads(_to_text(ack_body))
        if not ack.get("ok"):
            sock.close()
            raise RuntimeError("registration rejected: %s" % ack)
        _log("registered with relay: %s (instances=%d, spectre=%s)" % (
            json.dumps(ack, sort_keys=True),
            len(reg["instances"]),
            reg["spectre_bin"] or "none",
        ))

        def _heartbeat_loop():
            while not session_done.wait(self.heartbeat_sec):
                if self._stop.is_set():
                    break
                hb = {
                    "device_id": self.device_id,
                    "instances": _discover_virtuoso_instances(self.default_virtuoso_port),
                    "active_jobs": 0,
                    "timestamp_unix": int(time.time()),
                }
                try:
                    _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_HEARTBEAT, 0, _json_bytes(hb)))
                except Exception:
                    break

        hb_thread = threading.Thread(target=_heartbeat_loop)
        hb_thread.daemon = True
        hb_thread.start()

        try:
            while not self._stop.is_set():
                _, raw = _ws_read(sock, send_lock)
                ftype, sid, body = _decode_frame(raw)
                if ftype == FRAME_RPC_REQ:
                    t = threading.Thread(target=self._handle_rpc, args=(sock, send_lock, body))
                    t.daemon = True
                    t.start()
                elif ftype == FRAME_STREAM_OPEN:
                    t = threading.Thread(target=self._handle_stream_open, args=(sock, send_lock, sid, body))
                    t.daemon = True
                    t.start()
                elif ftype == FRAME_STREAM_DATA:
                    self._handle_stream_data(sid, body)
                elif ftype == FRAME_STREAM_HALF_CLOSE:
                    self._handle_stream_half_close(sid)
                elif ftype == FRAME_STREAM_CLOSE:
                    self._handle_stream_close(sid)
                elif ftype == FRAME_PTY_OPEN:
                    t = threading.Thread(target=self._handle_pty_open, args=(sock, send_lock, sid, body))
                    t.daemon = True
                    t.start()
                elif ftype == FRAME_PTY_DATA:
                    self._handle_pty_data(sid, body)
                elif ftype == FRAME_PTY_RESIZE:
                    self._handle_pty_resize(sid, body)
                elif ftype == FRAME_PTY_CLOSE:
                    self._handle_pty_close(sid)
                elif ftype == FRAME_HEARTBEAT:
                    pass
        finally:
            session_done.set()
            self._cleanup_all_streams_and_ptys()
            try:
                sock.close()
            except Exception:
                pass

    def _cleanup_all_streams_and_ptys(self):
        with self._state_lock:
            streams = list(self._streams.values())
            self._streams.clear()
            ptys = list(self._ptys.values())
            self._ptys.clear()
        for tc in streams:
            try:
                tc.close()
            except Exception:
                pass
        for mfd, pid in ptys:
            try:
                os.close(mfd)
            except Exception:
                pass
            try:
                os.killpg(pid, signal.SIGHUP)
            except Exception:
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass

    # --- RPC dispatch ---

    def _handle_rpc(self, sock, send_lock, body):
        t0 = time.time()
        req = json.loads(_to_text(body))
        req_id = req.get("req_id", "")
        method = req.get("method", "")
        params = req.get("params") or {}
        resp = {"req_id": req_id, "ok": False}
        try:
            result = self._dispatch_rpc(method, params)
            resp["ok"] = True
            resp["result"] = result
        except Exception as exc:
            resp["ok"] = False
            resp["error"] = str(exc)
        resp["duration_ms"] = round((time.time() - t0) * 1000.0, 2)
        try:
            _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_RPC_RESP, 0, _json_bytes(resp)))
        except Exception:
            pass

    def _dispatch_rpc(self, method, params):
        if method == "worker.ping":
            return {"pong": True, "device_id": self.device_id, "timestamp": int(time.time())}
        if method == "worker.status":
            return self._build_register_payload()
        if method == "bridge.instances":
            return {"instances": _discover_virtuoso_instances(self.default_virtuoso_port)}
        if method == "terminal.exec":
            return self._rpc_terminal_exec(params)
        if method == "fs.stat":
            return self.fs.stat(params.get("path", ""), with_sha256=bool(params.get("with_sha256")))
        if method == "fs.list":
            return self.fs.list_dir(params.get("path", ""))
        if method == "fs.mkdir":
            return self.fs.mkdir(params.get("path", ""))
        if method == "fs.delete":
            return self.fs.delete(params.get("path", ""), recursive=bool(params.get("recursive")))
        if method == "fs.read":
            return self.fs.read(
                params.get("path", ""),
                offset=params.get("offset", 0),
                limit=params.get("limit", 2097152),
                encoding=params.get("encoding", "utf-8"),
            )
        if method == "fs.write":
            return self.fs.write(
                params.get("path", ""),
                params.get("content", ""),
                encoding=params.get("encoding", "utf-8"),
                offset=params.get("offset", 0),
                truncate=bool(params.get("truncate", False)),
                create_dirs=bool(params.get("create_dirs", True)),
                expected_sha256=params.get("expected_sha256", ""),
            )
        if method == "fs.pack_targz":
            return self.fs.pack_targz(params.get("path", ""))
        if method == "fs.unpack_targz":
            return self.fs.unpack_targz(
                params.get("archive_path", ""),
                params.get("target_dir", ""),
                remove_archive=bool(params.get("remove_archive", False)),
            )
        raise ValueError("unsupported RPC method on relay_agent: %s" % method)

    def _wrap_cadence_command(self, cmd, shell_bin, source_cadence):
        if not source_cadence or not self.cadence_cshrc:
            return shell_bin, cmd
        env_script = self.cadence_cshrc
        if self.cadence_env_shell.lower() in ("csh", "tcsh"):
            csh = "/bin/csh" if os.path.exists("/bin/csh") else "/bin/tcsh"
            return csh, "source '%s'; %s" % (env_script.replace("'", "'\\''"), cmd)
        return shell_bin, ". '%s'; %s" % (env_script.replace("'", "'\\''"), cmd)

    def _rpc_terminal_exec(self, params):
        if not self.allow_terminal:
            raise OSError(errno.EACCES, "terminal.exec is disabled on this relay agent")
        cmd = params.get("command", "")
        if not cmd:
            raise ValueError("command is required")
        cwd = params.get("cwd") or None
        if cwd:
            cwd = os.path.expanduser(cwd)
        timeout_sec = float(params.get("timeout_sec") or 60.0)
        if os.name == "nt":
            shell_argv = ["cmd.exe", "/c", cmd]
        else:
            req_shell = (params.get("shell") or "").strip()
            if req_shell in ("", "bash"):
                shell_bin = "/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh"
            elif req_shell in ("sh", "/bin/sh"):
                shell_bin = "/bin/sh"
            elif os.path.exists(req_shell):
                shell_bin = req_shell
            else:
                shell_bin = "/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh"
            source_cadence = bool(params.get("source_cadence_env", False))
            shell_bin, full_cmd = self._wrap_cadence_command(cmd, shell_bin, source_cadence)
            shell_argv = [shell_bin, "-c", full_cmd]

        env = os.environ.copy()
        extra_env = params.get("env") or {}
        for k, v in extra_env.items():
            env[str(k)] = str(v)

        preexec = getattr(os, "setsid", None) if os.name != "nt" else None
        detached = bool(params.get("detached", False))
        if detached:
            log_path = params.get("log_path") or os.path.join(
                tempfile.gettempdir(), "vb-bg-%d.log" % int(time.time())
            )
            log_path = os.path.expanduser(log_path)
            log_f = open(log_path, "ab")
            devnull = open(os.devnull, "rb")
            try:
                proc = subprocess.Popen(
                    shell_argv,
                    cwd=cwd,
                    env=env,
                    stdin=devnull,
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                    preexec_fn=preexec,
                )
            finally:
                devnull.close()
                log_f.close()
            return {"pid": proc.pid, "log_path": log_path, "detached": True, "returncode": 0, "exit_code": 0}

        stdin_bytes = None
        if params.get("stdin_b64"):
            stdin_bytes = base64.b64decode(_to_bytes(params["stdin_b64"]))

        devnull = None if stdin_bytes is not None else open(os.devnull, "rb")
        try:
            proc = subprocess.Popen(
                shell_argv,
                cwd=cwd,
                env=env,
                stdin=(subprocess.PIPE if stdin_bytes is not None else devnull),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                preexec_fn=preexec,
            )
        finally:
            if devnull is not None:
                devnull.close()

        timed_out = [False]

        def _killer():
            timed_out[0] = True
            try:
                if os.name != "nt":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

        timer = threading.Timer(timeout_sec, _killer)
        timer.daemon = True
        timer.start()
        try:
            out_b, err_b = proc.communicate(stdin_bytes)
        finally:
            timer.cancel()

        if timed_out[0]:
            raise RuntimeError("command timed out after %.1fs" % timeout_sec)

        res = {
            "returncode": proc.returncode,
            "exit_code": proc.returncode,
            "stderr": _to_text(err_b),
        }
        if params.get("binary_stdout"):
            res["stdout_b64"] = _to_text(base64.b64encode(out_b))
            res["stdout"] = ""
        else:
            res["stdout"] = _to_text(out_b)
        return res

    # --- Multiplexed TCP stream tunnel (supports SHUT_WR half-close) ---

    def _handle_stream_open(self, sock, send_lock, sid, body):
        req = json.loads(_to_text(body))
        host = req.get("target_host") or "127.0.0.1"
        port = int(req.get("target_port") or 0)
        if host not in ("127.0.0.1", "localhost", "::1"):
            ack = {"ok": False, "error": "only loopback targets allowed"}
            _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_STREAM_ACK, sid, _json_bytes(ack)))
            return
        try:
            tc = socket.create_connection((host, port), timeout=10)
            tc.settimeout(None)
        except Exception as exc:
            ack = {"ok": False, "error": str(exc)}
            _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_STREAM_ACK, sid, _json_bytes(ack)))
            return

        with self._state_lock:
            self._streams[sid] = tc
        _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_STREAM_ACK, sid, _json_bytes({"ok": True})))

        try:
            while True:
                data = tc.recv(32768)
                if not data:
                    break
                _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_STREAM_DATA, sid, data))
        except Exception:
            pass
        finally:
            with self._state_lock:
                self._streams.pop(sid, None)
            try:
                tc.close()
            except Exception:
                pass
            try:
                _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_STREAM_CLOSE, sid, b""))
            except Exception:
                pass

    def _handle_stream_data(self, sid, data):
        with self._state_lock:
            tc = self._streams.get(sid)
        if tc is not None:
            try:
                tc.sendall(data)
            except Exception:
                self._handle_stream_close(sid)

    def _handle_stream_half_close(self, sid):
        with self._state_lock:
            tc = self._streams.get(sid)
        if tc is not None:
            try:
                tc.shutdown(socket.SHUT_WR)
            except Exception:
                pass

    def _handle_stream_close(self, sid):
        with self._state_lock:
            tc = self._streams.pop(sid, None)
        if tc is not None:
            try:
                tc.close()
            except Exception:
                pass

    # --- Interactive Linux PTY sessions ---

    def _set_pty_winsize(self, fd, rows, cols):
        try:
            ws = struct.pack("HHHH", int(rows or 24), int(cols or 80), 0, 0)
            fcntl.ioctl(fd, termios.TIOCSWINSZ, ws)
        except Exception:
            pass

    def _handle_pty_open(self, sock, send_lock, sid, body):
        if not self.allow_terminal:
            ack = {"ok": False, "error": "terminal/pty disabled on this relay agent"}
            _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_PTY_ACK, sid, _json_bytes(ack)))
            return
        if pty is None or fcntl is None or termios is None:
            ack = {"ok": False, "error": "PTY is only supported on POSIX/Linux hosts"}
            _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_PTY_ACK, sid, _json_bytes(ack)))
            return
        req = json.loads(_to_text(body))
        rows = int(req.get("rows") or 24)
        cols = int(req.get("cols") or 80)
        cwd = req.get("cwd") or os.path.expanduser("~")
        shell_bin = req.get("shell") or os.environ.get("SHELL") or "/bin/bash"
        if not os.path.exists(shell_bin):
            shell_bin = "/bin/sh"
        source_cadence = bool(req.get("source_cadence_env", False))

        try:
            master_fd, slave_fd = pty.openpty()
            self._set_pty_winsize(slave_fd, rows, cols)
            env = os.environ.copy()
            env["TERM"] = req.get("term") or "xterm-256color"
            for k, v in (req.get("env") or {}).items():
                env[str(k)] = str(v)

            if source_cadence and self.cadence_cshrc:
                if self.cadence_env_shell.lower() in ("csh", "tcsh"):
                    csh = "/bin/csh" if os.path.exists("/bin/csh") else "/bin/tcsh"
                    init_cmd = "source '%s'; exec %s -i" % (
                        self.cadence_cshrc.replace("'", "'\\''"), shell_bin
                    )
                    argv = [csh, "-c", init_cmd]
                else:
                    init_cmd = ". '%s'; exec %s -i" % (
                        self.cadence_cshrc.replace("'", "'\\''"), shell_bin
                    )
                    argv = [shell_bin, "-c", init_cmd]
            else:
                argv = [shell_bin, "-i"]

            def _preexec():
                os.setsid()
                # fd 0 is already dup2'd to slave_fd even on Python 2.7 where
                # close_fds=True closes slave_fd before preexec_fn runs.
                fcntl.ioctl(0, termios.TIOCSCTTY, 0)

            proc = subprocess.Popen(
                argv,
                cwd=cwd if os.path.isdir(cwd) else None,
                env=env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
                preexec_fn=_preexec,
            )
            os.close(slave_fd)
        except Exception as exc:
            ack = {"ok": False, "error": str(exc)}
            _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_PTY_ACK, sid, _json_bytes(ack)))
            return

        with self._state_lock:
            self._ptys[sid] = (master_fd, proc.pid)
        _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_PTY_ACK, sid, _json_bytes({"ok": True, "pid": proc.pid})))

        try:
            while True:
                rlist, _, _ = select.select([master_fd], [], [], 1.0)
                if rlist:
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError as e:
                        if e.errno == errno.EIO:
                            break
                        raise
                    if not chunk:
                        break
                    _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_PTY_DATA, sid, chunk))
                elif proc.poll() is not None:
                    break
        except Exception:
            pass
        finally:
            with self._state_lock:
                self._ptys.pop(sid, None)
            try:
                os.close(master_fd)
            except Exception:
                pass
            try:
                proc.wait()
            except Exception:
                pass
            try:
                _ws_send(sock, send_lock, 0x2, _encode_frame(FRAME_PTY_CLOSE, sid, b""))
            except Exception:
                pass

    def _handle_pty_data(self, sid, data):
        with self._state_lock:
            entry = self._ptys.get(sid)
        if entry is not None:
            try:
                os.write(entry[0], data)
            except Exception:
                pass

    def _handle_pty_resize(self, sid, body):
        with self._state_lock:
            entry = self._ptys.get(sid)
        if entry is not None:
            try:
                req = json.loads(_to_text(body))
                self._set_pty_winsize(entry[0], req.get("rows", 24), req.get("cols", 80))
            except Exception:
                pass

    def _handle_pty_close(self, sid):
        with self._state_lock:
            entry = self._ptys.pop(sid, None)
        if entry is not None:
            mfd, pid = entry
            try:
                os.close(mfd)
            except Exception:
                pass
            try:
                os.killpg(pid, signal.SIGHUP)
            except Exception:
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass


def main(argv=None):
    p = argparse.ArgumentParser(
        description="Virtuoso Bridge Lite Outbound Relay Agent (Zero-SSH, CentOS 7+ compatible)"
    )
    p.add_argument("--config", default="", help="Path to JSON config file")
    p.add_argument("--relay-url", default="", help="Relay server URL (e.g. https://relay.example.com:443)")
    p.add_argument("--token", default="", help="Worker Bearer token (or VB_RELAY_WORKER_TOKEN)")
    p.add_argument("--device", default="", help="Unique device ID for this IC server")
    p.add_argument("--tls-fingerprint", default="", help="Pinned Relay cert sha256:<hex>")
    p.add_argument("--tls-ca-file", default="", help="Custom CA certificate PEM path")
    p.add_argument("--insecure", action="store_true", help="Skip TLS verification (dev only)")
    p.add_argument("--virtuoso-port", type=int, default=0, help="Default Virtuoso RAMIC port (default 65432)")
    p.add_argument("--cadence-cshrc", default="", help="Cadence environment script path")
    p.add_argument("--cadence-env-shell", default="", help="Shell for Cadence script: sh or csh")
    p.add_argument("--spectre-bin", default="", help="Path to spectre executable")
    p.add_argument("--allow-terminal", action="store_true", default=None, help="Enable IC server terminal & PTY")
    p.add_argument("--no-terminal", action="store_true", help="Disable IC server terminal & PTY")
    args = p.parse_args(argv)

    cfg = {}
    cfg_path = args.config
    if (
        not cfg_path
        and not args.relay_url
        and not args.token
        and not os.environ.get("VB_RELAY_URL")
    ):
        default_cfg = os.path.expanduser("~/.virtuoso-bridge/relay/agent.json")
        if os.path.isfile(default_cfg):
            cfg_path = default_cfg
    if cfg_path:
        with open(os.path.expanduser(cfg_path), "r") as fh:
            cfg = json.load(fh)

    if not cfg.get("worker_token") and cfg.get("token"):
        cfg["worker_token"] = cfg["token"]

    if args.relay_url:
        cfg["relay_url"] = args.relay_url
    elif not cfg.get("relay_url") and os.environ.get("VB_RELAY_URL"):
        cfg["relay_url"] = os.environ["VB_RELAY_URL"]

    if args.token:
        cfg["worker_token"] = args.token
    elif not cfg.get("worker_token") and os.environ.get("VB_RELAY_WORKER_TOKEN"):
        cfg["worker_token"] = os.environ["VB_RELAY_WORKER_TOKEN"]

    if args.device:
        cfg["device_id"] = args.device
    elif not cfg.get("device_id"):
        cfg["device_id"] = os.environ.get("VB_RELAY_DEVICE") or socket.gethostname()

    if args.tls_fingerprint:
        cfg["tls_fingerprint"] = args.tls_fingerprint
    elif not cfg.get("tls_fingerprint") and os.environ.get("VB_RELAY_TLS_FINGERPRINT"):
        cfg["tls_fingerprint"] = os.environ["VB_RELAY_TLS_FINGERPRINT"]

    if args.tls_ca_file:
        cfg["tls_ca_file"] = args.tls_ca_file
    if args.insecure:
        cfg["insecure_skip_verify"] = True
    if args.virtuoso_port:
        cfg["default_virtuoso_port"] = args.virtuoso_port
    if args.cadence_cshrc:
        cfg["cadence_cshrc"] = args.cadence_cshrc
    if args.cadence_env_shell:
        cfg["cadence_env_shell"] = args.cadence_env_shell
    if args.spectre_bin:
        cfg["spectre_bin"] = args.spectre_bin
    if args.no_terminal:
        cfg["allow_terminal"] = False
    elif args.allow_terminal:
        cfg["allow_terminal"] = True
    elif "allow_terminal" not in cfg:
        cfg["allow_terminal"] = True

    if not cfg.get("relay_url") or not cfg.get("worker_token"):
        sys.stderr.write("ERROR: --relay-url and --token (or --config) are required.\n")
        return 2

    agent = RelayAgent(cfg)

    def _sig_handler(_signum, _frame):
        agent.stop()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)
    agent.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
