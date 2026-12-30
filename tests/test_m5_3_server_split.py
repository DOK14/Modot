"""M5-3 verification tests for bin/server.py modular split into loop/server_api/*."""

from __future__ import annotations

import ast
import base64
import http.client
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_PATH = REPO_ROOT / "bin" / "server.py"
SERVER_API_DIR = REPO_ROOT / "loop" / "server_api"
RELEASE_FILES_PATH = REPO_ROOT / "desktop" / "release-files.json"
MAX_SPLIT_LINES = 1450

EXPECTED_SUBMODULES = (
    "__init__.py",
    "cli_mcp_plugins.py",
    "conversations.py",
    "http_io.py",
    "projects_files.py",
    "scheduling_events.py",
    "settings_lifecycle.py",
)


def _load_server_via_spec(module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, SERVER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    token: str = "",
    body: object = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict | str, http.client.HTTPMessage]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    req_headers: dict[str, str] = {}
    if token:
        req_headers["X-Harness-Token"] = token
    raw = b""
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            raw = bytes(body)
        else:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req_headers["Content-Length"] = str(len(raw))
    if headers:
        req_headers.update(headers)
    try:
        conn.request(method, path, body=raw if body is not None else None, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(data) if data.strip() else {}
        except ValueError:
            parsed = data
        return resp.status, parsed, resp.headers
    finally:
        conn.close()


class TestM53ServerSplit(unittest.TestCase):
    def test_line_limits_and_release_registration(self) -> None:
        self.assertTrue(SERVER_PATH.is_file())
        self.assertTrue(SERVER_API_DIR.is_dir())

        server_lines = len(SERVER_PATH.read_bytes().splitlines())
        self.assertLessEqual(
            server_lines,
            MAX_SPLIT_LINES,
            f"bin/server.py has {server_lines}L > {MAX_SPLIT_LINES}L",
        )

        actual_files = sorted(p.name for p in SERVER_API_DIR.glob("*.py"))
        self.assertEqual(actual_files, list(EXPECTED_SUBMODULES))

        for name in actual_files:
            fpath = SERVER_API_DIR / name
            n_lines = len(fpath.read_bytes().splitlines())
            self.assertLessEqual(
                n_lines,
                MAX_SPLIT_LINES,
                f"loop/server_api/{name} has {n_lines}L > {MAX_SPLIT_LINES}L",
            )

        manifest = json.loads(RELEASE_FILES_PATH.read_text(encoding="utf-8"))
        backend = set(manifest.get("backend") or [])
        self.assertIn("bin/server.py", backend)
        for name in actual_files:
            rel = f"loop/server_api/{name}"
            self.assertIn(rel, backend, f"{rel} missing from desktop/release-files.json")

    def test_no_relative_imports_inside_bin_server(self) -> None:
        tree = ast.parse(SERVER_PATH.read_text(encoding="utf-8"), filename=str(SERVER_PATH))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(
                    node.level,
                    0,
                    f"Relative import found in bin/server.py at line {node.lineno}",
                )

    def test_isolated_importability_minus_i_minus_b(self) -> None:
        mod_names = [
            "loop.server_api",
            "loop.server_api.cli_mcp_plugins",
            "loop.server_api.conversations",
            "loop.server_api.http_io",
            "loop.server_api.projects_files",
            "loop.server_api.scheduling_events",
            "loop.server_api.settings_lifecycle",
            "bin.server",
        ]
        script = (
            "import importlib, sys\n"
            "from pathlib import Path\n"
            "root = Path(sys.argv[1]).resolve()\n"
            "sys.path.insert(0, str(root))\n"
            f"for name in {mod_names!r}:\n"
            "    mod = importlib.import_module(name)\n"
            "    assert Path(mod.__file__).resolve().is_relative_to(root), name\n"
            "print('ISOLATED_IMPORTS_OK')\n"
        )
        with tempfile.TemporaryDirectory(prefix="modot-m53-iso-") as td:
            clean_env = {
                k: v for k, v in os.environ.items()
                if not k.upper().startswith(("HARNESS_", "MODOT_", "PYTHON"))
            }
            clean_env["HARNESS_APP"] = str(REPO_ROOT)
            clean_env["HARNESS_DATA"] = td
            clean_env["PYTHONUTF8"] = "1"
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", script, str(REPO_ROOT)],
                cwd=td,
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertIn("ISOLATED_IMPORTS_OK", proc.stdout)

    def test_direct_script_invocation_token_mode(self) -> None:
        with tempfile.TemporaryDirectory(prefix="modot-m53-cli-") as td:
            env = {**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}
            env.pop("HARNESS_TOKEN", None)
            env.pop("HARNESS_AUTH_TOKEN", None)
            proc = subprocess.run(
                [sys.executable, "-B", str(SERVER_PATH), "--data-dir", td, "--token"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            tok = proc.stdout.strip()
            self.assertTrue(len(tok) >= 16, tok)
            self.assertEqual((Path(td) / "api-token").read_text(encoding="utf-8").strip(), tok)

    def test_spec_from_file_location_without_sys_modules_and_route_dispatch(self) -> None:
        mod_name = "modot_m53_unregistered_server"
        sys.modules.pop(mod_name, None)
        with tempfile.TemporaryDirectory(prefix="modot-m53-spec-") as td:
            data_dir = Path(td)
            orig_ch_root = None
            mod = None
            with patch.dict(os.environ, {"HARNESS_DATA": str(data_dir)}):
                mod = _load_server_via_spec(mod_name)
                orig_ch_root = mod.CH.ROOT
                self.assertNotIn(mod_name, sys.modules)
                self.assertIs(mod._self_mod(), mod._SELF_FALLBACK)

                mod._bind_data_dir(data_dir)
                token = "m53-test-secret-token"
                mod.TOKEN = token

                # Live global mutation propagates both ways through _self_mod()
                mod.POLICY = "readonly"
                self.assertEqual(mod._state(), {"policy": "readonly"})
                mod.POLICY = "workspace"
                self.assertEqual(mod._state(), {"policy": "workspace"})

                srv = mod.WorkbenchHTTPServer(("127.0.0.1", 0), mod.H)
                port = srv.server_address[1]
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    # 1. Health whitelist vs full auth
                    code, body, _ = _http_req(port, "GET", "/api/health")
                    self.assertEqual(code, 200)
                    self.assertTrue(body.get("ok"))
                    self.assertNotIn("paths", body)

                    code, _, _ = _http_req(port, "GET", "/api/health?full=1")
                    self.assertEqual(code, 401)

                    code, body, _ = _http_req(port, "GET", "/api/health?full=1", token=token)
                    self.assertEqual(code, 200)
                    self.assertEqual(body.get("instance"), mod.INSTANCE_ID)

                    # 2. Live globals over HTTP + legacy write migration guard + gflow save
                    code, body, _ = _http_req(port, "GET", "/api/state", token=token)
                    self.assertEqual((code, body), (200, {"policy": "workspace"}))
                    mod.POLICY = "readonly"
                    code, body, _ = _http_req(port, "GET", "/api/state", token=token)
                    self.assertEqual((code, body), (200, {"policy": "readonly"}))
                    mod.POLICY = "workspace"

                    code, body, _ = _http_req(port, "POST", "/api/policy", token=token, body={"policy": "readonly"})
                    self.assertEqual(code, 409)

                    code, body, _ = _http_req(
                        port,
                        "POST",
                        "/api/gflow/config",
                        token=token,
                        body={"codeowners": "# test", "pr_template": "## test"},
                        headers={"X-Harness-Client-Version": "2"},
                    )
                    self.assertEqual(code, 200, body)
                    self.assertTrue(body.get("ok"))

                    # 3. Voice route honors live monkeypatch on unregistered spec module
                    with patch.object(mod, "VOICE_AUDIO_MAX_BYTES", 32), \
                         patch.object(mod, "VOICE_TRANSCRIBE_JSON_LIMIT", 4096):
                        big_b64 = base64.b64encode(b"x" * 64).decode("ascii")
                        code, body, _ = _http_req(
                            port,
                            "POST",
                            "/api/v2/voice/transcribe",
                            token=token,
                            body={"audioBase64": big_b64},
                        )
                        self.assertEqual(code, 413)
                        self.assertEqual(body.get("code"), "audio_too_large")

                    # 4. Core GET routes across all extracted domains
                    for route in (
                        "/api/gflow/config",
                        "/api/config",
                        "/api/models",
                        "/api/skills",
                        "/api/commands",
                        "/api/mcp",
                        "/api/sessions",
                        "/api/jobs",
                        "/api/grants",
                        "/api/habits",
                        "/api/memory",
                        "/api/facts",
                        "/api/context",
                        "/api/v2/events/callbacks",
                    ):
                        code, body, _ = _http_req(port, "GET", route, token=token)
                        self.assertEqual(code, 200, f"GET {route} failed: {code} {body}")

                    # 5. Host-context PUT/GET/DELETE roundtrip
                    code, body, _ = _http_req(
                        port,
                        "PUT",
                        "/api/v2/conversations/threads/t-m53/host-context",
                        token=token,
                        body={"workspace": "demo"},
                    )
                    self.assertEqual(code, 200, body)
                    code, body, _ = _http_req(
                        port,
                        "GET",
                        "/api/v2/conversations/threads/t-m53/host-context",
                        token=token,
                    )
                    self.assertEqual(code, 200, body)
                    self.assertEqual(body.get("context"), {"workspace": "demo"})
                    code, body, _ = _http_req(
                        port,
                        "DELETE",
                        "/api/v2/conversations/threads/t-m53/host-context",
                        token=token,
                    )
                    self.assertEqual(code, 200, body)

                    # 6. OPTIONS, HEAD, 405, 404
                    code, _, hdrs = _http_req(port, "OPTIONS", "/api/health")
                    self.assertEqual(code, 204)
                    self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "*")

                    code, _, _ = _http_req(port, "HEAD", "/api/health")
                    self.assertEqual(code, 401)
                    code, _, _ = _http_req(port, "HEAD", "/api/health", token=token)
                    self.assertEqual(code, 404)

                    code, _, _ = _http_req(port, "PUT", "/api/unknown", token=token)
                    self.assertEqual(code, 405)
                    code, _, _ = _http_req(port, "DELETE", "/api/unknown", token=token)
                    self.assertEqual(code, 405)
                    code, _, _ = _http_req(port, "GET", "/outside-api", token=token)
                    self.assertEqual(code, 404)

                    # 7. Shutdown rejection gate
                    srv._shutting_down = True
                    code, body, _ = _http_req(port, "POST", "/api/policy", token=token, body={"policy": "workspace"})
                    self.assertEqual(code, 503)
                    self.assertEqual(body.get("code"), "server_shutting_down")
                    code, body, _ = _http_req(
                        port,
                        "POST",
                        "/api/v2/desktop/efficiency",
                        token=token,
                        body={"background": False, "revision": 1},
                    )
                    self.assertEqual(code, 200, body)
                finally:
                    srv.shutdown()
                    srv.server_close()
                    t.join(timeout=5)
                    if mod is not None and orig_ch_root is not None:
                        mod.CH.ROOT = orig_ch_root


if __name__ == "__main__":
    unittest.main()
