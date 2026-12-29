"""Unit, self-hosted integration, and live E2E tests for Relay Mode (VB_SSH_BACKEND=relay).

Completely self-contained inside virtuoso-bridge-lite — zero external relay
repositories or binaries required.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from virtuoso_bridge.transport.relay_agent import RelayAgent
from virtuoso_bridge.transport.relay_backend import (
    RelaySessionBackend,
    RelaySettings,
    _run_python_wss_tunnel,
    resolve_relay_settings,
)
from virtuoso_bridge.transport.relay_server import RelayServer
from virtuoso_bridge.transport.remote_roles import remote_host_roles_from_os
from virtuoso_bridge.transport.ssh import SSHRunner, ssh_backend_env_from_os
from virtuoso_bridge.transport.transfer import FileDownloadPlan, TarDownloadPlan, TextUploadPlan


def test_relay_backend_env_resolution(monkeypatch) -> None:
    monkeypatch.setenv("VB_SSH_BACKEND", "relay")
    monkeypatch.setenv("VB_RELAY_URL", "https://relay.example.com:443")
    monkeypatch.setenv("VB_RELAY_TOKEN", "tok-abc")
    monkeypatch.setenv("VB_RELAY_DEVICE", "eda-box-1")
    monkeypatch.delenv("VB_REMOTE_HOST", raising=False)

    env_cfg = ssh_backend_env_from_os(load=False)
    assert env_cfg.backend == "relay"

    roles = remote_host_roles_from_os(load=False)
    assert roles.legacy_host == "eda-box-1"
    assert roles.daemon_host == "eda-box-1"
    assert roles.spectre_host == "eda-box-1"

    settings = resolve_relay_settings()
    assert settings.relay_url == "https://relay.example.com:443"
    assert settings.client_token == "tok-abc"
    assert settings.device_id == "eda-box-1"

    runner = SSHRunner(host="eda-box-1", user="icuser", backend="relay")
    assert runner.backend == "relay"
    assert runner.persistent_shell_enabled is False
    runner.close()


def test_relay_agent_config_token_alias() -> None:
    """Verify relay_agent.py accepts both 'worker_token' and 'token' keys in agent.json."""
    from virtuoso_bridge.transport import relay_agent

    with tempfile.TemporaryDirectory(prefix="vb_agent_cfg_") as td:
        cfg_file = Path(td) / "agent.json"
        cfg_file.write_text(
            json.dumps({"relay_url": "https://relay.example.com:443", "token": "tok-alias-xyz"}),
            encoding="utf-8",
        )
        captured: dict[str, object] = {}
        orig_cls = relay_agent.RelayAgent

        class _DummyAgent:
            def __init__(self, cfg):
                captured.update(cfg)

            def run_forever(self):
                pass

            def stop(self):
                pass

        relay_agent.RelayAgent = _DummyAgent
        try:
            rc = relay_agent.main(["--config", str(cfg_file)])
            assert rc == 0
            assert captured.get("worker_token") == "tok-alias-xyz"
        finally:
            relay_agent.RelayAgent = orig_cls


def test_self_hosted_relay_server_and_agent_e2e() -> None:
    """Full offline integration test of built-in RelayServer + RelayAgent + RelaySessionBackend + TCP half-close tunnel."""
    with tempfile.TemporaryDirectory(prefix="vb_relay_selfhost_") as td:
        td_path = Path(td)
        client_tok = "test-client-tok-123"
        worker_tok = "test-worker-tok-456"

        # 1. Start built-in RelayServer on ephemeral localhost port
        srv = RelayServer(
            host="127.0.0.1",
            port=0,
            client_token=client_tok,
            worker_token=worker_tok,
            relay_id="vb-test-relay",
        )
        srv.start()
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        relay_url = f"http://127.0.0.1:{srv.bound_port}"

        # 2. Start built-in RelayAgent connecting outbound to RelayServer
        agent = RelayAgent({
            "relay_url": relay_url,
            "worker_token": worker_tok,
            "device_id": "selfhost-agent-1",
            "workspace_roots": [str(td_path), tempfile.gettempdir()],
            "allow_terminal": True,
            "heartbeat_sec": 30,
        })
        agent_thread = threading.Thread(target=agent.run_forever, daemon=True)
        agent_thread.start()

        # 3. Start a local TCP echo server that waits for client SHUT_WR (mimicking RAMIC daemon!)
        echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        echo_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        echo_srv.bind(("127.0.0.1", 0))
        echo_srv.listen(8)
        echo_port = echo_srv.getsockname()[1]
        echo_stop = threading.Event()

        def _echo_loop() -> None:
            echo_srv.settimeout(0.5)
            while not echo_stop.is_set():
                try:
                    c, _ = echo_srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                chunks = []
                while True:
                    d = c.recv(4096)
                    if not d:
                        break
                    chunks.append(d)
                c.sendall(b"ECHO:" + b"".join(chunks))
                c.close()

        threading.Thread(target=_echo_loop, daemon=True).start()

        settings = RelaySettings(
            relay_url=relay_url,
            client_token=client_tok,
            device_id="selfhost-agent-1",
        )
        backend = RelaySessionBackend(host="selfhost-agent-1", settings=settings)

        try:
            # Wait for agent registration
            deadline = time.monotonic() + 10.0
            devs = []
            while time.monotonic() < deadline:
                devs = backend.list_devices()
                if any(d.get("device_id") == "selfhost-agent-1" for d in devs):
                    break
                time.sleep(0.1)
            assert any(d.get("device_id") == "selfhost-agent-1" for d in devs), devs

            # Test connection & terminal.exec
            assert backend.test_connection(timeout=10.0) is True
            rc, out, err = backend.run_command("echo RELAY_SELFHOST_OK", timeout=15.0)
            assert rc == 0 and "RELAY_SELFHOST_OK" in out, (rc, out, err)

            # Test upload_text + download_file with SHA-256 verification
            remote_txt = str(td_path / "remote_sample.txt")
            up_plan = TextUploadPlan(
                remote_command="",
                remote_path=remote_txt,
                remote_dir=str(td_path),
                work_path=remote_txt + ".tmp",
                payload_size=18,
                payload_sha256="",
            )
            rc, _, err = backend.upload_text(up_plan, b"HELLO_SELFHOST_123", timeout=15.0)
            assert rc == 0, err

            dl_local = td_path / "downloaded.txt"
            dl_plan = FileDownloadPlan(
                remote_path=remote_txt,
                local_path=dl_local,
                stage_path=td_path / "_stage_f",
                staged_item=td_path / "_stage_f" / "downloaded.txt",
            )
            rc, _, err = backend.download_file(dl_plan, timeout=15.0)
            assert rc == 0 and dl_local.read_bytes() == b"HELLO_SELFHOST_123", (rc, err)

            # Test download_tar (directory pack + download + atomic stage install)
            src_dir = td_path / "sim.raw"
            src_dir.mkdir()
            (src_dir / "ac1.ac").write_text("HEADER\nVALUE 1.0\n", encoding="utf-8")
            dst_dir = td_path / "local_sim.raw"
            tar_plan = TarDownloadPlan(
                remote_path=str(src_dir),
                local_path=dst_dir,
                stage_path=td_path / "_stage_t",
                staged_item=td_path / "_stage_t" / "local_sim.raw",
                remote_command="",
                local_command=(),
            )
            rc, _, err = backend.download_tar(tar_plan, timeout=15.0)
            assert rc == 0 and (dst_dir / "ac1.ac").read_text(encoding="utf-8") == "HEADER\nVALUE 1.0\n", (rc, err)

            # Test pure-Python WSS TCP tunnel with TCP SHUT_WR half-close
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe.bind(("127.0.0.1", 0))
            tun_port = probe.getsockname()[1]
            probe.close()

            tun_thread = threading.Thread(
                target=_run_python_wss_tunnel,
                args=(settings, tun_port, echo_port),
                daemon=True,
            )
            tun_thread.start()
            time.sleep(0.4)

            c = socket.create_connection(("127.0.0.1", tun_port), timeout=5.0)
            c.sendall(b"RAMIC_HALF_CLOSE_TEST")
            c.shutdown(socket.SHUT_WR)
            reply = b""
            while True:
                chunk = c.recv(4096)
                if not chunk:
                    break
                reply += chunk
            c.close()
            assert reply == b"ECHO:RAMIC_HALF_CLOSE_TEST", reply
        finally:
            echo_stop.set()
            echo_srv.close()
            backend.close()
            agent.stop()
            srv.stop()


def run_live_relay_mode_suite(
    *,
    relay_url: str,
    client_token: str,
    tls_fingerprint: str,
    device_id: str,
    remote_user: str = "icuser",
    spectre_bin: str = "spectre",
    cadence_cshrc: str = "",
) -> None:
    """Live end-to-end test over Public Relay (100% pure Python inside virtuoso-bridge-lite, ZERO SSH)."""
    with tempfile.TemporaryDirectory(prefix="vb_relay_pure_e2e_") as td:
        td_path = Path(td)
        env_file = td_path / "relay.env"
        env_file.write_text(
            "VB_SSH_BACKEND=relay\n"
            f"VB_RELAY_URL={relay_url}\n"
            f"VB_RELAY_TOKEN={client_token}\n"
            f"VB_RELAY_TLS_FINGERPRINT={tls_fingerprint}\n"
            f"VB_RELAY_DEVICE={device_id}\n"
            "VB_RELAY_VBR_BIN=\n"
            f"VB_REMOTE_USER={remote_user}\n"
            "VB_REMOTE_PORT=65432\n"
            "VB_LOCAL_PORT=16551\n"
            f"VB_SPECTRE_BIN={spectre_bin}\n"
            f"VB_CADENCE_CSHRC={cadence_cshrc}\n"
            "VB_CADENCE_ENV_SHELL=sh\n",
            encoding="utf-8",
        )

        def run_cli(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
            cmd = [sys.executable, "-m", "virtuoso_bridge.cli", *args, "--env", str(env_file)]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
            if check and proc.returncode != 0:
                raise RuntimeError(
                    f"CLI failed ({proc.returncode}): {' '.join(args)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
                )
            return proc

        print(f"1) virtuoso-bridge devices (target={device_id}) ...")
        r_dev = run_cli("devices")
        print(r_dev.stdout.strip())
        assert device_id in r_dev.stdout

        print("2) virtuoso-bridge exec (pure-Python Relay agent terminal, NO SSH) ...")
        r_exec = run_cli("exec", "--cadence", "whoami && hostname && which spectre")
        print(r_exec.stdout.strip())
        assert remote_user in r_exec.stdout

        print("2b) virtuoso-bridge shell (100% pure-Python PTY client <-> relay_agent.py) ...")
        shell_proc = subprocess.run(
            [sys.executable, "-m", "virtuoso_bridge.cli", "shell", "--cadence", "--env", str(env_file)],
            input="tty; whoami; echo PURE_PY_PTY_OK; exit\n",
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert shell_proc.returncode == 0, f"shell failed: {shell_proc.stdout}\n{shell_proc.stderr}"
        assert "/dev/pts/" in shell_proc.stdout and "PURE_PY_PTY_OK" in shell_proc.stdout, shell_proc.stdout
        print("   Pure-Python Interactive PTY OK! Allocated remote /dev/pts/* over public Relay.")

        print("3) virtuoso-bridge start (100% pure-Python WSS tunnel + bridge_token + setup, NO SSH) ...")
        r_start = run_cli("start")
        print(r_start.stdout.strip()[:400])

        try:
            print("4) virtuoso-bridge status ...")
            r_st = run_cli("status")
            print(r_st.stdout.strip())
            assert "SSH backend : relay" in r_st.stdout
            assert "[spectre] OK" in r_st.stdout

            print("5) virtuoso-bridge eval '1+2' ...")
            r_ev = run_cli("eval", "1+2")
            ev_json = json.loads(r_ev.stdout)
            print("   eval output:", ev_json)
            assert ev_json["status"] == "success" and ev_json["output"].strip() == "3"

            print("6) virtuoso-bridge doctor --json ...")
            r_doc = run_cli("doctor", "--json", check=False)
            print("   doctor rc:", r_doc.returncode, "len:", len(r_doc.stdout))
            assert r_doc.returncode == 0

            print("7) Native VirtuosoClient.from_env() over pure-Python Relay stack ...")
            os.environ["VB_ENV_FILE"] = str(env_file)
            from virtuoso_bridge.env import set_runtime_env_file
            set_runtime_env_file(str(env_file))

            from virtuoso_bridge import SpectreSimulator, VirtuosoClient
            from virtuoso_bridge.spectre.psf import frequency_hz, read_psf_ascii, result_file, vector

            with VirtuosoClient.from_env(timeout=30) as client:
                assert client.execute_skill("40+2").output.strip() == "42"
                sh_res = client.run_shell_command("whoami && uname -m")
                assert remote_user in sh_res.output and "x86_64" in sh_res.output
                libs = client.library.list()
                assert "analogLib" in libs
                sample_up = td_path / "hello_relay.txt"
                sample_up.write_text("HELLO_PURE_PYTHON_RELAY\n", encoding="utf-8")
                up_r = client.upload_file(sample_up, "/tmp/vb_pure_py_relay_test.txt")
                assert up_r.status.value == "success", up_r.errors
                sample_dl = td_path / "hello_back.txt"
                dl_r = client.download_file("/tmp/vb_pure_py_relay_test.txt", sample_dl)
                assert dl_r.status.value == "success", dl_r.errors
                assert sample_dl.read_text(encoding="utf-8") == "HELLO_PURE_PYTHON_RELAY\n"
                print(f"   VirtuosoClient OK! 40+2=42 | libs={len(libs)} | shell={sh_res.output.strip()!r} | upload+download verified!")

            print("8) Native SpectreSimulator.from_env() over pure-Python Relay stack ...")
            scs_file = td_path / "tb_rc_relay.scs"
            scs_file.write_text(
                "simulator lang=spectre\n"
                "global 0\n"
                "V1 (in 0) vsource dc=1.0 mag=1.0\n"
                "R1 (in out) resistor r=1k\n"
                "C1 (out 0) capacitor c=1n\n"
                "dcOp dc\n"
                "ac1 ac start=1k stop=10M dec=10\n",
                encoding="utf-8",
            )
            sim = SpectreSimulator.from_env(work_dir=td_path / "sim_out", timeout=120)
            lic = sim.check_license()
            assert lic["ok"], lic
            sim_res = sim.run_simulation(scs_file, {})
            assert sim_res.ok, sim_res.errors
            raw_dir = Path(sim_res.metadata["output_dir"])
            ac = read_psf_ascii(result_file(raw_dir, "ac1.ac"))
            freqs = frequency_hz(ac)
            vout = vector(ac, "out")
            print(f"   SpectreSimulator.from_env() OK! freqs={len(freqs)} pts, |V(out)[0]|={abs(vout[0]):.4f}")

            print("9) Native `virtuoso-bridge mcp` stdio server (29 tools including terminal_exec, download_file, upload_file) ...")
            mcp_env = os.environ.copy()
            mcp_env["VB_ENV_FILE"] = str(env_file)
            proc = subprocess.Popen(
                [sys.executable, "-m", "virtuoso_bridge.mcp_server"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=mcp_env,
            )
            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "evaluate", "arguments": {"expr": "6*7"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "terminal_exec", "arguments": {"command": "whoami && hostname"}}},
            ]
            out, err = proc.communicate("\n".join(json.dumps(r) for r in reqs) + "\n", timeout=60)
            parsed = [json.loads(line) for line in out.strip().splitlines() if line.strip()]
            assert len(parsed[1]["result"]["tools"]) == 29
            assert not parsed[2]["result"].get("isError") and "42" in parsed[2]["result"]["content"][0]["text"]
            assert not parsed[3]["result"].get("isError") and remote_user in parsed[3]["result"]["content"][0]["text"]
            assert not parsed[3]["result"]["content"][0]["text"].lstrip().startswith("{")
            print("   virtuoso-bridge mcp OK! 29 tools | evaluate(6*7)=42 | terminal_exec verified")
        finally:
            print("10) virtuoso-bridge stop (cleanly terminating pure-Python Relay tunnel) ...")
            r_stop = run_cli("stop", check=False)
            print("   ", r_stop.stdout.strip())

    print("\nALL LIVE PURE-PYTHON BRIDGE-LITE RELAY MODE TESTS PASSED 100% (ZERO SSH)!")


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="Run live WAN Relay test")
    ap.add_argument("--relay-url", default=os.environ.get("VB_RELAY_URL", ""))
    ap.add_argument("--token", default=os.environ.get("VB_RELAY_TOKEN", ""))
    ap.add_argument("--tls-fingerprint", default=os.environ.get("VB_RELAY_TLS_FINGERPRINT", ""))
    ap.add_argument("--device", default=os.environ.get("VB_RELAY_DEVICE", "ic-server-01"))
    ap.add_argument("--remote-user", default=os.environ.get("VB_REMOTE_USER", "icuser"))
    ap.add_argument("--spectre-bin", default=os.environ.get("VB_SPECTRE_BIN", "spectre"))
    ap.add_argument("--cadence-cshrc", default=os.environ.get("VB_CADENCE_CSHRC", ""))
    ns = ap.parse_args()

    print("Running self-hosted RelayServer + RelayAgent + RelaySessionBackend integration test...")
    test_relay_agent_config_token_alias()
    test_self_hosted_relay_server_and_agent_e2e()
    print("SELF-HOSTED INTEGRATION TEST PASSED!")

    if ns.live:
        run_live_relay_mode_suite(
            relay_url=ns.relay_url,
            client_token=ns.token,
            tls_fingerprint=ns.tls_fingerprint,
            device_id=ns.device,
            remote_user=ns.remote_user,
            spectre_bin=ns.spectre_bin,
            cadence_cshrc=ns.cadence_cshrc,
        )
