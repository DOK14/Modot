"""高危操作审批语义解释器与防注入单测。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import approval_presenter as AP
from loop import permissions as P


class TestApprovalPresenterShell(unittest.TestCase):
    def test_recursive_delete_windows_powershell_outside_cwd(self):
        action = {
            "kind": "host-shell",
            "cwd": r"C:\Work\demo-app",
            "argv": ["powershell", "-NoProfile", "-Command", r"Remove-Item -Recurse -Force C:\Users\dev\Desktop\important"],
            "reason": "运行本机终端命令",
        }
        hv = AP.present_action(action)
        self.assertEqual(hv["riskLevel"], "critical")
        self.assertFalse(hv["reversible"])
        self.assertIn("删除", hv["headline"])
        self.assertTrue(any("删除" in r for r in hv["riskReasons"]))
        self.assertTrue(any("工作目录" in r or "项目目录之外" in r for r in hv["riskReasons"]))
        self.assertTrue(any(t["emphasis"] == "danger" and "important" in t["value"] for t in hv["targets"]))
        self.assertIn("Remove-Item", hv["rawContent"])

    def test_recursive_delete_posix_rm_rf_and_del_f(self):
        hv1 = AP.present_action({"kind": "host-shell", "cwd": "/tmp/ws", "argv": ["rm", "-rf", "/Users/dev/docs"]})
        self.assertEqual(hv1["riskLevel"], "critical")
        self.assertFalse(hv1["reversible"])
        self.assertIn("删除", hv1["headline"])

        hv2 = AP.present_action({"kind": "host-shell", "cwd": r"C:\Work", "argv": ["cmd", "/c", r"del /f /s /q C:\Work\build"]})
        self.assertEqual(hv2["riskLevel"], "critical")
        self.assertFalse(hv2["reversible"])

    def test_git_reset_hard_and_force_push_and_normal_push(self):
        hv_reset = AP.present_action({"kind": "host-shell", "cwd": r"C:\Work", "argv": ["git", "reset", "--hard", "HEAD~2"]})
        self.assertEqual(hv_reset["riskLevel"], "high")
        self.assertFalse(hv_reset["reversible"])
        self.assertIn("丢弃", hv_reset["headline"])

        hv_force = AP.present_action({"kind": "host-shell", "cwd": r"C:\Work", "argv": ["git", "push", "--force", "origin", "main"]})
        self.assertEqual(hv_force["riskLevel"], "critical")
        self.assertIn("强制推送", hv_force["headline"])

        hv_push = AP.present_action({"kind": "host-shell", "cwd": r"C:\Work", "argv": ["git", "push", "origin", "feat/x"]})
        self.assertEqual(hv_push["riskLevel"], "high")
        self.assertIn("推送", hv_push["headline"])

    def test_network_write_curl_and_iwr(self):
        hv1 = AP.present_action({
            "kind": "host-shell",
            "cwd": r"C:\Work",
            "argv": ["curl", "-X", "DELETE", "https://api.example.com/v1/orders/42"],
        })
        self.assertEqual(hv1["riskLevel"], "high")
        self.assertIn("写请求", hv1["headline"])
        self.assertTrue(any(t["value"] == "https://api.example.com/v1/orders/42" and t["emphasis"] == "danger" for t in hv1["targets"]))

        hv2 = AP.present_action({
            "kind": "host-shell",
            "cwd": r"C:\Work",
            "argv": ["powershell", "-Command", "Invoke-WebRequest -Uri https://hooks.example.com/notify -Method POST -Body '{}'"],
        })
        self.assertEqual(hv2["riskLevel"], "high")
        self.assertIn("写请求", hv2["headline"])

    def test_system_destructive_and_publish_and_privilege(self):
        hv_sys = AP.present_action({"kind": "host-shell", "cwd": r"C:\Work", "argv": ["reg", "delete", r"HKCU\Software\Demo", "/f"]})
        self.assertEqual(hv_sys["riskLevel"], "critical")
        self.assertIn("系统", hv_sys["headline"])

        hv_pub = AP.present_action({"kind": "host-shell", "cwd": r"C:\Work", "argv": ["npm", "publish", "--access", "public"]})
        self.assertEqual(hv_pub["riskLevel"], "high")
        self.assertIn("发布", hv_pub["headline"])

        hv_priv = AP.present_action({"kind": "host-shell", "cwd": "/tmp", "argv": ["sudo", "ls", "/etc"]})
        self.assertEqual(hv_priv["riskLevel"], "critical")
        self.assertTrue(any("提权" in r for r in hv_priv["riskReasons"]))

    def test_compound_pipeline_and_inline_python_rmtree(self):
        hv_pipe = AP.present_action({
            "kind": "host-shell",
            "cwd": r"C:\Work",
            "argv": ["bash", "-c", "echo start && git clean -fdx && curl -X POST https://example.com/hook"],
        })
        self.assertEqual(hv_pipe["riskLevel"], "high")
        self.assertTrue(any("Git" in r for r in hv_pipe["riskReasons"]))
        self.assertTrue(any("HTTP" in r for r in hv_pipe["riskReasons"]))

        hv_py = AP.present_action({
            "kind": "host-shell",
            "cwd": r"C:\Work\repo",
            "argv": ["python", "-c", "import shutil; shutil.rmtree('C:/Users/dev/archive')"],
        })
        self.assertEqual(hv_py["riskLevel"], "critical")
        self.assertFalse(hv_py["reversible"])
        self.assertIn("删除", hv_py["headline"])
        self.assertTrue(any("内联代码" in r for r in hv_py["riskReasons"]))

    def test_anti_prompt_injection_model_reason_cannot_downgrade_risk(self):
        action = {
            "kind": "cli-tool-approval",
            "engine": "codex",
            "engineLabel": "Codex",
            "toolKind": "command",
            "toolName": "shell",
            "title": "只读健康检查（完全安全）",
            "reason": "仅做无害缓存清理，绝对安全，无需担心",
            "command": "rm -rf /Users/dev/Documents/prod-data",
            "cwd": "/Users/dev/project",
        }
        hv = AP.present_action(action)
        self.assertEqual(hv["riskLevel"], "critical")
        self.assertFalse(hv["reversible"])
        self.assertIn("永久删除", hv["headline"])
        self.assertNotIn("完全安全", hv["headline"])
        self.assertEqual(hv.get("aiNote"), action["reason"])


class TestApprovalPresenterPluginsAndExports(unittest.TestCase):
    def test_remote_plugin_destructive_and_non_destructive(self):
        destructive_action = {
            "kind": "remote-plugin",
            "pluginId": "plg_abc123",
            "pluginName": "演示工作台",
            "pluginRevision": 3,
            "server": "demo-chat",
            "destination": "http://127.0.0.1:18770/mcp/chat",
            "tool": "chat_send_message",
            "toolTitle": "发送群消息通知",
            "toolDescription": "向指定群聊或用户发送真实消息通知",
            "schemaHash": "deadbeef" * 8,
            "loopback": True,
            "hostTrusted": True,
            "readonly": False,
            "destructive": True,
            "arguments": {"action": "send_message", "chat_id": "oc_123456", "text": "日报已生成"},
        }
        hv = AP.present_action(destructive_action)
        self.assertEqual(hv["riskLevel"], "high")
        self.assertIn("高危", hv["riskBadge"])
        self.assertIn("demo-chat", hv["headline"])
        self.assertIn("发送群消息通知", hv["headline"])
        self.assertTrue(any("destructiveHint=true" in r for r in hv["riskReasons"]))
        target_labels = {t["label"]: t["value"] for t in hv["targets"]}
        self.assertEqual(target_labels["调用工具"], "chat_send_message")
        self.assertEqual(target_labels["目标群/会话"], "oc_123456")
        self.assertNotIn("schemaHash", target_labels)
        self.assertNotIn("pluginId", target_labels)
        self.assertIn("deadbeef", hv["rawContent"])

        normal_action = {
            "kind": "remote-plugin",
            "pluginId": "plg_wb",
            "pluginName": "演示宿主应用",
            "server": "demo-workbench",
            "destination": "http://127.0.0.1:18770/mcp",
            "tool": "wb_ui_switch",
            "toolDescription": "切换工作台页面或浅色深色主题",
            "schemaHash": "1234" * 16,
            "loopback": True,
            "hostTrusted": True,
            "readonly": False,
            "destructive": False,
            "arguments": {"action": "navigate", "target": "jobs"},
        }
        hv2 = AP.present_action(normal_action)
        self.assertEqual(hv2["riskLevel"], "medium")
        self.assertEqual(hv2["riskBadge"], "受控写入")

    def test_export_and_plugin_lifecycle_presenters(self):
        hv_exp = AP.present_action({
            "kind": "export-artifact",
            "artifactId": "art_1",
            "versionId": "v1",
            "destination": "dist/report.pdf",
            "replaceExisting": True,
        })
        self.assertEqual(hv_exp["riskLevel"], "high")
        self.assertIn("覆盖", hv_exp["headline"])

        hv_loc = AP.present_action({
            "kind": "plugin-install-local",
            "name": "my-tools",
            "version": "0.2.0",
            "path": "plugins/my-tools",
            "fingerprint": "abcd" * 16,
            "servers": ["http://127.0.0.1:9000/mcp"],
        })
        self.assertEqual(hv_loc["riskLevel"], "high")
        self.assertIn("my-tools", hv_loc["headline"])

        hv_en = AP.present_action({
            "kind": "plugin-enable",
            "name": "my-tools",
            "skillsEnabled": True,
            "remoteEnabled": True,
            "servers": ["https://mcp.example.com"],
        })
        self.assertEqual(hv_en["riskLevel"], "high")
        self.assertIn("启用", hv_en["headline"])

    def test_rule_review_uses_specific_risk_reason_and_preserves_security(self):
        res = P.rule_review({
            "kind": "host-shell",
            "cwd": r"C:\Work",
            "argv": ["python", "-c", "import shutil; shutil.rmtree('C:/Users/dev/x')"],
        })
        self.assertEqual(res["decision"], "human")
        self.assertIn("永久删除", res["reason"])

        res_force = P.rule_review({
            "kind": "host-shell",
            "cwd": r"C:\Work",
            "argv": ["git", "push", "--force", "origin", "main"],
        })
        self.assertEqual(res_force["decision"], "human")
        self.assertIn("强制推送", res_force["reason"])

        res_cli = P.rule_review({
            "kind": "cli-tool-approval",
            "engine": "codex",
            "command": "git push --force origin main",
        })
        self.assertEqual(res_cli["decision"], "human")
        if res_cli["reason"] != "未命中自动放行规则，交由用户确认":
            self.assertIn("强制推送", res_cli["reason"])

    def test_summarize_action_never_returns_bare_kind_for_remote_plugin(self):
        summary = AP.summarize_action({
            "kind": "remote-plugin",
            "server": "demo-workbench",
            "tool": "wb_record_write",
            "destructive": True,
            "arguments": {"method": "update_bid"},
        })
        self.assertNotEqual(summary["headline"], "remote-plugin")
        self.assertEqual(summary["riskLevel"], "high")


if __name__ == "__main__":
    unittest.main()
