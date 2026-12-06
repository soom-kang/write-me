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
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from check import (  # noqa: E402
    CASES_PATH, CLIS, CODEX_READ_TOOLS, SAFE_NAME, SCHEMA, exit_status, load_cases, overall,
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
SESSION_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def skill_version(skill_dir):
    for line in (skill_dir / "SKILL.md").read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("version:"):
            return line.split(":", 1)[1].strip().strip('"')
    return "unknown"


def claude_command(skill_source, model=None, effort=None):
    command = [
        "claude", "-p", "--tools", "Skill,Read", "--allowedTools", "Skill,Read",
        "--permission-prompts", "none", "--no-session-persistence",
        "--output-format", "stream-json", "--verbose",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--settings", '{"disableAllHooks":true}', "--no-chrome",
    ]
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
    command = [
        "codex", "--no-daemon", "exec", "--ephemeral", "--sandbox", "read-only",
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


def parse_claude(stdout, cwd, expected):
    reads, models = {}, set()
    terminal, output, session_id = "missing", "", None
    for event in events(stdout):
        kind = event.get("type")
        session_id = session_id or identifier(event.get("session_id"), SESSION_ID)
        if kind == "result":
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
    return parsed_result(terminal, output, reads.values(), session_id, models)


READ_OPTIONS = {
    "cat": r"(?:-[bensTuv]+ )*(?:-- )?",
    "head": r"(?:(?:-n ?[1-9][0-9]*|-[1-9][0-9]*) )?(?:-- )?",
    "tail": r"(?:(?:-n ?[+]?[1-9][0-9]*|-[1-9][0-9]*) )?(?:-- )?",
    "sed": r"-n (?:-e )?[0-9]+(?:,(?:[0-9]+|\$))?p ",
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
        targets = [(tool, target) for path in paths if (target := skill_target(path, cwd, expected)) is not None]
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
        (tool, target, "missing" if target == "unresolved" else "failed" if target == "other_path" else status)
        for _, targets, status in reads.values() for tool, target in targets
    }
    return parsed_result(terminal, output, (
        {"tool": tool, "target": target, "status": status} for tool, target, status in sorted(evidence)
    ), session_id)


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
    try:
        with tempfile.TemporaryDirectory(prefix="write-me-eval-") as work_dir:
            cwd = Path(work_dir)
            if cli == "claude":
                project_skill = cwd / ".claude/skills/write-me"
                command, parse = claude_command(skill_source, model, effort), parse_claude
            else:
                project_skill = cwd / ".agents/skills/write-me"
                command, parse = codex_command(cwd, model, effort), parse_codex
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
            parsed = parse(stdout, cwd, expected)
    except (OSError, subprocess.CalledProcessError):
        detail = "setup_error"
    return parsed, {"returncode": returncode, "timed_out": timed_out,
                    "terminal": parsed["terminal"], "detail": detail}


def run_once(cli, case, run, out_dir, skill_source, skill_dir, installed, model, effort):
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
        "invoked": bool(verified) if successful and all(read["status"] == "success" for read in reads) else None,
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
    status = overall(score_record(case, record, skill_source=skill_source))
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
        cases = load_cases()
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
    except FileExistsError:
        parser.error("이미 있는 label입니다. 새 label을 지정하세요.")
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc) if isinstance(exc, ValueError) else "Skill 또는 결과 경로를 사용할 수 없습니다.")

    head = local_command(["git", "rev-parse", "HEAD"])
    dirty = local_command(["git", "status", "--porcelain"])
    meta = {
        "schema": SCHEMA, "label": label, "skill_version": version,
        "skill_sha256": skill_sha, "skill_tree_sha256": tree_sha, "selected_skill_sha256": selected_hashes,
        "source_sha256": {path.name: sha256(path) for path in (CASES_PATH, Path(__file__), CASES_PATH.with_name("check.py"))},
        "git_head": identifier(head, re.compile(r"[0-9a-f]{40,64}")),
        "git_dirty": bool(dirty) if dirty is not None else None,
        "clis": clis, "skill_source": skill_source, "runs": args.runs, "jobs": args.jobs,
        "cases": selected, "started_at": timestamp(), "cli_versions_start": cli_versions(clis),
        "model": {"requested": args.model, "effort": args.effort},
    }
    write_json(out_dir / "meta.json", meta)

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = [pool.submit(run_once, cli, cases[case_id], run, out_dir, skill_source[cli],
                               skill_dir, installed[cli], args.model, args.effort)
                   for cli in clis for case_id in selected for run in range(1, args.runs + 1)]
        for future in futures:
            try:
                future.result()
            except OSError:
                print("회차 결과를 저장하지 못했습니다.", file=sys.stderr)

    meta.update(finished_at=timestamp(), cli_versions_end=cli_versions(clis))
    write_json(out_dir / "meta.json", meta)
    print(f"\n# {out_dir.relative_to(ROOT)}")
    rows = rescore(out_dir)
    print_summary(rows)
    return exit_status(rows)


if __name__ == "__main__":
    sys.exit(main())
