// 端到端离屏 Electron + workbench.py + 原生 Win32 COM UIA 全链路验收脚本：
// 验证主模型触发指引、同名窗口消歧卡、UIA 无干扰操作 + 单窗抓图透明计数、1A 沙箱边界提示、
// 主桌面真键鼠结构化审批（本会话允许）、悬浮 Dock 一键「我操作完了，继续」单次唤醒与终态回执卡。
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { once } = require("node:events");

if (process.versions.electron && process.type === "browser") {
  const { app } = require("electron");
  app.on("browser-window-created", (_event, win) => {
    win.on("show", () => {
      win.hide();
      process.exitCode = 1;
      console.error("The isolated test window became visible");
    });
  });
  require("../desktop/main.js");
} else {
  run().catch(error => {
    console.error(error);
    process.exitCode = 1;
  });
}

function spawnWin32Fixture(pythonExe, tmpDir, tag, initialStatus) {
  const readyFile = path.join(tmpDir, `ready_${tag}.txt`);
  const scriptPath = path.join(tmpDir, `win32_${tag}.py`);
  const title = "季度报表 - 实测窗口 *";
  const script = `
import ctypes, ctypes.wintypes as wt, sys
from pathlib import Path
u = ctypes.windll.user32
k = ctypes.windll.kernel32
WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
u.DefWindowProcW.restype = ctypes.c_ssize_t
u.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
u.CreateWindowExW.restype = wt.HWND
u.RegisterClassW.argtypes = [ctypes.c_void_p]
u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
u.UpdateWindow.argtypes = [wt.HWND]
u.SetWindowTextW.argtypes = [wt.HWND, wt.LPCWSTR]
k.GetModuleHandleW.argtypes = [wt.LPCWSTR]
k.GetModuleHandleW.restype = wt.HMODULE
class WNDCLASSW(ctypes.Structure):
    _fields_ = [('style', wt.UINT), ('lpfnWndProc', WNDPROC), ('cbClsExtra', ctypes.c_int),
                ('cbWndExtra', ctypes.c_int), ('hInstance', wt.HINSTANCE), ('hIcon', wt.HICON),
                ('hCursor', wt.HANDLE), ('hbrBackground', wt.HBRUSH), ('lpszMenuName', wt.LPCWSTR),
                ('lpszClassName', wt.LPCWSTR)]
cnt = [0]
lbl_ref = [0]
def wndproc(hwnd, msg, wp, lp):
    if msg == 0x0111 and (wp & 0xFFFF) == 101:
        cnt[0] += 1
        u.SetWindowTextW(lbl_ref[0], f"${initialStatus}=" + str(cnt[0]))
        return 0
    if msg == 0x0002:
        u.PostQuitMessage(0)
        return 0
    return u.DefWindowProcW(hwnd, msg, wp, lp)
proc_cb = WNDPROC(wndproc)
hinst = k.GetModuleHandleW(None)
cls_name = "ModotE2EWin_${tag}"
wc = WNDCLASSW(0, proc_cb, 0, 0, hinst, None, None, 6, None, cls_name)
u.RegisterClassW(ctypes.byref(wc))
hwnd = u.CreateWindowExW(0, cls_name, ${JSON.stringify(title)}, 0x00CF0000, 120, 120, 420, 240, None, None, hinst, None)
lbl = u.CreateWindowExW(0, "STATIC", "${initialStatus}=0", 0x50000000, 20, 20, 220, 24, hwnd, wt.HMENU(100), hinst, None)
lbl_ref[0] = lbl
u.CreateWindowExW(0, "BUTTON", "点击导出测试", 0x50000000, 20, 60, 150, 32, hwnd, wt.HMENU(101), hinst, None)
u.CreateWindowExW(0x200, "EDIT", "", 0x50800000, 20, 110, 280, 26, hwnd, wt.HMENU(102), hinst, None)
u.ShowWindow(hwnd, 5)
u.UpdateWindow(hwnd)
Path(sys.argv[1]).write_text(str(hwnd), encoding="utf-8")
msg = wt.MSG()
while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
    u.TranslateMessage(ctypes.byref(msg))
    u.DispatchMessageW(ctypes.byref(msg))
`;
  fs.writeFileSync(scriptPath, script, "utf8");
  const child = spawn(pythonExe, [scriptPath, readyFile], { windowsHide: false, stdio: "ignore" });
  return { child, readyFile };
}

function sendToolCallSse(res, id, calls) {
  res.writeHead(200, { "Content-Type": "text/event-stream" });
  calls.forEach((call, idx) => {
    res.write(
      "data: " +
        JSON.stringify({
          id,
          choices: [
            {
              index: 0,
              delta: {
                role: idx === 0 ? "assistant" : undefined,
                tool_calls: [
                  {
                    index: idx,
                    id: call.id,
                    type: "function",
                    function: {
                      name: call.name,
                      arguments: JSON.stringify(call.args),
                    },
                  },
                ],
              },
              finish_reason: null,
            },
          ],
        }) +
        "\n\n",
    );
  });
  res.write(
    "data: " +
      JSON.stringify({
        id,
        choices: [{ index: 0, delta: {}, finish_reason: "tool_calls" }],
      }) +
      "\n\n",
  );
  res.end("data: [DONE]\n\n");
}

function sendTextSse(res, id, content) {
  res.writeHead(200, { "Content-Type": "text/event-stream" });
  res.write(
    "data: " +
      JSON.stringify({
        id,
        choices: [{ index: 0, delta: { role: "assistant", content }, finish_reason: null }],
      }) +
      "\n\n",
  );
  res.write(
    "data: " +
      JSON.stringify({
        id,
        choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
      }) +
      "\n\n",
  );
  res.end("data: [DONE]\n\n");
}

async function run() {
  const { Driver, wait } = require("./electron_cdp.cjs");
  const out = fs.mkdtempSync(path.join(process.env.MODOT_TEST_OUTPUT || os.tmpdir(), "modot-cu-e2e-"));
  const screenshotsDir = process.env.MODOT_CU_SCREENSHOTS || path.join(out, "screenshots");
  fs.mkdirSync(screenshotsDir, { recursive: true });
  const exe = process.env.HARNESS_ELECTRON || require("../desktop/node_modules/electron");
  const pythonExe = process.env.HARNESS_PYTHON;
  assert.ok(pythonExe && fs.existsSync(pythonExe), "HARNESS_PYTHON must point to python.exe");

  // 启动两个同名 Win32 原生窗口（触发真实同名消歧 + COM UIA + PrintWindow）
  const w1 = spawnWin32Fixture(pythonExe, out, "primary", "STATUS");
  const w2 = spawnWin32Fixture(pythonExe, out, "decoy", "DECOY");
  await wait(() => fs.existsSync(w1.readyFile) && fs.existsSync(w2.readyFile), 10000);
  const hwnd1 = parseInt(fs.readFileSync(w1.readyFile, "utf8").trim(), 10);
  const hwnd2 = parseInt(fs.readFileSync(w2.readyFile, "utf8").trim(), 10);
  const target1 = "win:" + hwnd1.toString(16);
  const target2 = "win:" + hwnd2.toString(16);

  const extSavePath = path.join(out, "external-exports", "季度报表_中文校验.xlsx");
  fs.mkdirSync(path.dirname(extSavePath), { recursive: true });

  // 协调闸门：让测试在关键时刻观测并截屏 UI
  let releaseAfterList = null;
  const hitAfterList = new Promise(resolve => {
    releaseAfterList = resolve;
  });
  let gateAfterList = null;
  const pauseAfterList = new Promise(resolve => {
    gateAfterList = resolve;
  });

  const facts = {
    systemHadDesktopGuide: false,
    listedTargetsCount: 0,
    ambiguousFound: false,
    observedControls: 0,
    observedHadImage: false,
    statusAfterClick: false,
    decoyUntouched: false,
    rollingPruningApplied: false,
    handoffTurn: 0,
    resumedByUserButton: false,
    turns: 0,
  };

  let snapVer = "";
  let btnId = "";
  let editId = "";

  const provider = http.createServer(async (req, res) => {
    try {
    if (req.method === "GET") {
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({ data: [{ id: "gemini-cu-fixture" }] }));
      return;
    }
    let payload = "";
    for await (const chunk of req) payload += chunk;
    const body = JSON.parse(payload);
    facts.turns += 1;
    const messages = body.messages || [];
    console.error("[MOCK_PROVIDER] turn", facts.turns, "msgCount", messages.length, "lastRole", messages.at(-1)?.role);

    if (facts.turns === 1) {
      const sysText = messages
        .filter(m => m.role === "system")
        .map(m => (typeof m.content === "string" ? m.content : JSON.stringify(m.content)))
        .join("\n");
      facts.systemHadDesktopGuide = sysText.includes('use_tool_group(group="desktop")');
      sendToolCallSse(res, "cu-turn-1", [{ id: "call_grp", name: "use_tool_group", args: { group: "desktop" } }]);
      return;
    }

    if (facts.turns === 2) {
      sendToolCallSse(res, "cu-turn-2", [
        { id: "call_list", name: "desktop_list_targets", args: { query: "季度报表" } },
      ]);
      return;
    }

    if (facts.turns === 3) {
      const lastTool = [...messages].reverse().find(m => m.role === "tool");
      const parsed = JSON.parse(lastTool.content);
      facts.listedTargetsCount = (parsed.targets || []).length;
      const amb = (parsed.targets || []).filter(t => t.ambiguityGroup);
      facts.ambiguousFound = amb.length >= 2;
      // 通知测试脚本：现在 DOM 已经可以检查同名消歧卡了，等待测试放行
      releaseAfterList();
      await pauseAfterList;
      sendToolCallSse(res, "cu-turn-3", [
        { id: "call_obs1", name: "desktop_observe", args: { target_id: target1, capture: "window" } },
      ]);
      return;
    }

    if (facts.turns === 4) {
      const lastTool = [...messages].reverse().find(m => m.role === "tool");
      console.error("[TURN4_TOOL_LEN]", lastTool?.content?.length, "PREVIEW:", String(lastTool?.content || "").slice(0, 300));
      const parsed = JSON.parse(lastTool.content);
      facts.observedControls = parsed.controlCount || 0;
      facts.observedHadImage = messages.some(
        m => Array.isArray(m.content) && m.content.some(p => p.type === "image_url"),
      );
      snapVer = parsed.snapshotVersion || "";
      const btn = (parsed.controls || []).find(c => c.name === "点击导出测试");
      const edit = (parsed.controls || []).find(c => c.role === "Edit");
      btnId = btn ? btn.elementId : "";
      editId = edit ? edit.elementId : "";
      console.error("[TURN4_IDS]", { snapVer, btnId, editId, controlsLen: (parsed.controls || []).length });
      sendToolCallSse(res, "cu-turn-4", [
        {
          id: "call_click",
          name: "desktop_act",
          args: {
            target_id: target1,
            action: "invoke",
            snapshot_version: snapVer,
            element_id: btnId,
            highlight_label: "后台点击导出测试按钮",
          },
        },
        {
          id: "call_edit",
          name: "desktop_act",
          args: {
            target_id: target1,
            action: "set_value",
            snapshot_version: snapVer,
            element_id: editId,
            value: "季度报表_中文校验.xlsx",
            may_write_disk: true,
            save_destination: extSavePath,
            highlight_label: "写入中文导出文件名",
          },
        },
      ]);
      return;
    }

    if (facts.turns === 5) {
      const turn4Tools = messages.filter(m => m.role === "tool").slice(-2);
      console.error("[TURN4_ACT_RESULTS]", turn4Tools.map(m => String(m.content).slice(0, 260)));
      // 触发一次真实主桌面键鼠权限申请（在 auto 档弹结构化 desktop-host-input 审批条）
      sendToolCallSse(res, "cu-turn-5", [
        {
          id: "call_host_in",
          name: "desktop_act",
          args: {
            target_id: target1,
            input_steps: [{ action: "wait_ms", ms: 20 }],
            highlight_label: "主桌面键鼠微调验证",
          },
        },
      ]);
      return;
    }

    if (facts.turns === 6) {
      // 触发一次人工接手等待（悬浮 Dock + 内嵌卡片显示一键「我操作完了，继续」）
      facts.handoffTurn = facts.turns;
      sendToolCallSse(res, "cu-turn-6", [
        {
          id: "call_human",
          name: "desktop_request_input",
          args: {
            target_id: target1,
            mode: "human_step",
            reason: "请在左侧自绘画布上手动拉选导出区域",
            resume_hint: "拉完后点击「我操作完了，继续」即可自动续跑",
          },
        },
      ]);
      return;
    }

    if (facts.turns === facts.handoffTurn + 1) {
      // 接手后的第一包必须已经带回本次操作的交回回执。
      const handoff = messages.find(m => m.role === "tool" && m.tool_call_id === "call_human");
      const { operationId } = JSON.parse(handoff.content);
      const update = messages.findLast(m => typeof m.content === "string" && m.content.startsWith("[context-update:awaited-project-results:"));
      const result = update && JSON.parse(update.content.split("\n").at(-1)).values.results[operationId];
      facts.resumedByUserButton = !!operationId && result?.operationId === operationId && result.observedFacts?.resumedBy === "user_button";
      sendToolCallSse(res, "cu-turn-7", [
        { id: "call_obs_check2", name: "desktop_observe", args: { target_id: target2, capture: "none" } },
      ]);
      return;
    }

    if (facts.turns === facts.handoffTurn + 2) {
      const decoyTool = [...messages].reverse().find(m => m.role === "tool");
      facts.decoyUntouched = String(decoyTool?.content || "").includes("DECOY=0");
      // 再复核主窗口状态变成 STATUS=1（同时验证更早的 desktop_observe 被滚动剪枝折叠为 pruned=true）
      sendToolCallSse(res, "cu-turn-8", [
        { id: "call_obs_check1", name: "desktop_observe", args: { target_id: target1, capture: "none" } },
      ]);
      return;
    }

    const toolMsgs = messages.filter(m => m.role === "tool");
    const lastPrimaryTool = toolMsgs.at(-1);
    const earlierPruned = toolMsgs.slice(0, -1).some(m => String(m.content || "").includes('"pruned": true'));
    facts.statusAfterClick = String(lastPrimaryTool?.content || "").includes("STATUS=1");
    facts.rollingPruningApplied = earlierPruned;
    sendTextSse(
      res,
      "cu-turn-9",
      "已完成季度报表窗口的导出测试：主窗口点击已生效（STATUS=1），中文文件名已写入，同名对照窗口未受影响（DECOY=0），并在你一键交回后顺利收尾。",
    );
    } catch (providerErr) {
      console.error("[MOCK_PROVIDER_ERROR]", providerErr);
      res.writeHead(500, { "Content-Type": "text/plain" });
      res.end(String(providerErr));
    }
  });

  provider.listen(0, "127.0.0.1");
  await once(provider, "listening");
  const baseUrl = "http://127.0.0.1:" + provider.address().port + "/v1";
  const modelsPath = path.join(out, "models.json");
  fs.writeFileSync(
    modelsPath,
    JSON.stringify(
      {
        version: 1,
        profiles: [
          {
            id: "p-cu-fixture",
            name: "gemini-cu-fixture",
            base_url: baseUrl,
            api_key: "local-fixture",
            model: "gemini-cu-fixture",
            at: "2026-12-12 16:00",
          },
        ],
        main: "p-cu-fixture",
        review: "",
        plan: "",
        vision: "",
        atlas: "",
      },
      null,
      2,
    ),
  );

  const driver = new Driver({
    exe,
    out,
    entry: __filename,
    env: {
      HARNESS_DATA: path.join(out, "data"),
      HARNESS_MODELS: modelsPath,
      HARNESS_PYTHON: pythonExe,
      HARNESS_GIT: process.env.HARNESS_GIT,
      PYTHONDONTWRITEBYTECODE: "1",
    },
  });

  const js = expression => driver.evaluate(expression);
  async function snap(name) {
    const { data } = await driver.page.call("Page.captureScreenshot", { format: "png" });
    const filePath = path.join(screenshotsDir, name + ".png");
    fs.writeFileSync(filePath, Buffer.from(data, "base64"));
    return filePath;
  }

  const report = {
    targets: { target1, target2 },
    screenshots: {},
    checks: {},
  };

  try {
    await driver.start();
    await wait(() => js("!!document.querySelector('.new-conversation-setup')"), 20000);

    // 1. 创建一个普通会话并切换权限为 auto + sandboxDraft=true（验证 1A 边界提示 + auto 档双线分流）
    const created = await driver.request("/api/v2/conversations/threads", {
      title: "Computer Use 端到端联调",
      permissionMode: "auto",
      sandboxDraft: true,
    });
    assert.equal(created.status, 200, "Create conversation failed: " + JSON.stringify(created.body));
    const cid = created.body.id;

    // 刷新并切进该会话
    await js(`window.location.hash = ""`);
    await wait(
      () =>
        js(`(() => {
          const btn = Array.from(document.querySelectorAll('button')).find(b => b.textContent && b.textContent.includes('Computer Use 端到端联调'));
          if (!btn) return false;
          btn.click();
          return true;
        })()`),
      15000,
    );
    await wait(() => js("!!document.querySelector('#agent-composer')"), 10000);

    // 核对会话权限档已处于 auto 且 sandboxDraft=true
    const curPerm = await driver.request(`/api/v2/conversations/threads/${encodeURIComponent(cid)}/permissions`);
    assert.equal(curPerm.status, 200);
    if (curPerm.body.mode !== "auto" || curPerm.body.sandboxDraft !== true) {
      const permRes = await driver.request(`/api/v2/conversations/threads/${encodeURIComponent(cid)}/permissions`, {
        mode: "auto",
        sandboxDraft: true,
        expectedRevision: curPerm.body.revision,
      });
      assert.equal(permRes.status, 200, "Set auto + sandboxDraft failed: " + JSON.stringify(permRes.body));
    }

    // 2. 发送任务，启动端到端链路
    await driver.type("帮我测一下左边季度报表应用的导出流程");
    await wait(
      () =>
        js(`(() => {
          const b = document.querySelector('#go');
          if (!b || b.disabled) return false;
          b.click();
          return true;
        })()`),
      10000,
    );

    // 3. 验证同名目标消歧卡（.desktop-picker）
    await hitAfterList;
    const pickerInfo = await wait(
      () =>
        js(`(() => {
          const items = Array.from(document.querySelectorAll('.desktop-picker-item'));
          if (items.length < 2) return null;
          const cardText = document.querySelector('.desktop-receipt-card')?.textContent || '';
          return {
            count: items.length,
            hasUnsaved: cardText.includes('未保存'),
            hasChooseBtn: items.every(i => i.textContent.includes('选择此目标')),
            zeroShotPill: cardText.includes('仅控件树 · 未发截图'),
          };
        })()`),
      15000,
    );
    assert.ok(pickerInfo.count >= 2, "Expected >=2 ambiguous target items");
    assert.equal(pickerInfo.hasUnsaved, true, "Expected 未保存 badge on targets");
    assert.equal(pickerInfo.hasChooseBtn, true, "Expected 选择此目标 button");
    assert.equal(pickerInfo.zeroShotPill, true, "Expected 仅控件树 · 未发截图 pill");
    report.checks.targetPicker = pickerInfo;
    report.screenshots.targetPicker = await snap("01-target-picker");

    // 放行进入 UIA 观测 + 后台点击/中文写值（外部写盘审批）+ 主桌面键鼠审批
    gateAfterList();

    // 4a. Turn 4 外部应用写盘（may_write_disk=true）在 auto 档先触发一次结构化 desktop-act 审批，核对并批准一次
    const diskActApproval = await wait(
      () =>
        js(`(() => {
          const box = document.querySelector('.composer-approval');
          if (!box) return null;
          const text = box.textContent || '';
          if (!text.includes('批准操作桌面窗口或内置浏览器')) return null;
          const allowOnce = Array.from(box.querySelectorAll('button')).find(b => b.textContent && b.textContent.includes('批准这一次'));
          if (!allowOnce || allowOnce.disabled) return null;
          return {
            headingOk: true,
            showsDestination: text.includes('季度报表_中文校验.xlsx'),
            noRawJsonPre: !box.querySelector('pre'),
          };
        })()`),
      25000,
    );
    assert.equal(diskActApproval.headingOk, true);
    assert.equal(diskActApproval.showsDestination, true, "Expected save destination in desktop-act approval");
    assert.equal(diskActApproval.noRawJsonPre, true, "desktop-act approval must NOT show raw JSON <pre>");
    report.checks.diskActApproval = diskActApproval;
    await js(`(() => {
      const box = document.querySelector('.composer-approval');
      const btn = Array.from(box.querySelectorAll('button')).find(b => b.textContent && b.textContent.includes('批准这一次'));
      btn.click();
    })()`);

    // 4b. 验证 Turn 5 主桌面真键鼠结构化审批卡（.composer-approval）并点击「本会话允许」
    const approvalInfo = await wait(
      () =>
        js(`(() => {
          const box = document.querySelector('.composer-approval');
          if (!box) return null;
          const text = box.textContent || '';
          if (!text.includes('批准接管主桌面鼠标键盘')) return null;
          const sessionBtn = box.querySelector('.approval-allow-session');
          if (!sessionBtn || sessionBtn.disabled) return null;
          return {
            headingOk: text.includes('批准接管主桌面鼠标键盘'),
            brakeNoticeOk: text.includes('Esc'),
            noRawJsonPre: !box.querySelector('pre'),
            hasSessionAllow: true,
          };
        })()`),
      25000,
    );
    assert.equal(approvalInfo.headingOk, true);
    assert.equal(approvalInfo.brakeNoticeOk, true);
    assert.equal(approvalInfo.noRawJsonPre, true, "Desktop approval must NOT fall back to raw JSON <pre>");
    report.checks.hostInputApproval = approvalInfo;
    report.screenshots.hostInputApproval = await snap("02-host-input-approval");

    // 点击真实的「本会话允许」按钮
    await js("document.querySelector('.composer-approval .approval-allow-session').click()");

    // 5. 验证人工接手挂起态：悬浮 Dock + 内嵌卡片均显示，且有 1A 外部写盘提示与单窗抓图透明计数
    const handoffInfo = await wait(
      () =>
        js(`(() => {
          const dock = document.querySelector('.bg-tasks-dock');
          if (!dock) return null;
          const dockText = dock.textContent || '';
          const resumeBtn = Array.from(dock.querySelectorAll('button')).find(b => b.textContent && b.textContent.includes('我操作完了，继续'));
          if (!resumeBtn || resumeBtn.disabled) return null;
          const allText = document.body.textContent || '';
          return {
            dockShowsWaiting: dockText.includes('等待你操作'),
            dockHasResumeBtn: true,
            dockHasStopBtn: dockText.includes('停止'),
            timelineHas1ANotice: allText.includes('外部写盘边界提示') && allText.includes('不可由 Modot 回滚'),
            timelineHasImageCount: allText.includes('已发送 1 张单窗/局部画面'),
            timelineHasHandoffBanner: allText.includes('当前正在等待你接手'),
          };
        })()`),
      25000,
    );
    assert.equal(handoffInfo.dockShowsWaiting, true);
    assert.equal(handoffInfo.dockHasResumeBtn, true);
    assert.equal(handoffInfo.dockHasStopBtn, true);
    assert.equal(handoffInfo.timelineHas1ANotice, true, "1A sandbox external disk boundary notice missing");
    assert.equal(handoffInfo.timelineHasImageCount, true, "Screenshot transparency counter missing");
    assert.equal(handoffInfo.timelineHasHandoffBanner, true);
    report.checks.dockAndHandoff = handoffInfo;
    report.screenshots.dockAndHandoff = await snap("03-dock-handoff-waiting");

    // 点击悬浮 Dock 的「我操作完了，继续」（不打字、不发消息！）
    assert.equal(facts.turns, facts.handoffTurn, "No model request is allowed while waiting for the user");
    await js(`(() => {
      const dock = document.querySelector('.bg-tasks-dock');
      const btn = Array.from(dock.querySelectorAll('button')).find(b => b.textContent && b.textContent.includes('我操作完了，继续'));
      btn.click();
    })()`);

    // 6. 验证单次唤醒、最终回复送达、悬浮 Dock 消失且终态回执卡收敛
    const finalInfo = await wait(
      () =>
        js(`(() => {
          const bodyText = document.body.textContent || '';
          if (!bodyText.includes('并在你一键交回后顺利收尾')) return null;
          const dockStillHasHumanWait = (document.querySelector('.bg-tasks-dock')?.textContent || '').includes('等待你操作');
          const cards = Array.from(document.querySelectorAll('.desktop-receipt-card'));
          return {
            finalReplyVisible: true,
            dockClearedHumanWait: !dockStillHasHumanWait,
            receiptCardCount: cards.length,
            hasEvidenceButton: cards.some(c => (c.textContent || '').includes('查看原始证据')),
          };
        })()`),
      25000,
    );
    assert.equal(finalInfo.finalReplyVisible, true);
    assert.equal(finalInfo.dockClearedHumanWait, true, "Dock should clear human wait after resume");
    assert.equal(finalInfo.hasEvidenceButton, true);
    report.checks.finalReceipt = finalInfo;
    report.screenshots.finalReceipt = await snap("04-final-receipt");

    // 7. 核对全部后端事实断言
    assert.equal(facts.systemHadDesktopGuide, true, "System instruction must advertise use_tool_group(desktop)");
    assert.equal(facts.ambiguousFound, true, "Two same-title Win32 windows must produce ambiguityGroup");
    assert.equal(facts.observedHadImage, true, "desktop_observe(window) must pass real PNG to model");
    assert.equal(facts.resumedByUserButton, true, "First request after handoff must carry user_button for this operation");
    assert.equal(facts.turns, facts.handoffTurn + 3, "One click must resume once for two observations and a final reply");
    assert.equal(facts.statusAfterClick, true, "Primary Win32 window must be STATUS=1 after UIA click");
    assert.equal(facts.decoyUntouched, true, "Decoy same-title Win32 window must remain DECOY=0");
    assert.equal(facts.rollingPruningApplied, true, "Earlier desktop_observe control trees must be pruned in outgoing request");
    report.facts = facts;

    const resultPath = path.join(out, "result.json");
    fs.writeFileSync(resultPath, JSON.stringify(report, null, 2), "utf8");
    console.log("COMPUTER_USE_E2E_PASS", JSON.stringify({ resultPath, screenshotsDir, facts, checks: report.checks }, null, 2));
  } catch (err) {
    try {
      const perms = await driver.request("/api/v2/permissions").catch(e => ({ err: String(e) }));
      const diag = await js(`(() => ({
        approvalText: document.querySelector('.composer-approval')?.textContent || null,
        dockText: document.querySelector('.bg-tasks-dock')?.textContent || null,
        timelineText: (document.querySelector('.conversation-timeline')?.textContent || '').slice(-1200),
      }))()`);
      console.error("[E2E_DIAG]", JSON.stringify({ facts, perms: perms?.body, diag }, null, 2));
    } catch (diagErr) {
      console.error("[E2E_DIAG_ERR]", diagErr);
    }
    throw err;
  } finally {
    await driver.abort();
    provider.close();
    try { w1.child.kill(); } catch {}
    try { w2.child.kill(); } catch {}
  }
}
