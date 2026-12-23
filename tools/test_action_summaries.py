import unittest
from loop.tools import describe


class ActionSummaryTests(unittest.TestCase):
    def test_scoped_actions_use_factual_descriptions_without_command_arguments(self):
        self.assertEqual(describe('prepare_code_branch',dict(branch='agent/repair')),'创建开发分支：agent/repair')
        self.assertEqual(describe('inspect_code',dict(relative_path='src/login.ts')),'查看代码：login.ts')
        self.assertEqual(describe('write_project_file',dict(relative_path='src/login.ts')),'修改 login.ts')
        title=describe('run_project_check',dict(argv=['C:/runtime/python.exe','-c','private-command-argument']))
        self.assertEqual(title,'执行项目命令：python.exe')
        self.assertNotIn('通过',title)
        self.assertNotIn('private',title)
        self.assertTrue(describe('read_action_evidence',{}))
        self.assertEqual(describe('future_unknown_tool',{}),'')

    def test_run_project_shell_emits_safe_high_entropy_subcommands(self):
        self.assertEqual(
            describe('run_project_shell', dict(argv=['git', 'status', '--short'])),
            '运行命令：git status --short',
        )
        self.assertEqual(
            describe('run_project_shell', dict(argv=['git', '-c', 'user.name=alice', '-c', 'user.email=a@b.c', 'commit', '-m', 'private commit body'])),
            '运行命令：git commit',
        )
        self.assertEqual(
            describe('run_project_shell', dict(argv=['git', '-C', 'C:/repo', 'push', 'origin', 'main'])),
            '运行命令：git push origin main',
        )
        self.assertEqual(
            describe('run_project_shell', dict(argv=['powershell.exe', '-NoProfile', '-Command', 'git diff --cached'])),
            '运行命令：git diff --cached',
        )
        self.assertEqual(
            describe('run_project_shell', dict(argv=['gh', 'auth', 'login', '--with-token', 'ghp_secret123456'])),
            '运行命令：gh auth login',
        )
        py_inline = describe('run_project_shell', dict(argv=['python', '-c', 'print("top-secret")']))
        self.assertEqual(py_inline, '运行命令：python')
        self.assertNotIn('top-secret', py_inline)


if __name__ == '__main__': unittest.main()
