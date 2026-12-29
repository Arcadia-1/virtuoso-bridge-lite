"""Zero-dependency Public Relay transport backend for virtuoso-bridge-lite.

Drop-in sibling to ``ParamikoSessionBackend`` enabled via ``VB_SSH_BACKEND=relay``
(or automatically when ``VB_RELAY_URL`` is set). Routes every remote command,
file transfer, Spectre simulation, Virtuoso RAMIC TCP tunnel (with TCP SHUT_WR
half-close), and interactive Linux PTY shell strictly through the configured
HTTPS/WSS Relay (built-in ``virtuoso-bridge relay-server`` + ``relay_agent.py``
or any protocol-compatible Relay) with ZERO SSH and NO localhost fallback.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import logging
import os
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from virtuoso_bridge.transport.transfer import (
    FileDownloadPlan,
    TarDownloadPlan,
    TarUploadPlan,
    TextUploadPlan,
    discard_stage,
    install_staged_item,
    install_staged_path,
)

logger = logging.getLogger(__name__)

# Multiplexed binary frame types matching Relay protocol v0.2.0
_FRAME_STREAM_OPEN = 4
_FRAME_STREAM_DATA = 5
_FRAME_STREAM_CLOSE = 6
_FRAME_STREAM_ACK = 7
_FRAME_STREAM_HALF_CLOSE = 11
_FRAME_PTY_OPEN = 12
_FRAME_PTY_DATA = 13
_FRAME_PTY_RESIZE = 14
_FRAME_PTY_CLOSE = 15
_FRAME_PTY_ACK = 16

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


@dataclass(frozen=True)
class RelaySettings:
    relay_url: str
    client_token: str
    device_id: str
    tls_fingerprint: str = ""
    tls_ca_file: str = ""
    insecure_skip_verify: bool = False
    vbr_bin: str = ""


def _env_with_profile(name: str, profile: str | None) -> str:
    if profile:
        v = os.environ.get(f"{name}_{profile}", "").strip()
        if v:
            return v
    return os.environ.get(name, "").strip()


def resolve_relay_settings(
    *,
    profile: str | None = None,
    host_hint: str | None = None,
) -> RelaySettings:
    """Resolve Relay settings from VB_RELAY_* env vars with optional ~/.virtuoso-bridge/relay.json fallback."""
    cfg_path_raw = (
        _env_with_profile("VB_RELAY_CONFIG", profile)
        or os.environ.get("VBR_CLIENT_CONFIG", "").strip()
    )
    if cfg_path_raw:
        cfg_path = Path(cfg_path_raw)
    else:
        native_cfg = Path.home() / ".virtuoso-bridge" / "relay.json"
        legacy_cfg = Path.home() / ".vbr" / "client.json"
        cfg_path = native_cfg if native_cfg.is_file() else legacy_cfg
    file_data: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            file_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Could not parse Relay client config %s: %s", cfg_path, exc)

    relay_url = (
        _env_with_profile("VB_RELAY_URL", profile)
        or os.environ.get("VBR_RELAY_URL", "").strip()
        or str(file_data.get("relay_url", "")).strip()
    ).rstrip("/")
    client_token = (
        _env_with_profile("VB_RELAY_TOKEN", profile)
        or os.environ.get("VBR_CLIENT_TOKEN", "").strip()
        or str(file_data.get("client_token", "")).strip()
    )
    device_id = (
        _env_with_profile("VB_RELAY_DEVICE", profile)
        or os.environ.get("VBR_DEVICE_ID", "").strip()
        or str(file_data.get("default_device", "")).strip()
    )
    if not device_id and host_hint and host_hint not in ("vbr-relay", "relay", "localhost", "127.0.0.1"):
        device_id = host_hint

    tls_fp = (
        _env_with_profile("VB_RELAY_TLS_FINGERPRINT", profile)
        or os.environ.get("VBR_TLS_FINGERPRINT", "").strip()
        or str(file_data.get("tls_fingerprint", "")).strip()
    )
    tls_ca = (
        _env_with_profile("VB_RELAY_TLS_CA_FILE", profile)
        or os.environ.get("VBR_TLS_CA_FILE", "").strip()
        or str(file_data.get("tls_ca_file", "")).strip()
    )
    insecure = (
        _env_with_profile("VB_RELAY_INSECURE_SKIP_VERIFY", profile) == "1"
        or os.environ.get("VBR_INSECURE_SKIP_VERIFY", "").strip() == "1"
        or bool(file_data.get("insecure_skip_verify", False))
    )
    vbr_bin = _env_with_profile("VB_RELAY_VBR_BIN", profile)

    if not relay_url:
        raise RuntimeError(
            "VB_SSH_BACKEND=relay requires VB_RELAY_URL (or ~/.virtuoso-bridge/relay.json with relay_url). "
            "Set VB_RELAY_URL / VB_RELAY_TOKEN / VB_RELAY_DEVICE in .env."
        )

    return RelaySettings(
        relay_url=relay_url,
        client_token=client_token,
        device_id=device_id,
        tls_fingerprint=tls_fp,
        tls_ca_file=tls_ca,
        insecure_skip_verify=insecure,
        vbr_bin=vbr_bin,
    )


def find_vbr_binary() -> str:
    for cand in ("vbr", "vbr.exe"):
        found = shutil.which(cand)
        if found:
            return found
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            p = Path(local_app) / "VBR" / "vbr.exe"
            if p.is_file():
                return str(p)
    else:
        p = Path.home() / ".vbr" / "vbr"
        if p.is_file():
            return str(p)
    return ""


def _normalize_fp(fp: str) -> str:
    fp = fp.strip().lower()
    if fp.startswith("sha256:"):
        fp = fp[7:]
    return fp.replace(":", "")


def _build_ssl_context(settings: RelaySettings) -> ssl.SSLContext:
    if settings.tls_ca_file:
        ctx = ssl.create_default_context(cafile=settings.tls_ca_file)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx
    if settings.tls_fingerprint or settings.insecure_skip_verify:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _verify_cert_pin(sock: ssl.SSLSocket, expected_fp: str) -> None:
    if not expected_fp:
        return
    der = sock.getpeercert(binary_form=True)
    if not der:
        raise RuntimeError("Relay presented no TLS certificate")
    actual = hashlib.sha256(der).hexdigest().lower()
    if not hmac.compare_digest(actual, _normalize_fp(expected_fp)):
        raise RuntimeError(f"Relay TLS fingerprint mismatch: got sha256:{actual}, expected {expected_fp}")


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, *, expected_fp: str, timeout: float, context: ssl.SSLContext):
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._expected_fp = expected_fp

    def connect(self) -> None:
        super().connect()
        if self._expected_fp:
            _verify_cert_pin(self.sock, self._expected_fp)


class RelaySessionBackend:
    """Drop-in replacement for ParamikoSessionBackend routing all traffic via Public Relay."""

    def __init__(
        self,
        *,
        host: str,
        user: str | None = None,
        connect_timeout: int = 30,
        max_sessions: int = 10,
        profile: str | None = None,
        settings: RelaySettings | None = None,
    ) -> None:
        self._host = host
        self._user = user
        self._connect_timeout = connect_timeout
        self._max_sessions = max_sessions
        self._settings = settings or resolve_relay_settings(profile=profile, host_hint=host)
        parsed = urlparse(self._settings.relay_url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"Unsupported VB_RELAY_URL scheme: {self._settings.relay_url}")
        self._scheme = parsed.scheme
        self._relay_host = parsed.hostname or ""
        self._relay_port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._ssl_ctx = _build_ssl_context(self._settings) if self._scheme == "https" else None
        self._local = threading.local()

    @property
    def settings(self) -> RelaySettings:
        return self._settings

    @property
    def max_sessions(self) -> int:
        return self._max_sessions

    def _open_conn(self, timeout: float) -> http.client.HTTPConnection:
        if self._scheme == "https":
            assert self._ssl_ctx is not None
            if self._settings.tls_fingerprint:
                return _PinnedHTTPSConnection(
                    self._relay_host,
                    self._relay_port,
                    expected_fp=self._settings.tls_fingerprint,
                    timeout=timeout,
                    context=self._ssl_ctx,
                )
            return http.client.HTTPSConnection(
                self._relay_host, self._relay_port, timeout=timeout, context=self._ssl_ctx
            )
        return http.client.HTTPConnection(self._relay_host, self._relay_port, timeout=timeout)

    def _drop_conn(self) -> None:
        conn: http.client.HTTPConnection | None = getattr(self._local, "conn", None)
        self._local.conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {"Accept": "application/json", "Connection": "keep-alive"}
        if self._settings.client_token:
            headers["Authorization"] = f"Bearer {self._settings.client_token}"
        body: bytes | None = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        full_path = f"{self._base_path}{path}"
        last_exc: Exception | None = None
        for attempt in range(2):
            conn: http.client.HTTPConnection | None = getattr(self._local, "conn", None)
            reused = conn is not None and conn.sock is not None
            if reused:
                assert conn is not None
                conn.timeout = timeout
                try:
                    conn.sock.settimeout(timeout)
                except OSError:
                    self._drop_conn()
                    conn = self._open_conn(timeout)
                    reused = False
            else:
                conn = self._open_conn(timeout)
            try:
                conn.request(method, full_path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                if resp.will_close:
                    conn.close()
                    self._local.conn = None
                else:
                    self._local.conn = conn
                break
            except (OSError, socket.timeout, http.client.HTTPException, ssl.SSLError) as exc:
                last_exc = exc
                self._drop_conn()
                try:
                    conn.close()
                except Exception:
                    pass
                if reused and attempt == 0:
                    continue
                raise RuntimeError(f"Relay unreachable ({self._settings.relay_url}{path}): {exc}") from exc
        else:
            raise RuntimeError(f"Relay unreachable: {last_exc}")

        if resp.status >= 400:
            raise RuntimeError(f"Relay HTTP {resp.status}: {raw.decode('utf-8', 'replace')}")
        return json.loads(raw.decode("utf-8"))

    def call_rpc(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 60.0) -> dict[str, Any]:
        req_id = f"vb-relay-{int(time.time() * 1000)}-{secrets.token_hex(6)}"
        envelope = {
            "req_id": req_id,
            "device_id": self._settings.device_id,
            "method": method,
            "params": params or {},
            "timeout_sec": float(timeout),
            "sent_at_unix_ms": int(time.time() * 1000),
        }
        return self._request_json("POST", "/api/v1/rpc", envelope, timeout=float(timeout) + 15.0)

    def list_devices(self, timeout: float = 15.0) -> list[dict[str, Any]]:
        data = self._request_json("GET", "/api/v1/devices", timeout=timeout)
        return list(data.get("devices", []))

    def relay_stats(self, timeout: float = 15.0) -> dict[str, Any]:
        return self._request_json("GET", "/api/v1/stats", timeout=timeout)

    # -- ParamikoSessionBackend compatible interface -------------------------

    def ensure_connected(self, timeout: float | None = None) -> None:
        t = float(timeout or self._connect_timeout)
        resp = self.call_rpc("worker.ping", {}, timeout=t)
        if not resp.get("ok"):
            raise RuntimeError(f"Relay agent ping failed: {resp.get('error')}")

    def test_connection(self, timeout: float | None = None) -> bool:
        try:
            self.ensure_connected(timeout=timeout or self._connect_timeout)
            return True
        except Exception as exc:
            logger.warning("Relay connection test failed: %s", exc)
            return False

    def run_command(self, command: str, timeout: float) -> tuple[int, str, str]:
        resp = self.call_rpc(
            "terminal.exec",
            {"command": command, "timeout_sec": float(timeout), "shell": "bash"},
            timeout=float(timeout),
        )
        if not resp.get("ok"):
            return 1, "", str(resp.get("error") or "relay terminal.exec failed")
        res = resp.get("result") or {}
        rc = res.get("returncode") if "returncode" in res else res.get("exit_code", 1)
        return int(rc), str(res.get("stdout", "")), str(res.get("stderr", ""))

    def upload_text(self, plan: TextUploadPlan, payload: bytes, *, timeout: float) -> tuple[int, str, str]:
        if not plan.remote_command:
            resp = self.call_rpc(
                "fs.write",
                {
                    "path": plan.remote_path,
                    "content": base64.b64encode(payload).decode("ascii"),
                    "encoding": "base64",
                    "truncate": True,
                    "create_dirs": True,
                    "expected_sha256": hashlib.sha256(payload).hexdigest(),
                },
                timeout=float(timeout),
            )
            if not resp.get("ok"):
                return 1, "", str(resp.get("error") or "relay fs.write failed")
            return 0, "", ""
        resp = self.call_rpc(
            "terminal.exec",
            {
                "command": plan.remote_command,
                "stdin_b64": base64.b64encode(payload).decode("ascii"),
                "timeout_sec": float(timeout),
                "shell": "bash",
            },
            timeout=float(timeout),
        )
        if not resp.get("ok"):
            return 1, "", str(resp.get("error") or "relay upload_text failed")
        res = resp.get("result") or {}
        rc = res.get("returncode") if "returncode" in res else res.get("exit_code", 1)
        return int(rc), str(res.get("stdout", "")), str(res.get("stderr", ""))

    def upload_tar(self, plan: TarUploadPlan, *, timeout: float) -> tuple[int, str, str]:
        # Run local tar command to collect archive bytes, then deliver via Relay
        proc = subprocess.run(
            list(plan.local_command),
            capture_output=True,
            timeout=max(10.0, float(timeout)),
            check=False,
        )
        if proc.returncode != 0:
            return proc.returncode, "", proc.stderr.decode("utf-8", "replace")
        tar_bytes = proc.stdout
        if len(tar_bytes) <= 6 * 1024 * 1024:
            resp = self.call_rpc(
                "terminal.exec",
                {
                    "command": plan.remote_command,
                    "stdin_b64": base64.b64encode(tar_bytes).decode("ascii"),
                    "timeout_sec": float(timeout),
                    "shell": "bash",
                },
                timeout=float(timeout),
            )
            if not resp.get("ok"):
                return 1, "", str(resp.get("error") or "relay upload_tar failed")
            res = resp.get("result") or {}
            return int(res.get("returncode", 1)), str(res.get("stdout", "")), str(res.get("stderr", ""))

        # Large tar (> 6 MiB): stream in 1 MiB verified chunks to /tmp and pipe into remote_command
        tmp_remote = f"/tmp/.vb_relay_tar_{secrets.token_hex(8)}.tar"
        try:
            self._upload_bytes_chunked(tar_bytes, tmp_remote, timeout=timeout)
            resp = self.call_rpc(
                "terminal.exec",
                {
                    "command": f"{plan.remote_command} < '{tmp_remote}'; rc=$?; rm -f '{tmp_remote}'; exit $rc",
                    "timeout_sec": float(timeout),
                    "shell": "bash",
                },
                timeout=float(timeout),
            )
            if not resp.get("ok"):
                return 1, "", str(resp.get("error") or "relay large upload_tar failed")
            res = resp.get("result") or {}
            return int(res.get("returncode", 1)), str(res.get("stdout", "")), str(res.get("stderr", ""))
        except Exception as exc:
            return 1, "", str(exc)

    def _upload_bytes_chunked(self, data: bytes, remote_path: str, *, timeout: float) -> None:
        init = self.call_rpc("fs.upload_init", {"path": remote_path, "expected_size": len(data)}, timeout=30.0)
        if not init.get("ok"):
            raise RuntimeError(init.get("error") or "fs.upload_init failed")
        upload_id = init["result"]["upload_id"]
        chunk_size = 1024 * 1024
        offset = 0
        while offset < len(data):
            chunk = data[offset : offset + chunk_size]
            r = self.call_rpc(
                "fs.upload_chunk",
                {"upload_id": upload_id, "data_b64": base64.b64encode(chunk).decode("ascii"), "offset": offset},
                timeout=min(float(timeout), 60.0),
            )
            if not r.get("ok"):
                raise RuntimeError(r.get("error") or "fs.upload_chunk failed")
            offset += len(chunk)
        sha = hashlib.sha256(data).hexdigest()
        fin = self.call_rpc("fs.upload_commit", {"upload_id": upload_id, "expected_sha256": sha}, timeout=60.0)
        if not fin.get("ok"):
            raise RuntimeError(fin.get("error") or "fs.upload_commit failed")

    def download_file(self, plan: FileDownloadPlan, *, timeout: float) -> tuple[int, str, str]:
        discard_stage(plan.stage_path)
        plan.stage_path.mkdir(parents=True, exist_ok=True)
        try:
            st = self.call_rpc("fs.stat", {"path": plan.remote_path, "with_sha256": True}, timeout=30.0)
            if not st.get("ok"):
                discard_stage(plan.stage_path)
                return 1, "", str(st.get("error") or f"remote stat failed: {plan.remote_path}")
            expected_sha = str((st.get("result") or {}).get("sha256", ""))
            hasher = hashlib.sha256()
            offset = 0
            chunk_size = 1024 * 1024
            with plan.staged_item.open("wb") as out_f:
                while True:
                    r = self.call_rpc(
                        "fs.read",
                        {"path": plan.remote_path, "offset": offset, "limit": chunk_size, "encoding": "base64"},
                        timeout=min(float(timeout), 60.0),
                    )
                    if not r.get("ok"):
                        raise RuntimeError(r.get("error") or "fs.read failed")
                    chunk_info = r.get("result") or {}
                    raw = base64.b64decode(chunk_info.get("content", ""))
                    if raw:
                        out_f.write(raw)
                        hasher.update(raw)
                        offset += len(raw)
                    if chunk_info.get("eof") or not raw:
                        break
            if expected_sha and hasher.hexdigest().lower() != expected_sha.lower():
                raise RuntimeError(f"SHA-256 mismatch downloading {plan.remote_path}")
            install_staged_item(plan.stage_path, plan.staged_item, plan.local_path)
            return 0, "", ""
        except Exception as exc:
            discard_stage(plan.stage_path)
            return 1, "", str(exc)

    def download_tar(self, plan: TarDownloadPlan, *, timeout: float) -> tuple[int, str, str]:
        discard_stage(plan.stage_path)
        plan.stage_path.mkdir(parents=True, exist_ok=True)
        try:
            packed = self.call_rpc("fs.pack_targz", {"path": plan.remote_path}, timeout=float(timeout))
            if not packed.get("ok"):
                discard_stage(plan.stage_path)
                return 1, "", str(packed.get("error") or "fs.pack_targz failed")
            archive_remote = str((packed.get("result") or {})["archive_path"])
            tgz_local = plan.stage_path / "bundle.tar.gz"
            try:
                dl_plan = FileDownloadPlan(
                    remote_path=archive_remote,
                    local_path=tgz_local,
                    stage_path=plan.stage_path / "_dl",
                    staged_item=plan.stage_path / "_dl" / "bundle.tar.gz",
                )
                rc, out, err = self.download_file(dl_plan, timeout=timeout)
                if rc != 0:
                    discard_stage(plan.stage_path)
                    return rc, out, err
                import tarfile

                plan.staged_item.mkdir(parents=True, exist_ok=True)
                with tarfile.open(tgz_local, "r:gz") as tf:
                    if hasattr(tarfile, "data_filter"):
                        tf.extractall(plan.staged_item, filter="data")
                    else:
                        tf.extractall(plan.staged_item)
                tgz_local.unlink(missing_ok=True)
                install_staged_path(plan)
                return 0, "", ""
            finally:
                try:
                    self.call_rpc("fs.delete", {"path": archive_remote}, timeout=15.0)
                except Exception:
                    pass
        except Exception as exc:
            discard_stage(plan.stage_path)
            return 1, "", str(exc)

    def build_port_forward_cmd(self, local_port: int, remote_port: int) -> list[str]:
        """Build command to launch a standalone Relay TCP forwarder process."""
        if self._settings.vbr_bin and Path(self._settings.vbr_bin).is_file():
            cmd = [
                self._settings.vbr_bin,
                "connect",
                "--local-port",
                str(local_port),
                "--remote-port",
                str(remote_port),
            ]
            if self._settings.device_id:
                cmd.extend(["--device", self._settings.device_id])
            return cmd

        # Pure-Python fallback WSS tunnel (zero external binary required!)
        return [
            sys.executable,
            "-m",
            "virtuoso_bridge.transport.relay_backend",
            "--tunnel",
            "--relay-url",
            self._settings.relay_url,
            "--device",
            self._settings.device_id,
            "--local-port",
            str(local_port),
            "--remote-port",
            str(remote_port),
            "--tls-fingerprint",
            self._settings.tls_fingerprint,
            "--tls-ca-file",
            self._settings.tls_ca_file,
        ]

    def port_forward_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["VBR_RELAY_URL"] = self._settings.relay_url
        if self._settings.client_token:
            env["VBR_CLIENT_TOKEN"] = self._settings.client_token
        if self._settings.device_id:
            env["VBR_DEVICE_ID"] = self._settings.device_id
        if self._settings.tls_fingerprint:
            env["VBR_TLS_FINGERPRINT"] = self._settings.tls_fingerprint
        if self._settings.tls_ca_file:
            env["VBR_TLS_CA_FILE"] = self._settings.tls_ca_file
        if self._settings.insecure_skip_verify:
            env["VBR_INSECURE_SKIP_VERIFY"] = "1"
        return env

    def close(self) -> None:
        self._drop_conn()


# ---------------------------------------------------------------------------
# Pure-Python RFC 6455 WSS TCP Tunnel Fallback (supports TCP SHUT_WR half-close)
# ---------------------------------------------------------------------------


def _ws_send_frame(sock: socket.socket, lock: threading.Lock, opcode: int, payload: bytes) -> None:
    mask = os.urandom(4)
    header = bytearray([0x80 | (opcode & 0x0F)])
    plen = len(payload)
    if plen < 126:
        header.append(0x80 | plen)
    elif plen <= 0xFFFF:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", plen))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", plen))
    header.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    with lock:
        sock.sendall(bytes(header) + masked)


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("websocket closed")
        buf.extend(chunk)
    return bytes(buf)


def _ws_read_frame(sock: socket.socket) -> tuple[int, bytes]:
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
            payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        if op == 0x9:  # ping -> pong
            continue
        if op == 0xA:
            continue
        if op == 0x8:
            raise EOFError("websocket close")
        return op, payload


def _encode_vbr_frame(ftype: int, sid: int, payload: bytes) -> bytes:
    return struct.pack("!BI", ftype, sid) + payload


def _connect_client_ws(settings: RelaySettings) -> socket.socket:
    parsed = urlparse(settings.relay_url)
    host = parsed.hostname or ""
    is_tls = parsed.scheme in ("https", "wss")
    port = parsed.port or (443 if is_tls else 80)
    raw = socket.create_connection((host, port), timeout=15)
    raw.settimeout(None)
    if is_tls:
        ctx = _build_ssl_context(settings)
        sock: socket.socket = ctx.wrap_socket(raw, server_hostname=host)
        _verify_cert_pin(sock, settings.tls_fingerprint)
    else:
        sock = raw

    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    path = parsed.path.rstrip("/") + "/ws/client"
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {ws_key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n"
        f"Authorization: Bearer {settings.client_token}\r\n\r\n"
    ).encode("utf-8")
    sock.sendall(req)

    hdr_buf = b""
    while b"\r\n\r\n" not in hdr_buf:
        ch = sock.recv(1)
        if not ch:
            sock.close()
            raise RuntimeError("WebSocket handshake closed by relay")
        hdr_buf += ch
    if b" 101 " not in hdr_buf.split(b"\r\n", 1)[0]:
        sock.close()
        raise RuntimeError(f"WebSocket upgrade failed: {hdr_buf.decode('utf-8', 'replace')}")
    return sock


def _run_python_wss_tunnel(settings: RelaySettings, local_port: int, remote_port: int) -> None:
    sock = _connect_client_ws(settings)

    send_lock = threading.Lock()
    state_lock = threading.Lock()
    conns: dict[int, socket.socket] = {}
    acks: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
    next_sid = [0]

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", local_port))
    srv.listen(32)

    def _ws_reader() -> None:
        try:
            while True:
                _, body = _ws_read_frame(sock)
                if len(body) < 5:
                    continue
                ftype, sid = struct.unpack("!BI", body[:5])
                data = body[5:]
                if ftype == _FRAME_STREAM_ACK:
                    with state_lock:
                        pair = acks.pop(sid, None)
                    if pair:
                        ev, box = pair
                        box.update(json.loads(data.decode("utf-8")))
                        ev.set()
                elif ftype == _FRAME_STREAM_DATA:
                    with state_lock:
                        tc = conns.get(sid)
                    if tc is not None:
                        try:
                            tc.sendall(data)
                        except OSError:
                            pass
                elif ftype == _FRAME_STREAM_HALF_CLOSE:
                    with state_lock:
                        tc = conns.get(sid)
                    if tc is not None:
                        try:
                            tc.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                elif ftype == _FRAME_STREAM_CLOSE:
                    with state_lock:
                        tc = conns.pop(sid, None)
                    if tc is not None:
                        try:
                            tc.close()
                        except OSError:
                            pass
        except Exception:
            pass
        finally:
            try:
                srv.close()
            except OSError:
                pass

    threading.Thread(target=_ws_reader, daemon=True).start()

    def _handle_local(tc: socket.socket) -> None:
        with state_lock:
            next_sid[0] += 1
            sid = next_sid[0]
            conns[sid] = tc
            ev = threading.Event()
            box: dict[str, Any] = {}
            acks[sid] = (ev, box)
        open_req = json.dumps({
            "req_id": f"pytun-{secrets.token_hex(6)}",
            "device_id": settings.device_id,
            "target_host": "127.0.0.1",
            "target_port": remote_port,
        }).encode("utf-8")
        try:
            _ws_send_frame(sock, send_lock, 0x2, _encode_vbr_frame(_FRAME_STREAM_OPEN, sid, open_req))
            if not ev.wait(15.0) or not box.get("ok"):
                tc.close()
                return
            while True:
                chunk = tc.recv(32768)
                if not chunk:
                    _ws_send_frame(sock, send_lock, 0x2, _encode_vbr_frame(_FRAME_STREAM_HALF_CLOSE, sid, b""))
                    return
                _ws_send_frame(sock, send_lock, 0x2, _encode_vbr_frame(_FRAME_STREAM_DATA, sid, chunk))
        except OSError:
            with state_lock:
                conns.pop(sid, None)
            try:
                tc.close()
            except OSError:
                pass
            try:
                _ws_send_frame(sock, send_lock, 0x2, _encode_vbr_frame(_FRAME_STREAM_CLOSE, sid, b""))
            except OSError:
                pass

    try:
        while True:
            tc, _ = srv.accept()
            threading.Thread(target=_handle_local, args=(tc,), daemon=True).start()
    except OSError:
        pass
    finally:
        sock.close()


def run_python_pty_shell(
    settings: RelaySettings,
    *,
    cwd: str = "",
    shell: str = "",
    source_cadence_env: bool = False,
) -> int:
    """Open an interactive remote Linux PTY shell over Relay WSS (pure Python, zero external binaries)."""
    sock = _connect_client_ws(settings)
    send_lock = threading.Lock()
    sid = 1

    try:
        ts = shutil.get_terminal_size((80, 24))
        cols, rows = ts.columns, ts.lines
    except Exception:
        cols, rows = 80, 24

    open_req = json.dumps({
        "req_id": f"pypty-{secrets.token_hex(6)}",
        "device_id": settings.device_id,
        "shell": shell,
        "cwd": cwd,
        "cols": cols,
        "rows": rows,
        "source_cadence_env": source_cadence_env,
    }).encode("utf-8")
    _ws_send_frame(sock, send_lock, 0x2, _encode_vbr_frame(_FRAME_PTY_OPEN, sid, open_req))

    # Wait for PTY ACK
    _, ack_raw = _ws_read_frame(sock)
    if len(ack_raw) < 5:
        sock.close()
        raise RuntimeError("Invalid PTY ACK frame from relay")
    ftype, _, ack_body = struct.unpack("!BI", ack_raw[:5])[0], struct.unpack("!BI", ack_raw[:5])[1], ack_raw[5:]
    if ftype != _FRAME_PTY_ACK:
        sock.close()
        raise RuntimeError(f"Unexpected frame {ftype} waiting for PTY ACK")
    ack = json.loads(ack_body.decode("utf-8"))
    if not ack.get("ok"):
        sock.close()
        raise RuntimeError(f"Remote PTY open failed: {ack.get('error', 'unknown error')}")

    done = threading.Event()
    first_output = threading.Event()
    stdout_buf = getattr(sys.stdout, "buffer", None)

    def _reader() -> None:
        try:
            while not done.is_set():
                _, raw = _ws_read_frame(sock)
                if len(raw) < 5:
                    continue
                ft, _ = struct.unpack("!BI", raw[:5])
                payload = raw[5:]
                if ft == _FRAME_PTY_DATA:
                    first_output.set()
                    if stdout_buf is not None:
                        stdout_buf.write(payload)
                        stdout_buf.flush()
                    else:
                        sys.stdout.write(payload.decode("utf-8", "replace"))
                        sys.stdout.flush()
                elif ft == _FRAME_PTY_CLOSE:
                    break
        except Exception:
            pass
        finally:
            done.set()

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()

    is_tty = bool(sys.stdin and hasattr(sys.stdin, "isatty") and sys.stdin.isatty())
    restore_fn = None

    try:
        if is_tty and os.name == "nt":
            # Enable VT100 output processing on Windows Console
            try:
                import ctypes
                k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                h_out = k32.GetStdHandle(-11)
                h_in = k32.GetStdHandle(-10)
                out_mode = ctypes.c_uint32()
                in_mode = ctypes.c_uint32()
                k32.GetConsoleMode(h_out, ctypes.byref(out_mode))
                k32.GetConsoleMode(h_in, ctypes.byref(in_mode))
                orig_out, orig_in = out_mode.value, in_mode.value
                k32.SetConsoleMode(h_out, orig_out | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
                # Raw input: disable line input, echo, processed input; enable VT input
                k32.SetConsoleMode(h_in, (orig_in & ~(0x0002 | 0x0004 | 0x0001)) | 0x0200)

                def _restore_win() -> None:
                    k32.SetConsoleMode(h_out, orig_out)
                    k32.SetConsoleMode(h_in, orig_in)

                restore_fn = _restore_win
            except Exception:
                pass

            import msvcrt
            while not done.is_set():
                if msvcrt.kbhit():
                    ch = msvcrt.getch()
                    if ch in (b"\x00", b"\xe0") and msvcrt.kbhit():
                        ch2 = msvcrt.getch()
                        arrow = {b"H": b"\x1b[A", b"P": b"\x1b[B", b"M": b"\x1b[C", b"K": b"\x1b[D"}.get(ch2)
                        ch = arrow if arrow is not None else (ch + ch2)
                    _ws_send_frame(sock, send_lock, 0x2, _encode_vbr_frame(_FRAME_PTY_DATA, sid, ch))
                else:
                    time.sleep(0.01)

        elif is_tty and os.name != "nt":
            import select as _select
            import signal as _signal
            import termios as _termios
            import tty as _tty

            fd = sys.stdin.fileno()
            old_attrs = _termios.tcgetattr(fd)
            _tty.setraw(fd)

            def _restore_posix() -> None:
                _termios.tcsetattr(fd, _termios.TCSADRAIN, old_attrs)

            restore_fn = _restore_posix

            def _on_winch(_s: Any, _f: Any) -> None:
                try:
                    ns = shutil.get_terminal_size((80, 24))
                    body = json.dumps({"cols": ns.columns, "rows": ns.lines}).encode("utf-8")
                    _ws_send_frame(sock, send_lock, 0x2, _encode_vbr_frame(_FRAME_PTY_RESIZE, sid, body))
                except Exception:
                    pass

            try:
                _signal.signal(_signal.SIGWINCH, _on_winch)
            except Exception:
                pass

            while not done.is_set():
                rlist, _, _ = _select.select([fd], [], [], 0.05)
                if rlist:
                    data = os.read(fd, 4096)
                    if not data:
                        break
                    _ws_send_frame(sock, send_lock, 0x2, _encode_vbr_frame(_FRAME_PTY_DATA, sid, data))
        else:
            # Non-TTY / piped stdin mode (automated scripts & CI)
            stdin_buf = getattr(sys.stdin, "buffer", None)
            if stdin_buf is not None:
                data = stdin_buf.read()
            else:
                data = (sys.stdin.read() or "").encode("utf-8")
            # Wait briefly for the remote interactive shell prompt so init scripts
            # (such as sourcing Cadence env) do not consume piped commands.
            first_output.wait(2.0)
            if data:
                # Normalize CRLF to LF for remote Linux PTY
                data = data.replace(b"\r\n", b"\n")
                _ws_send_frame(sock, send_lock, 0x2, _encode_vbr_frame(_FRAME_PTY_DATA, sid, data))
            done.wait(30.0)
    finally:
        if restore_fn is not None:
            try:
                restore_fn()
            except Exception:
                pass
        try:
            _ws_send_frame(sock, send_lock, 0x2, _encode_vbr_frame(_FRAME_PTY_CLOSE, sid, b""))
        except Exception:
            pass
        try:
            sock.close()
        except OSError:
            pass
        reader_thread.join(timeout=1.0)
    return 0


def _main() -> None:
    p = argparse.ArgumentParser(description="Virtuoso Bridge Lite Relay TCP Tunnel")
    p.add_argument("--tunnel", action="store_true", required=True)
    p.add_argument("--relay-url", default="")
    p.add_argument("--device", default="")
    p.add_argument("--local-port", type=int, required=True)
    p.add_argument("--remote-port", type=int, required=True)
    p.add_argument("--tls-fingerprint", default="")
    p.add_argument("--tls-ca-file", default="")
    args = p.parse_args()

    base = resolve_relay_settings(host_hint=args.device or None)
    settings = RelaySettings(
        relay_url=args.relay_url or base.relay_url,
        client_token=os.environ.get("VBR_CLIENT_TOKEN", "").strip() or base.client_token,
        device_id=args.device or base.device_id,
        tls_fingerprint=args.tls_fingerprint or base.tls_fingerprint,
        tls_ca_file=args.tls_ca_file or base.tls_ca_file,
        insecure_skip_verify=base.insecure_skip_verify,
    )
    _run_python_wss_tunnel(settings, args.local_port, args.remote_port)


if __name__ == "__main__":
    _main()
