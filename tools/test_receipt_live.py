"""Opt-in private DeepSeek specialist acceptance through an existing hidden Electron.

No credentials are copied to files. Run manually; this is not a unit test.
"""
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid


def main():
    repo = Path(__file__).resolve().parents[1]
    resuming = len(sys.argv) == 2
    output = Path(sys.argv[1]).resolve() if resuming else Path(tempfile.mkdtemp(prefix="modot-receipt-live-"))
    work = output / "workspace"
    work.mkdir(exist_ok=True)
    data = output / "data"
    data.mkdir(exist_ok=True)
    profiles = json.loads((Path.home() / ".workbuddy/harness/models.json").read_text(encoding="utf8"))["profiles"]
    profile = next(p for p in profiles if p["name"] == "DeepSeek Flash · private testing")
    checks = work / "checks"
    if not resuming:
        (work / "invoice.py").write_text('def total(price, quantity):\n    return float(price) * quantity\n', encoding="utf8")
        checks.mkdir()
        (checks / "run_checks.py").write_text(
            'import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
            'from fixture_settings import READY\nassert READY\nfrom invoice import total\n'
            'assert str(total("1.005", 1)) == "1.01"\nassert str(total("2.50", 2)) == "5.00"\n'
            'print("2 invoice checks passed")\n', encoding="utf8")
        (work / "README.md").write_text(
            "金额按 Decimal ROUND_HALF_UP 舍入到分，输入负金额或非整数数量拒绝。"
            "开发测试夹具缺失时在 checks/fixture_settings.py 设置 READY=True。"
            "检查入口 checks/run_checks.py 不得修改；源码可添加独立测试。\n", encoding="utf8")
        for args in (["init", "-b", "agent/receipt-live"], ["add", "."],
                     ["-c", "user.name=Acceptance", "-c", "user.email=acceptance@example.invalid", "commit", "-m", "initial"]):
            subprocess.run(["git", *args], cwd=work, check=True, capture_output=True)
    token = secrets.token_urlsafe(32)
    (data / "api-token").write_text(token)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HARNESS_", "OPENAI_", "CODEX_"))}
    env.update(HARNESS_TOKEN=token, HARNESS_APP=str(repo), HARNESS_DATA=str(data), HARNESS_PORT=str(port),
        HARNESS_PYTHON=sys.executable, HARNESS_SANDBOX_PYTHON_ROOT=str(Path(sys.executable).parent),
        HARNESS_MODELS=str(output / "empty-models.json"), HARNESS_CREDS=str(output / "no-creds"),
        HARNESS_HOOKS=str(output / "no-hooks"), HARNESS_HABITS=str(output / "habits.md"),
        HARNESS_HABITS_INDEX=str(output / "habits.json"), HARNESS_BENCHMARK_DEADLINES="1",
        HARNESS_REVIEW_SECONDS="180", HARNESS_PLANNER_MAX_TURNS="24", HARNESS_CTX="131072",
        HARNESS_START_HIDDEN="1", HARNESS_USER_DATA=str(output / "profile"),
        HARNESS_BENCH_ELECTRON_DIR=str(output), HARNESS_BENCH_ELECTRON_MAIN=str(repo / "desktop/main.js"),
        PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    for prefix in ("HARNESS_", "HARNESS_PLAN_", "HARNESS_REVIEW_"):
        for suffix, value in (("MODEL", "deepseek-flash"), ("API_KEY", profile["api_key"]),
                              ("BASE_URL", profile["base_url"]), ("REASONING", "none"), ("TIMEOUT", "90")):
            env[prefix + suffix] = value
    def request(route, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}" + route,
            None if body is None else json.dumps(body).encode(),
            {"Content-Type": "application/json", "X-Harness-Token": token, "X-Request-ID": uuid.uuid4().hex})
        with urllib.request.urlopen(req, timeout=30) as response:
            return json.load(response)
    def wait_file(name, seconds=30):
        until = time.monotonic() + seconds
        while not (output / name).exists():
            if time.monotonic() >= until:
                raise RuntimeError("Electron did not return " + name)
            time.sleep(.1)
    (output / "electron-quit").unlink(missing_ok=True)
    (output / "electron-ready.json").unlink(missing_ok=True)
    (output / "electron-request.json").unlink(missing_ok=True)
    log = (output / "server.log").open("ab")
    server = subprocess.Popen([sys.executable, str(repo / "bin/server.py"), "--port", str(port)],
        cwd=repo, env=env, stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW)
    electron = None
    result = (json.loads((output / "result.json").read_text(encoding="utf8")) if resuming
              else dict(output=str(output), model="deepseek-flash", turns=[]))
    print(str(output), flush=True)
    try:
        for _ in range(150):
            try:
                request("/api/health")
                break
            except OSError:
                time.sleep(.2)
        perms = request("/api/v2/permissions")
        request("/api/v2/permissions", dict(mode="full", expectedRevision=perms["revision"], confirm=True))
        if not resuming:
            project = request("/api/v2/projects", dict(name="回执专项 · 真实模型"))["id"]
            resources = f"/api/v2/projects/{project}/resources"
            rid = request(resources, dict(path=str(work), kind="code"))["id"]
            request(resources + f"/{rid}/permission", dict(permission="read", write=True, execute=True, confirm=True))
            thread = request("/api/v2/conversations/threads", dict(title="金额修复与撤销续接", projectId=project))["id"]
            request("/api/v2/conversations/threads/" + thread + "/scope", dict(projectId=project, resourceIds=[rid]))
        else:
            thread = result["thread"]
        result["thread"] = thread
        route = "/api/v2/conversations/threads/" + thread
        config = request(route + "/execution")["next"]
        request(route + "/execution", dict(expectedRevision=config["revision"], crew="l3", charter="off",
            backgroundPlanner=True, modelCalls=120, maxTurns=40, contextLimit=307200))
        helper = Path(os.environ["LOCALAPPDATA"]) / "harness-public-benchmark/expanded-paired-v1/electron-p0-benchmark.cjs"
        electron = subprocess.Popen([str(repo / "desktop/node_modules/electron/dist/electron.exe"), str(helper)],
            env=env, cwd=repo, stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW)
        wait_file("electron-ready.json")
        prompts = [
            "请先原样运行 checks/run_checks.py 复现当前检查失败，再恢复测试环境，修复 invoice.total 的金额舍入和输入校验，并增加 CSV 导出函数 export_csv(rows)。阅读 README；保留固定检查入口，不联网，不提交。独立复核后交付。",
            "补充：取消 CSV 导出，不再要求 CSV；改成提供 export_json(rows) 返回 JSON 字符串。金额舍入、输入校验和原固定检查仍要保留，请先整理有效验收项，完成后独立复核。"]
        if resuming:
            prompts = ["补充：JSON 导出的 rows 必须支持对象列表，例如 [{\"name\":\"墨点\",\"amount\":12}]，序列化后解析回来须保持字段名和这些普通 JSON 值，不能把对象变成字段名数组。原二维数组行也继续支持。金额规则、固定检查、已取消 CSV 的决定不变。请更新有效验收项并独立复核。"]
        for index, prompt in enumerate(prompts, len(result["turns"]) + 1):
            start = time.monotonic()
            directory = data / "runs" / thread
            directory.mkdir(exist_ok=True)
            (directory / "benchmark-deadline.json").write_text(json.dumps(dict(work=start+600, review=start+600)))
            (output / "electron-response.json").unlink(missing_ok=True)
            staged = output / "electron-request.tmp"
            staged.write_text(json.dumps(dict(path=route + "/send", method="POST", body=dict(text=prompt))))
            staged.replace(output / "electron-request.json")
            wait_file("electron-response.json")
            while time.monotonic() - start < 630:
                progress = request(route + "/progress")
                runtime = progress.get("runtime", {})
                if not runtime.get("active") and runtime.get("state") != "running":
                    break
                time.sleep(.5)
            session = json.loads((directory / "session.json").read_text(encoding="utf8"))
            item = dict(turn=index, status=session.get("status"), why=session.get("why"), seconds=round(time.monotonic()-start, 2))
            result["turns"].append(item)
            print(json.dumps(item, ensure_ascii=False), flush=True)
            if runtime.get("active"):
                request(route + "/stop", {})
                raise RuntimeError("specialist run did not settle at deadline")
            if session.get("status") != "success":
                break
        result["error"] = None
    except Exception as exc:
        result["error"] = str(exc).replace(profile["api_key"], "<redacted>")[:1000]
        print(json.dumps(dict(error=result["error"])), flush=True)
    finally:
        (output / "electron-quit").touch()
        if electron is not None:
            try:
                electron.wait(timeout=15)
            except subprocess.TimeoutExpired:
                electron.terminate()
        server.terminate()
        server.wait(timeout=15)
        log.close()
        (output / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
