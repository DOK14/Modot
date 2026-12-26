"""Unit and live subprocess tests for headless compiled-core launch, watchdog, and manifest."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import build_compiled_core


def _clean_subprocess_env(**overrides: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("HARNESS_", "MODOT_"))
    }
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env.update(overrides)
    return env


def _wait_ready_file(ready_path: Path, proc: subprocess.Popen, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=5)
            raise AssertionError(
                f"server exited early rc={proc.returncode}\nstdout={out}\nstderr={err}"
            )
        if ready_path.is_file():
            raw = ready_path.read_text(encoding="utf-8")
            return json.loads(raw)
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for ready file: {ready_path.name}")


def _http_json(
    method: str,
    url: str,
    *,
    token: str = "",
    body: dict | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token:
        headers["X-Harness-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return int(resp.status), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {"raw": raw}
        return int(err.code), payload


def _stop_proc(proc: subprocess.Popen) -> None:
    try:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


class HeadlessLaunchTests(unittest.TestCase):
    def test_headless_ready_file_health_delete_auth_and_graceful_shutdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            data_dir = base / "data"
            ready_file = base / "runtime" / "ready.json"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(ROOT / "bin" / "server.py"),
                    "--data-dir",
                    str(data_dir),
                    "--port",
                    "0",
                    "--headless",
                    "--ready-file",
                    str(ready_file),
                ],
                cwd=str(ROOT),
                env=_clean_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.addCleanup(_stop_proc, proc)

            ready = _wait_ready_file(ready_file, proc)
            self.assertEqual(ready["pid"], proc.pid)
            self.assertIsInstance(ready["port"], int)
            self.assertGreater(ready["port"], 0)
            self.assertEqual(ready["host"], "127.0.0.1")
            self.assertEqual(ready["baseUrl"], f"http://127.0.0.1:{ready['port']}")
            self.assertTrue(isinstance(ready["instanceId"], str) and ready["instanceId"])
            self.assertEqual(ready["protocol"], "v2")
            self.assertIs(ready["headless"], True)

            token_path = Path(ready["tokenPath"])
            self.assertEqual(token_path.resolve(), (data_dir / "api-token").resolve())
            self.assertTrue(token_path.is_file())
            token = token_path.read_text(encoding="utf-8").strip()
            self.assertTrue(token)
            raw_ready = ready_file.read_text(encoding="utf-8")
            self.assertNotIn(token, raw_ready)

            base_url = ready["baseUrl"]
            code, health = _http_json("GET", f"{base_url}/api/health")
            self.assertEqual(code, 200)
            self.assertIs(health.get("ok"), True)

            code, full_health = _http_json("GET", f"{base_url}/api/health?full=1", token=token)
            self.assertEqual(code, 200)
            self.assertEqual(Path(full_health["paths"]["data"]).resolve(), data_dir.resolve())

            # Unauthenticated DELETE must be denied with 401.
            code, denied = _http_json("DELETE", f"{base_url}/api/v2/host/mcp-servers/sample")
            self.assertEqual(code, 401)
            self.assertIs(denied.get("auth"), True)

            # Unsupported DELETE path under /api/ returns 405 when authenticated.
            code, _ = _http_json("DELETE", f"{base_url}/api/v2/workspaces", token=token)
            self.assertEqual(code, 405)

            # Lifecycle without confirm: true must NOT shut down server.
            code, _ = _http_json(
                "POST",
                f"{base_url}/api/v2/lifecycle",
                token=token,
                body={"confirm": False, "shutdownServer": True},
            )
            self.assertEqual(code, 400)
            self.assertIsNone(proc.poll())

            # Lifecycle with confirm: true and shutdownServer: true drains and exits cleanly.
            code, reply = _http_json(
                "POST",
                f"{base_url}/api/v2/lifecycle",
                token=token,
                body={"confirm": True, "shutdownServer": True},
            )
            self.assertEqual(code, 200, reply)
            self.assertIs(reply.get("serverShuttingDown"), True)

            rc = proc.wait(timeout=15)
            self.assertEqual(rc, 0)
            self.assertFalse(ready_file.exists())

    def test_parent_pid_watchdog_triggers_clean_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            data_dir = base / "data"
            ready_file = base / "ready.json"

            dummy_parent = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.addCleanup(_stop_proc, dummy_parent)

            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(ROOT / "bin" / "server.py"),
                    "--data-dir",
                    str(data_dir),
                    "--port",
                    "0",
                    "--headless",
                    "--ready-file",
                    str(ready_file),
                    "--parent-pid",
                    str(dummy_parent.pid),
                ],
                cwd=str(ROOT),
                env=_clean_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.addCleanup(_stop_proc, proc)

            ready = _wait_ready_file(ready_file, proc)
            code, health = _http_json("GET", f"{ready['baseUrl']}/api/health")
            self.assertEqual(code, 200)
            self.assertIs(health.get("ok"), True)

            dummy_parent.terminate()
            dummy_parent.wait(timeout=5)

            rc = proc.wait(timeout=15)
            self.assertEqual(rc, 0)
            self.assertFalse(ready_file.exists())

    def test_live_host_mcp_config_and_crud_routes(self):
        if not (ROOT / "loop" / "host_mcp.py").is_file():
            self.skipTest("loop/host_mcp.py not present")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            data_dir = base / "data"
            ready_file = base / "ready.json"
            cfg_file = base / "host-mcp.json"
            secret_value = "Bearer host-secret-token-should-not-leak"
            cfg_file.write_text(
                json.dumps(
                    {
                        "servers": [
                            {
                                "id": "boot-srv",
                                "name": "Boot Server",
                                "transport": "streamable-http",
                                "url": "http://127.0.0.1:19876/mcp",
                                "headers": {"Authorization": secret_value},
                                "allowWrite": False,
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(ROOT / "bin" / "server.py"),
                    "--data-dir",
                    str(data_dir),
                    "--port",
                    "0",
                    "--headless",
                    "--ready-file",
                    str(ready_file),
                    "--host-mcp-config",
                    str(cfg_file),
                ],
                cwd=str(ROOT),
                env=_clean_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.addCleanup(_stop_proc, proc)

            ready = _wait_ready_file(ready_file, proc)
            token = Path(ready["tokenPath"]).read_text(encoding="utf-8").strip()
            base_url = ready["baseUrl"]

            # Preloaded server from --host-mcp-config is present and redacted.
            code, listed = _http_json("GET", f"{base_url}/api/v2/host/mcp-servers", token=token)
            self.assertEqual(code, 200, listed)
            self.assertEqual([s["id"] for s in listed["servers"]], ["boot-srv"])
            self.assertEqual(listed["servers"][0]["headerNames"], ["Authorization"])
            self.assertNotIn(secret_value, json.dumps(listed))

            # Dynamically register a second server via POST.
            code, added = _http_json(
                "POST",
                f"{base_url}/api/v2/host/mcp-servers",
                token=token,
                body={
                    "id": "dyn-srv",
                    "name": "Dynamic Server",
                    "transport": "streamable-http",
                    "url": "http://127.0.0.1:19877/mcp",
                    "headers": {"X-Api-Key": "dynamic-secret-value"},
                },
            )
            self.assertEqual(code, 200, added)
            self.assertEqual(added["server"]["id"], "dyn-srv")
            self.assertNotIn("dynamic-secret-value", json.dumps(added))

            # GET by id works and stays redacted.
            code, single = _http_json("GET", f"{base_url}/api/v2/host/mcp-servers/dyn-srv", token=token)
            self.assertEqual(code, 200, single)
            self.assertEqual(single["server"]["pluginId"], "host:dyn-srv")
            self.assertNotIn("dynamic-secret-value", json.dumps(single))

            # Host MCP servers must never leak into /api/v2/plugins or installed.json.
            code, plugins_resp = _http_json("GET", f"{base_url}/api/v2/plugins", token=token)
            self.assertEqual(code, 200, plugins_resp)
            plugin_ids = [p.get("id") for p in (plugins_resp.get("plugins") or [])]
            self.assertNotIn("host:boot-srv", plugin_ids)
            self.assertNotIn("host:dyn-srv", plugin_ids)
            self.assertFalse((data_dir / "runs" / "workbench" / "plugins" / "installed.json").exists())

            # DELETE removes dyn-srv cleanly.
            code, removed = _http_json("DELETE", f"{base_url}/api/v2/host/mcp-servers/dyn-srv", token=token)
            self.assertEqual(code, 200, removed)
            self.assertEqual(removed.get("removed"), "dyn-srv")

            code, listed_after = _http_json("GET", f"{base_url}/api/v2/host/mcp-servers", token=token)
            self.assertEqual(code, 200, listed_after)
            self.assertEqual([s["id"] for s in listed_after["servers"]], ["boot-srv"])

            # Graceful shutdown via lifecycle.
            code, shut = _http_json(
                "POST",
                f"{base_url}/api/v2/lifecycle",
                token=token,
                body={"confirm": True, "shutdownServer": True},
            )
            self.assertEqual(code, 200, shut)
            self.assertIs(shut.get("serverShuttingDown"), True)
            self.assertEqual(proc.wait(timeout=15), 0)
            self.assertFalse(ready_file.exists())

    def test_data_dir_binding_cli_harness_core_and_inprocess_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dir_cli = base / "cli-data"
            dir_core = base / "core-data"
            dir_inproc = base / "inproc-data"

            res_cli = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "bin" / "server.py"),
                    "--data-dir",
                    str(dir_cli),
                    "--token",
                ],
                cwd=str(ROOT),
                env=_clean_subprocess_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
                check=True,
            )
            tok_cli = res_cli.stdout.strip()
            self.assertTrue(tok_cli)
            self.assertEqual((dir_cli / "api-token").read_text(encoding="utf-8").strip(), tok_cli)

            res_core = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "harness_core.py"),
                    "server",
                    f"--data-dir={dir_core}",
                    "--token",
                ],
                cwd=str(ROOT),
                env=_clean_subprocess_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
                check=True,
            )
            tok_core = res_core.stdout.strip()
            self.assertTrue(tok_core)
            self.assertEqual((dir_core / "api-token").read_text(encoding="utf-8").strip(), tok_core)

            from bin import server as sv

            orig_env = os.environ.get("HARNESS_DATA")
            orig_token_env = os.environ.get("HARNESS_TOKEN")
            orig_root, orig_runs, orig_jobs = sv.ROOT, sv.RUNS, sv.JOBS
            orig_wt, orig_gf, orig_tp = sv._WT_LOCK, sv.GFLOW_CFG, sv.TOKEN_PATH
            orig_ch_root = sv.CH.ROOT
            orig_token = sv.TOKEN
            try:
                os.environ.pop("HARNESS_TOKEN", None)
                buf = io.StringIO()
                with patch("sys.stdout", buf):
                    rc = sv.main(["--data-dir", str(dir_inproc), "--token"])
                self.assertEqual(rc, 0)
                tok_inproc = buf.getvalue().strip()
                self.assertTrue(tok_inproc)
                self.assertEqual(sv.ROOT.resolve(), dir_inproc.resolve())
                self.assertEqual(sv.RUNS.resolve(), (dir_inproc / "runs").resolve())
                self.assertEqual(sv.JOBS.resolve(), (dir_inproc / "runs" / "jobs").resolve())
                self.assertEqual(sv.TOKEN_PATH.resolve(), (dir_inproc / "api-token").resolve())
                self.assertEqual(sv.CH.ROOT.resolve(), dir_inproc.resolve())
                self.assertEqual(
                    (dir_inproc / "api-token").read_text(encoding="utf-8").strip(),
                    tok_inproc,
                )
            finally:
                if orig_env is None:
                    os.environ.pop("HARNESS_DATA", None)
                else:
                    os.environ["HARNESS_DATA"] = orig_env
                if orig_token_env is None:
                    os.environ.pop("HARNESS_TOKEN", None)
                else:
                    os.environ["HARNESS_TOKEN"] = orig_token_env
                sv.ROOT, sv.RUNS, sv.JOBS = orig_root, orig_runs, orig_jobs
                sv._WT_LOCK, sv.GFLOW_CFG, sv.TOKEN_PATH = orig_wt, orig_gf, orig_tp
                sv.CH.ROOT = orig_ch_root
                sv.TOKEN = orig_token

    def test_workbench_host_mcp_routes_and_lifecycle_shutdown_flag(self):
        import loop
        from loop import workbench as W

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            with patch.object(W.P, "data_root", return_value=data_dir):
                seen = []
                fake_host_mcp = types.ModuleType("loop.host_mcp")

                def fake_route(method, path, query, body):
                    seen.append((method, path, dict(query), dict(body)))
                    return 200, {"ok": True, "method": method, "path": path}

                fake_host_mcp.route = fake_route
                sv_dummy = type("Server", (), {"APP": ROOT})

                with (
                    patch.dict(sys.modules, {"loop.host_mcp": fake_host_mcp}),
                    patch.object(loop, "host_mcp", fake_host_mcp, create=True),
                ):
                    st, out = W.handle("GET", "/api/v2/host/mcp-servers", {"x": ["1"]}, {}, sv_dummy)
                    self.assertEqual(st, 200)
                    self.assertEqual(out["method"], "GET")

                    st, out = W.handle(
                        "POST",
                        "/api/v2/host/mcp-servers",
                        {},
                        {"id": "demo", "transport": "http", "url": "http://127.0.0.1:9999/mcp"},
                        sv_dummy,
                    )
                    self.assertEqual(st, 200)
                    self.assertEqual(out["method"], "POST")

                    st, out = W.handle("DELETE", "/api/v2/host/mcp-servers/demo", {}, {}, sv_dummy)
                    self.assertEqual(st, 200)
                    self.assertEqual(out["method"], "DELETE")
                    self.assertEqual(out["path"], "/api/v2/host/mcp-servers/demo")

                    st, err = W.handle("DELETE", "/api/v2/workspaces", {}, {}, sv_dummy)
                    self.assertEqual(st, 405)
                    self.assertEqual(err.get("code"), "method_not_allowed")

                self.assertEqual([item[0] for item in seen], ["GET", "POST", "DELETE"])

                # Lifecycle without shutdownServer must NOT invoke _request_shutdown.
                calls = []
                sv_with_shutdown = type(
                    "Server",
                    (),
                    {"APP": ROOT, "_request_shutdown": staticmethod(lambda: (calls.append(1) or True))},
                )
                st, reply = W.handle("POST", "/api/v2/lifecycle", {}, {"confirm": True}, sv_with_shutdown)
                self.assertEqual(st, 200)
                self.assertEqual(calls, [])
                self.assertNotIn("serverShuttingDown", reply)

                # Lifecycle with shutdownServer: true invokes _request_shutdown and reports it.
                st, reply = W.handle(
                    "POST",
                    "/api/v2/lifecycle",
                    {},
                    {"confirm": True, "shutdownServer": True},
                    sv_with_shutdown,
                )
                self.assertEqual(st, 200)
                self.assertEqual(len(calls), 1)
                self.assertIs(reply.get("serverShuttingDown"), True)

    def test_write_core_manifest_generic_and_hashed(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp) / "harness_core.dist"
            dist_dir.mkdir(parents=True)
            binary_name = "harness-core.exe"
            payload = b"compiled-core-test-binary-payload"
            (dist_dir / binary_name).write_bytes(payload)

            manifest_path = build_compiled_core.write_core_manifest(
                dist_dir,
                binary_name,
                include_clihub=True,
                packages=["atlas_core", "loop.engines"],
            )
            self.assertEqual(manifest_path, dist_dir / "core-manifest.json")
            raw = manifest_path.read_text(encoding="utf-8")
            manifest = json.loads(raw)

            self.assertEqual(manifest["format"], 1)
            self.assertRegex(manifest["builtAt"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            self.assertTrue(manifest["platform"])
            self.assertTrue(manifest["arch"])
            self.assertIs(manifest["includeClihub"], True)
            self.assertEqual(manifest["binary"], binary_name)
            self.assertEqual(manifest["binarySha256"], hashlib.sha256(payload).hexdigest())
            self.assertIn("server", manifest["entrypoints"])
            self.assertIn("mcp-server", manifest["entrypoints"])
            self.assertIn("loop.host_mcp", manifest["baseModules"])
            self.assertIn("loop.commands", manifest["baseModules"])
            self.assertIn("loop.cli_engines", manifest["clihubModules"])
            self.assertEqual(manifest["packages"], ["atlas_core", "loop.engines"])

            # Strictly generic: zero local filesystem paths or drive letters.
            self.assertNotIn(str(dist_dir), raw)
            self.assertNotIn(str(ROOT), raw)
            self.assertNotIn("\\", raw)
            self.assertIsNone(re.search(r"[A-Za-z]:/", raw))

            manifest_no_cli_path = build_compiled_core.write_core_manifest(
                dist_dir,
                binary_name,
                include_clihub=False,
                packages=["atlas_core"],
            )
            manifest_no_cli = json.loads(manifest_no_cli_path.read_text(encoding="utf-8"))
            self.assertIs(manifest_no_cli["includeClihub"], False)
            self.assertEqual(manifest_no_cli["clihubModules"], [])

    def test_release_manifest_and_verify_script(self):
        release_files = json.loads(
            (ROOT / "desktop" / "release-files.json").read_text(encoding="utf-8")
        )
        backend = release_files["backend"]
        self.assertIn("loop/host_mcp.py", backend)
        self.assertIn("loop/commands.py", backend)
        self.assertLess(backend.index("loop/hooks.py"), backend.index("loop/host_mcp.py"))
        self.assertLess(backend.index("loop/host_mcp.py"), backend.index("loop/housekeep.py"))

        verify_script = ROOT / "desktop" / "scripts" / "verify-release-backend.cjs"
        script_text = verify_script.read_text(encoding="utf-8")
        self.assertIn('"host_mcp"', script_text)

        node = shutil.which("node")
        self.assertTrue(node, "node executable is required to verify .cjs syntax")
        check = subprocess.run(
            [node, "--check", str(verify_script)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(check.returncode, 0, check.stderr)


if __name__ == "__main__":
    unittest.main()
