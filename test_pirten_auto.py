import datetime
import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


runner = runpy.run_path(str(Path(__file__).with_name("pirten-auto.py")))


class DesktopTests(unittest.TestCase):
    def test_handoff_effort_is_per_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            path = project / "rollout.jsonl"
            for level in ("persistent", "medium", None, "unknown"):
                records = []

                def add(kind, **payload):
                    records.append(json.dumps(dict(type=kind, payload=payload,
                                                   timestamp=f"1970-01-01T00:00:0{len(records)}Z")))

                add("session_meta", cwd=directory, source="vscode", model_provider="magpie")
                add("event_msg", type="task_started", turn_id="old")
                add("turn_context", cwd=directory, model="pirten/model", effort="ultra", turn_id="old")
                add("event_msg", type="turn_aborted", turn_id="old")
                add("event_msg", type="task_started", turn_id="new")
                add("turn_context", cwd=directory, model="pirten/model", effort=level, turn_id="new")
                add("event_msg", type="task_complete", turn_id="new",
                    last_agent_message="已到交接点，请新开会话，阅读 HANDOFF.md 继续执行")
                path.write_text("\n".join(records) + "\n")
                result = runner["completed_session"](path, project, 5.5)
                self.assertEqual(result, ("magpie", "pirten/model", None if level == "unknown" else level))

    def test_open_same_thread_once_without_resubmitting(self):
        thread_id = "12345678-1234-1234-1234-123456789abc"
        for show, failure in ((False, None), (True, None), (True, OSError())):
            with patch("subprocess.Popen") as spawn, patch("subprocess.run", side_effect=failure) as opener:
                process = spawn.return_value.__enter__.return_value
                process.wait.return_value = 0
                process.stdout = [json.dumps({"type": kind, "thread_id": thread_id}) for kind in
                                  ("thread.started", "turn.started", "item.started", "turn.completed")]
                runner["launch"]("codex", "/tmp/demo", "magpie", "pirten/model", "persistent", managed=True, show=show)
                command = spawn.call_args.args[0]
                self.assertEqual(command[command.index("--effort") + 1], "persistent")
                spawn.assert_called_once()
                if show:
                    opener.assert_called_once()
                    self.assertEqual(opener.call_args.args[0][-1], "codex://threads/" + thread_id)
                else:
                    opener.assert_not_called()

    def test_invalid_thread_id_never_opens_url(self):
        with patch("subprocess.run") as opener:
            runner["show_thread"]("new?prompt=unexpected")
            opener.assert_not_called()


class WindowsCompatTests(unittest.TestCase):
    def test_disconnected_follows_stdin_probe_without_select(self):
        event = runner["stdin_closed"]
        event.clear()
        self.addCleanup(event.clear)
        self.assertFalse(runner["disconnected"](0))
        event.set()
        self.assertTrue(runner["disconnected"](0))
        self.assertTrue(runner["disconnected"](1))

    def test_watch_stdin_sets_event_at_eof(self):
        event = runner["stdin_closed"]
        event.clear()
        self.addCleanup(event.clear)
        with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(b""))):
            runner["watch_stdin"]()
            self.assertTrue(event.wait(5))

    def test_lock_file_locks_empty_file(self):
        with tempfile.TemporaryDirectory() as directory:
            with (Path(directory) / "lock").open("a+") as stream:
                runner["lock_file"](stream)

    def test_launch_decodes_child_stdout_as_utf8(self):
        with patch("subprocess.Popen") as spawn:
            process = spawn.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = [json.dumps({"type": "turn.completed"})]
            runner["launch"]("codex", "/tmp/demo", "magpie", "pirten/model", managed=True)
            self.assertEqual(spawn.call_args.kwargs.get("encoding"), "utf-8")

class CodeyRouterTests(unittest.TestCase):
    def test_codey_router_route_model_completes_session(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "product"
            other = Path(directory) / "evolution"
            project.mkdir()
            other.mkdir()
            path = project / "rollout.jsonl"
            records = []

            def add(kind, **payload):
                records.append(json.dumps(dict(type=kind, payload=payload,
                                               timestamp=f"1970-01-01T00:00:0{len(records)}Z")))

            add("session_meta", cwd=str(project), source="vscode", model_provider="codey_router",
                runtime_workspace_roots=[str(project), str(other)])
            add("event_msg", type="task_started", turn_id="t1")
            add("turn_context", cwd=str(project), model="route-my75ba87-9hoh75/pirten/gpt-6.3-astra",
                effort="xhigh", turn_id="t1")
            add("event_msg", type="task_complete", turn_id="t1",
                last_agent_message="已到交接点，请新开一个会话，阅读 HANDOFF.md 继续执行")
            path.write_text("\n".join(records) + "\n")
            self.assertTrue(runner["route"]("codey_router", "route-my75ba87-9hoh75/pirten/gpt-6.3-astra"))
            self.assertFalse(runner["route"]("codey_router", "other/model"))
            self.assertEqual(runner["completed_session"](path, project, 2.5),
                             ("codey_router", "route-my75ba87-9hoh75/pirten/gpt-6.3-astra", "xhigh"))

    def test_launch_maps_codey_router_to_magpie_gateway(self):
        with patch("subprocess.Popen") as spawn:
            process = spawn.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = [json.dumps({"type": "turn.completed"})]
            runner["launch"]("codex", "C:/demo", "codey_router",
                             "route-my75ba87-9hoh75/pirten/gpt-6.3-astra", "xhigh", managed=True)
            command = spawn.call_args.args[0]
            self.assertEqual(command[command.index("-c") + 1], 'model_provider="magpie"')
            self.assertEqual(command[command.index("--model") + 1], "pirten/gpt-6.3-astra")

    def test_handoff_target_accepts_sibling_workspace_root(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            sessions = home / "sessions" / "2026" / "12" / "30"
            sessions.mkdir(parents=True)
            project = Path(directory) / "product"
            other = Path(directory) / "evolution"
            project.mkdir()
            other.mkdir()
            handoff = other / "HANDOFF.md"
            handoff.write_text("目标 已完成 验证 下一步 约束", encoding="utf-8")
            rollout = sessions / "rollout-x.jsonl"
            rollout.write_text(json.dumps({"type": "session_meta", "payload": {
                "cwd": str(project), "source": "vscode", "model_provider": "codey_router",
                "runtime_workspace_roots": [str(project), str(other)]}}) + "\n", encoding="utf-8")
            self.assertEqual(runner["handoff_target"](project, home / "sessions"), handoff)
            own = project / "HANDOFF.md"
            own.write_text("目标 已完成 验证 下一步 约束", encoding="utf-8")
            self.assertEqual(runner["handoff_target"](project, home / "sessions"), own)

class CodeyWorkspaceTests(unittest.TestCase):
    def test_workspace_roots_lists_other_existing_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "product"
            other = Path(directory) / "evolution"
            project.mkdir()
            other.mkdir()
            path = project / "rollout.jsonl"
            path.write_text(json.dumps({"type": "session_meta", "payload": {
                "cwd": str(project), "runtime_workspace_roots": [str(project), str(other), str(project / "missing")]}}) + "\n")
            self.assertEqual(runner["workspace_roots"](path, project), [str(other)])

    def test_launch_adds_writable_roots_and_prompt(self):
        with patch("subprocess.Popen") as spawn:
            process = spawn.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = [json.dumps({"type": "turn.completed"})]
            runner["launch"]("codex", "C:/demo", "magpie", "pirten/model", managed=True,
                             extra_dirs=["C:/other"], prompt="continue here")
            command = spawn.call_args.args[0]
            self.assertEqual(command[command.index("--add-dir") + 1], "C:/other")
            self.assertEqual(command[-1], "continue here")

class HandoffPhrasingTests(unittest.TestCase):
    def test_handoff_summary_without_literal_checkpoint_word(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            path = project / "rollout.jsonl"
            records = []

            def add(kind, **payload):
                records.append(json.dumps(dict(type=kind, payload=payload,
                                               timestamp=f"1970-01-01T00:00:0{len(records)}Z")))

            add("session_meta", cwd=directory, source="vscode", model_provider="codey_router",
                runtime_workspace_roots=[directory])
            add("event_msg", type="task_started", turn_id="t1")
            add("turn_context", cwd=directory, model="route-my75ba87-9hoh75/pirten/gpt-6.3-astra",
                effort="xhigh", turn_id="t1")
            add("event_msg", type="task_complete", turn_id="t1",
                last_agent_message="已按 AGENTS.md 第五节完成收尾，五节交接记录已写入 HANDOFF.md。\n"
                                   "请新开一个会话，首句直接发送：`阅读 HANDOFF.md 继续执行`，即可接续。\n"
                                   "持续任务：HANDOFF｜第 13 版待提交合入。")
            path.write_text("\n".join(records) + "\n")
            self.assertEqual(runner["completed_session"](path, project, 2.5),
                             ("codey_router", "route-my75ba87-9hoh75/pirten/gpt-6.3-astra", "xhigh"))


class StaleRolloutMtimeTests(unittest.TestCase):
    def test_touched_since_reads_last_timestamp_when_mtime_is_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rollout.jsonl"
            path.write_text(
                json.dumps({"type": "session_meta", "payload": {}, "timestamp": "1970-01-01T00:00:01Z"}) + "\n"
                + json.dumps({"type": "event_msg", "payload": {}, "timestamp": "1970-01-01T00:00:04Z"}) + "\n",
                encoding="utf-8")
            os.utime(path, (1, 1))
            self.assertLess(path.stat().st_mtime, 3.5)
            self.assertTrue(runner["touched_since"](path, 3.5))
            self.assertFalse(runner["touched_since"](path, 4.5))

    def test_watch_resumes_handoff_written_before_it_started(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            project = root / "project"
            day = home / "sessions" / "2026" / "12" / "30"
            day.mkdir(parents=True)
            project.mkdir()
            now = time.time()

            def iso(stamp):
                return datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%S.%fZ")

            records = [
                {"type": "session_meta", "payload": {
                    "cwd": str(project), "source": "vscode", "model_provider": "codey_router",
                    "runtime_workspace_roots": [str(project)]}, "timestamp": iso(now - 12)},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"},
                 "timestamp": iso(now - 10)},
                {"type": "turn_context", "payload": {
                    "cwd": str(project), "model": "route-my75ba87-9hoh75/pirten/gpt-6.3-astra",
                    "effort": "xhigh", "turn_id": "t1"}, "timestamp": iso(now - 9)},
                {"type": "event_msg", "payload": {
                    "type": "task_complete", "turn_id": "t1",
                    "last_agent_message": "交接已写入 HANDOFF.md。请新开会话，阅读 HANDOFF.md 继续执行。"},
                 "timestamp": iso(now - 1)},
            ]
            rollout = day / "rollout-x.jsonl"
            rollout.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
            handoff_path = project / "HANDOFF.md"
            handoff_path.write_text("目标 已完成 验证 下一步 约束", encoding="utf-8")
            past = now - 5
            os.utime(handoff_path, (past, past))
            with patch("time.sleep"), patch("subprocess.Popen") as spawn:
                process = spawn.return_value.__enter__.return_value
                process.wait.return_value = 0
                process.stdout = [json.dumps({"type": "turn.completed"})]
                runner["watch"](project, home, "codex", managed=False)
                self.assertTrue(spawn.called)
                command = spawn.call_args.args[0]
                self.assertEqual(command[0], "codex")
                self.assertEqual(command[command.index("--cd") + 1], str(project))
                self.assertEqual(command[command.index("--model") + 1], "pirten/gpt-6.3-astra")


class CodexBinaryTests(unittest.TestCase):
    def test_skips_binary_without_required_exec_flags(self):
        old = "C:/fake/old/codex.exe"
        new = "C:/fake/new/codex.exe"

        def fake_run(command, **kwargs):
            text = "--approvals-reviewer --effort" if command[0] == new else "--sandbox"
            return subprocess.CompletedProcess(command, 0, stdout=text)

        with patch("subprocess.run", side_effect=fake_run):
            self.assertEqual(runner["codex_binary"]([old, new]), new)
            self.assertEqual(runner["codex_binary"]([old]), old)
            self.assertIsNone(runner["codex_binary"]([]))


class RelabelledProviderTests(unittest.TestCase):
    def test_route_accepts_openai_provider_only_for_pirten_models(self):
        self.assertTrue(runner["route"]("openai", "pirten/gpt-6.3-astra"))
        self.assertFalse(runner["route"]("openai", "gpt-5.1-codex"))
        self.assertFalse(runner["route"]("openai", "route-my75ba87-9hoh75/pirten/gpt-6.3-astra"))

    def test_completed_session_accepts_relabelled_openai_session(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            path = project / "rollout.jsonl"
            records = []

            def add(kind, **payload):
                records.append(json.dumps(dict(type=kind, payload=payload,
                                               timestamp=f"1970-01-01T00:00:0{len(records)}Z")))

            add("session_meta", cwd=directory, source="exec", model_provider="openai")
            add("event_msg", type="task_started", turn_id="t1")
            add("turn_context", cwd=directory, model="pirten/gpt-6.3-astra", effort="xhigh", turn_id="t1")
            add("event_msg", type="task_complete", turn_id="t1",
                last_agent_message="交接已写入 HANDOFF.md。请新开会话，阅读 HANDOFF.md 继续执行。")
            path.write_text("\n".join(records) + "\n")
            self.assertEqual(runner["completed_session"](path, project, 2.5),
                             ("openai", "pirten/gpt-6.3-astra", "xhigh"))

    def test_launch_maps_relabelled_openai_to_magpie(self):
        with patch("subprocess.Popen") as spawn:
            process = spawn.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = [json.dumps({"type": "turn.completed"})]
            runner["launch"]("codex", "C:/demo", "openai", "pirten/gpt-6.3-astra", "xhigh", managed=True)
            command = spawn.call_args.args[0]
            self.assertEqual(command[command.index("-c") + 1], 'model_provider="magpie"')
            self.assertEqual(command[command.index("--model") + 1], "pirten/gpt-6.3-astra")


class LaunchExitTests(unittest.TestCase):
    def test_launch_ends_child_that_never_closes_stdout_after_turn_completed(self):
        class StuckStdout:
            def __init__(self, line):
                self.line = line
                self.release = threading.Event()

            def __iter__(self):
                return self

            def __next__(self):
                if self.line is not None:
                    line, self.line = self.line, None
                    return line
                self.release.wait(60)
                raise StopIteration

        stdout = StuckStdout(json.dumps({"type": "turn.completed"}) + "\n")
        stop = Mock()
        with patch("subprocess.Popen") as spawn, \
                patch.dict(runner["launch"].__globals__, {"EXIT_GRACE": 0.3, "stop_process": stop}):
            process = spawn.return_value.__enter__.return_value
            process.poll.return_value = None
            process.wait.side_effect = subprocess.TimeoutExpired("codex", 1)
            process.stdout = stdout
            started = time.time()
            runner["launch"]("codex", "C:/demo", "magpie", "pirten/model", managed=True)
            self.assertLess(time.time() - started, 10)
            stop.assert_called_once_with(process)
            stdout.release.set()

    def test_launch_treats_completed_turn_as_finished_even_if_child_exits_nonzero(self):
        with patch("subprocess.Popen") as spawn:
            process = spawn.return_value.__enter__.return_value
            process.wait.return_value = 1
            process.stdout = [json.dumps({"type": "turn.completed"})]
            runner["launch"]("codex", "C:/demo", "magpie", "pirten/model", managed=True)

    def test_launch_fails_without_turn_completed(self):
        with patch("subprocess.Popen") as spawn:
            process = spawn.return_value.__enter__.return_value
            process.stdout = ["not json\n"]
            with self.assertRaises(SystemExit):
                runner["launch"]("codex", "C:/demo", "magpie", "pirten/model", managed=True)

    def test_stop_process_terminates_running_child(self):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        runner["stop_process"](process)
        self.assertIsNotNone(process.poll())


class BudgetHookTests(unittest.TestCase):
    def test_launch_wires_token_budget_hooks(self):
        with patch("subprocess.Popen") as spawn:
            process = spawn.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = [json.dumps({"type": "turn.completed"})]
            runner["launch"]("codex", "C:/demo", "magpie", "pirten/model", managed=True)
            command = spawn.call_args.args[0]
            self.assertIn("--dangerously-bypass-hook-trust", command)
            joined = "\n".join(command)
            self.assertIn("hooks.PreToolUse=[", joined)
            self.assertIn("hooks.Stop=[", joined)
            self.assertIn("hooks.PreCompact=[", joined)
            self.assertIn("pirten-budget-hook.mjs", joined)
            self.assertEqual(command[-1].startswith("继续第") or command[-1].startswith("请先阅读"), True)


class HandoffPromptTests(unittest.TestCase):
    def handoff(self, text):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "HANDOFF.md"
        path.write_text(text, encoding="utf-8")
        return path

    def test_opening_names_next_iteration_from_heading(self):
        path = self.handoff("# 支付双后端对照 · 01～23 已合入，下一版 24 交班前查在途款\n\n## 1. 当前总目标\n目标 已完成 验证 下一步 约束\n")
        prompt = runner["resume_prompt"](path)
        self.assertEqual(prompt, "继续第 24 版迭代（交班前查在途款）：" + runner["CONTINUE"])
        for phrase in ("MISSION.md", "不要停在阶段成果", "上下文预算预警", "上下文预算硬限", "下一场开场白",
                       "新开一个会话", "继续执行", "仅执行原任务授权范围内的工作"):
            self.assertIn(phrase, prompt)

    def test_opening_prefers_next_iteration_over_completed_one(self):
        path = self.handoff("# 支付双后端对照 · 第 24 版已合入并复验，下一版 25 支付轨迹\n目标 已完成 验证 下一步 约束\n")
        self.assertEqual(runner["resume_prompt"](path),
                         "继续第 25 版迭代（支付轨迹）：" + runner["CONTINUE"])

    def test_opening_names_ordinal_iteration_and_drops_separator(self):
        path = self.handoff("# 第 25 版迭代：修复结算清单分页与筛选条件\n目标 已完成 验证 下一步 约束\n")
        self.assertEqual(runner["resume_prompt"](path),
                         "继续第 25 版迭代（修复结算清单分页与筛选条件）：" + runner["CONTINUE"])

    def test_opening_accepts_iteration_word_and_leading_number(self):
        for heading in ("# 迭代 26 · 在途款清单续查", "# 26 · 在途款清单续查"):
            path = self.handoff(heading + "\n目标 已完成 验证 下一步 约束\n")
            self.assertEqual(runner["resume_prompt"](path),
                             "继续第 26 版迭代（在途款清单续查）：" + runner["CONTINUE"])

    def test_opening_uses_heading_when_it_has_no_iteration_number(self):
        path = self.handoff("# 在途款分页修复\n目标 已完成 验证 下一步 约束\n")
        self.assertEqual(runner["resume_prompt"](path), "继续「在途款分页修复」：" + runner["CONTINUE"])

    def test_opening_keeps_base_prompt_without_heading_or_file(self):
        path = self.handoff("目标 已完成 验证 下一步 约束\n")
        self.assertEqual(runner["resume_prompt"](path), runner["PROMPT"])
        self.assertEqual(runner["resume_prompt"](path.with_name("missing.md")), runner["PROMPT"])

    def test_opening_prefers_the_line_the_handoff_wrote(self):
        opening = "继续第 25 版迭代（支付轨迹）：请先读 AGENTS.md、MISSION.md 与 HANDOFF.md，核对现状后从下一步继续，不要停在阶段成果。"
        path = self.handoff("# 支付双后端对照 · 第 24 版已合入，下一版 25 支付轨迹\n\n## 4. 未完成事项与下一步第一条指令\n\n**下一场开场白**：" + opening + "\n\n1. 下一步\n\n目标 已完成 验证 下一步 约束\n")
        self.assertEqual(runner["resume_prompt"](path), opening + "\n\n" + runner["CONTINUE"])

    def test_opening_uses_last_reply_when_handoff_has_no_line(self):
        path = self.handoff("# 支付双后端对照 · 第 24 版已合入，下一版 25 支付轨迹\n目标 已完成 验证 下一步 约束\n")
        reply = "已收尾。\n下一场开场白：继续第 25 版迭代（支付轨迹）\n持续任务：HANDOFF｜第 25 版待做"
        self.assertEqual(runner["resume_prompt"](path, reply=reply),
                         "继续第 25 版迭代（支付轨迹）\n\n" + runner["CONTINUE"])

    def test_last_reply_reads_the_latest_completed_message(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        rollout = Path(folder.name) / "rollout.jsonl"
        records = [
            {"type": "session_meta", "payload": {}},
            {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "旧回复"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "下一场开场白：继续第 25 版迭代（支付轨迹）"}},
        ]
        rollout.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
        self.assertEqual(runner["last_reply"](rollout), "下一场开场白：继续第 25 版迭代（支付轨迹）")
        self.assertIsNone(runner["last_reply"](rollout.with_name("missing.jsonl")))

    def test_completed_session_accepts_handoff_status_marker(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        directory = folder.name
        project = Path(directory)
        path = project / "rollout.jsonl"
        records = []

        def add(kind, **payload):
            records.append(json.dumps(dict(type=kind, payload=payload,
                                           timestamp=f"1970-01-01T00:00:0{len(records)}Z")))

        add("session_meta", cwd=directory, source="vscode", model_provider="magpie")
        add("event_msg", type="task_started", turn_id="t1")
        add("turn_context", cwd=directory, model="pirten/gpt-6.3-astra", effort="xhigh", turn_id="t1")
        add("event_msg", type="task_complete", turn_id="t1",
            last_agent_message="已更新 HANDOFF.md。\n持续任务：HANDOFF｜第 24 版已验收，下一版为 25")
        path.write_text("\n".join(records) + "\n", encoding="utf-8")
        self.assertEqual(runner["completed_session"](path, project, 2.5), ("magpie", "pirten/gpt-6.3-astra", "xhigh"))

    def test_elsewhere_prompt_is_kept_only_without_a_subject(self):
        path = self.handoff("目标 已完成 验证 下一步 约束\n")
        self.assertEqual(runner["resume_prompt"](path, runner["PROMPT_ELSEWHERE"]), runner["PROMPT_ELSEWHERE"])
        path = self.handoff("# 第 24 版 · 在途款\n目标 已完成 验证 下一步 约束\n")
        self.assertEqual(runner["resume_prompt"](path, runner["PROMPT_ELSEWHERE"]),
                         "继续第 24 版迭代（在途款）：" + runner["CONTINUE"])

    def test_watch_launches_with_iteration_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            project = root / "project"
            day = home / "sessions" / "2026" / "12" / "30"
            day.mkdir(parents=True)
            project.mkdir()
            now = time.time()

            def iso(stamp):
                return datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%S.%fZ")

            records = [
                {"type": "session_meta", "payload": {
                    "cwd": str(project), "source": "vscode", "model_provider": "codey_router",
                    "runtime_workspace_roots": [str(project)]}, "timestamp": iso(now - 12)},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"},
                 "timestamp": iso(now - 10)},
                {"type": "turn_context", "payload": {
                    "cwd": str(project), "model": "route-my75ba87-9hoh75/pirten/gpt-6.3-astra",
                    "effort": "xhigh", "turn_id": "t1"}, "timestamp": iso(now - 9)},
                {"type": "event_msg", "payload": {
                    "type": "task_complete", "turn_id": "t1",
                    "last_agent_message": "交接已写入 HANDOFF.md。请新开会话，阅读 HANDOFF.md 继续执行。"},
                 "timestamp": iso(now - 1)},
            ]
            rollout = day / "rollout-x.jsonl"
            rollout.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
            handoff_path = project / "HANDOFF.md"
            handoff_path.write_text("# 第 24 版 · 在途款\n目标 已完成 验证 下一步 约束\n", encoding="utf-8")
            past = now - 5
            os.utime(handoff_path, (past, past))
            def fake_pump(process, events, stop):
                events.put(json.dumps({"type": "turn.completed"}))
                events.put(None)

            with patch("time.sleep"), patch("subprocess.Popen") as spawn, \
                    patch.dict(runner["launch"].__globals__, {"pump_stdout": fake_pump}):
                process = spawn.return_value.__enter__.return_value
                process.wait.return_value = 0
                process.stdout = Mock()
                runner["watch"](project, home, "codex", managed=False)
                command = spawn.call_args.args[0]
                self.assertEqual(command[-1], "继续第 24 版迭代（在途款）：" + runner["CONTINUE"])
