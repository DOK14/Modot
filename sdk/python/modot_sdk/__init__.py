"""Synchronous, standard-library Modot v2 SDK."""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlencode, urlsplit


class ModotError(RuntimeError):
    def __init__(self, status, body):
        self.status = status
        self.body = body
        super().__init__(body.get("error") or body.get("code") or f"HTTP {status}")


def _slot(session_id):
    return "/api/v2/conversations/threads/" + quote(session_id, safe="") + "/host-context"


def _frames(response):
    data = []
    for line in response:
        raw = line.rstrip(b"\r\n")
        if raw.startswith(b"data:"):
            data.append(raw[5:].lstrip())
        elif not raw and data:
            yield json.loads(b"\n".join(data))
            data.clear()
    # An incomplete frame at EOF must be replayed, never acknowledged.


class ModotClient:
    def __init__(self, base_url: str, token: str, *, timeout: float = 30):
        url = urlsplit(base_url)
        if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1") or url.username is not None
                or url.path not in ("", "/") or url.query or url.fragment or not token.strip()):
            raise ValueError("A loopback HTTP origin and a token are required")
        self.base_url = base_url.rstrip("/")
        self._host = url.hostname
        self._port = url.port
        self._headers = {"Authorization": "Bearer " + token.strip(), "X-Harness-Client-Version": "2"}
        self.timeout = timeout

    def _connection(self):
        return http.client.HTTPConnection(self._host, self._port, timeout=self.timeout)

    def request(self, method: str, path: str, body=None, *, request_id=None):
        if not path.startswith("/api/"):
            raise ValueError("Expected an absolute API path")
        headers = self._headers.copy()
        raw = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if request_id:
            headers["X-Request-ID"] = request_id
        conn = self._connection()
        try:
            conn.request(method, path, raw, headers)
            with conn.getresponse() as response:
                result = json.load(response)
                if not 200 <= response.status < 300 or result.get("ok") is False:
                    raise ModotError(response.status, result)
                return result
        finally:
            conn.close()

    def register_mcp(self, server: dict):
        return self.request("POST", "/api/v2/host/mcp-servers", server)["server"]

    def create_conversation(self, title: str, **options):
        return self.request("POST", "/api/v2/conversations/threads", {"title": title, **options})

    def set_host_context(self, session_id: str, context: dict, *, entries=None, merge=False):
        body = {"context": context, "merge": merge}
        if entries is not None:
            body["entries"] = entries
        return self.request("PUT", _slot(session_id), body)

    def get_host_context(self, session_id: str):
        return self.request("GET", _slot(session_id))

    def clear_host_context(self, session_id: str):
        return self.request("DELETE", _slot(session_id))

    def trigger_event(self, event: str, **options):
        return self.request("POST", "/api/v2/events/trigger", {"event": event, **options})

    def decide_approval(self, request_id: str, fingerprint: str, decision: str, **options):
        path = "/api/v2/permissions/requests/" + quote(request_id, safe="") + "/decide"
        return self.request("POST", path, {"fingerprint": fingerprint, "decision": decision, **options})

    def events(self, *, session_id=None, types=(), last_event_id=None, reconnect=True):
        """Yield complete events. Use contextlib.closing when leaving a stream early."""
        query = {}
        if session_id:
            query["sessionId"] = session_id
        if types:
            query["types"] = types if isinstance(types, str) else ",".join(types)
        path = "/api/v2/events/stream?" + urlencode(query)
        cursor = last_event_id
        while True:
            conn = self._connection()
            headers = {**self._headers, "Accept": "text/event-stream"}
            if cursor is not None:
                headers["Last-Event-ID"] = str(cursor)
            try:
                conn.request("GET", path, headers=headers)
                with conn.getresponse() as response:
                    if response.status != 200:
                        raise ModotError(response.status, json.load(response))
                    if response.headers.get_content_type() != "text/event-stream":
                        raise ValueError("Expected an SSE response")
                    for event in _frames(response):
                        cursor = event["id"]
                        yield event
            except (OSError, http.client.IncompleteRead):
                if not reconnect:
                    raise
            finally:
                conn.close()
            if not reconnect:
                return
            time.sleep(0.25)

    def shutdown(self):
        return self.request("POST", "/api/v2/lifecycle", {"action": "shutdown", "confirm": True})


class HeadlessServer:
    """Own one child process and its temporary readiness file. The host owns the data directory."""

    def __init__(self, data_dir, *, server="bin/server.py", python=sys.executable, timeout=30):
        self._runtime = tempfile.TemporaryDirectory(prefix="modot-sdk-")
        self.ready_path = Path(self._runtime.name) / "ready.json"
        self.process = None
        self.timeout = timeout
        server = Path(server).resolve()
        env = {**os.environ, "PYTHONUTF8": "1"}
        # The launcher uses the engine's token file, even when embedded by another Modot process.
        env.pop("HARNESS_TOKEN", None)
        try:
            self.process = subprocess.Popen(
                [str(python), "-B", str(server), "--headless", "--port", "0", "--ready-file",
                 str(self.ready_path), "--data-dir", str(Path(data_dir).resolve()), "--parent-pid", str(os.getpid())],
                cwd=server.parent.parent, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            deadline = time.monotonic() + timeout
            while not self.ready_path.is_file():
                if self.process.poll() is not None:
                    raise RuntimeError(f"Server exited before readiness ({self.process.returncode})")
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for headless server")
                time.sleep(0.04)
            ready = json.loads(self.ready_path.read_text(encoding="utf-8"))
            if ready["pid"] != self.process.pid or ready["protocol"] != "v2" or ready["host"] != "127.0.0.1":
                raise RuntimeError("Unexpected readiness metadata")
            self.instance_id = ready["instanceId"]
            token = Path(ready["tokenPath"]).read_text(encoding="utf-8").strip()
            self.client = ModotClient(f"http://127.0.0.1:{ready['port']}", token, timeout=timeout)
        except BaseException:
            self._cleanup()
            raise

    def _cleanup(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        self._runtime.cleanup()

    def shutdown(self):
        try:
            if self.process.poll() is None:
                result = self.client.shutdown()
                if not result.get("serverShuttingDown"):
                    raise RuntimeError("Headless server did not accept shutdown")
                code = self.process.wait(self.timeout)
                if code:
                    raise RuntimeError(f"Headless server exited with status {code}")
                return result
        finally:
            self._cleanup()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.shutdown()
