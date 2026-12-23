"""Exercise the standalone runner in subprocesses against a local model fixture."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import Thread
import unittest


APP = Path(__file__).resolve().parents[1]
MODEL = "standalone-fixture"
LEGACY_IMPORT = re.compile(r"^import time:.*[|]\s+loop\.legacy_entry\s*$", re.MULTILINE)
LIVE_IMPORT = re.compile(r"^import time:.*[|]\s+loop\.live\s*$", re.MULTILINE)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def tool_call(ident, name, **arguments):
    return {"tool_calls": [{"id": ident, "type": "function", "index": 0,
                            "function": {"name": name, "arguments": json.dumps(arguments)}}]}


class StandaloneRunner(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="modot-standalone-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.data = self.root / "data"
        self.work = self.root / "中文 工程"
        self.work.mkdir()
        self.task = self.root / "task.md"
        self.session = self.data / "runs" / "cli-explicit"
        self.requests = []
        self.catalogue_requests = 0
        self.catalogue = {"id": MODEL, "context_window": 131072, "max_output_tokens": 1024}
        self.responses = deque()

        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def send(self, content_type, body, status=200):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.end_headers()
                self.wfile.write(body.encode("utf-8"))

            def do_GET(self):
                if self.path != "/v1/models":
                    self.send_error(404)
                    return
                test.catalogue_requests += 1
                self.send("application/json", json.dumps({"data": [test.catalogue]}))

            def do_POST(self):
                if self.path != "/v1/chat/completions":
                    self.send_error(404)
                    return
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                test.requests.append(body)
                ceiling = test.catalogue["max_output_tokens"]
                if body.get("max_tokens", 0) > ceiling:
                    self.send("application/json", json.dumps({"error": {
                        "type": "invalid_request_error", "message": f"max_tokens must be <= {ceiling}",
                    }}), 400)
                    return
                if not test.responses:
                    self.send_error(400, "Unexpected extra model call")
                    return
                delta = test.responses.popleft()
                if callable(delta):
                    delta = delta()
                finish = "tool_calls" if "tool_calls" in delta else "stop"
                if body.get("stream"):
                    frame = {"model": MODEL, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                    self.send("text/event-stream", "data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n")
                else:
                    frame = {"model": MODEL, "choices": [{"index": 0, "message": delta, "finish_reason": finish}]}
                    self.send("application/json", json.dumps(frame))

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        excluded = ("HARNESS_", "PYTHON", "OPENAI_", "DEEPSEEK_", "KIMI_", "GLM_")
        self.env = {key: value for key, value in os.environ.items()
                    if not key.upper().startswith(excluded) and not key.upper().endswith(("_API_KEY", "_AUTH_TOKEN"))}
        self.env.update(HARNESS_APP=str(APP), HARNESS_DATA=str(self.data),
                        HARNESS_SANDBOX_LIFECYCLE_ROOT=str(self.root / "sandbox-lifecycle"),
                        HARNESS_CREDS=str(self.root / "no-credentials.env"),
                        HARNESS_MODELS=str(self.root / "models.json"), HARNESS_HOOKS=str(self.root / "no-hooks.json"),
                        HARNESS_HABITS=str(self.root / "habits.md"), HARNESS_HABITS_INDEX=str(self.root / "habits.json"),
                        HARNESS_SKILLS=str(self.root / "skills"), HARNESS_AGENTS=str(self.root / "agents"),
                        HARNESS_MCP=str(self.root / "no-mcp.json"),
                        HARNESS_BASELINE_HITS=str(self.root / "baseline-hits.jsonl"),
                        NO_PROXY="127.0.0.1,localhost", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        for prefix in ("HARNESS", "HARNESS_PLAN", "HARNESS_REVIEW"):
            self.env.update({prefix + "_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                             prefix + "_API_KEY": "fixture-only", prefix + "_MODEL": MODEL,
                             prefix + "_MAXTOK": "1024"})

    def cli(self, *args, **kwargs):
        result = self.run_process(*args, **kwargs)
        self.assertFalse(self.responses, "The CLI did not consume all fixture replies")
        return result

    def run_process(self, *args, expected=0, live=False):
        result = subprocess.run([sys.executable, "-B", "-X", "importtime", str(APP / "bin" / "run-task.py"),
                                 *map(str, args)], cwd=self.root, env=self.env, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=60,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        errors = "\n".join(line for line in result.stderr.splitlines() if not line.startswith("import time:"))
        self.assertEqual(result.returncode, expected, errors or result.stdout[-4000:])
        self.assertIsNone(LEGACY_IMPORT.search(result.stderr), "Standalone CLI loaded the historical role adapter")
        self.assertEqual(bool(LIVE_IMPORT.search(result.stderr)), live, "Unexpected live watcher import")
        return result

    def events(self, directory):
        return [json.loads(line) for line in (directory / "events.jsonl").read_text("utf-8").splitlines()]

    def user_text(self, messages):
        return [row["content"].removeprefix("[goal]\n") for row in messages if row["role"] == "user"]

    def paired_results(self, messages):
        pairs = []
        for call_id in ("fixture-read", "fixture-write"):
            calls = [index for index, row in enumerate(messages) if row.get("role") == "assistant"
                     and any(call.get("id") == call_id for call in row.get("tool_calls", []))]
            results = [index for index, row in enumerate(messages)
                       if row.get("role") == "tool" and row.get("tool_call_id") == call_id]
            self.assertEqual((len(calls), len(results)), (1, 1), call_id)
            self.assertLess(calls[0], results[0], call_id)
            pairs.append(messages[results[0]]["content"])
        return pairs

    def test_absolute_session_reads_and_writes_with_mechanical_checks_then_resumes_by_relative_path(self):
        task = "核对独立 CLI 编号。\r\n    这一行的缩进和换行保留。\r\n写出你看到的编号。"
        self.task.write_bytes(task.encode("utf-8"))
        marker = "standalone-read-619"
        (self.work / "fixture.txt").write_text(marker, encoding="utf-8")
        output = self.work / "report.md"
        first_reply = "实际读取的编号是 " + marker
        self.responses.extend([tool_call("fixture-read", "read_file", path="fixture.txt"),
                               tool_call("fixture-write", "write_file", path=output.name, content=first_reply),
                               {"content": first_reply}])
        self.cli("--task", self.task, "--session", self.session, "--cwd", self.work,
                 "--out", output, "--trace", self.root / "first.json", "--min-reads", 1, "--min-chars", 12)
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.catalogue_requests, 1)
        self.assertTrue(all(packet.get("stream") for packet in self.requests))
        self.assertIn(task, self.user_text(self.requests[0]["messages"]))
        tool_results = self.paired_results(self.requests[-1]["messages"])
        self.assertIn(marker, tool_results[0])
        self.assertTrue(json.loads(tool_results[1])["ok"])
        self.assertEqual(output.read_text("utf-8").strip(), first_reply)
        self.assertEqual((self.work / "fixture.txt").read_text("utf-8"), marker)
        self.assertTrue(read_json(self.session / "summary.json")["verify"]["ok"])
        original = read_json(self.session / "session.json")
        self.assertEqual(original["status"], "success")

        followup = "继续上次的文件检查，引用原文中的编号，不需要再读取文件。"
        response = "沿用原回执中的编号 " + marker
        self.responses.append({"content": response})
        self.cli("--resume", self.session.relative_to(self.root), "--say", followup,
                 "--cwd", self.work.name, "--out", "follow-up.md", "--trace", "follow-up.json", "--no-stream")
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(self.catalogue_requests, 1, "续问在新进程中复用同一份目录结果")
        packet = self.requests[-1]
        self.assertFalse(packet.get("stream"))
        messages = packet["messages"]
        user_messages = self.user_text(messages)
        self.assertIn(task, user_messages)
        # 续问入包时，宿主会在原文后追加任务归属说明。
        self.assertEqual(user_messages[-1].partition("\n【宿主输出协议】")[0], followup)
        self.assertIn(first_reply, [row.get("content") for row in messages if row["role"] == "assistant"])
        self.assertEqual(self.paired_results(messages), tool_results)
        current = read_json(self.session / "session.json")
        self.assertEqual(current["status"], "success")
        self.assertNotEqual(current["run_id"], original["run_id"])
        self.assertEqual((self.work / "follow-up.md").read_text("utf-8").strip(), response)
        self.assertTrue((self.root / "follow-up.json").is_file())
        self.assertTrue(any(row.get("run_id") == current["run_id"] and row.get("act") == "say"
                            and row.get("text") == response for row in self.events(self.session)))

    def test_output_limit_changes_after_write_retries_only_rejected_request(self):
        self.task.write_text("生成一次文件，并报告结果。", encoding="utf-8")
        self.env["HARNESS_MAXTOK"] = "16384"
        self.catalogue["max_output_tokens"] = 8192

        def write_then_change_catalogue():
            self.catalogue.update(context_window=65536, max_output_tokens=2048)
            return tool_call("fixture-write", "write_file", path="once.txt", content="only once")

        self.responses.extend([write_then_change_catalogue, {"content": "写入成功。"}])
        self.cli("--task", self.task, "--session", self.session, "--cwd", self.work,
                 "--out", self.work / "answer.md")
        self.assertEqual([req["max_tokens"] for req in self.requests], [8192, 8192, 2048])
        self.assertEqual(self.requests[1]["messages"], self.requests[2]["messages"])
        receipts = [m for m in self.requests[2]["messages"] if m.get("tool_call_id") == "fixture-write"]
        self.assertEqual(len(receipts), 1)
        writes = [event for event in self.events(self.session)
                  if event.get("act") == "tool" and event.get("tool") == "write_file"]
        self.assertEqual(len(writes), 1)
        self.assertTrue(writes[0]["ok"])
        self.assertEqual((self.work / "once.txt").read_text("utf-8"), "only once")
        self.assertEqual(self.catalogue_requests, 2)
        self.responses.append({"content": "重开成功。"})
        self.cli("--task", self.task, "--cwd", self.work, "--out", self.work / "again.md", "--no-stream")
        self.assertEqual(self.catalogue_requests, 2)
        self.assertEqual(self.requests[-1]["max_tokens"], 2048)

    def test_two_sessions_share_one_cold_catalogue_lookup_but_send_separate_prompts(self):
        self.task.write_text("核对连接。", encoding="utf-8")
        self.responses.extend([{"content": "已收到。"}, {"content": "已收到。"}])
        with ThreadPoolExecutor(max_workers=2) as pool:
            runs = []
            for name in ("one", "two"):
                work = self.root / name
                work.mkdir()
                runs.append(pool.submit(self.run_process, "--task", self.task, "--cwd", work,
                                        "--session", self.data / "runs" / name, "--out", work / "reply.md"))
            for run in runs:
                run.result()
        self.assertEqual((self.catalogue_requests, len(self.requests)), (1, 2))
        self.assertFalse(self.responses)
        for name in ("one", "two"):
            self.assertEqual((self.root / name / "reply.md").read_text("utf-8").strip(), "已收到。")

    def test_omitted_session_uses_an_isolated_default_directory(self):
        self.task.write_text("CLI_DEFAULT_SESSION_FIXTURE", encoding="utf-8")
        self.responses.append({"content": "默认会话的真实回复。"})
        self.cli("--task", self.task.name, "--cwd", self.work.name, "--out", "relative.md", "--no-stream")
        self.assertEqual(len(self.requests), 1)
        self.assertIn("CLI_DEFAULT_SESSION_FIXTURE", self.user_text(self.requests[0]["messages"]))
        sessions = list((self.data / "runs" / "sessions").glob("*/session.json"))
        self.assertEqual(len(sessions), 1)
        self.assertEqual(read_json(sessions[0])["status"], "success")
        self.assertEqual((self.work / "relative.md").read_text("utf-8").strip(), "默认会话的真实回复。")

    def test_explicit_draft_stays_unlocked_and_execution_does_not_import_legacy(self):
        self.task.write_text("CLI_DRAFT_FIXTURE，检查本地记录。", encoding="utf-8")
        claim = "核对本地标记"
        (self.work / "check_marker.py").write_text("assert 6 * 7 == 42\n", encoding="utf-8")
        answer = "已整理本地记录。"
        self.responses.extend([{"content": json.dumps([{"claim": claim, "check": "python check_marker.py",
                                                        "pass": "退出码 0"}], ensure_ascii=False)},
                               {"content": answer}])
        self.cli("--task", self.task.name, "--session", self.session.relative_to(self.root),
                 "--cwd", self.work.name, "--out", "draft-result.md", "--draft-contract")
        self.assertEqual(len(self.requests), 2)
        self.assertFalse(self.requests[0].get("tools"))
        self.assertTrue(self.requests[1].get("tools"))
        self.assertIn("CLI_DRAFT_FIXTURE", json.dumps(self.requests[0]["messages"]))
        contract = read_json(self.work / "done.json")
        self.assertEqual([item["claim"] for item in contract["done"]], [claim])
        self.assertFalse((self.work / "done.lock").exists())
        self.assertEqual((self.work / "draft-result.md").read_text("utf-8").strip(), answer)
        self.assertTrue(any(row.get("act") == "contract" and row.get("ok") and row.get("need_lock")
                            for row in self.events(self.session)))

    def test_explicit_live_uses_l0_and_keeps_the_watcher(self):
        self.task.write_text("CLI_LIVE_FIXTURE，回报当前状态。", encoding="utf-8")
        self.responses.append({"content": "显式实时自检的会话仍能完成。"})
        result = self.cli("--task", self.task, "--session", self.session, "--cwd", self.work,
                          "--out", "live-result.md", "--live", "--no-stream", live=True)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(read_json(self.session / "session.json")["status"], "success")
        self.assertEqual((self.work / "live-result.md").read_text("utf-8").strip(), "显式实时自检的会话仍能完成。")
        rows = self.events(self.session)
        self.assertFalse(any(event.get("act") == "benni" for event in rows))
        self.assertFalse(any(event.get("role") == "reviewer" for event in rows))
        self.assertIn("实时自检：", result.stdout)


if __name__ == "__main__":
    unittest.main()
