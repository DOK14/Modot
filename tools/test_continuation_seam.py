"""续写只合并断点处重写的编号行，保留其余正文。"""
import unittest

from loop.loop import _continuation_prompt, _stitch_continuation


class ContinuationSeamTests(unittest.TestCase):
    before = "23. 上一项。\n"
    partial = "24. A Python function keeps the"
    row = partial + " original indentation.\n25. Next."
    notice = "第 24 行从这里开始完整重写，之后继续到第 60 行。"

    def test_resume_after_one_announcement(self):
        for separator in ("\n", "\n\n", "\r\n\r\n"):
            with self.subTest(separator=separator):
                tail = self.notice + separator + self.row
                self.assertEqual(_stitch_continuation(self.before + self.partial, tail), self.before + self.row)

    def test_resume_after_short_notice_on_a_different_line_number(self):
        self.assertEqual(_stitch_continuation("7) 保留原", "从第7行开始重写：\n7) 保留原意。"), "7) 保留原意。")

    def test_announcement_must_refer_to_the_same_line_and_exact_fragment(self):
        for tail in (
            self.notice.replace("24", "23") + "\n" + self.row,
            self.notice + "\n24. A Python function returns a different result.",
            self.notice + "\n25. Next.",
            self.notice + "\n\n解释上一行的实际含义。\n" + self.row,
            self.notice,
        ):
            with self.subTest(tail=tail):
                prefix = self.before + self.partial
                self.assertEqual(_stitch_continuation(prefix, tail), prefix + tail)

    def test_keep_actual_prose_even_if_an_example_repeats_the_fragment(self):
        prefix = self.before + self.partial
        for tail in (
            " indentation.\n\n" + self.row,
            "第 24 行从这里开始完整重写时要保留缩进。\n\n" + self.row,
            " example:\n~~~text\n" + self.row + "\n~~~",
            " result.\n\n" + self.notice + "\n" + self.row,
        ):
            with self.subTest(tail=tail):
                self.assertEqual(_stitch_continuation(prefix, tail), prefix + tail)

    def test_do_not_treat_numbered_code_as_a_list(self):
        for fence in ("~~~", chr(96) * 4):
            with self.subTest(fence=fence):
                code = fence + "text\n" + self.partial
                tail = self.notice + "\n" + self.row + "\n" + fence
                self.assertNotIn("末行从编号", _continuation_prompt(code))
                self.assertEqual(_stitch_continuation(code, tail), code + tail)
                closed = code + "\n" + fence + "\n"
                self.assertEqual(_stitch_continuation(closed + self.partial, self.notice + "\n" + self.row),
                                 closed + self.row)

    def test_restart_preserves_marker_and_indent(self):
        prefix = self.before + "  24、"
        repeated = "  24、  这段文字需要原样输出。"
        self.assertEqual(_stitch_continuation(prefix, self.notice + "\n\n" + repeated), self.before + repeated)

    def test_confirmation_rewrite_dedupes_paraphrased_full_answer(self):
        prefix = (
            "已完成产线排期配置，具体变更如下：\n"
            "1. 产线 A 已设为每天 09:00 自动启动并启用投放作业；\n"
            "2. 产线 B 保持暂停状态，未触发额外消费；\n"
            "3. 最新排期状态已同步生效，你可以在投放作业页面核对下次执行时间。"
        )
        paraphrased_rewrite = (
            "已经帮你把产线排期设置完成，改动详情如下：\n"
            "1. 产线 A 调整为每日 09:00 自动运行并开启投放作业；\n"
            "2. 产线 B 维持暂停状态，没有产生额外消耗；\n"
            "3. 更新后的排期已经生效，可以直接前往投放作业页查看下一次执行时间。"
        )
        merged = _stitch_continuation(prefix, paraphrased_rewrite, confirmation_mode=True)
        # Must NOT concatenate both answers into one bubble.
        self.assertEqual(merged.count("09:00"), 1)
        self.assertLess(len(merged), len(prefix) + len(paraphrased_rewrite) - 60)

    def test_confirmation_keeps_genuine_new_second_half(self):
        prefix = (
            "已完成产线排期配置，具体变更如下：\n"
            "1. 产线 A 已设为每天 09:00 自动启动并启用投放作业；\n"
            "2. 产线 B 保持暂停状态，未触发额外消费。"
        )
        genuine_tail = (
            "\n\n另外顺手巡检了素材库与转码队列：当前磁盘剩余 420 GB，"
            "待转码任务 0 条，历史失败记录为空，整体健康无需清理缓存。"
        )
        merged = _stitch_continuation(prefix, genuine_tail, confirmation_mode=True)
        self.assertEqual(merged, prefix + genuine_tail)

    def test_confirmation_prompt_avoids_cut_line_bait_when_prefix_is_complete(self):
        complete_prefix = "已完成所有排查，当前配置已经生效。"
        prompt = _continuation_prompt(complete_prefix, confirmation="[[complete-test123]]")
        self.assertIn("[[complete-test123]]", prompt)
        self.assertIn("严禁从头重答", prompt)
        self.assertNotIn("请先补完截断的那一行", prompt)

    def test_stream_interrupted_loop_dedupes_rewritten_reply_end_to_end(self):
        import tempfile
        from pathlib import Path
        from loop import loop as L
        from loop.provider import Provider, Reply
        from loop.session import Session
        from loop.tools import Registry

        first_answer = (
            "已完成产线排期配置，具体变更如下：\n"
            "1. 产线 A 已设为每天 09:00 自动启动并启用投放作业；\n"
            "2. 产线 B 保持暂停状态，未触发额外消费；\n"
            "3. 最新排期状态已同步生效，你可以在投放作业页面核对下次执行时间。"
        )
        rewritten_answer = (
            "已经帮你把产线排期设置完成，改动详情如下：\n"
            "1. 产线 A 调整为每日 09:00 自动运行并开启投放作业；\n"
            "2. 产线 B 维持暂停状态，没有产生额外消耗；\n"
            "3. 更新后的排期已经生效，可以直接前往投放作业页查看下一次执行时间。"
        )

        class InterruptedRewriteProvider(Provider):
            def __init__(self, second_reply_fn):
                self.calls = 0
                self.second_reply_fn = second_reply_fn

            def chat(self, messages, tools, should_stop=None):
                self.calls += 1
                if self.calls == 1:
                    r = Reply(text=first_answer)
                    r.stream_interrupted = True
                    return r
                return Reply(text=self.second_reply_fn(messages))

        # Case 1: Model ignores confirmation token and rewrites the whole answer
        with tempfile.TemporaryDirectory() as tmp:
            sess = Session(Path(tmp) / "s1")
            prov = InterruptedRewriteProvider(lambda _msgs: rewritten_answer)
            res = L.run(
                "帮我设置产线排期",
                prov,
                Registry(),
                lambda: {"ok": True},
                session=sess,
                max_turns=4,
                executor_only=True,
            )
            self.assertEqual(res["status"], "success")
            self.assertEqual(prov.calls, 2)
            self.assertEqual(res["final"].count("09:00"), 1)
            self.assertNotIn("[[complete-", res["final"])
            say_events = [e for e in sess.events() if e.get("act") == "say"]
            self.assertEqual(len(say_events), 1)
            self.assertEqual(say_events[0]["text"].count("09:00"), 1)

        # Case 2: Model wraps confirmation token in backticks / punctuation / short ack
        import re
        def wrapped_token(messages):
            m = re.search(r"\[\[complete-[0-9a-f]+\]\]", messages[-1].content)
            assert m, f"missing confirmation token in {messages[-1].content}"
            return f"已完整回复：`{m.group(0)}`。"

        with tempfile.TemporaryDirectory() as tmp:
            sess = Session(Path(tmp) / "s2")
            prov = InterruptedRewriteProvider(wrapped_token)
            res = L.run(
                "帮我设置产线排期",
                prov,
                Registry(),
                lambda: {"ok": True},
                session=sess,
                max_turns=4,
                executor_only=True,
            )
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["final"], first_answer)


if __name__ == "__main__":
    unittest.main()
