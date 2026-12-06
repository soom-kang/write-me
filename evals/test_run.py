"""Exercise both CLI event streams and runner subprocesses without model calls."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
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

    def test_claude_slash_proof_is_bound_to_command_session_project_and_body(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": temp}):
            cwd = Path(temp).resolve() / "project"
            skill = cwd / self.claude_path
            skill.parent.mkdir(parents=True)
            skill.write_text("---\nname: write-me\n---\n\n# Synthetic\n")
            sid, command_id, prompt_id = (str(uuid.uuid4()) for _ in range(3))
            folder = Path(temp) / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd))
            folder.mkdir(parents=True)
            transcript = folder / f"{sid}.jsonl"
            prompt = "/write-me 합성 요청"
            header = ("<command-message>write-me</command-message>\n<command-name>/write-me</command-name>\n"
                      "<command-args>합성 요청</command-args>")
            command = {"type": "user", "sessionId": sid, "cwd": str(cwd), "isSidechain": False,
                       "uuid": command_id, "parentUuid": None, "promptId": prompt_id,
                       "message": {"role": "user", "content": header}}
            text = f"Base directory for this skill: {skill.parent}\n\n# Synthetic\n\n\nARGUMENTS: 합성 요청"
            payload = {"role": "user", "content": [{"type": "text", "text": text}]}
            meta = {**command, "uuid": str(uuid.uuid4()), "isMeta": True,
                    "parentUuid": command_id, "message": payload}
            def inspect(*rows):
                transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
                return run.claude_slash_context(sid, prompt, cwd, skill)

            self.assertEqual(inspect(command, meta), {"tool": "slash_context", "status": "success",
                             "target": self.claude_path, "package_sha256": run.package_hash(skill.parent)})
            for rows in (
                [command], [meta], [{"type": "system", "skills": ["write-me"]}, command],
                [{**command, "message": {"role": "user", "content": text}}, meta],
                [{**command, "message": {"role": "user", "content": header + "other"}}, meta],
                [command, {**meta, "isMeta": False}], [command, {**meta, "isSidechain": True}],
                [command, {**meta, "cwd": "/other"}], [command, {**meta, "sessionId": str(uuid.uuid4())}],
                [command, {**meta, "parentUuid": prompt_id}], [command, {**meta, "promptId": command_id}],
                [command, {**meta, "type": "assistant", "message": {**payload, "role": "assistant"}}, meta],
            ):
                self.assertEqual(inspect(*rows)["status"], "missing")
            for wrong in (text.replace("# Synthetic", "# Other"), text.replace(str(skill.parent), "/other"),
                          text.replace("합성 요청", "other args")):
                self.assertEqual(inspect(command, {**meta, "message": {
                    **payload, "content": [{"type": "text", "text": wrong}]}})["status"], "failed")
            transcript.rename(folder / "other-session.jsonl")
            self.assertEqual(run.claude_slash_context(sid, prompt, cwd, skill)["status"], "missing")
            transcript.symlink_to(folder / "other-session.jsonl")
            self.assertEqual(run.claude_slash_context(sid, prompt, cwd, skill)["status"], "missing")

    def test_claude_native_session_id_needs_a_matching_terminal_event(self):
        sid = str(uuid.uuid4())
        init = {"type": "system", "subtype": "init", "session_id": sid}
        for candidate, expected in ((sid, sid), (str(uuid.uuid4()), None), (None, None)):
            self.assertEqual(self.claude(init, {**CLAUDE_SUCCESS, "session_id": candidate})["session_id"], expected)
        # A conflicting provider event after a successful terminal still invalidates the stream.
        conflict = {**init, "session_id": str(uuid.uuid4())}
        result = self.claude(init, {**CLAUDE_SUCCESS, "session_id": sid}, conflict)
        self.assertEqual((result["terminal"], result["output"]), ("mixed_session", ""))

    def test_mixed_claude_session_discards_tool_and_terminal_evidence(self):
        a, b = str(uuid.uuid4()), str(uuid.uuid4())
        for tool, payload in (("Skill", {"skill": "write-me"}), ("Read", {"file_path": self.claude_path})):
            for ids, ok in (((a, a, a), True), ((None, a, a), True), ((a, None, a), True),
                            ((None, None, None), True), ((a, a, b), False), ((a, b, a), False)):
                events = [claude_tool(tool, payload), claude_result(), CLAUDE_SUCCESS.copy()]
                for event, sid in zip(events, ids):
                    if sid:
                        event["session_id"] = sid
                result = self.claude(*events)
                with self.subTest(tool=tool, ids=ids):
                    if ok:
                        self.assertEqual((result["terminal"], result["reads"][0]["status"]), ("success", "success"))
                    else:
                        self.assertEqual((result["terminal"], result["output"], result["reads"]), ("mixed_session", "", []))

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

    def test_codex_multifile_reads_distinguish_whole_files_from_ranges(self):
        target = self.codex_path
        other_file = ".agents/skills/write-me/references/editing-guide.md"
        for tool, options in (("cat", "-n --"), ("head", "-n 2"), ("tail", "-n +2"),
                              ("sed", "-n '1,$p'"), ("nl", "-b a")):
            for operands in (f"{target} {other_file}", f"'{other_file}' '{target}'"):
                with self.subTest(tool=tool, operands=operands):
                    command = f"{tool} {options} {operands}"
                    result = self.codex(codex_command_event(command), CODEX_MESSAGE, CODEX_SUCCESS)
                    ranged = tool in ("head", "tail")
                    self.assertEqual(result["reads"], [{"tool": "multifile_range" if ranged else tool,
                                                        "target": target, "status": "missing" if ranged else "success"}])

    def test_codex_sed_accepts_a_quoted_script_of_print_ranges(self):
        target = self.codex_path
        command = f"/bin/zsh -lc \"sed -n '64,82p;125,140p' {target}\""
        started = codex_command_event(command, "item.started", exit_code=None, status="in_progress")
        result = self.codex(started, codex_command_event(command), CODEX_MESSAGE, CODEX_SUCCESS)
        self.assertEqual(result["reads"], [{"tool": "sed", "target": target, "status": "success"}])

        for unsafe_script in (f"sed -n '1,2p;e printf unsafe' {target}",
                              f"sed -n '1,2p;3w output' {target}",
                              f"sed -n '1,2p;3,4p' {target} | head -n 1"):
            with self.subTest(command=unsafe_script):
                result = self.codex(codex_command_event(unsafe_script), CODEX_MESSAGE, CODEX_SUCCESS)
                self.assertEqual(result["reads"], [{"tool": "shell", "target": "unresolved", "status": "missing"}])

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
import uuid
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
requested = sys.argv[sys.argv.index('--session-id') + 1] if '--session-id' in sys.argv else None
if cli == 'codex':
    assert '--ephemeral' not in sys.argv
    thread, turn = str(uuid.uuid4()), str(uuid.uuid4())
    print(json.dumps({'type': 'thread.started', 'thread_id': thread}))
    def message(role, text, kind='input_text'):
        return {'type': 'response_item', 'payload': {'type': 'message', 'role': role,
                'content': [{'type': kind, 'text': text}]}}
    rows = [
        {'type': 'session_meta', 'payload': {'id': thread, 'cwd': str(Path.cwd())}},
        {'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': turn}},
        message('user', prompt),
    ]
    if mode in ('injected', 'other-path', 'wrong-body', 'assistant-echo'):
        path = Path.cwd() / '.agents/skills/write-me/SKILL.md'
        if not path.exists():
            path = Path.home() / '.agents/skills/write-me/SKILL.md'
        body = path.read_text() if mode != 'wrong-body' else 'SYNTHETIC_BODY_CANARY'
        if mode == 'other-path':
            path = Path('/other/write-me/SKILL.md')
        block = f'<skill>\\n<name>write-me</name>\\n<path>{path}</path>\\n{body}\\n</skill>'
        rows.append(message('assistant' if mode == 'assistant-echo' else 'user', block))
    rows.append(message('assistant', 'done', 'output_text'))
    rows.append({'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': turn}})
    if mode == 'wrong-session':
        rows[0]['payload']['id'] = str(uuid.uuid4())
    if mode == 'wrong-cwd':
        rows[0]['payload']['cwd'] = '/other'
    if mode == 'truncated':
        rows.pop()
    if mode != 'no-rollout':
        folder = Path.home() / '.codex/sessions/2026/01/01'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f'rollout-test-{thread}.jsonl').write_text(''.join(json.dumps(x) + '\\n' for x in rows))
    if prompt.startswith('$write-me '):
        answer = prompt.strip().splitlines()[-1]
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
if mode.startswith('range-'):
    answer = prompt.strip().splitlines()[-1]
    base = Path('.agents/skills/write-me')
    if not base.exists():
        base = Path.home() / base
    skill, guide = base / 'SKILL.md', base / 'references/editing-guide.md'
    # sed counts across files. The first selected line comes entirely from the guide.
    line = len(skill.read_text().splitlines()) + 1
    command = f"sed -n '{line}p' '{skill}' '{guide}'"
    assert not subprocess.check_output(['sed', '-n', f'{line}p', skill])
    commands = [command] if mode != 'range-direct' else []
    if mode != 'range-only-guide':
        commands.append(f"sed -n '1,2p' '{skill}'")
    for index, cmd in enumerate(commands):
        content = subprocess.check_output(['/bin/sh', '-c', cmd], text=True)
        assert content.strip()
        print(json.dumps({'type': 'item.completed', 'item': {'type': 'command_execution',
              'id': f'item_{index}', 'command': cmd, 'exit_code': 0, 'status': 'completed', 'aggregated_output': content}}))
if mode.startswith('session-'):
    answer = prompt.strip().splitlines()[-1]
    sid = str(uuid.uuid4())
    print(json.dumps({'type': 'assistant', 'session_id': sid, 'message': {'content': [
        {'type': 'tool_use', 'name': 'Skill', 'id': 'use', 'input': {'skill': 'write-me'}}]}}))
    print(json.dumps({'type': 'user', 'session_id': sid, 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': 'use', 'content': 'done'}]}}))
if mode.startswith('binding-'):
    assert requested and prompt.startswith('/write-me ')
    answer = prompt.strip().splitlines()[-1]
    _, binding, tool = mode.split('-')
    other = str(uuid.uuid4())
    tool_session = other if binding in ('wrong', 'mixed') else requested
    if binding == 'malformed':
        tool_session = 'SYNTHETIC_ID_CANARY'
    fields = {} if binding == 'missing' else {'session_id': tool_session}
    path = Path('.claude/skills/write-me/SKILL.md')
    payload = {'skill': 'write-me'} if tool == 'Skill' else {'file_path': str(path)}
    content = 'done' if tool == 'Skill' else path.read_text()
    print(json.dumps({'type': 'assistant', **fields, 'message': {'content': [
        {'type': 'tool_use', 'name': tool, 'id': 'use', 'input': payload}]}}))
    print(json.dumps({'type': 'user', **fields, 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': 'use', 'content': content}]}}))
if mode in ('positive', 'installed', 'spacing-correction'):
    answer = prompt.strip().splitlines()[-1]
    if mode == 'spacing-correction':
        answer = answer.replace('시작 합니다', '시작합니다')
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
    terminal_session = requested
    if mode.startswith('session-'):
        terminal_session = sid if mode == 'session-agrees' else str(uuid.uuid4())
    if mode.startswith('binding-'):
        terminal_session = {'missing': None, 'sparse': None, 'wrong': other}.get(binding, requested)
    print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': mode == 'terminal', 'result': answer,
                      **({'session_id': terminal_session} if terminal_session else {})}), flush=True)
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
                self.assertEqual(len(list(folder.rglob("*.*"))), 4)
                for cli in ("claude", "codex"):
                    record = (folder / cli / "arithmetic-1.json").read_text(encoding="utf-8")
                    self.assertNotIn("CANARY", record + result.stderr + result.stdout)
                    expected = "" if mode == "missing" and cli == "codex" else output
                    self.assertEqual(json.loads(record)["output"], expected)

    def test_snapshot_replay_survives_live_edits_and_checks_override_inputs(self):
        local_cases = self.directory / "evals/cases.json"
        original = local_cases.read_bytes() + b"\n"
        local_cases.write_bytes(original)
        proc = self.runner("--cli", "claude", "--label", "frozen")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        folder = self.results / "frozen"
        meta = json.loads((folder / "meta.json").read_text())
        snapshot = folder / meta["cases_snapshot"]
        self.assertEqual(snapshot.read_bytes(), original)
        self.assertEqual(run.sha256(snapshot), meta["source_sha256"]["cases.json"])

        def replay(*args):
            return subprocess.run([sys.executable, "-B", "evals/check.py", folder, *args],
                                  cwd=self.directory, capture_output=True, text=True)

        data = json.loads(original)
        case = next(c for c in data["cases"] if c["id"] == "arithmetic")
        case["expect"]["forbid"] = ["4"]
        local_cases.write_text(json.dumps(data))
        saved = replay()
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertIn("criteria=original source=snapshot snapshot=verified", saved.stdout)
        self.assertIn("checker=match", saved.stdout)
        for arg in ("live", str(local_cases)):
            revised = replay("--cases", arg)
            self.assertEqual(revised.returncode, 1, revised.stderr)
            self.assertIn("criteria=reanalysis", revised.stdout)
            self.assertIn("inputs=verified", revised.stdout)
        for field, value in (("prompt", "SYNTHETIC_INPUT_CANARY"), ("tags", ["explicit"])):
            previous = case[field]
            case[field] = value
            local_cases.write_text(json.dumps(data))
            result = replay("--cases", "live")
            self.assertEqual(result.returncode, 2)
            self.assertIn("input mismatch", result.stderr)
            self.assertNotIn("CANARY", result.stderr)
            case[field] = previous
        self.assertEqual(snapshot.read_bytes(), original)
        self.assertEqual(json.loads((folder / "meta.json").read_text()), meta)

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

    def test_attribution_in_project_and_installed_cli_runs(self):
        for parent in (".claude", ".agents"):
            shutil.copytree(run.SKILL_DIR, self.home / parent / "skills/write-me")
        for source in ("project", "installed"):
            for cli, mode, verdict in (
                ("codex", "range-only-guide", "NOT_RUN"), ("codex", "range-direct", "PASS"),
                ("codex", "range-then-direct", "PASS"), ("claude", "session-agrees", "PASS"),
                ("claude", "session-conflicts", "NOT_RUN"),
            ):
                label = f"{mode}-{source}"
                result = self.runner("--cli", cli, f"--{cli}-skills", source, "--label", label,
                                     mode=mode, case_id="already-natural")
                scored = subprocess.run([sys.executable, "-B", "evals/check.py", self.results / label],
                                        capture_output=True, text=True)
                for proc in (result, scored):
                    with self.subTest(label=label, verdict=verdict):
                        self.assertEqual(proc.returncode, int(verdict != "PASS"), proc.stderr + proc.stdout)
                        self.assertIn(verdict + " 1", proc.stdout)

    def test_explicit_claude_project_binds_tool_success_to_requested_session(self):
        case = "explicit-already-natural-meeting"
        for tool in ("Skill", "Read"):
            for mode, terminal, observed in (
                ("same", "success", 1), ("sparse", "success", 1),
                ("wrong", "session_mismatch", 1), ("mixed", "session_mismatch", 2),
                ("missing", "session_unverified", 0), ("malformed", "session_unverified", 1),
            ):
                label = f"binding-{mode}-{tool}"
                with self.subTest(label=label):
                    runner = self.runner("--cli", "claude", "--label", label, mode=label, case_id=case)
                    folder = self.results / label
                    checker = subprocess.run([sys.executable, "-B", "evals/check.py", folder], cwd=self.directory,
                                             capture_output=True, text=True)
                    success = terminal == "success"
                    for proc in (runner, checker):
                        self.assertEqual(proc.returncode, int(not success), proc.stderr + proc.stdout)
                        self.assertIn("PASS 1" if success else "NOT_RUN 1", proc.stdout)
                    row_path = folder / "claude" / f"{case}-1.json"
                    raw = row_path.read_text()
                    self.assertNotIn("SYNTHETIC_ID_CANARY", raw)
                    record = json.loads(raw)
                    execution = record["execution"]
                    self.assertEqual((execution["returncode"], execution["terminal"]), (0, terminal))
                    binding = execution["session_binding"]
                    self.assertEqual(len(binding["observed"]), observed)
                    self.assertEqual(binding["requested"] in binding["observed"], mode not in ("wrong", "missing"))
                    self.assertIs(binding["invalid_observed"], mode == "malformed")
                    self.assertIs(record["invoked"], True if success else None)
                    if success:
                        self.assertEqual([read["tool"] for read in record["reads"]], [tool, "slash_context"])
                    else:
                        self.assertEqual((record["output"], record["reads"], record["skill_paths"]), ("", [], []))
                    if mode == "wrong" and tool == "Read":
                        path = ".claude/skills/write-me/SKILL.md"
                        record.update(invoked=True, output=run.load_cases()[case]["expect"]["original"],
                                      skill_paths=[path], reads=[
                                          {"tool": "Read", "target": path, "status": "success"},
                                          {"tool": "slash_context", "target": path, "status": "missing"},
                                      ])
                        execution["terminal"] = "success"
                        row_path.write_text(json.dumps(record))
                        forged = subprocess.run([sys.executable, "-B", "evals/check.py", folder],
                                                cwd=self.directory, capture_output=True, text=True)
                        self.assertEqual(forged.returncode, 1, forged.stderr + forged.stdout)
                        self.assertIn("요청한 CLI 세션과 관측한 세션 ID 불일치", forged.stdout)

    def test_explicit_claude_installed_does_not_require_stream_ids(self):
        shutil.copytree(run.SKILL_DIR, self.home / ".claude/skills/write-me")
        case = "explicit-already-natural-meeting"
        runner = self.runner("--cli", "claude", "--claude-skills", "installed", "--label", "installed-explicit",
                             mode="installed", case_id=case)
        self.assertEqual(runner.returncode, 0, runner.stderr + runner.stdout)
        record = json.loads((self.results / "installed-explicit" / "claude" / f"{case}-1.json").read_text())
        self.assertIsNone(record["session_id"])
        self.assertNotIn("session_binding", record["execution"])
        self.assertIs(record["invoked"], True)

    def test_native_skill_context_and_negative_controls(self):
        shutil.copytree(run.SKILL_DIR, self.home / ".agents/skills/write-me")
        for mode, source, explicit, status, invoked, verdict in (
            ("injected", "installed", True, "success", True, "PASS"),
            ("injected", "project", True, "success", True, "PASS"),
            ("success", "project", True, "absent", False, "FAIL"),
            ("success", "project", False, "absent", False, "PASS"),
            ("injected", "project", False, "success", True, "FAIL"),
            ("assistant-echo", "project", True, "absent", False, "FAIL"),
            ("other-path", "project", True, "failed", None, "FAIL"),
            ("wrong-body", "project", True, "failed", None, "FAIL"),
            ("no-rollout", "project", False, "missing", None, "NOT_RUN"),
            ("wrong-session", "project", False, "missing", None, "NOT_RUN"),
            ("wrong-cwd", "project", False, "missing", None, "NOT_RUN"),
            ("truncated", "project", False, "missing", None, "NOT_RUN"),
        ):
            case = "explicit-already-natural" if explicit else "arithmetic"
            label = f"{mode}-{source}-{case}"
            with self.subTest(label=label):
                result = self.runner("--cli", "codex", "--codex-skills", source, "--label", label,
                                     mode=mode, case_id=case)
                self.assertEqual(result.returncode, int(verdict != "PASS"), result.stdout + result.stderr)
                self.assertIn(f"{verdict} 1", result.stdout)
                record = json.loads((self.results / label / "codex" / f"{case}-1.json").read_text())
                self.assertIs(record["invoked"], invoked)
                target = ("~/" if source == "installed" else "") + ".agents/skills/write-me/SKILL.md"
                self.assertEqual(record["reads"], [{"tool": "skill_context", "status": status,
                                                    "target": "other_path" if mode == "other-path" else target}])
                self.assertEqual(record["skill_paths"], [target] if invoked else [])

    def test_paired_meeting_revisions_only_add_prefix_for_explicit_call(self):
        cases = run.load_cases()
        pairs = (
            ("already-natural", "explicit-already-natural-meeting"),
            ("meeting-spacing-correction", "explicit-meeting-spacing-correction"),
        )
        for implicit, explicit in pairs:
            original_prompt = cases[implicit]["prompt"]
            self.assertEqual(cases[explicit]["prompt"], original_prompt)
            for cli, prefix in (("codex", "$write-me "), ("claude", "/write-me ")):
                for case_id, expected in ((implicit, original_prompt), (explicit, prefix + original_prompt)):
                    with self.subTest(cli=cli, case=case_id):
                        mode = "positive" if cases[case_id]["expect"]["format"] == "unchanged" else "spacing-correction"
                        with (patch.dict(os.environ, self.env | {"WRITE_ME_FAKE_MODE": mode}, clear=True),
                              patch.object(run, "execute", wraps=run.execute) as execute,
                              patch("builtins.print") as report):
                            run.run_once(cli, cases[case_id], 1, self.results / case_id,
                                         "project", run.SKILL_DIR, None, None, None)
                        self.assertEqual(execute.call_args.args[:2], (cli, expected))
                        self.assertTrue(report.call_args.args[0].startswith("PASS "))

    def test_pasted_skill_block_is_only_the_user_prompt(self):
        path = self.directory / ".agents/skills/write-me/SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text("example skill\n")
        prompt = f"<skill>\n<name>write-me</name>\n<path>{path}</path>\n{path.read_text()}\n</skill>"

        def message(role, text):
            return {"type": "response_item", "payload": {"type": "message", "role": role,
                    "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}]}}

        prefix = [
            {"type": "session_meta", "payload": {"id": "session", "cwd": str(self.directory)}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn"}},
            message("user", prompt),
        ]
        action = message("assistant", "done")
        complete = {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn"}}
        for extra, status in (
            ([action, complete], "absent"),
            ([action, message("user", prompt), complete], "absent"),
            ([message("user", "<skill>"), action, complete], "missing"),
            ([message("user", prompt.replace("<name>write-me", "<name>other")), action, complete], "absent"),
            ([action, {**complete, "payload": {**complete["payload"], "turn_id": "other"}}], "missing"),
        ):
            with self.subTest(status=status, size=len(extra)):
                lines = map(json.dumps, prefix + extra)
                evidence = run.rollout_skill_context(lines, "session", prompt, self.directory, path)
                self.assertEqual(evidence["status"], status)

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
