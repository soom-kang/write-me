"""Exercise both CLI event streams and runner subprocesses without model calls."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import run  # noqa: E402


def jsonl(*events):
    return "warning before JSON\n[]\nnull\n" + "\n".join(json.dumps(event) for event in events)


def claude_tool(tool, payload, tool_id="toolu_1"):
    return {"type": "assistant", "message": {"model": "claude-test", "content": [
        {"type": "tool_use", "name": tool, "input": payload, "id": tool_id},
    ]}}


def claude_result(tool_id="toolu_1", **fields):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tool_id, "content": "synthetic", **fields},
    ]}}


CLAUDE_SUCCESS = {"type": "result", "subtype": "success", "is_error": False, "result": "good"}
CODEX_SUCCESS = {"type": "turn.completed"}
CODEX_MESSAGE = {"type": "item.completed", "item": {"type": "agent_message", "text": "good"}}


def codex_command_event(command, kind="item.completed", **fields):
    return {"type": kind, "item": {"type": "command_execution", "id": "item_0", "command": command,
                                  "exit_code": 0, "status": "completed", "aggregated_output": "synthetic",
                                  **fields}}


class ParserTest(unittest.TestCase):
    cwd = Path("/write-me-eval-test")
    claude_path = ".claude/skills/write-me/SKILL.md"
    codex_path = ".agents/skills/write-me/SKILL.md"

    def claude(self, *events):
        return run.parse_claude(jsonl(*events), self.cwd, self.cwd / self.claude_path)

    def codex(self, *events):
        return run.parse_codex(jsonl(*events), self.cwd, self.cwd / self.codex_path)

    def test_claude_read_matches_only_its_result_and_exact_skill(self):
        request = claude_tool("Read", {"file_path": str(self.cwd / self.claude_path)})
        for events, status in (
            ([claude_result()], "success"),
            ([claude_result(is_error=True)], "failed"),
            ([claude_result(), claude_result()], "failed"),
            ([claude_result("other")], "missing"),
            ([], "missing"),
        ):
            with self.subTest(events=events):
                result = self.claude(request, *events, CLAUDE_SUCCESS)
                self.assertEqual(result["reads"], [{"tool": "Read", "target": self.claude_path, "status": status}])
                self.assertEqual(result["observed_models"], ["claude-test"])
        skill = claude_tool("Skill", {"skill": "write-me"})
        self.assertEqual(self.claude(skill, claude_result(), CLAUDE_SUCCESS)["reads"][0]["status"], "success")
        unrelated = claude_tool("Skill", {"skill": "other", "args": "write-me"})
        self.assertEqual(self.claude(unrelated, claude_result(), CLAUDE_SUCCESS)["reads"], [])
        stray = claude_tool("Read", {"file_path": "/another/write-me/SKILL.md"})
        self.assertEqual(self.claude(stray, claude_result(), CLAUDE_SUCCESS)["reads"], [
            {"tool": "Read", "target": "other_path", "status": "failed"},
        ])

    def test_claude_terminal_failure_or_no_terminal_has_no_output(self):
        self.assertEqual(self.claude(CLAUDE_SUCCESS)["output"], "good")
        for events, status in (
            ([{**CLAUDE_SUCCESS, "is_error": True}], "failed"),
            ([{**CLAUDE_SUCCESS, "subtype": "error_during_execution"}], "failed"),
            ([CLAUDE_SUCCESS, {**CLAUDE_SUCCESS, "is_error": True}], "failed"),
            ([{"type": "assistant", "message": {"content": "interim"}}], "missing"),
        ):
            with self.subTest(events=events):
                result = self.claude(*events)
                self.assertEqual((result["terminal"], result["output"]), (status, ""))

    def test_codex_only_successful_completed_reads_count(self):
        command = f"/bin/zsh -lc \"sed -n '1,180p' '{self.cwd / self.codex_path}'\""
        started = codex_command_event(command, "item.started", exit_code=None, status="in_progress")
        for events, state in (
            ([started, codex_command_event(command)], "success"),
            ([codex_command_event(f"cat {self.codex_path}")], "success"),
            ([started], "missing"),
            ([started, codex_command_event(command, id="item_1")], "missing"),
            ([codex_command_event(command, exit_code=3)], "failed"),
            ([codex_command_event(command, status="failed")], "failed"),
            ([codex_command_event(command, status="unknown")], "missing"),
            ([codex_command_event(command, aggregated_output="")], "missing"),
            ([codex_command_event(command, id=None)], "missing"),
            ([codex_command_event("cat /another/write-me/SKILL.md")], "failed"),
        ):
            with self.subTest(events=events):
                result = self.codex(*events, CODEX_MESSAGE, CODEX_SUCCESS)
                self.assertEqual(result["reads"][0]["status"], state)
                if state == "success":
                    self.assertEqual(result["reads"][0]["target"], self.codex_path)

    def test_codex_path_mentions_do_not_count(self):
        for command in (
            f"echo {self.codex_path}", f"ls {self.codex_path}", f"rg target {self.codex_path}",
            f"printf '%s' {self.codex_path}", f"ls {self.codex_path}; printf done",
            f"cat {self.codex_path}.bak", f"/bin/sh -c 'rg target {self.codex_path}'",
            f"./cat {self.codex_path}",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.codex(codex_command_event(command), CODEX_MESSAGE, CODEX_SUCCESS)["reads"], [])

    def test_codex_static_readers_accept_multiple_file_operands(self):
        target = self.codex_path
        other_file = ".agents/skills/write-me/references/editing-guide.md"
        for tool, options in (("cat", "-n --"), ("head", "-n 2"), ("tail", "-n +2"),
                              ("sed", "-n '1,$p'"), ("nl", "-b a")):
            for operands in (f"{target} {other_file}", f"'{other_file}' '{target}'"):
                with self.subTest(tool=tool, operands=operands):
                    command = f"{tool} {options} {operands}"
                    result = self.codex(codex_command_event(command), CODEX_MESSAGE, CODEX_SUCCESS)
                    self.assertEqual(result["reads"], [{"tool": tool, "target": target, "status": "success"}])

    def test_codex_mixed_correct_wrong_failed_and_unresolved_reads(self):
        target = self.codex_path
        good = codex_command_event(f"cat {target}", id="good")
        for events, expected in (
            ([codex_command_event(f"cat {target} /another/write-me/SKILL.md")],
             {("cat", target, "success"), ("cat", "other_path", "failed")}),
            ([codex_command_event(f"cat /another/write-me/SKILL.md {target}", exit_code=1)],
             {("cat", target, "failed"), ("cat", "other_path", "failed")}),
            ([good, codex_command_event(f"cat {target} /no-file", exit_code=1)],
             {("cat", target, "success"), ("cat", target, "failed")}),
            ([good, codex_command_event(f"cat {target} | head -n 2")],
             {("cat", target, "success"), ("shell", "unresolved", "missing")}),
            ([good, codex_command_event(f"cat {target}", "item.started")],
             {("cat", target, "success"), ("cat", target, "missing")}),
            ([good, codex_command_event(f"cat {target}", aggregated_output=None)],
             {("cat", target, "success"), ("cat", target, "missing")}),
        ):
            with self.subTest(expected=expected):
                result = self.codex(*events, CODEX_MESSAGE, CODEX_SUCCESS)
                self.assertEqual({(r["tool"], r["target"], r["status"]) for r in result["reads"]}, expected)

    def test_codex_ambiguous_reads_never_verify_negative_cases(self):
        target = self.codex_path
        for command in (
            f"true || cat {target}", f"/bin/sh -c 'cat {target}; true'",
            f"/bin/sh -c 'cat {target}' script-name",
            "cat SKILL.md", f"cd .agents/skills/write-me && cat SKILL.md", f"printf done\ncat {target}",
            f"cat {target} | head -n 2", f"cat {target} > /dev/null", f"cat < {target}",
            f"cat -A {target}", f"head -n 0 {target}", f"cat {target}*",
            f"cat {target[:-3]}'.md'",
            f"find . -name SKILL.md -exec cat '{{}}' \\;", f"echo {target} | xargs -r cat",
            f"skill={target}; cat \"$skill\"", 'cat "$file"', f'echo "$(cat {target})"',
        ):
            with self.subTest(command=command):
                result = self.codex(codex_command_event(command), CODEX_MESSAGE, CODEX_SUCCESS)
                self.assertEqual(result["reads"], [{"tool": "shell", "target": "unresolved", "status": "missing"}])

    def test_codex_does_not_reuse_interim_messages(self):
        self.assertEqual(self.codex(CODEX_MESSAGE, CODEX_SUCCESS)["output"], "good")
        for events, status in (
            ([CODEX_MESSAGE], "missing"),
            ([CODEX_MESSAGE, {"type": "turn.failed"}], "failed"),
            ([CODEX_MESSAGE, {"type": "error"}, CODEX_SUCCESS], "failed"),
            ([CODEX_MESSAGE, CODEX_SUCCESS, {"type": "error"}], "failed"),
            ([CODEX_MESSAGE, codex_command_event(f"cat {self.codex_path}"), CODEX_SUCCESS], "success"),
            ([CODEX_MESSAGE, {"type": "item.completed", "item": {"type": "reasoning"}}, CODEX_SUCCESS], "success"),
            ([{"type": "item.completed", "item": {**CODEX_MESSAGE["item"], "phase": "commentary"}},
              CODEX_SUCCESS], "success"),
        ):
            with self.subTest(events=events):
                result = self.codex(*events)
                self.assertEqual((result["terminal"], result["output"]), (status, ""))


FAKE_CLI = """#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import time
from pathlib import Path

cli = Path(sys.argv[0]).name
if '--version' in sys.argv:
    print('2.1.333 (Claude Code)' if cli == 'claude' else 'codex-cli 0.172.0')
    sys.exit(0)
prompt = sys.stdin.read()
mode = os.environ.get('WRITE_ME_FAKE_MODE', 'success')
print('SYNTHETIC_STDERR_CANARY', file=sys.stderr, flush=True)
if mode == 'stderr-only':
    sys.exit(17)
if mode == 'flags':
    assert sys.argv[sys.argv.index('--model') + 1] == 'dummy-model'
    if cli == 'claude':
        assert sys.argv[sys.argv.index('--effort') + 1] == 'high'
        assert Path('.claude/skills/write-me/SKILL.md').is_file()
    else:
        assert sys.argv[sys.argv.index('-c') + 1] == 'model_reasoning_effort="high"'
        assert Path('.agents/skills/write-me/SKILL.md').is_file()
answer = '4'
if mode == 'answer-canary':
    answer = '# SYNTHETIC_ANSWER_CANARY\\n2027-02-08 45초 tenant_id'
if mode == 'surrogate':
    answer = '한글 SYNTHETIC_SURROGATE_CANARY\\ud800'
if mode in ('multi-read', 'compound-read'):
    skill = '.agents/skills/write-me/SKILL.md'
    guide = '.agents/skills/write-me/references/editing-guide.md'
    command = f'cat {skill} {guide}' if mode == 'multi-read' else f'cat {skill} | head -n 2'
    read = subprocess.run(['/bin/sh', '-c', command], capture_output=True, text=True, check=True)
    print(json.dumps({'type': 'item.completed', 'item': {
        'type': 'command_execution', 'id': 'item_0', 'command': command,
        'exit_code': read.returncode, 'status': 'completed', 'aggregated_output': read.stdout,
    }}))
if mode in ('positive', 'installed'):
    answer = prompt.strip().splitlines()[-1]
    parent = '.claude' if cli == 'claude' else '.agents'
    path = Path(parent) / 'skills/write-me/SKILL.md'
    if mode == 'installed':
        assert not path.exists()
        path = Path.home() / path
    assert path.is_file()
    if cli == 'claude':
        print(json.dumps({'type': 'assistant', 'message': {'content': [{
            'type': 'tool_use', 'name': 'Read', 'id': 'toolu_01', 'input': {'file_path': str(path)},
        }]}}))
        print(json.dumps({'type': 'user', 'message': {'content': [{
            'type': 'tool_result', 'tool_use_id': 'toolu_01', 'content': 'SYNTHETIC_READ_CANARY',
        }]}}))
    else:
        print(json.dumps({'type': 'item.completed', 'item': {
            'type': 'command_execution', 'id': 'item_0', 'command': 'cat ' + str(path),
            'exit_code': 0, 'status': 'completed', 'aggregated_output': 'SYNTHETIC_READ_CANARY',
        }}))
if cli == 'claude':
    print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': mode == 'terminal', 'result': answer}), flush=True)
else:
    print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': answer}}), flush=True)
    if mode != 'missing':
        print(json.dumps({'type': 'turn.failed' if mode == 'terminal' else 'turn.completed'}), flush=True)
print('SYNTHETIC_STDOUT_TRACE_CANARY', flush=True)
if mode == 'timeout':
    time.sleep(5)
if mode == 'nonzero':
    sys.exit(17)
"""


class RunnerCLITest(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.directory = Path(temp_dir.name)
        self.bin = self.directory / "bin"
        self.bin.mkdir()
        for cli in ("claude", "codex"):
            executable = self.bin / cli
            executable.write_text(FAKE_CLI, encoding="utf-8")
            executable.chmod(0o700)
        (self.directory / "evals").mkdir()
        for name in ("run.py", "check.py", "cases.json"):
            shutil.copy2(Path(__file__).with_name(name), self.directory / "evals" / name)
        shutil.copytree(run.SKILL_DIR, self.directory / "skills" / "write-me")
        self.results = self.directory / "evals" / "results"
        self.home = self.directory / "home"
        self.home.mkdir()
        self.env = {"PATH": str(self.bin) + os.pathsep + os.environ["PATH"], "HOME": str(self.home)}

    def runner(self, *args, mode="success", case_id="arithmetic"):
        command = [sys.executable, "-B", "evals/run.py", "--case", case_id, *args]
        return subprocess.run(command, cwd=self.directory, env={**self.env, "WRITE_ME_FAKE_MODE": mode},
                              capture_output=True, text=True)

    def test_runner_and_scorer_exit_status_and_record_safety(self):
        for mode, exit_code, output, summary in (
            ("success", 0, "4", "PASS 2"), ("stderr-only", 1, "", "FAIL 2"),
            ("nonzero", 1, "", "FAIL 2"), ("terminal", 1, "", "FAIL 2"),
            ("missing", 1, "4", "NOT_RUN 1 · PASS 1"),
        ):
            with self.subTest(mode=mode):
                result = self.runner("--cli", "claude,codex", "--label", mode, mode=mode)
                self.assertEqual(result.returncode, exit_code, result.stderr)
                self.assertIn(summary, result.stdout)
                folder = self.results / mode
                scored = subprocess.run([sys.executable, "-B", "evals/check.py", folder], cwd=self.directory,
                                        capture_output=True, text=True)
                self.assertEqual(scored.returncode, exit_code, scored.stderr)
                self.assertIn(summary, scored.stdout)
                self.assertEqual(len(list(folder.rglob("*.*"))), 3)
                for cli in ("claude", "codex"):
                    record = (folder / cli / "arithmetic-1.json").read_text(encoding="utf-8")
                    self.assertNotIn("CANARY", record + result.stderr + result.stdout)
                    expected = "" if mode == "missing" and cli == "codex" else output
                    self.assertEqual(json.loads(record)["output"], expected)

    def test_verified_project_and_installed_reads_end_to_end(self):
        for parent in (".claude", ".agents"):
            shutil.copytree(run.SKILL_DIR, self.home / parent / "skills" / "write-me")
        for mode, options, prefix in (
            ("positive", (), ""),
            ("installed", ("--claude-skills", "installed", "--codex-skills", "installed"), "~/"),
        ):
            with self.subTest(mode=mode):
                result = self.runner("--cli", "claude,codex", "--label", mode, *options,
                                     mode=mode, case_id="already-natural")
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                for cli, parent in (("claude", ".claude"), ("codex", ".agents")):
                    text = (self.results / mode / cli / "already-natural-1.json").read_text()
                    record = json.loads(text)
                    self.assertIs(record["invoked"], True)
                    self.assertEqual(record["skill_paths"], [f"{prefix}{parent}/skills/write-me/SKILL.md"])
                    self.assertNotIn("CANARY", text)

    def test_provider_output_round_trips_surrogate_and_readable_korean(self):
        for mode, case_id, status, exit_code in (
            ("surrogate", "arithmetic", "FAIL 2", 1),
            ("positive", "already-natural", "PASS 2", 0),
        ):
            with self.subTest(mode=mode):
                result = self.runner("--cli", "claude,codex", "--label", mode, mode=mode, case_id=case_id)
                folder = self.results / mode
                scored = subprocess.run([sys.executable, "-B", "evals/check.py", folder], cwd=self.directory,
                                        capture_output=True, text=True)
                for proc in (result, scored):
                    self.assertEqual(proc.returncode, exit_code, proc.stderr)
                    self.assertIn(status, proc.stdout)
                    self.assertEqual(proc.stderr, "")
                    self.assertNotIn("CANARY", proc.stdout)
                meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
                self.assertTrue(meta["finished_at"])
                self.assertEqual(meta["cli_versions_end"], meta["cli_versions_start"])
                self.assertEqual(list(folder.rglob("*.tmp")), [])
                for cli in ("claude", "codex"):
                    raw = (folder / cli / f"{case_id}-1.json").read_text(encoding="utf-8")
                    expected = ("한글 SYNTHETIC_SURROGATE_CANARY\ud800" if mode == "surrogate"
                                else run.load_cases()[case_id]["prompt"].strip().splitlines()[-1])
                    self.assertEqual(json.loads(raw)["output"], expected)
                    self.assertIn(expected.replace("\ud800", r"\ud800"), raw)

    def test_failed_json_replace_cleans_scoped_temp_file(self):
        path = self.directory / "result.json"
        path.write_text("original", encoding="utf-8")
        with patch.object(Path, "replace", side_effect=OSError), self.assertRaises(OSError):
            run.write_json(path, {"output": "한글"})
        self.assertEqual(path.read_text(encoding="utf-8"), "original")
        self.assertFalse(path.with_suffix(".tmp").exists())

    def test_negative_case_distinguishes_actual_and_unresolved_reads(self):
        for mode, summary, invoked in (("multi-read", "FAIL 1", True), ("compound-read", "NOT_RUN 1", None)):
            with self.subTest(mode=mode):
                proc = self.runner("--cli", "codex", "--label", mode, mode=mode)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn(summary, proc.stdout)
                record = json.loads((self.results / mode / "codex" / "arithmetic-1.json").read_text())
                self.assertIs(record["invoked"], invoked)

    def test_failed_answer_is_saved_but_not_printed(self):
        mode = "answer-canary"
        result = self.runner("--cli", "claude,codex", "--label", mode, mode=mode,
                             case_id="draft-confirmed-vs-proposed")
        self.assertEqual(result.returncode, 1)
        self.assertIn("format:prose (본문 1행)", result.stdout)
        self.assertNotIn("CANARY", result.stdout + result.stderr)
        record = self.results / mode / "codex" / "draft-confirmed-vs-proposed-1.json"
        self.assertIn("SYNTHETIC_ANSWER_CANARY", json.loads(record.read_text())["output"])

    def test_provider_specific_flags_and_manifest(self):
        alternate = self.directory / "alternate"
        shutil.copytree(run.SKILL_DIR, alternate)
        for cli, version in (("claude", "2.1.333"), ("codex", "0.172.0")):
            with self.subTest(cli=cli):
                result = self.runner("--cli", cli, "--label", cli, "--skill-dir", str(alternate),
                                     "--model", "dummy-model", "--effort", "high", mode="flags")
                self.assertEqual(result.returncode, 0, result.stderr)
                meta = json.loads((self.results / cli / "meta.json").read_text())
                self.assertEqual(meta["cli_versions_start"], {cli: version})
                self.assertEqual(meta["cli_versions_end"], {cli: version})
                self.assertEqual(meta["skill_tree_sha256"], run.package_hash(alternate))
                self.assertEqual(meta["model"], {"requested": "dummy-model", "effort": "high"})

    def test_invalid_usage_and_reused_label_return_two(self):
        for args in (
            ("--cli", "vendor"), ("--cli", "claude,"), ("--cli", "claude,claude"),
            ("--case", "unknown"), ("--case", "arithmetic"), ("--runs", "0"), ("--jobs", "0"),
            ("--label", "../escape"), ("--label", ""), ("--skill-dir", "missing-skill"),
            ("--cli", "claude,codex", "--model", "dummy-model"),
        ):
            with self.subTest(args=args):
                result = self.runner(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(self.results.exists())
        self.assertEqual(self.runner("--label", "fresh").returncode, 0)
        original = (self.results / "fresh" / "meta.json").read_bytes()
        self.assertEqual(self.runner("--label", "fresh", mode="nonzero").returncode, 2)
        self.assertEqual((self.results / "fresh" / "meta.json").read_bytes(), original)

    def test_timeout_discards_prior_response_even_after_terminal(self):
        env = {**self.env, "WRITE_ME_FAKE_MODE": "timeout"}
        with patch.dict(os.environ, env, clear=True), patch.object(run, "TIMEOUT_SECONDS", 1):
            run.run_once("codex", run.load_cases()["arithmetic"], 1, self.directory, "project",
                         run.SKILL_DIR, None, None, None)
        record = json.loads((self.directory / "codex" / "arithmetic-1.json").read_text())
        self.assertTrue(record["execution"]["timed_out"])
        self.assertEqual(record["execution"]["terminal"], "success")
        self.assertEqual(record["output"], "")
        self.assertIsNone(record["invoked"])


if __name__ == "__main__":
    unittest.main()
