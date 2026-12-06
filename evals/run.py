"""Claude Code·Codex CLI로 cases.json의 사례를 실행하고 결정적으로 판정합니다.

사용 예:
    python3 evals/run.py --cli claude --runs 3
    python3 evals/run.py --cli claude,codex --case notice-bookclub --case arithmetic

- 각 회차는 빈 임시 디렉터리와 새 세션에서 실행합니다. 입력은 stdin으로만 전달합니다.
- Claude Code는 기본으로 이 저장소의 `skills/write-me`를 임시 프로젝트 Skill로 복사하고
  `--setting-sources project`로 실행합니다. 사용자 설치본을 쓰려면 `--claude-skills installed`.
- Codex도 기본으로 같은 Skill을 임시 git 저장소의 `.agents/skills`에 복사합니다.
  사용자 설치본을 쓰려면 `--codex-skills installed`(저장소와 hash가 다르면 경고).
- 각 결과에 확인된 읽기와 프로세스·종료 이벤트 상태를 남깁니다.
- 결과는 `evals/results/<label>/<cli>/<case>-<run>.json`에 저장합니다(gitignore 대상).
"""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from check import (  # noqa: E402
    CASES_PATH, CASES_SNAPSHOT, CHECKER_SHA256, CLIS, CODEX_READ_TOOLS, SAFE_NAME, SCHEMA, SESSION_ID, exit_status,
    claude_binding_error, claude_slash_arguments, invocation_from_reads, load_cases, overall, parse_cases,
    print_summary, rescore, score_record,
)

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "skills" / "write-me"
RESULTS_DIR = Path(__file__).resolve().parent / "results"
CODEX_SKILL_DIRS = [Path.home() / ".agents/skills/write-me", Path.home() / ".codex/skills/write-me"]
CLAUDE_SKILL_DIR = Path.home() / ".claude/skills/write-me"
TIMEOUT_SECONDS = 600
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")
VERSION = re.compile(r"(?:codex-cli )?(\d+\.\d+\.\d+(?:[-+.][A-Za-z0-9.-]+)?)(?: \(Claude Code\))?")


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def skill_version(skill_dir):
    for line in (skill_dir / "SKILL.md").read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("version:"):
            return line.split(":", 1)[1].strip().strip('"')
    return "unknown"


def claude_command(skill_source, model=None, effort=None, *, session=None):
    command = [
        "claude", "-p", "--tools", "Skill,Read", "--allowedTools", "Skill,Read",
        "--permission-prompts", "none",
        "--output-format", "stream-json", "--verbose",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--settings", '{"disableAllHooks":true}', "--no-chrome",
    ]
    command += ["--session-id", session] if session else ["--no-session-persistence"]
    if skill_source == "project":
        command += ["--setting-sources", "project"]
    else:
        command += ["--add-dir", str(Path.home() / ".claude/skills")]
    if model:
        command += ["--model", model]
    if effort:
        command += ["--effort", effort]
    return command


def codex_command(cwd, model=None, effort=None):
    # Native skill inputs appear in the persisted rollout, outside the exec JSON stream.
    command = [
        "codex", "--no-daemon", "exec", "--sandbox", "read-only",
        "--skip-git-repo-check", "--json", "--color", "never", "-C", str(cwd),
    ]
    if model:
        command += ["--model", model]
    if effort:
        command += ["-c", f'model_reasoning_effort="{effort}"']
    return command + ["-"]


def events(stdout):
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield event


def skill_target(value, cwd, expected):
    if not isinstance(value, str) or "\0" in value:
        return None
    path = Path(value)
    if path.name != "SKILL.md" or path.parent.name != "write-me":
        return None
    if value.startswith("~/"):
        path = Path.home() / value[2:]
    try:
        if (cwd / path).resolve() == expected.resolve():
            if expected.is_relative_to(cwd):
                return expected.relative_to(cwd).as_posix()
            return "~/" + expected.relative_to(Path.home()).as_posix()
    except (OSError, RuntimeError):
        pass
    return "other_path"


def identifier(value, pattern):
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def parsed_result(terminal, output, reads, session_id, models=()):
    return {
        "terminal": terminal,
        "output": output if terminal == "success" and isinstance(output, str) else "",
        "reads": list(reads),
        "session_id": identifier(session_id, SESSION_ID),
        "observed_models": sorted(set(models)),
    }


def parse_claude(stdout, cwd, expected, *, requested_session=None):
    reads, models = {}, set()
    terminal, output, session_id = "missing", "", None
    sessions = set()
    invalid_observed = False
    for event in events(stdout):
        kind = event.get("type")
        stream_session = event.get("session_id")
        if requested_session is not None and stream_session not in (None, ""):
            valid = identifier(stream_session, SESSION_ID)
            if valid:
                sessions.add(valid.lower())
            else:
                invalid_observed = True
        elif isinstance(stream_session, str) and stream_session:
            sessions.add(stream_session)
        if kind == "result":
            session_id = identifier(stream_session, SESSION_ID)
            success = event.get("subtype") == "success" and event.get("is_error", False) is False
            terminal = "success" if terminal == "missing" and success else "failed"
            output = event.get("result")
            continue
        if terminal != "missing":
            continue
        message = event.get("message")
        if kind == "system" and event.get("subtype") == "init":
            model = identifier(event.get("model"), MODEL_NAME)
            if model:
                models.add(model)
        if kind not in ("assistant", "user") or not isinstance(message, dict):
            continue
        model = identifier(message.get("model"), MODEL_NAME)
        if kind == "assistant" and model:
            models.add(model)
        blocks = message.get("content")
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if kind == "assistant" and block.get("type") == "tool_use":
                payload = block.get("input")
                if not isinstance(payload, dict):
                    continue
                tool, tool_id = block.get("name"), block.get("id")
                target = None
                if tool == "Skill" and payload.get("skill") == "write-me":
                    target = "write-me"
                elif tool == "Read":
                    target = skill_target(payload.get("file_path"), cwd, expected)
                if target is not None:
                    # Missing IDs cannot match any result, even if another tool succeeded.
                    key = tool_id if isinstance(tool_id, str) and tool_id else object()
                    status = "failed" if target == "other_path" or key in reads else "missing"
                    reads[key] = {"tool": tool, "target": target, "status": status}
            elif kind == "user" and block.get("type") == "tool_result":
                tool_id = block.get("tool_use_id")
                if isinstance(tool_id, str) and tool_id in reads:
                    read = reads[tool_id]
                    ok = read["status"] == "missing" and block.get("is_error", False) is False
                    read["status"] = "success" if ok else "failed"
    if requested_session is not None:
        session_id = session_id.lower() if session_id else None
        binding = {"requested": requested_session, "observed": sorted(sessions), "invalid_observed": invalid_observed}
        error = claude_binding_error(binding, session_id)
        if error:
            terminal = error
            reads, models = {}, set()
        return {**parsed_result(terminal, output, reads.values(), session_id, models), "session_binding": binding}
    if len(sessions) > 1:
        return parsed_result("mixed_session", "", [], None)
    return parsed_result(terminal, output, reads.values(), session_id, models)


SED_PRINT_RANGE = r"[0-9]+(?:,(?:[0-9]+|\$))?p"
READ_OPTIONS = {
    "cat": r"(?:-[bensTuv]+ )*(?:-- )?",
    "head": r"(?:(?:-n ?[1-9][0-9]*|-[1-9][0-9]*) )?(?:-- )?",
    "tail": r"(?:(?:-n ?[+]?[1-9][0-9]*|-[1-9][0-9]*) )?(?:-- )?",
    "sed": rf"-n (?:-e )?{SED_PRINT_RANGE}(?:;{SED_PRINT_RANGE})* ",
    "nl": r"(?:-b ?[atn] )?(?:-- )?",
}
SHELLS = ("sh", "bash", "zsh", "/bin/sh", "/bin/bash", "/bin/zsh")
STATIC_WORD = r"""[A-Za-z0-9_./~+:,@%=-]+|'[^'\r\n]*'""" + r'|"[^"$`\\\r\n]*"'
STATIC_COMMAND = re.compile(rf"(?:{STATIC_WORD})(?:[ \t]+(?:{STATIC_WORD}))*")
READER_START = re.compile(
    r"(?:^|[;&|(\n]|\s-l?c\s+['\"]|"
    r"(?:^|\s)(?:command|exec|env|xargs|time|if|while|until|then|else|do|-exec|!)\s+)"
    r"(?:-[\w-]+[ \t]+)*"
    rf"[ \t]*(?:(?:/usr)?/bin/)?(?:{'|'.join(CODEX_READ_TOOLS)}|awk|bat|less|more)(?=\s|$)"
)
ENTRYPOINT_NAME = re.compile(r"(?<![\w.-])SKILL\.md(?![\w.-])")
DYNAMIC_OPERAND = re.compile(r"[$`*?\[\\]")
UNRESOLVED_READ = (("shell", "unresolved"),)


def static_file_reads(command, cwd, expected):
    """Return targets for a supported direct reader or None for other syntax."""
    if not STATIC_COMMAND.fullmatch(command):
        return None
    words = re.findall(STATIC_WORD, command)
    args = shlex.split(command)
    tool = Path(args[0]).name
    if tool not in READ_OPTIONS or args[0] not in (tool, f"/bin/{tool}", f"/usr/bin/{tool}"):
        return None
    for index in range(1, len(args)):
        options = args[1:index]
        if any(re.search(r"\s", arg) for arg in options):
            break
        if not re.fullmatch(READ_OPTIONS[tool], "".join(arg + " " for arg in options)):
            continue
        operands = args[index:]
        if any(not arg or arg.startswith("-") for arg in operands):
            continue
        paths = [
            "./" + arg if arg.startswith("~/") and word[0] in ("'", '"') else arg
            for arg, word in zip(operands, words[index:])
        ]
        # sed counts lines across files; head/tail may return only headers or
        # another file's lines. A successful aggregate cannot certify a range.
        ranged = (len(paths) > 1 and tool in ("head", "tail", "sed")
                  and not (tool == "sed" and options[-1] == "1,$p"))
        targets = []
        for path in paths:
            target = skill_target(path, cwd, expected)
            if target is not None:
                reader = "multifile_range" if ranged and target != "other_path" else tool
                targets.append((reader, target))
        if any(Path(path) == Path("SKILL.md") for path in paths):
            # The item does not identify a command-specific working directory.
            targets.extend(UNRESOLVED_READ)
        return tuple(dict.fromkeys(targets))
    return None


def read_command(command, cwd, expected):
    if not isinstance(command, str) or not command.strip():
        return UNRESOLVED_READ
    command = command.strip()
    if command.split(maxsplit=1)[0] in SHELLS:
        try:
            wrapper = shlex.split(command)
        except ValueError:
            return UNRESOLVED_READ
        if len(wrapper) >= 3 and wrapper[1] in ("-c", "-lc"):
            script = wrapper[2].strip()
            command = script if len(wrapper) == 3 else f"{script}\n{command}"
    if command:
        targets = static_file_reads(command, cwd, expected)
        if targets is not None:
            return targets
    # A compound exit code cannot verify its constituent reads. Keep only a
    # fixed marker for a plausible read. Path mentions alone carry no evidence.
    readers = list(READER_START.finditer(command))
    mention = ENTRYPOINT_NAME.search(command.replace("'", "").replace('"', ""))
    if mention and (readers or re.search(r"(?<!<)<(?!<)", command)):
        return UNRESOLVED_READ
    if any(DYNAMIC_OPERAND.search(command[match.end():].partition("\n")[0]) for match in readers):
        return UNRESOLVED_READ
    return ()


def parse_codex(stdout, cwd, expected):
    reads = {}
    terminal, output, session_id = "missing", "", None
    for event in events(stdout):
        kind = event.get("type")
        if kind == "thread.started":
            session_id = identifier(event.get("thread_id"), SESSION_ID)
        if kind in ("turn.completed", "turn.failed", "error"):
            terminal = "success" if terminal == "missing" and kind == "turn.completed" else "failed"
            continue
        if terminal != "missing" or kind not in ("item.started", "item.completed"):
            continue
        item = event.get("item")
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "agent_message" and kind == "item.completed":
            output = item.get("text") if item.get("phase") in (None, "final_answer") else ""
        else:
            # A message followed by another action may only be an interim update.
            output = ""
        if item_type != "command_execution":
            continue
        command = item.get("command")
        targets = read_command(command, cwd, expected)
        item_id = item.get("id")
        key = item_id if isinstance(item_id, str) and item_id else object()
        previous = reads.get(key)
        if not targets and previous is None:
            continue
        signature = None
        if isinstance(command, str):
            signature = hashlib.sha256(command.encode("utf-8", "surrogatepass")).digest()
        status = "missing"
        if kind == "item.completed" and isinstance(key, str):
            code = item.get("exit_code")
            state = item.get("status", "completed")
            content = item.get("aggregated_output")
            if state == "failed" or (type(code) is int and code != 0):
                status = "failed"
            elif type(code) is int and state == "completed" and isinstance(content, str) and content.strip():
                status = "success"
        if previous and (kind != "item.completed" or previous != (signature, targets, "missing")):
            targets = tuple(dict.fromkeys((*previous[1], *targets)))
            status = "failed"
        reads[key] = (signature, targets, status)
    evidence = {
        (tool, target, "missing" if target == "unresolved" or (tool == "multifile_range" and status == "success")
         else "failed" if target == "other_path" else status)
        for _, targets, status in reads.values() for tool, target in targets
    }
    return parsed_result(terminal, output, (
        {"tool": tool, "target": target, "status": status} for tool, target, status in sorted(evidence)
    ), session_id)


def rollout_skill_context(lines, session, prompt, cwd, expected):
    """Inspect one fresh turn. Only a separate model input can carry the native skill."""
    target = skill_target(str(expected), cwd, expected)
    missing = {"tool": "skill_context", "target": target, "status": "missing"}
    observed = {**missing, "status": "absent"}
    meta = json.loads(next(lines))
    info = meta["payload"]
    if (meta["type"] != "session_meta" or info["id"] != session
            or Path(info["cwd"]).resolve() != cwd.resolve()):
        return missing
    turn = None
    saw_prompt = saw_action = False
    for line in lines:
        event = json.loads(line)
        kind, data = event["type"], event["payload"]
        if kind == "event_msg" and data.get("type") == "task_started":
            if turn is not None or not isinstance(data.get("turn_id"), str) or not data["turn_id"]:
                return missing
            turn = data["turn_id"]
        if kind == "event_msg" and data.get("type") == "task_complete":
            if turn and turn == data.get("turn_id") and saw_prompt and saw_action:
                return observed
            return missing
        if kind != "response_item" or not turn or saw_action:
            continue
        if data.get("role") == "assistant" or data.get("type") in ("reasoning", "function_call", "custom_tool_call"):
            saw_action = True
            continue
        if data.get("type") != "message" or data.get("role") != "user":
            continue
        content = data["content"]
        if not saw_prompt:
            saw_prompt = (len(content) == 1 and content[0].get("type") == "input_text"
                          and content[0].get("text") == prompt)
            continue
        for block in content:
            if block.get("type") != "input_text":
                return missing
            text = block["text"]
            if not text.startswith("<skill>"):
                continue
            match = re.fullmatch(r"<skill>\n<name>([^<\n]+)</name>\n<path>([^\n]+)</path>\n(.*)\n</skill>",
                                 text, re.S)
            if not match:
                return missing
            name, path, body = match.groups()
            if name != "write-me":
                continue
            if observed["status"] != "absent":
                return missing
            if not Path(path).is_absolute() or skill_target(path, cwd, expected) != target:
                observed = {**missing, "target": "other_path", "status": "failed"}
            else:
                source = expected.read_bytes()
                observed["status"] = "success" if source and body.encode("utf-8") == source else "failed"
    return missing


def codex_skill_context(session, prompt, cwd, expected):
    if identifier(session, SESSION_ID):
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        try:
            paths = list((home / "sessions").glob(f"????/??/??/rollout-*-{session}.jsonl"))
            if len(paths) == 1 and not paths[0].is_symlink():
                with paths[0].open(encoding="utf-8") as lines:
                    return rollout_skill_context(lines, session, prompt, cwd, expected)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, StopIteration, RuntimeError):
            pass  # An incomplete or unsupported rollout cannot prove non-invocation.
    return {"tool": "skill_context", "target": skill_target(str(expected), cwd, expected), "status": "missing"}


def claude_slash_context(session, prompt, cwd, expected):
    """Match the first command and its provider-generated expansion in one new session."""
    target = skill_target(str(expected), cwd, expected)
    missing = {"tool": "slash_context", "target": target, "status": "missing"}
    args = claude_slash_arguments(prompt)
    if not identifier(session, SESSION_ID) or not args:
        return missing
    project = cwd.resolve()
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    folder = home / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(project))
    transcript = folder / f"{session}.jsonl"
    command = (f"<command-message>write-me</command-message>\n<command-name>/write-me</command-name>\n"
               f"<command-args>{args}</command-args>")
    command_id = prompt_id = None
    try:
        if folder.is_symlink() or transcript.is_symlink():
            return missing
        with transcript.open(encoding="utf-8") as lines:
            for line in lines:
                event = json.loads(line)
                kind = event.get("type")
                if kind not in ("user", "assistant"):
                    continue
                if (event.get("sessionId") != session or event.get("cwd") != str(project)
                        or event.get("isSidechain") is not False):
                    return missing
                message = event.get("message")
                if not isinstance(message, dict) or message.get("role") != kind:
                    return missing
                if kind == "assistant":
                    return missing
                content = message.get("content")
                if command_id is None:
                    if (content != command or event.get("isMeta") or event.get("parentUuid") is not None
                            or not identifier(event.get("uuid"), SESSION_ID)
                            or not identifier(event.get("promptId"), SESSION_ID)):
                        return missing
                    command_id, prompt_id = event["uuid"], event["promptId"]
                    continue
                if (event.get("isMeta") is not True or event.get("parentUuid") != command_id
                        or event.get("promptId") != prompt_id or not isinstance(content, list)
                        or len(content) != 1 or content[0].get("type") != "text"):
                    return missing
                expansion = content[0].get("text")
                if not isinstance(expansion, str) or not expansion.startswith("Base directory for this skill: "):
                    return missing
                body = expected.read_text(encoding="utf-8").partition("\n---\n")[2].strip()
                if not body:
                    return missing
                full = f"Base directory for this skill: {expected.parent.resolve()}\n\n{body}\n\n\nARGUMENTS: {args}"
                if expansion != full:
                    return {**missing, "status": "failed"}
                return {**missing, "status": "success", "package_sha256": package_hash(expected.parent)}
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        pass
    return missing


def write_json(path, data):
    temp_path = path.with_suffix(".tmp")
    try:
        # Escape lone surrogates from provider JSON while keeping valid Unicode readable.
        temp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8", errors="backslashreplace")
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def execute(cli, prompt, skill_source, skill_dir, installed, model, effort):
    returncode, timed_out, detail = None, False, ""
    parsed = parsed_result("missing", "", [], None)
    slash = cli == "claude" and claude_slash_arguments(prompt) is not None
    session = str(uuid.uuid4()) if slash and skill_source == "project" else None
    try:
        with tempfile.TemporaryDirectory(prefix="write-me-eval-") as work_dir:
            cwd = Path(work_dir)
            if cli == "claude":
                project_skill = cwd / ".claude/skills/write-me"
                command = claude_command(skill_source, model, effort, session=session)
            else:
                project_skill = cwd / ".agents/skills/write-me"
                command = codex_command(cwd, model, effort)
            if skill_source == "project":
                shutil.copytree(skill_dir, project_skill)
                if cli == "codex":
                    subprocess.run(["git", "init", "-q", cwd], check=True, capture_output=True)
            expected = (project_skill if skill_source == "project" else installed) / "SKILL.md"
            try:
                proc = subprocess.run(
                    command, input=prompt, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    encoding="utf-8", errors="replace",
                    cwd=cwd, timeout=TIMEOUT_SECONDS,
                )
                returncode, stdout = proc.returncode, proc.stdout
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                stdout = exc.stdout or b""
                if isinstance(stdout, bytes):
                    stdout = stdout.decode("utf-8", errors="replace")
            except OSError:
                detail, stdout = "startup_error", ""
            parsed = (parse_claude(stdout, cwd, expected, requested_session=session) if cli == "claude"
                      else parse_codex(stdout, cwd, expected))
            if cli == "codex" and returncode == 0 and parsed["terminal"] == "success":
                parsed["reads"].append(codex_skill_context(parsed["session_id"], prompt, cwd, expected))
            if slash and returncode == 0 and parsed["terminal"] == "success":
                matched_session = session if session == parsed["session_id"] else None
                parsed["reads"].append(claude_slash_context(matched_session, prompt, cwd, expected))
    except (OSError, subprocess.CalledProcessError):
        detail = "setup_error"
    execution = {"returncode": returncode, "timed_out": timed_out, "terminal": parsed["terminal"], "detail": detail}
    if session is not None:
        execution["session_binding"] = parsed.get(
            "session_binding", {"requested": session, "observed": [], "invalid_observed": False},
        )
    return parsed, execution


def run_once(cli, case, run, out_dir, skill_source, skill_dir, installed, model, effort, selected_tree=None):
    started = time.monotonic()
    prompt = case["prompt"]
    if "explicit" in case.get("tags", []):
        prompt = ("$write-me " if cli == "codex" else "/write-me ") + prompt
    parsed, execution = execute(cli, prompt, skill_source, skill_dir, installed, model, effort)
    successful = (execution["returncode"] == 0 and execution["terminal"] == "success"
                  and not execution["timed_out"] and not execution["detail"])
    reads = parsed["reads"]
    verified = {read["target"] for read in reads if read["status"] == "success"}
    record = {
        "schema": SCHEMA, "case_id": case["id"], "cli": cli, "run": run,
        "invoked": invocation_from_reads(reads) if successful else None,
        "output": parsed["output"] if successful else "",
        "reads": reads, "execution": execution,
        "skill_paths": sorted(target for target in verified if target != "write-me"),
        "session_id": parsed["session_id"], "returncode": execution["returncode"],
        "model": {"requested": model, "effort": effort, "observed": parsed["observed_models"]},
        "elapsed_seconds": round(time.monotonic() - started, 1),
    }
    path = out_dir / cli / f"{case['id']}-{run}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, record)
    status = overall(score_record(case, record, skill_source=skill_source, selected_tree=selected_tree))
    print(f"{status:7} {cli:6} {case['id']:28} #{run}", flush=True)


def package_hash(directory):
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("Skill 패키지에는 일반 파일과 디렉터리만 사용할 수 있습니다.")
        if path.is_file():
            digest.update(path.relative_to(directory).as_posix().encode("utf-8") + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def local_command(command):
    try:
        result = subprocess.run(command, cwd=ROOT, capture_output=True, encoding="utf-8",
                                errors="replace", timeout=5, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip()


def cli_versions(clis):
    versions = {}
    for cli in clis:
        match = VERSION.fullmatch(local_command([cli, "--version"]) or "")
        versions[cli] = match.group(1) if match else None
    return versions


def timestamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cli", default="claude", help="claude, codex 또는 claude,codex")
    parser.add_argument("--case", action="append", help="실행할 사례 id(반복 가능). 생략하면 전체")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--jobs", type=int, default=2, help="동시에 실행할 회차 수")
    parser.add_argument("--label", help="결과 디렉터리 이름. 기본값은 <version>-<시각>")
    parser.add_argument("--claude-skills", choices=["project", "installed"], default="project")
    parser.add_argument("--codex-skills", choices=["project", "installed"], default="project")
    parser.add_argument("--skill-dir", type=Path, help="프로젝트 모드에서 복사할 Skill 디렉터리")
    parser.add_argument("--model", help="단일 CLI에 요청할 model")
    parser.add_argument("--effort", help="단일 CLI에 요청할 reasoning effort")
    args = parser.parse_args()

    clis = [cli.strip() for cli in args.cli.split(",")]
    if any(cli not in CLIS for cli in clis) or len(set(clis)) != len(clis):
        parser.error("--cli에는 claude와 codex를 각각 한 번씩 지정할 수 있습니다.")
    if args.jobs < 1 or args.runs < 1:
        parser.error("--jobs와 --runs는 양의 정수여야 합니다.")
    for value in (args.model, args.effort):
        if value is not None and not MODEL_NAME.fullmatch(value):
            parser.error("--model 또는 --effort 값이 올바르지 않습니다.")
    if len(clis) > 1 and (args.model is not None or args.effort is not None):
        parser.error("--model과 --effort는 --cli에 하나만 지정할 때 사용할 수 있습니다.")
    skill_source = {"claude": args.claude_skills, "codex": args.codex_skills}
    if args.skill_dir is not None and all(skill_source[cli] == "installed" for cli in clis):
        parser.error("--skill-dir에는 프로젝트 모드의 CLI가 필요합니다.")
    installed = {"claude": CLAUDE_SKILL_DIR, "codex": next(
        (directory for directory in CODEX_SKILL_DIRS if (directory / "SKILL.md").is_file()), None,
    )}
    if "codex" in clis and args.codex_skills == "installed" and installed["codex"] is None:
        parser.error("Codex 설치본 write-me를 찾지 못했습니다.")
    try:
        skill_dir = (args.skill_dir or SKILL_DIR).resolve()
        cases_bytes = CASES_PATH.read_bytes()
        cases = parse_cases(cases_bytes)
        selected = args.case if args.case is not None else list(cases)
        if len(set(selected)) != len(selected) or any(case_id not in cases for case_id in selected):
            parser.error(f"--case에 알 수 없거나 중복된 사례 ID가 있습니다. {' '.join(cases)}")
        version = skill_version(skill_dir)
        label = args.label if args.label is not None else f"{version}-{datetime.now():%Y%m%d-%H%M%S}"
        if not SAFE_NAME.fullmatch(label) or label.endswith("."):
            parser.error("--label에는 영문, 숫자, 밑줄, 하이픈, 점을 사용하세요.")
        skill_sha = sha256(skill_dir / "SKILL.md")
        tree_sha = package_hash(skill_dir)
        selected_hashes = {}
        for cli in clis:
            if skill_source[cli] == "project":
                selected_hashes[cli] = tree_sha
            else:
                directory = installed[cli]
                try:
                    selected_hashes[cli] = (package_hash(directory.resolve())
                                            if (directory / "SKILL.md").is_file() else None)
                except (OSError, RuntimeError, ValueError):
                    selected_hashes[cli] = None
                if cli == "codex" and sha256(directory / "SKILL.md") != skill_sha:
                    print("경고: Codex 설치본 SKILL.md가 비교 대상과 다릅니다.", file=sys.stderr)
        if RESULTS_DIR.is_symlink():
            parser.error("results 디렉터리는 심볼릭 링크일 수 없습니다.")
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        out_dir = RESULTS_DIR / label
        out_dir.mkdir(mode=0o700)
        (out_dir / CASES_SNAPSHOT).write_bytes(cases_bytes)
    except FileExistsError:
        parser.error("이미 있는 label입니다. 새 label을 지정하세요.")
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc) if isinstance(exc, ValueError) else "Skill 또는 결과 경로를 사용할 수 없습니다.")

    head = local_command(["git", "rev-parse", "HEAD"])
    dirty = local_command(["git", "status", "--porcelain"])
    meta = {
        "schema": SCHEMA, "label": label, "skill_version": version,
        "skill_sha256": skill_sha, "skill_tree_sha256": tree_sha, "selected_skill_sha256": selected_hashes,
        "cases_snapshot": CASES_SNAPSHOT,
        "source_sha256": {"cases.json": hashlib.sha256(cases_bytes).hexdigest(),
                          "run.py": sha256(Path(__file__)), "check.py": CHECKER_SHA256},
        "git_head": identifier(head, re.compile(r"[0-9a-f]{40,64}")),
        "git_dirty": bool(dirty) if dirty is not None else None,
        "clis": clis, "skill_source": skill_source, "runs": args.runs, "jobs": args.jobs,
        "cases": selected, "started_at": timestamp(), "cli_versions_start": cli_versions(clis),
        "model": {"requested": args.model, "effort": args.effort},
    }
    write_json(out_dir / "meta.json", meta)

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = [pool.submit(run_once, cli, cases[case_id], run, out_dir, skill_source[cli],
                               skill_dir, installed[cli], args.model, args.effort, selected_hashes[cli])
                   for cli in clis for case_id in selected for run in range(1, args.runs + 1)]
        for future in futures:
            try:
                future.result()
            except OSError:
                print("회차 결과를 저장하지 못했습니다.", file=sys.stderr)

    meta.update(finished_at=timestamp(), cli_versions_end=cli_versions(clis))
    write_json(out_dir / "meta.json", meta)
    print(f"\n# {out_dir.relative_to(ROOT)}")
    try:
        rows = rescore(out_dir, audit=print)
    except ValueError as exc:
        parser.error(str(exc))
    print_summary(rows)
    return exit_status(rows)


if __name__ == "__main__":
    sys.exit(main())
