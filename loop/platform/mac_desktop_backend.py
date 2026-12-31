#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""macOS 原生 Swift 桌面后端（M4.1/M4.2）：Electron 主进程回环桥 + 独立 Swift 助手回退。

跨平台安全：仅依赖标准库与 `loop.paths` / `loop.workbench`，零顶层 POSIX 专属导入，
可在 Windows 与 macOS 的 `python -I -B` 隔离环境下安全导入。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

from .. import paths as PATHS
from .. import workbench as W


class _MacHelperSession:
    """长驻原生 Swift 助手（`bin/modot-mac-desktop`），支持请求 ID 多路复用、同应用串行与跨应用并发。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._pending: dict[str, tuple[threading.Event, list]] = {}
        self._reader: threading.Thread | None = None
        self._compiled_cache: Path | None = None

    def _resolve_binary(self) -> tuple[Path | None, str | None]:
        env_bin = os.environ.get("MODOT_MAC_DESKTOP_BIN")
        if env_bin:
            p = Path(env_bin)
            if p.is_file() and os.access(p, os.X_OK):
                return p, None
            return None, f"MODOT_MAC_DESKTOP_BIN 不可执行：{env_bin}"
        app_bin = W.P.app_root() / "bin" / "modot-mac-desktop"
        if app_bin.is_file() and os.access(app_bin, os.X_OK):
            return app_bin, None
        swift_src = W.P.app_root() / "bin" / "modot-mac-desktop.swift"
        if not swift_src.is_file():
            return None, "缺少 macOS 原生桌面助手源码 bin/modot-mac-desktop.swift"
        if sys.platform != "darwin":
            return None, "仅在 macOS 上支持原生桌面助手"
        if self._compiled_cache and self._compiled_cache.is_file() and os.access(self._compiled_cache, os.X_OK):
            return self._compiled_cache, None
        swiftc = "/usr/bin/swiftc"
        if not os.access(swiftc, os.X_OK):
            return None, "找不到 /usr/bin/swiftc，请先安装 Xcode Command Line Tools（xcode-select --install）"
        digest = hashlib.sha256(swift_src.read_bytes()).hexdigest()[:16]
        cache_dir = PATHS.user_cache_base() / "Modot" / "bin"
        cache_dir.mkdir(parents=True, exist_ok=True)
        out_bin = cache_dir / f"modot-mac-desktop-{digest}"
        if out_bin.is_file() and os.access(out_bin, os.X_OK):
            self._compiled_cache = out_bin
            return out_bin, None
        tmp_bin = cache_dir / f".modot-mac-desktop-{digest}.{os.getpid()}.tmp"
        try:
            with tempfile.TemporaryDirectory(prefix="modot-cli-main-") as cli_tmp:
                cli_main = Path(cli_tmp) / "main.swift"
                cli_main.write_text("runMacDesktopCLI()\n", encoding="utf-8")
                proc = subprocess.run(
                    [
                        swiftc, "-swift-version", "5", "-O",
                        "-framework", "Foundation", "-framework", "AppKit",
                        "-framework", "ApplicationServices", "-framework", "CoreGraphics",
                        "-framework", "CoreImage", "-framework", "CoreMedia", "-framework", "CoreVideo",
                        "-framework", "ImageIO", "-framework", "QuartzCore", "-framework", "ScreenCaptureKit",
                        "-framework", "UniformTypeIdentifiers", "-framework", "Vision",
                        "-o", str(tmp_bin), str(swift_src), str(cli_main),
                    ],
                    capture_output=True, text=True, timeout=90,
                )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()[:400]
                return None, f"编译 macOS 原生桌面助手失败：{detail}"
            os.chmod(tmp_bin, 0o755)
            os.replace(tmp_bin, out_bin)
            self._compiled_cache = out_bin
            return out_bin, None
        except (OSError, subprocess.SubprocessError) as exc:
            try:
                tmp_bin.unlink(missing_ok=True)
            except OSError:
                pass
            return None, f"无法准备 macOS 原生桌面助手：{exc}"

    def _fail_all_pending(self, error_msg: str) -> None:
        with self._lock:
            items = list(self._pending.values())
            self._pending.clear()
        for ev, box in items:
            if not box:
                box.append(dict(ok=False, errorCode="helper_exited", error=error_msg))
            ev.set()

    def _read_loop(self, proc: subprocess.Popen) -> None:
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                req_id = msg.get("id")
                if not req_id:
                    continue
                with self._lock:
                    entry = self._pending.pop(req_id, None)
                if entry is not None:
                    ev, box = entry
                    box.append(msg.get("result") if isinstance(msg.get("result"), dict) else dict(ok=False, error="invalid_helper_reply"))
                    ev.set()
        except Exception:
            pass
        finally:
            self._fail_all_pending("macOS 桌面助手连接已断开")

    def _ensure_started(self) -> tuple[subprocess.Popen | None, str | None]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc, None
        binary, err = self._resolve_binary()
        if binary is None:
            return None, err
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc, None
            try:
                proc = subprocess.Popen(
                    [str(binary)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=False,
                )
            except OSError as exc:
                return None, f"无法启动 macOS 原生桌面助手：{exc}"
            self._proc = proc
            reader = threading.Thread(target=self._read_loop, args=(proc,), name="mac-desktop-helper-reader", daemon=True)
            reader.start()
            self._reader = reader
            return proc, None

    def call(self, method: str, params: dict | None = None, *, timeout: float = 15.0, should_stop=None) -> dict:
        proc, err = self._ensure_started()
        if proc is None:
            return dict(ok=False, errorCode="mac_desktop_helper_unavailable", error=err or "macOS 桌面助手不可用")
        req_id = uuid.uuid4().hex[:16]
        ev = threading.Event()
        box: list = []
        with self._lock:
            self._pending[req_id] = (ev, box)
        payload = (json.dumps({"id": req_id, "method": method, "params": params or {}}, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            with self._write_lock:
                assert proc.stdin is not None
                proc.stdin.write(payload)
                proc.stdin.flush()
        except OSError as exc:
            with self._lock:
                self._pending.pop(req_id, None)
            self.kill()
            return dict(ok=False, errorCode="helper_write_failed", error=f"向 macOS 桌面助手发送请求失败：{exc}")

        deadline = time.monotonic() + float(timeout or 15.0)
        while not ev.is_set():
            if should_stop and should_stop():
                with self._lock:
                    self._pending.pop(req_id, None)
                self.kill()
                return dict(ok=False, errorCode="stopped", status="stopped", error="收到停止信号，已中止 macOS 桌面操作。")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._lock:
                    self._pending.pop(req_id, None)
                if method in {"observe_window", "act_click_text", "act_scroll_read"}:
                    return dict(
                        ok=False,
                        errorCode="timeout",
                        retryable=True,
                        error=(
                            f"macOS 桌面操作（{method}）超时。"
                            "若为首次调用 Apple Vision 本地 OCR，系统可能正在冷加载识别模型，请稍后重试一次。"
                        ),
                    )
                return dict(ok=False, errorCode="timeout", error=f"macOS 桌面操作（{method}）超时。")
            ev.wait(timeout=min(0.05, remaining))
        return box[0] if box else dict(ok=False, errorCode="helper_empty", error="macOS 桌面助手未返回有效结果")

    def kill(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            try:
                if proc.stdout:
                    proc.stdout.close()
            except OSError:
                pass
        self._fail_all_pending("macOS 桌面助手已停止")


class _ElectronMacBridge:
    """直连 Electron 主进程 `/mac-desktop/*` 鉴权回环桥（复用 `browser-cdp-bridge.json`），让 macOS 原生能力在 `Modot.app` 同 PID 内执行。"""

    def _bridge_meta(self) -> dict | None:
        path = W.P.data_root() / "runs" / "workbench" / "browser-cdp-bridge.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("port") and data.get("token"):
                return data
        except (OSError, ValueError):
            return None
        return None

    def available(self) -> bool:
        return self._bridge_meta() is not None

    def call(self, method: str, params: dict | None = None, *, timeout: float = 15.0, should_stop=None) -> dict:
        meta = self._bridge_meta()
        if not meta:
            return dict(ok=False, errorCode="electron_bridge_unavailable", error="Electron 主进程桌面桥接未就绪")
        url = f"http://127.0.0.1:{int(meta['port'])}/mac-desktop/call"
        body = json.dumps({"method": str(method or ""), "params": params or {}}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "X-Modot-Browser-Token": str(meta["token"]),
            },
            method="POST",
        )
        ev = threading.Event()
        box: list = []

        def _worker():
            try:
                with urllib.request.urlopen(req, timeout=max(2.0, float(timeout or 15.0))) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                    box.append(parsed if isinstance(parsed, dict) else dict(ok=False, errorCode="invalid_bridge_reply", error="主进程桌面桥返回格式无效"))
            except urllib.error.HTTPError as err:
                try:
                    detail = json.loads(err.read().decode("utf-8"))
                except Exception:
                    detail = {"error": str(err)}
                box.append(dict(
                    ok=False,
                    errorCode=str(detail.get("errorCode") or ("electron_bridge_not_found" if err.code == 404 else "electron_bridge_error")),
                    error=str(detail.get("error") or err),
                ))
            except Exception as exc:
                if isinstance(getattr(exc, "reason", exc), TimeoutError) or isinstance(exc, TimeoutError):
                    box.append(dict(
                        ok=False,
                        errorCode="timeout",
                        retryable=method in {"observe_window", "act_click_text", "act_scroll_read"},
                        error=f"macOS 桌面操作（{method}）超时。",
                    ))
                else:
                    box.append(dict(ok=False, errorCode="electron_bridge_unreachable", error=f"连接 Electron 主进程桌面桥失败：{exc}"))
            finally:
                ev.set()

        th = threading.Thread(target=_worker, name="mac-electron-bridge-call", daemon=True)
        th.start()
        deadline = time.monotonic() + max(2.0, float(timeout or 15.0)) + 1.0
        while not ev.is_set():
            if should_stop and should_stop():
                return dict(ok=False, errorCode="stopped", status="stopped", error="收到停止信号，已中止 macOS 桌面操作。")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return dict(
                    ok=False,
                    errorCode="timeout",
                    retryable=method in {"observe_window", "act_click_text", "act_scroll_read"},
                    error=f"macOS 桌面操作（{method}）超时。",
                )
            ev.wait(timeout=min(0.05, remaining))
        return box[0] if box else dict(ok=False, errorCode="electron_bridge_empty", error="主进程桌面桥未返回结果")


class MacHostDesktopBackend:
    """macOS 外置应用窗口后端：优先直连 Modot.app 主进程原生桥（同 PID 持久 SCStream / AX / Vision），无桌面壳时回退独立 Swift 助手。"""

    name = "mac_host_desktop"
    isolated_input = False

    def __init__(self, helper: _MacHelperSession | None = None, electron_bridge: _ElectronMacBridge | None = None):
        self._explicit_helper = helper is not None
        self._helper = helper or _MacHelperSession()
        self._electron_bridge = electron_bridge if electron_bridge is not None else _ElectronMacBridge()
        self._pid_locks_guard = threading.Lock()
        self._pid_locks: dict[int, threading.Lock] = {}
        self._ocr_warmed = False

    def _use_electron_bridge(self) -> bool:
        if self._explicit_helper or os.environ.get("MODOT_MAC_DESKTOP_BIN"):
            return False
        return bool(self._electron_bridge and self._electron_bridge.available())

    def _call_native(self, method: str, params: dict | None = None, *, timeout: float = 15.0, should_stop=None) -> tuple[dict, str]:
        if self._use_electron_bridge():
            res = self._electron_bridge.call(method, params, timeout=timeout, should_stop=should_stop)
            fallback_codes = {
                "electron_bridge_unavailable",
                "electron_bridge_unreachable",
                "electron_bridge_not_found",
                "mac_native_addon_unavailable",
            }
            if res.get("errorCode") not in fallback_codes:
                return res, "electron_in_process"
        return self._helper.call(method, params, timeout=timeout, should_stop=should_stop), "cli_subprocess"

    def _note_ocr_warmed(self, res: dict) -> dict:
        if isinstance(res, dict) and (res.get("ocrEngine") == "apple_vision" or "ocrLineCount" in res):
            self._ocr_warmed = True
        return res

    def available(self) -> bool:
        return sys.platform == "darwin"

    def owns_target(self, target_id: str) -> bool:
        return isinstance(target_id, str) and target_id.startswith("mac:")

    @staticmethod
    def parse_target(target_id: str) -> tuple[int, int]:
        raw = str(target_id or "")
        if not raw.startswith("mac:"):
            raise ValueError(f"invalid mac target: {target_id}")
        parts = raw.split(":")
        if len(parts) != 3:
            raise ValueError(f"invalid mac target: {target_id}")
        pid = int(parts[1])
        win_num = int(parts[2])
        if pid <= 0 or win_num <= 0:
            raise ValueError(f"invalid mac target: {target_id}")
        return pid, win_num

    def _pid_lock(self, pid: int) -> threading.Lock:
        with self._pid_locks_guard:
            lock = self._pid_locks.get(pid)
            if lock is None:
                lock = threading.Lock()
                self._pid_locks[pid] = lock
            return lock

    @staticmethod
    def capabilities_from_permissions(perms: dict | None) -> dict:
        p = perms if isinstance(perms, dict) else {}
        ax_ok = bool(p.get("accessibility"))
        sc_ok = bool(p.get("screenRecording"))
        return {
            "canListWindows": True,
            "canObserveControls": ax_ok,
            "canBackgroundControl": ax_ok,
            "canCaptureAndOcr": sc_ok,
            "canLiveMonitor": sc_ok,
        }

    def permissions(self) -> dict:
        if not self.available():
            return dict(ok=False, errorCode="unsupported_platform", error="仅 macOS 支持查询辅助功能与屏幕录制权限")
        res, _ = self._call_native("permissions", {}, timeout=5.0)
        if res.get("ok") and isinstance(res.get("permissions"), dict):
            res["capabilities"] = self.capabilities_from_permissions(res["permissions"])
        return res

    def request_permission(self, kind: str = "accessibility", *, open_settings: bool = False) -> dict:
        if not self.available():
            return dict(ok=False, errorCode="unsupported_platform", error="仅 macOS 支持请求辅助功能与屏幕录制权限")
        res, _ = self._call_native(
            "request_permission",
            {"kind": str(kind or "accessibility"), "open_settings": bool(open_settings)},
            timeout=8.0,
        )
        if res.get("ok") and isinstance(res.get("permissions"), dict):
            res["capabilities"] = self.capabilities_from_permissions(res["permissions"])
        return res

    def open_permission_settings(self, kind: str = "accessibility") -> dict:
        if not self.available():
            return dict(ok=False, errorCode="unsupported_platform", error="仅 macOS 支持打开系统隐私设置")
        res, _ = self._call_native("open_permission_settings", {"kind": str(kind or "accessibility")}, timeout=5.0)
        if res.get("ok") and isinstance(res.get("permissions"), dict):
            res["capabilities"] = self.capabilities_from_permissions(res["permissions"])
        return res

    @staticmethod
    def _normalize_window_meta(item: dict) -> dict:
        """保留并对齐 macOS 单窗显示缩放与 Space/全屏/最小化元数据，不裁剪原生字段。"""
        if not isinstance(item, dict):
            return item
        if "isMinimized" in item and "minimized" not in item:
            item["minimized"] = bool(item["isMinimized"])
        elif "minimized" in item and "isMinimized" not in item:
            item["isMinimized"] = bool(item["minimized"])
        return item

    @classmethod
    def _normalize_act_result(cls, res: dict) -> dict:
        """保留并补齐 macOS 协作让路/刹车中断与窗口状态字段，不裁剪原生字段。"""
        if not isinstance(res, dict):
            return res
        cls._normalize_window_meta(res)
        err_code = str(res.get("errorCode") or "")
        if err_code == "user_reclaimed_mouse" and "yieldReason" not in res:
            res["yieldReason"] = "user_reclaimed_mouse"
        elif err_code == "user_pressed_esc" and "abortReason" not in res:
            res["abortReason"] = "user_pressed_esc"
        elif err_code == "user_busy_timeout" and "yieldReason" not in res:
            res["yieldReason"] = "user_busy_timeout"
        if res.get("yieldReason") or res.get("abortReason") or err_code in {
            "user_reclaimed_mouse",
            "user_pressed_esc",
            "user_busy_timeout",
        }:
            res.setdefault("interrupted", True)
            res.setdefault("reclaimedByUser", True)
        return res

    @staticmethod
    def _build_cooperative_params(kwargs: dict, *, coop_on: bool) -> dict:
        """构造传递给 Swift MacCooperativeBrake 的协作空闲检测与物理刹车选项。"""
        if "respect_user_idle" in kwargs and kwargs["respect_user_idle"] is not None:
            respect_idle = bool(kwargs["respect_user_idle"])
        elif "check_active_user_input" in kwargs and kwargs["check_active_user_input"] is not None:
            respect_idle = bool(kwargs["check_active_user_input"])
        else:
            respect_idle = bool(coop_on)
        enable_brake = (
            bool(kwargs["enable_physical_brake"])
            if ("enable_physical_brake" in kwargs and kwargs["enable_physical_brake"] is not None)
            else bool(coop_on)
        )
        out: dict = {
            "cooperative": bool(coop_on),
            "respect_user_idle": respect_idle,
            "enable_physical_brake": enable_brake,
        }
        mouse_idle = kwargs.get("mouse_idle_ms")
        if mouse_idle is None:
            mouse_idle = kwargs.get("idle_wait_ms")
        if mouse_idle is not None:
            out["mouse_idle_ms"] = int(mouse_idle)
        key_idle = kwargs.get("key_idle_ms")
        if key_idle is None:
            key_idle = kwargs.get("typing_idle_ms")
        if key_idle is not None:
            out["key_idle_ms"] = int(key_idle)
        if kwargs.get("max_wait_ms") is not None:
            out["max_wait_ms"] = int(kwargs["max_wait_ms"])
        return out

    def list_targets_with_status(self, query: str = "", include_minimized: bool = True) -> tuple[list[dict], dict]:
        if not self.available():
            return [], dict(status="unavailable", error="非 macOS 平台")
        res, _ = self._call_native(
            "list_targets",
            {"query": str(query or ""), "include_minimized": bool(include_minimized)},
            timeout=8.0,
        )
        if not res.get("ok"):
            return [], dict(status="error", error=str(res.get("error") or "枚举 macOS 窗口失败"))
        items = [self._normalize_window_meta(item) for item in list(res.get("targets") or [])]
        perms = res.get("permissions") or {}
        caps = self.capabilities_from_permissions(perms)
        ax_ok = bool(perms.get("accessibility"))
        sc_ok = bool(perms.get("screenRecording"))
        adhoc_tip = ""
        if perms.get("isAdhoc"):
            app_path = str(perms.get("appPath") or "当前 Modot.app")
            adhoc_tip = f"（当前为本机 ad-hoc 签名：若系统设置里已显示开启但仍无效，请先选中旧条目点「−」删除，再点「+」添加 {app_path} 并重启 Modot。）"
        if not ax_ok and not sc_ok:
            st = dict(
                status="permissions_missing",
                permissions=perms,
                capabilities=caps,
                error="尚未授予 Modot「辅助功能」与「屏幕录制」权限，请在「设置 → 权限」或系统设置中完成两步授权。" + adhoc_tip,
            )
        elif not ax_ok:
            st = dict(
                status="accessibility_missing",
                permissions=perms,
                capabilities=caps,
                error="当前已可单窗截屏、Vision OCR 与小窗监看（仅可看，不能后台点击）；开启「辅助功能」后即可读取控件树并纯后台操控。" + adhoc_tip,
            )
        elif not sc_ok:
            st = dict(
                status="screen_recording_missing",
                permissions=perms,
                capabilities=caps,
                error="当前已可读控件树并执行纯后台点击；开启「屏幕录制」后可启用单窗截屏、Vision OCR 与小窗实时监看。" + adhoc_tip,
            )
        else:
            st = dict(status="ready" if items else "empty", permissions=perms, capabilities=caps)
        return items, st

    def list_targets(self, query: str = "", include_minimized: bool = True) -> list[dict]:
        items, _ = self.list_targets_with_status(query=query, include_minimized=include_minimized)
        return items

    _WINDOW_MANAGE_ALIASES = {
        "move": "move",
        "move_window": "move",
        "resize": "resize",
        "resize_window": "resize",
        "maximize": "maximize",
        "maximize_window": "maximize",
        "minimize": "minimize",
        "minimize_window": "minimize",
        "restore": "restore",
        "restore_window": "restore",
        "close": "close",
        "close_window": "close",
    }

    def manage_window(
        self,
        target_id: str,
        action: str,
        *,
        x=None,
        y=None,
        width=None,
        height=None,
        should_stop=None,
    ) -> dict:
        """通过 macOS Accessibility 原语执行 move / resize / maximize / minimize / restore / close。"""
        try:
            pid, win_num = self.parse_target(target_id)
        except ValueError as exc:
            return dict(ok=False, errorCode="invalid_target", error=str(exc))
        raw_action = str(action or "").strip().lower()
        norm_action = self._WINDOW_MANAGE_ALIASES.get(raw_action)
        if not norm_action:
            return dict(
                ok=False,
                errorCode="invalid_action",
                action=raw_action,
                targetId=target_id,
                executionBackend=self.name,
                isolatedInput=False,
                error=f"不支持的窗口管理动作：{action}",
            )
        params: dict = {
            "pid": pid,
            "windowNumber": win_num,
            "action": norm_action,
        }
        if x is not None:
            params["x"] = float(x)
        if y is not None:
            params["y"] = float(y)
        if width is not None:
            params["width"] = float(width)
        if height is not None:
            params["height"] = float(height)
        with self._pid_lock(pid):
            res, _ = self._call_native("manage_window", params, timeout=8.0, should_stop=should_stop)
        if not isinstance(res, dict):
            return dict(
                ok=False,
                errorCode="invalid_helper_reply",
                action=norm_action,
                targetId=target_id,
                executionBackend=self.name,
                isolatedInput=False,
                error="macOS 窗口管理未返回有效结果",
            )
        res = dict(res)
        res.setdefault("targetId", target_id)
        res.setdefault("action", norm_action)
        res.setdefault("executionBackend", self.name)
        res.setdefault("isolatedInput", False)
        res.setdefault("inputOccupied", False)
        res.setdefault("focusStolenByApp", False)
        rect = res.get("rect")
        if isinstance(rect, list) and len(rect) >= 4:
            res["rect"] = dict(
                x=int(round(rect[0])),
                y=int(round(rect[1])),
                width=int(round(rect[2])),
                height=int(round(rect[3])),
            )
        elif isinstance(rect, dict):
            if "width" not in rect and "w" in rect:
                rect = dict(rect, width=rect["w"])
            if "height" not in rect and "h" in rect:
                rect = dict(rect, height=rect["h"])
            res["rect"] = rect
        elif isinstance(res.get("windowBounds"), dict):
            wb = res["windowBounds"]
            res["rect"] = dict(
                x=int(wb.get("x") or 0),
                y=int(wb.get("y") or 0),
                width=int(wb.get("width") if wb.get("width") is not None else (wb.get("w") or 0)),
                height=int(wb.get("height") if wb.get("height") is not None else (wb.get("h") or 0)),
            )
        return res

    def restore_window(self, target_id: str, *, should_stop=None) -> dict:
        """通过 Accessibility 取消最小化并抬升 macOS 目标窗口。"""
        return self.manage_window(target_id, "restore", should_stop=should_stop)

    @staticmethod
    def _should_retry_sck_capture(res: dict | None) -> bool:
        if not isinstance(res, dict):
            return False
        if res.get("sckTimedOut"):
            return True
        code = str(res.get("errorCode") or "")
        if code in {"screen_capture_timeout", "capture_blank_frame"}:
            return True
        cap_err = str(res.get("captureError") or "")
        return cap_err.startswith("screen_capture_timeout") or cap_err == "capture_blank_frame"

    def capture_monitor_frame(self, target_id: str, *, max_width: int = 784) -> dict:
        if not self.available():
            return dict(ok=False, errorCode="unsupported_platform", error="非 macOS 平台")
        try:
            pid, win_num = self.parse_target(target_id)
        except ValueError as exc:
            return dict(ok=False, errorCode="invalid_target", error=str(exc))
        res, _ = self._call_native(
            "capture_frame",
            {"pid": pid, "windowNumber": win_num, "max_width": int(max_width or 784)},
            timeout=6.0,
        )
        return self._normalize_window_meta(res)

    def get_window_rect(self, target_id: str, *, should_stop=None) -> dict:
        """轻量查询 macOS 窗口尺寸与外框（不遍历 AX 控件树、不写入快照缓存）。"""
        try:
            pid, win_num = self.parse_target(target_id)
        except ValueError as exc:
            return dict(ok=False, errorCode="invalid_target", error=str(exc))
        res, _ = self._call_native(
            "get_window_rect",
            {"pid": pid, "windowNumber": win_num},
            timeout=4.0,
            should_stop=should_stop,
        )
        if isinstance(res, dict):
            res.setdefault("targetId", target_id)
            res.setdefault("executionBackend", self.name)
            self._normalize_window_meta(res)
            if res.get("ok"):
                rect = res.get("rect")
                bounds = res.get("bounds")
                if not isinstance(rect, list) and isinstance(bounds, list) and len(bounds) >= 4:
                    rect = [int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3])]
                    res["rect"] = rect
                elif not isinstance(rect, list) and isinstance(bounds, dict):
                    x0 = int(bounds.get("x") or 0)
                    y0 = int(bounds.get("y") or 0)
                    w0 = int(bounds.get("w") or bounds.get("width") or 0)
                    h0 = int(bounds.get("h") or bounds.get("height") or 0)
                    rect = [x0, y0, w0, h0]
                    res["rect"] = rect
                if isinstance(rect, list) and len(rect) >= 4:
                    x0, y0, w0, h0 = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
                    wb = dict(x=x0, y=y0, w=w0, h=h0)
                    res.setdefault("width", w0)
                    res.setdefault("height", h0)
                    res.setdefault("bounds", wb)
                    res.setdefault("windowBounds", wb)
                    res.setdefault("viewport", dict(width=w0, height=h0, w=w0, h=h0))
        return res

    def observe(self, target_id: str, **kwargs) -> dict:
        try:
            pid, win_num = self.parse_target(target_id)
        except ValueError as exc:
            return dict(ok=False, errorCode="invalid_target", error=str(exc))
        capture_mode = str(kwargs.get("capture") or "none").strip().lower()
        ocr_mode = str(kwargs.get("ocr") or "auto").strip().lower()
        explicit_timeout = kwargs.get("timeout")
        if explicit_timeout is not None:
            timeout_sec = float(explicit_timeout)
        elif ocr_mode != "none" and not self._ocr_warmed:
            # First Apple Vision OCR cold load on macOS can take ~55-60s; subsequent calls are ~0.2s.
            timeout_sec = 90.0
        else:
            timeout_sec = 20.0
        should_stop = kwargs.get("should_stop")
        params = {
            "pid": pid,
            "windowNumber": win_num,
            "capture": capture_mode,
            "crop_bounds": kwargs.get("crop_bounds"),
            "element_id": str(kwargs.get("element_id") or ""),
            "max_nodes": int(kwargs.get("max_nodes") or 160),
            "text_offset": int(kwargs.get("text_offset") or 0),
            "max_text_chars": int(kwargs.get("max_text_chars") or 6000),
            "ocr": ocr_mode,
            "zoom_scale": kwargs.get("zoom_scale"),
        }
        if kwargs.get("max_long_edge") is not None:
            params["max_long_edge"] = int(kwargs["max_long_edge"])
        if kwargs.get("image_format"):
            params["image_format"] = str(kwargs["image_format"]).strip().lower()
        with self._pid_lock(pid):
            res, transport = self._call_native("observe_window", params, timeout=timeout_sec, should_stop=should_stop)
            if transport == "cli_subprocess" and (capture_mode != "none" or ocr_mode != "none") and self._should_retry_sck_capture(res):
                if not (should_stop and should_stop()):
                    self._helper.kill()
                    res = self._helper.call("observe_window", params, timeout=timeout_sec, should_stop=should_stop)
            if isinstance(res, dict) and res.get("ok"):
                img = res.get("image") if isinstance(res.get("image"), dict) else None
                if img is not None:
                    for k in (
                        "imageWidth", "imageHeight",
                        "windowWidth", "windowHeight",
                        "imageScale",
                        "pointsPerPixel",
                        "displayBackingScale",
                        "mime",
                        "format",
                    ):
                        if k in img and k not in res:
                            res[k] = img[k]
                        elif k in res and k not in img:
                            img[k] = res[k]
                self._normalize_window_meta(res)
            return self._note_ocr_warmed(res)

    def act(self, target_id: str, **kwargs) -> dict:
        try:
            pid, win_num = self.parse_target(target_id)
        except ValueError as exc:
            return dict(ok=False, errorCode="invalid_target", error=str(exc))
        action_l = str(kwargs.get("action") or "").strip().lower()
        coop_on = bool(kwargs.get("cooperative", True))
        coop_params = self._build_cooperative_params(kwargs, coop_on=coop_on)
        should_stop = kwargs.get("should_stop")
        explicit_timeout = kwargs.get("timeout")
        with self._pid_lock(pid):
            if action_l in {"click_text", "double_click_text", "right_click_text"}:
                timeout_sec = float(explicit_timeout) if explicit_timeout is not None else (90.0 if not self._ocr_warmed else 30.0)
                eff_type = str(kwargs.get("type_text") or "")
                eff_enter = bool(kwargs.get("press_enter", False))
                raw_verify = kwargs.get("verify_before_enter")
                eff_verify = (bool(eff_enter and eff_type) if raw_verify is None else bool(raw_verify))
                params = {
                    "pid": pid,
                    "windowNumber": win_num,
                    "action": action_l,
                    "text": str(kwargs.get("text") or kwargs.get("anchor_text") or kwargs.get("name") or ""),
                    "type_text": eff_type,
                    "press_enter": eff_enter,
                    "select_all": bool(kwargs.get("select_all", False)),
                    "input_method": str(kwargs.get("input_method") or "auto"),
                    "verify_before_enter": eff_verify,
                    "region_bounds": kwargs.get("region_bounds"),
                    "occurrence": kwargs.get("occurrence"),
                    "exact": bool(kwargs.get("exact", False)),
                    "snapshot_version": str(kwargs.get("snapshot_version") or ""),
                    # macOS 严格不抢焦点策略：即使走视觉 OCR 兜底也默认禁止临时切前台，由原生侧优先 AX 坐标命中或定向后台投递
                    "auto_foreground": bool(kwargs.get("auto_foreground", False)),
                    "restore_cursor": bool(kwargs.get("restore_cursor", True)),
                    "restore_focus": bool(kwargs.get("restore_focus", coop_on)),
                    "verify_visual_change": bool(kwargs.get("verify_visual_change", True)),
                    **coop_params,
                }
                res, transport = self._call_native("act_click_text", params, timeout=timeout_sec, should_stop=should_stop)
                if transport == "cli_subprocess" and not res.get("ok") and self._should_retry_sck_capture(res) and not (should_stop and should_stop()):
                    self._helper.kill()
                    res = self._helper.call("act_click_text", params, timeout=timeout_sec, should_stop=should_stop)
                return self._normalize_act_result(self._note_ocr_warmed(res))
            if action_l in {"scroll_read", "scroll_until"}:
                timeout_sec = float(explicit_timeout) if explicit_timeout is not None else (90.0 if not self._ocr_warmed else 50.0)
                params = {
                    "pid": pid,
                    "windowNumber": win_num,
                    "direction": str(kwargs.get("direction") or kwargs.get("value") or "down"),
                    "snapshot_version": str(kwargs.get("snapshot_version") or ""),
                    "pages": int(kwargs.get("pages") or 3),
                    "region_bounds": kwargs.get("region_bounds"),
                    "wheel_delta": kwargs.get("delta"),
                    "settle_ms": int(kwargs.get("settle_ms") or 260),
                }
                res, transport = self._call_native("act_scroll_read", params, timeout=timeout_sec, should_stop=should_stop)
                if transport == "cli_subprocess" and not res.get("ok") and self._should_retry_sck_capture(res) and not (should_stop and should_stop()):
                    self._helper.kill()
                    res = self._helper.call("act_scroll_read", params, timeout=timeout_sec, should_stop=should_stop)
                return self._normalize_act_result(self._note_ocr_warmed(res))
            if kwargs.get("input_steps"):
                res, _ = self._call_native(
                    "act_input",
                    {
                        "pid": pid,
                        "windowNumber": win_num,
                        "steps": kwargs["input_steps"],
                        "relative_to_window": bool(kwargs.get("relative_to_window", True)),
                        "snapshot_version": str(kwargs.get("snapshot_version") or ""),
                        "restore_cursor": bool(kwargs.get("restore_cursor", True)),
                        "restore_focus": bool(kwargs.get("restore_focus", coop_on)),
                        "force_foreground": bool(kwargs.get("force_foreground", False)),
                        **coop_params,
                    },
                    timeout=float(kwargs.get("timeout") or 45.0),
                    should_stop=should_stop,
                )
                return self._normalize_act_result(res)
            res, _ = self._call_native(
                "act_ax",
                {
                    "pid": pid,
                    "windowNumber": win_num,
                    "action": action_l,
                    "snapshot_version": str(kwargs.get("snapshot_version") or ""),
                    "element_id": str(kwargs.get("element_id") or ""),
                    "aid": str(kwargs.get("aid") or ""),
                    "name": str(kwargs.get("name") or ""),
                    "value": str(kwargs.get("value") or ""),
                },
                timeout=float(kwargs.get("timeout") or 15.0),
                should_stop=should_stop,
            )
            return self._normalize_act_result(res)

    def focus(self, target_id: str, payload: dict) -> dict:
        if not self.available():
            return dict(ok=True, skipped=True)
        if isinstance(payload, dict) and payload.get("raise") and target_id:
            try:
                pid, win_num = self.parse_target(target_id)
            except ValueError:
                return dict(ok=True, skipped=True)
            params: dict = {"pid": pid, "windowNumber": win_num, "raise": True}
            if "respect_user_idle" in payload and payload["respect_user_idle"] is not None:
                params["respect_user_idle"] = bool(payload["respect_user_idle"])
            for k in ("mouse_idle_ms", "idle_wait_ms", "key_idle_ms", "typing_idle_ms", "max_wait_ms"):
                if payload.get(k) is not None:
                    params[k] = int(payload[k])
            res, _ = self._call_native(
                "focus",
                params,
                timeout=8.0 if params.get("respect_user_idle") else 3.0,
            )
            return self._normalize_act_result(res)
        return dict(ok=True, skipped=True)

    def close(self) -> None:
        self._ocr_warmed = False
        self._helper.kill()

    def shutdown(self) -> None:
        self.close()


__all__ = [
    "_ElectronMacBridge",
    "_MacHelperSession",
    "MacHostDesktopBackend",
]
