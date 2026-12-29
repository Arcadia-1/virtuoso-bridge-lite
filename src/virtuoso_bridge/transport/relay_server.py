"""Zero-dependency HTTPS/WSS Public Relay Server for virtuoso-bridge-lite.

Compatible with Python 3.6+ (including CentOS 7 / RHEL 8 / Alibaba Cloud Linux 3
stock Python 3.6.8 through Python 3.13) using only the Python standard library.

Runs on any Linux/Windows host with a public IP so ``virtuoso-bridge`` clients
and outbound ``relay_agent.py`` workers on NATed/no-SSH IC servers can exchange
RPCs, multiplexed TCP tunnels (with TCP SHUT_WR half-close), and interactive
Linux PTY sessions over TCP 443.
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROTOCOL_VERSION = "0.2.0"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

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


def _log(msg: str) -> None:
    ts = time.strftime("%Y/%m/%d %H:%M:%S", time.gmtime())
    sys.stderr.write("[relay-server] %s %s\n" % (ts, msg))
    sys.stderr.flush()


def _encode_frame(ftype: int, sid: int, payload: bytes) -> bytes:
    return struct.pack("!BI", ftype, sid) + payload


def _decode_frame(raw: bytes) -> Tuple[int, int, bytes]:
    if len(raw) < 5:
        return 0, 0, b""
    ftype, sid = struct.unpack("!BI", raw[:5])
    return ftype, sid, raw[5:]


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("socket closed")
        buf.extend(chunk)
    return bytes(buf)


def _ws_send_server(sock: socket.socket, lock: threading.Lock, opcode: int, payload: bytes) -> None:
    """Send an unmasked RFC 6455 WebSocket frame from server to peer."""
    plen = len(payload)
    b0 = 0x80 | (opcode & 0x0F)
    if plen < 126:
        header = struct.pack("!BB", b0, plen)
    elif plen <= 0xFFFF:
        header = struct.pack("!BBH", b0, 126, plen)
    else:
        header = struct.pack("!BBQ", b0, 127, plen)
    with lock:
        sock.sendall(header + payload)


def _ws_read_server(sock: socket.socket, send_lock: threading.Lock) -> Tuple[int, bytes]:
    while True:
        hdr = _recv_exact(sock, 2)
        op = hdr[0] & 0x0F
        masked = (hdr[1] & 0x80) != 0
        plen = hdr[1] & 0x7F
        if plen == 126:
            plen = struct.unpack("!H", _recv_exact(sock, 2))[0]
        elif plen == 127:
            plen = struct.unpack("!Q", _recv_exact(sock, 8))[0]
        mask = _recv_exact(sock, 4) if masked else b""
        payload = _recv_exact(sock, plen) if plen else b""
        if masked:
            m0, m1, m2, m3 = mask[0], mask[1], mask[2], mask[3]
            ms = (m0, m1, m2, m3)
            out = bytearray(len(payload))
            for i, b in enumerate(payload):
                out[i] = b ^ ms[i & 3]
            payload = bytes(out)
        if op == 0x9:
            try:
                _ws_send_server(sock, send_lock, 0xA, payload)
            except OSError:
                pass
            continue
        if op == 0xA:
            continue
        if op == 0x8:
            raise EOFError("websocket closed")
        return op, payload


def _const_eq(a: str, b: str) -> bool:
    return bool(a) and hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class _WorkerSession:
    def __init__(
        self,
        device_id: str,
        sock: socket.socket,
        send_lock: threading.Lock,
        info: Dict[str, Any],
        addr: str,
    ) -> None:
        self.device_id = device_id
        self.sock = sock
        self.send_lock = send_lock
        self.info = info
        self.addr = addr
        self.connected_at = time.time()
        self.last_seen = time.time()
        self.rpc_count = 0

    def send_frame(self, ftype: int, sid: int, payload: bytes) -> None:
        _ws_send_server(self.sock, self.send_lock, 0x2, _encode_frame(ftype, sid, payload))


class _ClientSession:
    def __init__(self, sock: socket.socket, send_lock: threading.Lock, addr: str) -> None:
        self.sock = sock
        self.send_lock = send_lock
        self.addr = addr

    def send_frame(self, ftype: int, sid: int, payload: bytes) -> None:
        _ws_send_server(self.sock, self.send_lock, 0x2, _encode_frame(ftype, sid, payload))


class RelayServer:
    """Lightweight threaded HTTPS/WSS Relay Server (zero third-party dependencies)."""

    def __init__(
        self,
        *,
        host: str = "0.0.0.0",
        port: int = 443,
        client_token: str,
        worker_token: str,
        cert_file: str = "",
        key_file: str = "",
        relay_id: str = "virtuoso-bridge-relay",
        heartbeat_timeout_sec: float = 60.0,
    ) -> None:
        self.host = host
        self.port = port
        self.client_token = client_token
        self.worker_token = worker_token
        self.cert_file = cert_file
        self.key_file = key_file
        self.relay_id = relay_id
        self.heartbeat_timeout_sec = max(15.0, float(heartbeat_timeout_sec))

        self._started_at = time.time()
        self._lock = threading.Lock()
        self._workers: Dict[str, _WorkerSession] = {}
        self._pending_rpcs: Dict[str, Tuple[threading.Event, Dict[str, Any]]] = {}
        self._next_gsid = 0
        self._streams: Dict[int, Tuple[_ClientSession, int, _WorkerSession]] = {}
        self._total_rpcs = 0
        self._failed_rpcs = 0
        self._total_streams = 0
        self._recent: List[Dict[str, Any]] = []
        self._srv_sock: Optional[socket.socket] = None
        self._stop = threading.Event()
        self._ssl_ctx: Optional[ssl.SSLContext] = None
        if cert_file and key_file:
            proto = getattr(ssl, "PROTOCOL_TLS_SERVER", ssl.PROTOCOL_TLS)
            ctx = ssl.SSLContext(proto)
            if hasattr(ssl, "TLSVersion") and hasattr(ctx, "minimum_version"):
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            else:
                for opt_name in ("OP_NO_SSLv2", "OP_NO_SSLv3", "OP_NO_TLSv1", "OP_NO_TLSv1_1"):
                    ctx.options |= getattr(ssl, opt_name, 0)
            ctx.load_cert_chain(certfile=cert_file, keyfile=key_file)
            self._ssl_ctx = ctx

    @property
    def bound_port(self) -> int:
        if self._srv_sock is not None:
            return int(self._srv_sock.getsockname()[1])
        return self.port

    def start(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.host, self.port))
        srv.listen(128)
        srv.settimeout(1.0)
        self._srv_sock = srv
        wd = threading.Thread(target=self._watchdog_loop, daemon=True)
        wd.start()

    def _watchdog_loop(self) -> None:
        while not self._stop.wait(15.0):
            now = time.time()
            stale: List[_WorkerSession] = []
            with self._lock:
                for dev_id, w in list(self._workers.items()):
                    if (now - w.last_seen) > self.heartbeat_timeout_sec:
                        stale.append(w)
                        del self._workers[dev_id]
            for w in stale:
                _log("worker heartbeat timeout: device=%s addr=%s" % (w.device_id, w.addr))
                try:
                    w.sock.close()
                except OSError:
                    pass

    def serve_forever(self) -> None:
        if self._srv_sock is None:
            self.start()
        assert self._srv_sock is not None
        while not self._stop.is_set():
            try:
                raw_conn, addr = self._srv_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                raw_conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                raw_conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            t = threading.Thread(
                target=self._handle_conn,
                args=(raw_conn, "%s:%d" % (addr[0], addr[1])),
                daemon=True,
            )
            t.start()

    def stop(self) -> None:
        self._stop.set()
        if self._srv_sock is not None:
            try:
                self._srv_sock.close()
            except OSError:
                pass

    def _read_http_request(self, sock: socket.socket) -> Optional[Tuple[str, str, Dict[str, str], bytes]]:
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                return None
            buf.extend(chunk)
            if len(buf) > 128 * 1024:
                raise ValueError("HTTP headers too large")
        sep = buf.index(b"\r\n\r\n")
        head = bytes(buf[:sep]).decode("latin-1")
        body = bytearray(buf[sep + 4:])
        lines = head.split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) < 2:
            return None
        method, path = parts[0].upper(), parts[1].split("?", 1)[0]
        headers: Dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        clen = int(headers.get("content-length") or "0")
        while len(body) < clen:
            chunk = sock.recv(min(65536, clen - len(body)))
            if not chunk:
                break
            body.extend(chunk)
        return method, path, headers, bytes(body[:clen])

    def _send_http_json(self, sock: socket.socket, status: int, obj: Any, *, keep_alive: bool = True) -> None:
        reason = {
            200: "OK",
            400: "Bad Request",
            401: "Unauthorized",
            404: "Not Found",
            502: "Bad Gateway",
            504: "Gateway Timeout",
        }.get(status, "Error")
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        conn_hdr = "keep-alive" if keep_alive else "close"
        hdr = (
            "HTTP/1.1 %d %s\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: %d\r\n"
            "Connection: %s\r\n\r\n"
            % (status, reason, len(raw), conn_hdr)
        ).encode("ascii")
        sock.sendall(hdr + raw)

    def _upgrade_ws(self, sock: socket.socket, headers: Dict[str, str]) -> bool:
        key = headers.get("sec-websocket-key", "")
        if not key:
            self._send_http_json(sock, 400, {"error": "missing Sec-WebSocket-Key"}, keep_alive=False)
            return False
        accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Accept: %s\r\n\r\n" % accept
        ).encode("ascii")
        sock.sendall(resp)
        return True

    def _bearer(self, headers: Dict[str, str]) -> str:
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return ""

    def _handle_conn(self, raw_conn: socket.socket, addr: str) -> None:
        sock: socket.socket = raw_conn
        try:
            sock.settimeout(60.0)
            if self._ssl_ctx is not None:
                sock = self._ssl_ctx.wrap_socket(raw_conn, server_side=True)
            while not self._stop.is_set():
                req = self._read_http_request(sock)
                if req is None:
                    break
                method, path, headers, body = req
                keep_alive = headers.get("connection", "").lower() != "close"

                if path == "/health":
                    self._send_http_json(
                        sock,
                        200,
                        {"ok": True, "relay_id": self.relay_id, "version": PROTOCOL_VERSION},
                        keep_alive=keep_alive,
                    )
                    if not keep_alive:
                        break
                    continue

                tok = self._bearer(headers)

                if path == "/ws/worker":
                    if not _const_eq(tok, self.worker_token):
                        self._send_http_json(sock, 401, {"error": "unauthorized worker"}, keep_alive=False)
                        break
                    if self._upgrade_ws(sock, headers):
                        sock.settimeout(None)
                        self._serve_worker_ws(sock, addr)
                    break

                if path == "/ws/client":
                    if not _const_eq(tok, self.client_token):
                        self._send_http_json(sock, 401, {"error": "unauthorized client"}, keep_alive=False)
                        break
                    if self._upgrade_ws(sock, headers):
                        sock.settimeout(None)
                        self._serve_client_ws(sock, addr)
                    break

                if not _const_eq(tok, self.client_token):
                    self._send_http_json(sock, 401, {"error": "unauthorized"}, keep_alive=False)
                    break

                if path == "/api/v1/devices" and method == "GET":
                    devs = self._list_devices()
                    self._send_http_json(
                        sock,
                        200,
                        {"ok": True, "relay_id": self.relay_id, "count": len(devs), "devices": devs},
                        keep_alive=keep_alive,
                    )
                elif path in ("/api/v1/status", "/api/v1/stats") and method == "GET":
                    with self._lock:
                        payload: Dict[str, Any] = {
                            "version": PROTOCOL_VERSION,
                            "relay_id": self.relay_id,
                            "uptime_seconds": round(time.time() - self._started_at, 2),
                            "online_workers": len(self._workers),
                            "total_rpcs": self._total_rpcs,
                            "failed_rpcs": self._failed_rpcs,
                            "total_streams": self._total_streams,
                            "devices": self._list_devices_locked(),
                        }
                        if path == "/api/v1/stats":
                            payload["recent_requests"] = list(self._recent[-200:])
                    self._send_http_json(sock, 200, payload, keep_alive=keep_alive)
                elif path == "/api/v1/rpc" and method == "POST":
                    self._handle_http_rpc(sock, body, addr, keep_alive=keep_alive)
                else:
                    self._send_http_json(sock, 404, {"error": "not found: %s" % path}, keep_alive=keep_alive)

                if not keep_alive:
                    break
        except Exception:
            pass
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _list_devices_locked(self) -> List[Dict[str, Any]]:
        out = []
        for dev_id, w in sorted(self._workers.items()):
            out.append({
                "device_id": dev_id,
                "username": w.info.get("username") or w.info.get("user", ""),
                "hostname": w.info.get("hostname") or w.info.get("host", ""),
                "os": w.info.get("os", ""),
                "arch": w.info.get("arch", ""),
                "worker_version": w.info.get("worker_version") or w.info.get("version", ""),
                "tags": w.info.get("tags", []),
                "online": True,
                "remote_addr": w.addr,
                "instances": w.info.get("instances", []),
                "spectre_bin": w.info.get("spectre_bin") or w.info.get("spectre_path", ""),
                "allow_terminal": bool(w.info.get("allow_terminal", False)),
                "total_rpcs": w.rpc_count,
                "connected_at": int(w.connected_at),
                "last_seen": int(w.last_seen),
            })
        return out

    def _list_devices(self) -> List[Dict[str, Any]]:
        with self._lock:
            return self._list_devices_locked()

    def _handle_http_rpc(self, sock: socket.socket, body: bytes, addr: str, *, keep_alive: bool) -> None:
        t0 = time.time()
        req = json.loads(body.decode("utf-8"))
        req_id = req.get("req_id") or ("r-" + secrets.token_hex(6))
        req["req_id"] = req_id
        device_id = req.get("device_id") or ""
        timeout_sec = max(1.0, float(req.get("timeout_sec") or 60.0))

        with self._lock:
            worker = self._workers.get(device_id) if device_id else (next(iter(self._workers.values()), None))
            if worker is None:
                self._failed_rpcs += 1
                self._send_http_json(
                    sock,
                    502,
                    {"req_id": req_id, "ok": False, "error": "device %r is offline or not registered" % device_id},
                    keep_alive=keep_alive,
                )
                return
            ev = threading.Event()
            box: Dict[str, Any] = {}
            self._pending_rpcs[req_id] = (ev, box)
            self._total_rpcs += 1
            worker.rpc_count += 1

        try:
            worker.send_frame(FRAME_RPC_REQ, 0, json.dumps(req, ensure_ascii=False).encode("utf-8"))
        except Exception as exc:
            with self._lock:
                self._pending_rpcs.pop(req_id, None)
                self._failed_rpcs += 1
            self._send_http_json(sock, 502, {"req_id": req_id, "ok": False, "error": str(exc)}, keep_alive=keep_alive)
            return

        if not ev.wait(timeout_sec):
            with self._lock:
                self._pending_rpcs.pop(req_id, None)
                self._failed_rpcs += 1
            self._send_http_json(
                sock,
                504,
                {"req_id": req_id, "ok": False, "error": "RPC timeout after %.1fs" % timeout_sec},
                keep_alive=keep_alive,
            )
            return

        dur_ms = round((time.time() - t0) * 1000.0, 2)
        with self._lock:
            if not box.get("ok"):
                self._failed_rpcs += 1
            self._recent.append({
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "req_id": req_id,
                "device_id": worker.device_id,
                "method": req.get("method", ""),
                "client_addr": addr,
                "ok": bool(box.get("ok")),
                "duration_ms": dur_ms,
            })
            if len(self._recent) > 500:
                self._recent = self._recent[-500:]
        self._send_http_json(sock, 200, box, keep_alive=keep_alive)

    def _serve_worker_ws(self, sock: socket.socket, addr: str) -> None:
        send_lock = threading.Lock()
        ws: Optional[_WorkerSession] = None
        try:
            _, first = _ws_read_server(sock, send_lock)
            ftype, _, body = _decode_frame(first)
            if ftype != FRAME_REGISTER:
                return
            info = json.loads(body.decode("utf-8"))
            dev_id = str(info.get("device_id") or "").strip()
            if not dev_id:
                return
            ws = _WorkerSession(dev_id, sock, send_lock, info, addr)
            with self._lock:
                old = self._workers.get(dev_id)
                self._workers[dev_id] = ws
            if old is not None:
                _log("worker re-registered: device=%s addr=%s (closing prior)" % (dev_id, addr))
                try:
                    old.sock.close()
                except OSError:
                    pass
            ack = {"ok": True, "device_id": dev_id, "relay_id": self.relay_id, "version": PROTOCOL_VERSION}
            ws.send_frame(FRAME_REGISTER_ACK, 0, json.dumps(ack).encode("utf-8"))
            _log("worker connected: device=%s user=%s host=%s addr=%s instances=%d" % (
                dev_id,
                info.get("username") or info.get("user", ""),
                info.get("hostname") or info.get("host", ""),
                addr,
                len(info.get("instances") or []),
            ))

            while not self._stop.is_set():
                _, raw = _ws_read_server(sock, send_lock)
                ftype, gsid, payload = _decode_frame(raw)
                ws.last_seen = time.time()
                if ftype == FRAME_HEARTBEAT:
                    try:
                        hb = json.loads(payload.decode("utf-8"))
                        if "instances" in hb:
                            ws.info["instances"] = hb["instances"]
                    except Exception:
                        pass
                elif ftype == FRAME_RPC_RESP:
                    resp = json.loads(payload.decode("utf-8"))
                    rid = resp.get("req_id", "")
                    with self._lock:
                        pair = self._pending_rpcs.pop(rid, None)
                    if pair is not None:
                        ev, box = pair
                        box.update(resp)
                        ev.set()
                elif ftype in (
                    FRAME_STREAM_ACK,
                    FRAME_STREAM_DATA,
                    FRAME_STREAM_HALF_CLOSE,
                    FRAME_STREAM_CLOSE,
                    FRAME_PTY_ACK,
                    FRAME_PTY_DATA,
                    FRAME_PTY_CLOSE,
                ):
                    with self._lock:
                        bridge = self._streams.get(gsid)
                        if ftype in (FRAME_STREAM_CLOSE, FRAME_PTY_CLOSE):
                            self._streams.pop(gsid, None)
                    if bridge is not None:
                        client_sess, csid, _ = bridge
                        try:
                            client_sess.send_frame(ftype, csid, payload)
                        except OSError:
                            pass
        except Exception:
            pass
        finally:
            if ws is not None:
                with self._lock:
                    if self._workers.get(ws.device_id) is ws:
                        del self._workers[ws.device_id]
                _log("worker disconnected: device=%s addr=%s" % (ws.device_id, addr))

    def _serve_client_ws(self, sock: socket.socket, addr: str) -> None:
        send_lock = threading.Lock()
        cs = _ClientSession(sock, send_lock, addr)
        local_map: Dict[int, int] = {}
        try:
            while not self._stop.is_set():
                _, raw = _ws_read_server(sock, send_lock)
                ftype, csid, payload = _decode_frame(raw)
                if ftype in (FRAME_STREAM_OPEN, FRAME_PTY_OPEN):
                    req = json.loads(payload.decode("utf-8"))
                    dev_id = str(req.get("device_id") or "")
                    with self._lock:
                        worker = self._workers.get(dev_id) if dev_id else next(iter(self._workers.values()), None)
                        if worker is None:
                            ack_type = FRAME_PTY_ACK if ftype == FRAME_PTY_OPEN else FRAME_STREAM_ACK
                            cs.send_frame(
                                ack_type,
                                csid,
                                json.dumps({"ok": False, "error": "device %r offline" % dev_id}).encode("utf-8"),
                            )
                            continue
                        self._next_gsid += 1
                        gsid = self._next_gsid
                        self._total_streams += 1
                        self._streams[gsid] = (cs, csid, worker)
                    local_map[csid] = gsid
                    worker.send_frame(ftype, gsid, payload)
                elif ftype in (
                    FRAME_STREAM_DATA,
                    FRAME_STREAM_HALF_CLOSE,
                    FRAME_STREAM_CLOSE,
                    FRAME_PTY_DATA,
                    FRAME_PTY_RESIZE,
                    FRAME_PTY_CLOSE,
                ):
                    gsid = local_map.get(csid)
                    if gsid is None:
                        continue
                    with self._lock:
                        bridge = self._streams.get(gsid)
                        if ftype in (FRAME_STREAM_CLOSE, FRAME_PTY_CLOSE):
                            self._streams.pop(gsid, None)
                            local_map.pop(csid, None)
                    if bridge is not None:
                        _, _, worker = bridge
                        worker.send_frame(ftype, gsid, payload)
        except Exception:
            pass
        finally:
            for csid, gsid in list(local_map.items()):
                with self._lock:
                    bridge = self._streams.pop(gsid, None)
                if bridge is not None:
                    _, _, worker = bridge
                    try:
                        worker.send_frame(FRAME_STREAM_CLOSE, gsid, b"")
                        worker.send_frame(FRAME_PTY_CLOSE, gsid, b"")
                    except OSError:
                        pass


def _generate_self_signed_cert(cert_path: Path, key_path: Path, hosts: List[str]) -> str:
    """Generate an ECDSA P-256 self-signed TLS certificate via openssl CLI and return sha256 fingerprint."""
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    san_items = []
    for h in hosts:
        h = h.strip()
        if not h:
            continue
        try:
            socket.inet_aton(h)
            san_items.append("IP:%s" % h)
        except OSError:
            san_items.append("DNS:%s" % h)
    if not san_items:
        san_items = ["IP:127.0.0.1", "DNS:localhost"]
    san = ",".join(san_items)
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "ec",
            "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-keyout", str(key_path), "-out", str(cert_path),
            "-days", "1095", "-nodes",
            "-subj", "/CN=virtuoso-bridge-relay",
            "-addext", "subjectAltName=%s" % san,
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    os.chmod(str(key_path), 0o600)
    return _cert_sha256_fingerprint(cert_path)


def _cert_sha256_fingerprint(cert_path: Path) -> str:
    pem = cert_path.read_text(encoding="utf-8")
    der = ssl.PEM_cert_to_DER_cert(pem)
    return "sha256:" + hashlib.sha256(der).hexdigest().lower()


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Virtuoso Bridge Lite Built-in HTTPS/WSS Relay Server")
    p.add_argument("--config", default="", help="Path to JSON config file")
    p.add_argument("--init-config", default="", help="Create a new config + TLS cert at this path and exit")
    p.add_argument("--listen", default="0.0.0.0:443", help="Listen host:port (default 0.0.0.0:443)")
    p.add_argument("--tls-hosts", default="127.0.0.1", help="Comma-separated public IPs/hostnames for TLS SAN")
    p.add_argument("--cert", default="", help="TLS certificate PEM file")
    p.add_argument("--key", default="", help="TLS private key PEM file")
    p.add_argument("--no-tls", action="store_true", help="Listen plain HTTP/WS (local testing only)")
    p.add_argument("--client-token", default="", help="Client Bearer token")
    p.add_argument("--worker-token", default="", help="Worker Bearer token")
    args = p.parse_args(argv)

    if args.init_config:
        cfg_path = Path(args.init_config).expanduser().resolve()
        cfg_dir = cfg_path.parent
        cert_path = cfg_dir / "certs" / "relay.crt"
        key_path = cfg_dir / "certs" / "relay.key"
        fp = _generate_self_signed_cert(cert_path, key_path, args.tls_hosts.split(","))
        cfg = {
            "listen": args.listen,
            "relay_id": "virtuoso-bridge-relay-01",
            "client_token": args.client_token or secrets.token_hex(32),
            "worker_token": args.worker_token or secrets.token_hex(32),
            "tls_cert": str(cert_path),
            "tls_key": str(key_path),
            "tls_fingerprint": fp,
            "heartbeat_timeout_sec": 60,
        }
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(str(cfg_path), 0o600)
        except OSError:
            pass
        print(json.dumps(cfg, indent=2))
        return 0

    cfg: Dict[str, Any] = {}
    if args.config:
        cfg = json.loads(Path(args.config).expanduser().read_text(encoding="utf-8"))

    listen = cfg.get("listen") or cfg.get("listen_addr") or args.listen
    host, _, port_s = listen.rpartition(":")
    host = host or "0.0.0.0"
    port = int(port_s or "443")
    client_token = args.client_token or cfg.get("client_token") or os.environ.get("VB_RELAY_TOKEN", "")
    worker_token = args.worker_token or cfg.get("worker_token") or os.environ.get("VB_RELAY_WORKER_TOKEN", "")
    cert_file = "" if args.no_tls else (args.cert or cfg.get("tls_cert") or cfg.get("tls_cert_file", ""))
    key_file = "" if args.no_tls else (args.key or cfg.get("tls_key") or cfg.get("tls_key_file", ""))

    if not client_token or not worker_token:
        sys.stderr.write("ERROR: client_token and worker_token are required (use --init-config or --config).\n")
        return 2

    srv = RelayServer(
        host=host,
        port=port,
        client_token=client_token,
        worker_token=worker_token,
        cert_file=cert_file,
        key_file=key_file,
        relay_id=cfg.get("relay_id", "virtuoso-bridge-relay"),
        heartbeat_timeout_sec=float(cfg.get("heartbeat_timeout_sec") or 60.0),
    )
    srv.start()
    scheme = "https" if cert_file else "http"
    _log("listening on %s://%s:%d (id=%s version=%s)" % (scheme, host, srv.bound_port, srv.relay_id, PROTOCOL_VERSION))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
