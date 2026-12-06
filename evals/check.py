"""cases.json의 기대 조건으로 실행 결과를 결정적으로 판정합니다.

사용:
    python3 evals/check.py evals/results/<label>
meta.json의 기대 행렬을 기준으로 저장된 결과를 다시 판정합니다.
"""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

CASES_PATH = Path(__file__).with_name("cases.json")
CLIS = ("claude", "codex")
SCHEMA = 5
CASES_SNAPSHOT = "cases.snapshot.json"
SHA256 = re.compile(r"[0-9a-f]{64}")
CHECKER_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
SESSION_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
CODEX_READ_TOOLS = ("cat", "head", "tail", "sed", "nl")
READ_PATHS = {
    "claude": {
        "project": (".claude/skills/write-me/SKILL.md",),
        "installed": ("~/.claude/skills/write-me/SKILL.md",),
    },
    "codex": {
        "project": (".agents/skills/write-me/SKILL.md",),
        "installed": ("~/.agents/skills/write-me/SKILL.md", "~/.codex/skills/write-me/SKILL.md"),
    },
}
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
BULLET_RE = re.compile(r"^\s*(?:[-*•·]|\d+[.)])\s+")
HEADING_RE = re.compile(r"^\s*(?:#{1,6}\s|\*\*[^*]+\*\*\s*$)")
FENCE_RE = re.compile(r"^\s*```")


def read_bytes(path, description):
    try:
        return path.read_bytes()
    except (OSError, ValueError) as exc:
        raise ValueError(f"{description}을(를) 읽을 수 없습니다.") from exc


def parse_object(raw, description):
    def unique_keys(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate key")
        return obj

    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"{description}의 JSON 형식이 올바르지 않습니다.") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{description}은(는) JSON 객체여야 합니다.")
    return data


def read_object(path, description):
    return parse_object(read_bytes(path, description), description)


def load_cases(path=CASES_PATH):
    return parse_cases(read_bytes(Path(path), "cases.json"))


def parse_cases(raw):
    data = parse_object(raw, "cases.json")
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("cases.json에 사례가 필요합니다.")
    indexed = {}
    for case in cases:
        case_id = case.get("id") if isinstance(case, dict) else None
        if not isinstance(case_id, str) or not SAFE_NAME.fullmatch(case_id) or case_id in indexed:
            raise ValueError("cases.json에 잘못되었거나 중복된 사례 ID가 있습니다.")
        expect = case.get("expect")
        if not text_list(case.get("tags", [])):
            raise ValueError("cases.json의 tags는 문자열 목록이어야 합니다.")
        if (not isinstance(case.get("prompt"), str) or not case["prompt"].strip()
                or not isinstance(expect, dict) or type(expect.get("invoke")) is not bool):
            raise ValueError(f"{case_id}에 유효한 prompt와 expect.invoke가 필요합니다.")
        fmt = expect.get("format", "any")
        if fmt not in ("any", "bullets", "prose", "unchanged"):
            raise ValueError(f"{case_id}의 expect.format이 올바르지 않습니다.")
        if fmt == "unchanged" and not isinstance(expect.get("original"), str):
            raise ValueError(f"{case_id}에 expect.original이 필요합니다.")
        groups = expect.get("bullets", [])
        if not isinstance(groups, list) or any(not text_list(group) or not group for group in groups):
            raise ValueError(f"{case_id}의 expect.bullets가 올바르지 않습니다.")
        maximum = expect.get("max_bullets", 0)
        if type(maximum) is not int or maximum < 0:
            raise ValueError(f"{case_id}의 expect.max_bullets가 올바르지 않습니다.")
        for field in ("require", "forbid"):
            patterns = expect.get(field, [])
            if not text_list(patterns):
                raise ValueError(f"{case_id}의 expect.{field}가 올바르지 않습니다.")
            try:
                for pattern in patterns:
                    re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"{case_id}의 expect.{field}에 잘못된 정규식이 있습니다.") from exc
        indexed[case_id] = case
    return indexed


def text_list(value):
    return isinstance(value, list) and all(isinstance(entry, str) for entry in value)


def claude_slash_arguments(prompt):
    command = re.fullmatch(r"/write-me(?:\s+(.*))?", prompt, re.S)
    return (command.group(1) or "").strip() if command else None


def claude_binding_error(binding, result_session):
    """Validate the normalized IDs of an explicit project invocation."""
    if not isinstance(binding, dict):
        return "session_unverified"
    requested, observed = binding.get("requested"), binding.get("observed")
    if (not isinstance(requested, str) or not SESSION_ID.fullmatch(requested)
            or not text_list(observed) or any(not SESSION_ID.fullmatch(sid) for sid in observed)
            or type(binding.get("invalid_observed")) is not bool):
        return "session_unverified"
    requested = requested.lower()
    observed = {sid.lower() for sid in observed}
    if observed - {requested}:
        return "session_mismatch"
    if result_session is not None:
        if not isinstance(result_session, str) or not SESSION_ID.fullmatch(result_session):
            return "session_unverified"
        if result_session.lower() != requested:
            return "session_mismatch"
    if not observed or binding["invalid_observed"]:
        return "session_unverified"
    return None


def normalize(text):
    return re.sub(r"\s+", " ", text.replace("\r\n", "\n").replace("\r", "\n")).strip()


def strip_fences(text):
    return "\n".join(line for line in text.splitlines() if not FENCE_RE.match(line))


def bullet_lines(text):
    return [line for line in text.splitlines() if BULLET_RE.match(line)]


def can_assign_groups(groups, lines):
    """각 그룹을 서로 다른 불릿 줄에 배정할 수 있는지 확인합니다."""
    candidates = [
        [i for i, line in enumerate(lines) if any(alt in line for alt in group)]
        for group in groups
    ]
    order = sorted(range(len(groups)), key=lambda g: len(candidates[g]))
    used = {}

    def place(k):
        if k == len(order):
            return True
        g = order[k]
        for i in candidates[g]:
            if i not in used:
                used[i] = g
                if place(k + 1):
                    return True
                del used[i]
        return False

    return place(0)


def check(case, invoked, output, *, legacy=False):
    """판정 목록을 돌려줍니다. 각 항목은 (이름, PASS|FAIL|NOT_RUN, 설명)입니다."""
    expect = case["expect"]
    body = strip_fences(output or "")
    results = []

    if not legacy and not (output or "").strip():
        results.append(("output:nonempty", "FAIL", "최종 응답이 비어 있음"))

    if invoked is None:
        results.append(("invoke", "NOT_RUN", "호출 여부를 판별하지 못함"))
    else:
        ok = invoked == expect["invoke"]
        results.append(("invoke", "PASS" if ok else "FAIL", f"expected={expect['invoke']} actual={invoked}"))

    fmt = expect.get("format", "any")
    bullets = bullet_lines(body)
    if fmt == "bullets":
        missing = not can_assign_groups(expect.get("bullets", []), bullets)
        detail = "불릿 없음" if not bullets else "필수 항목별 불릿 확인 실패" if missing else ""
        results.append(("format:bullets", "FAIL" if detail else "PASS", detail))
        if "max_bullets" in expect:
            ok = len(bullets) <= expect["max_bullets"]
            results.append(("max_bullets", "PASS" if ok else "FAIL", f"{len(bullets)} > {expect['max_bullets']}" if not ok else ""))
    elif fmt == "prose":
        line_number = next((i for i, line in enumerate(body.splitlines(), 1)
                            if BULLET_RE.match(line) or HEADING_RE.match(line)), None)
        results.append(("format:prose", "FAIL" if line_number else "PASS",
                        f"본문 {line_number}행" if line_number else ""))
    elif fmt == "unchanged":
        original = expect["original"]
        if legacy:
            ok = normalize(body) == normalize(original)
        else:
            ok = output in (original, original + "\n", original + "\r\n")
        results.append(("format:unchanged", "PASS" if ok else "FAIL", ""))

    for field in ("require", "forbid"):
        for i, pattern in enumerate(expect.get(field, []), 1):
            matched = re.search(pattern, body) is not None
            ok = matched == (field == "require")
            results.append((f"{field}[{i}]", "PASS" if ok else "FAIL", ""))
    return results


def overall(results):
    statuses = {status for _, status, _ in results}
    if "FAIL" in statuses:
        return "FAIL"
    if "NOT_RUN" in statuses:
        return "NOT_RUN"
    return "PASS"


def valid_read(read, cli, paths):
    if not isinstance(read, dict):
        return False
    tool, target, status = (read.get(field) for field in ("tool", "target", "status"))
    if cli == "claude" and tool == "slash_context":
        return target in paths and status in ("success", "missing", "failed")
    if cli == "codex" and tool == "skill_context":
        return ((target in paths and status in ("success", "absent", "missing", "failed"))
                or (target == "other_path" and status == "failed"))
    if status not in ("success", "failed", "missing"):
        return False
    if cli == "claude" and tool == "Skill":
        return target == "write-me"
    if cli == "codex" and tool == "shell":
        return target == "unresolved" and status == "missing"
    if cli == "codex" and tool == "multifile_range":
        return target in paths and status in ("missing", "failed")
    tools = ("Read",) if cli == "claude" else CODEX_READ_TOOLS
    return tool in tools and (target in paths or (target == "other_path" and status == "failed"))


def invocation_from_reads(reads):
    verified = {read["target"] for read in reads if read["status"] == "success"}
    for read in reads:
        if read["status"] == "failed":
            return None
        if read["status"] != "missing":
            continue
        if read["tool"] == "multifile_range" and read["target"] in verified:
            continue
        if not (verified and read["tool"] in ("skill_context", "slash_context")):
            return None
    return bool(verified)


def score_record(case, record, *, skill_source=None, selected_tree=None):
    if not isinstance(record, dict):
        return [("execution", "NOT_RUN", "회차 증거 없음")]
    output, invoked = record.get("output", ""), record.get("invoked")
    if not isinstance(output, str) or (invoked is not None and type(invoked) is not bool):
        return [("execution", "NOT_RUN", "응답 또는 호출 값의 형식 오류")]
    if "schema" not in record:
        return check(case, invoked, output, legacy=True)
    if type(record["schema"]) is not int or not 1 <= record["schema"] <= SCHEMA:
        return [("execution", "NOT_RUN", "지원하지 않는 결과 schema")]

    execution = record.get("execution")
    if not isinstance(execution, dict):
        return [("execution", "NOT_RUN", "실행 증거 없음")]
    if execution.get("detail") in ("startup_error", "setup_error"):
        return [("execution", "FAIL", "CLI 시작 실패 또는 임시 프로젝트 준비 실패")]
    if execution.get("timed_out") is True:
        return [("execution", "FAIL", "timeout")]
    code = execution.get("returncode")
    if type(code) is not int or execution.get("timed_out") is not False:
        return [("execution", "NOT_RUN", "프로세스 종료 증거 없음")]
    if code != 0:
        return [("execution", "FAIL", "종료 코드가 0이 아님")]
    terminal = execution.get("terminal")
    if terminal == "mixed_session":
        return [("execution", "NOT_RUN", "하나의 CLI 실행에 서로 다른 세션 ID가 있음")]
    if terminal == "failed":
        return [("execution", "FAIL", "CLI 종료 이벤트 실패")]
    cli = record.get("cli")
    explicit = "explicit" in case.get("tags", []) or claude_slash_arguments(case.get("prompt", "")) is not None
    if record["schema"] >= 5 and cli == "claude" and explicit and skill_source == "project":
        error = claude_binding_error(execution.get("session_binding"), record.get("session_id"))
        if error == "session_mismatch" or terminal == "session_mismatch":
            return [("execution", "NOT_RUN", "요청한 CLI 세션과 관측한 세션 ID 불일치")]
        if error == "session_unverified" or terminal == "session_unverified":
            return [("execution", "NOT_RUN", "요청한 CLI 세션을 확인할 수 없음")]
    if terminal != "success":
        return [("execution", "NOT_RUN", "성공한 CLI 종료 이벤트 없음")]

    reads = record.get("reads")
    if cli not in CLIS or skill_source not in ("project", "installed"):
        return [("read", "NOT_RUN", "CLI 또는 Skill 설치 모드 증거 없음")]
    paths = READ_PATHS[cli][skill_source]
    if not isinstance(reads, list) or any(not valid_read(read, cli, paths) for read in reads):
        return [("read", "NOT_RUN", "읽기 증거가 CLI 또는 Skill 설치 모드와 불일치")]
    slash = [read for read in reads if read["tool"] == "slash_context"]
    if len(slash) != int(cli == "claude" and explicit and record["schema"] >= 4):
        return [("read", "NOT_RUN", "slash 확장 관측값 누락 또는 불일치")]
    if slash and slash[0]["status"] in ("success", "failed"):
        session = record.get("session_id")
        if skill_source != "project" or not isinstance(session, str) or not SESSION_ID.fullmatch(session):
            return [("read", "NOT_RUN", "프로젝트 slash 확장의 세션 증거 없음")]
        if slash[0]["status"] == "success":
            if not isinstance(selected_tree, str) or not SHA256.fullmatch(selected_tree):
                return [("read", "NOT_RUN", "선택한 Skill 패키지 해시 없음")]
            if slash[0].get("package_sha256") != selected_tree:
                return [("read", "FAIL", "slash 확장과 선택한 Skill 패키지 해시 불일치")]
    contexts = [read for read in reads if read["tool"] == "skill_context"]
    if len(contexts) != int(cli == "codex" and record["schema"] >= 2):
        return [("read", "NOT_RUN", "세션 본문 주입 관측값 누락 또는 불일치")]
    if contexts and contexts[0]["status"] != "missing":
        session = record.get("session_id")
        if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
            return [("read", "NOT_RUN", "본문 주입을 확인한 세션 ID 없음")]
    verified = {read["target"] for read in reads if read["status"] == "success"}
    if "skill_paths" in record and record["skill_paths"] != sorted(verified - {"write-me"}):
        return [("read", "NOT_RUN", "Skill 경로 목록과 읽기 증거 불일치")]
    if any(read["status"] == "failed" for read in reads):
        return [("read", "FAIL", "Skill 읽기 실패 또는 경로·본문 불일치")]
    observed = invocation_from_reads(reads)
    if observed is None:
        return [("read", "NOT_RUN", "Skill 읽기 또는 세션 본문 주입 증거 불완전")]
    if invoked is not observed:
        return [("read", "NOT_RUN", "호출 값과 읽기 증거 불일치")]
    return check(case, invoked, output)


def matrix_values(meta, cases):
    clis, case_ids, runs = meta.get("clis"), meta.get("cases"), meta.get("runs")
    for values, allowed in ((clis, CLIS), (case_ids, cases)):
        if (not text_list(values) or not values or len(set(values)) != len(values)
                or any(value not in allowed for value in values)):
            raise ValueError("meta.json의 clis 또는 cases에 알 수 없거나 중복된 값이 있습니다.")
    if type(runs) is not int or runs < 1:
        raise ValueError("meta.json의 runs는 양의 정수여야 합니다.")
    return clis, case_ids, runs


def validate_schema(data):
    if "schema" in data and (type(data["schema"]) is not int or not 1 <= data["schema"] <= SCHEMA):
        raise ValueError("지원하지 않는 결과 schema입니다.")


def manifest_hashes(meta, owned):
    hashes = meta.get("source_sha256", {})
    if (not isinstance(hashes, dict)
            or any(not isinstance(v, str) or not SHA256.fullmatch(v) for v in hashes.values())
            or ("source_sha256" in meta and "cases.json" not in hashes)
            or (owned and not {"cases.json", "check.py", "run.py"} <= hashes.keys())):
        raise ValueError("meta.json의 source_sha256이 올바르지 않습니다.")
    if ((owned and meta.get("cases_snapshot") != CASES_SNAPSHOT)
            or (not owned and "cases_snapshot" in meta)):
        raise ValueError("meta.json의 cases_snapshot과 schema가 일치하지 않습니다.")
    return hashes


def verified_snapshot(path, expected_hash):
    if path.is_symlink() or not path.is_file():
        return None, "unavailable"
    raw = read_bytes(path, "cases snapshot")
    if hashlib.sha256(raw).hexdigest() != expected_hash:
        return None, "mismatch"
    return raw, "verified"


def verify_reanalysis_inputs(meta, original, cases):
    original_cases = parse_cases(original)
    _, selected_ids, _ = matrix_values(meta, original_cases)
    matrix_values(meta, cases)
    for case_id in selected_ids:
        old, new = original_cases[case_id], cases[case_id]
        if (old["prompt"] != new["prompt"]
                or ("explicit" in old.get("tags", [])) != ("explicit" in new.get("tags", []))):
            raise ValueError("reanalysis input mismatch: prompt 또는 명시 호출 방식이 달라졌습니다.")


def scoring_cases(directory, meta, override, audit):
    owned = meta.get("schema", 0) >= 3
    hashes = manifest_hashes(meta, owned)

    original_hash = hashes.get("cases.json")
    original = None
    snapshot_state = "none"
    if owned:
        original, snapshot_state = verified_snapshot(directory / CASES_SNAPSHOT, original_hash)
        if original is None and override is None:
            raise ValueError(f"cases snapshot {snapshot_state}. --cases PATH로 원본 해시가 일치하는 파일을 지정하세요.")

    if override is None and owned:
        selected, source = original, "snapshot"
    else:
        live = override is None or override == "live"
        selected = read_bytes(CASES_PATH if live else Path(override), "채점 기준")
        source = "live" if live else "file"
    selected_hash = hashlib.sha256(selected).hexdigest()
    checker = CHECKER_SHA256
    recorded_checker = hashes.get("check.py")
    mode = "original"
    inputs = "verified"
    if original_hash is None:
        mode = "legacy-unverified" if override is None else "reanalysis"
        inputs = "unverified"
    elif selected_hash != original_hash:
        if override is None:
            raise ValueError(f"criteria mismatch: recorded={original_hash} live={selected_hash}. "
                             "--cases PATH로 원본을 지정하거나 --cases live로 재분석하세요.")
        if owned and original is None:
            raise ValueError(f"cases snapshot {snapshot_state}. 복구 파일의 해시도 일치하지 않습니다.")
        mode = "reanalysis"
        if not owned and source == "file" and CASES_PATH.is_file():
            live_raw = read_bytes(CASES_PATH, "cases.json")
            if hashlib.sha256(live_raw).hexdigest() == original_hash:
                original = live_raw
        inputs = "verified" if original is not None else "unverified"

    cases = parse_cases(selected)
    if mode == "reanalysis" and original is not None:
        verify_reanalysis_inputs(meta, original, cases)
    if audit:
        checker_state = ("unknown" if not recorded_checker else
                         "match" if checker == recorded_checker else "changed")
        audit(f"criteria={mode} source={source} snapshot={snapshot_state} inputs={inputs} "
              f"recorded_cases={original_hash or 'unknown'} scored_cases={selected_hash}\n"
              f"checker={checker_state} recorded_checker={recorded_checker or 'unknown'} scoring_checker={checker}")
    return cases


def rescore(results_dir, *, cases_override=None, audit=None):
    directory = Path(results_dir)
    meta_path = directory / "meta.json"
    if meta_path.is_symlink():
        raise ValueError("meta.json은 심볼릭 링크일 수 없습니다.")
    meta = read_object(meta_path, "meta.json")
    validate_schema(meta)
    cases = scoring_cases(directory, meta, cases_override, audit)
    clis, case_ids, runs = matrix_values(meta, cases)
    sources = {}
    selected_trees = meta.get("selected_skill_sha256", {})
    if not isinstance(selected_trees, dict):
        raise ValueError("meta.json의 selected_skill_sha256이 올바르지 않습니다.")
    if "schema" in meta:
        sources = meta.get("skill_source")
        if not isinstance(sources, dict) or any(sources.get(cli) not in ("project", "installed") for cli in clis):
            raise ValueError("meta.json에 각 CLI의 유효한 skill_source가 필요합니다.")
    expected = {
        (cli, case_id, run): directory / cli / f"{case_id}-{run}.json"
        for cli in clis for case_id in case_ids for run in range(1, runs + 1)
    }
    rows = []
    seen, matched = set(), set()
    canonical_paths = set(expected.values())
    # A misplaced copy must not make the canonical row look like an extra row.
    paths = sorted(directory.rglob("*.json"), key=lambda path: (path not in canonical_paths, path))
    for path in paths:
        if path == meta_path or (meta.get("schema", 0) >= 3 and path == directory / CASES_SNAPSHOT):
            continue
        if path.is_symlink():
            rows.append(("?", "?", "?", "UNEXPECTED", [("matrix", "UNEXPECTED", "결과 심볼릭 링크")]))
            continue
        record = read_object(path, "회차 결과")
        validate_schema(record)
        cli, case_id, run = record.get("cli"), record.get("case_id"), record.get("run")
        if not isinstance(cli, str) or not isinstance(case_id, str) or type(run) is not int:
            raise ValueError("회차 결과에 유효한 cli, case_id, run이 필요합니다.")
        key = (cli, case_id, run)
        problems = []
        if key in seen:
            problems.append("중복 회차 ID")
        seen.add(key)
        if key not in expected:
            problems.append("기대 행렬 밖의 회차 ID")
        elif path != expected[key]:
            problems.append("결과 경로와 회차 ID 불일치")
        if problems:
            safe_key = key if key in expected else ("?", "?", "?")
            rows.append((*safe_key, "UNEXPECTED", [("matrix", "UNEXPECTED", ", ".join(problems))]))
        if path != expected.get(key):
            continue
        matched.add(key)
        if record.get("schema") != meta.get("schema"):
            results = [("execution", "NOT_RUN", "회차와 meta.json의 증거 schema 불일치")]
        else:
            output, invoked = record.get("output", ""), record.get("invoked")
            if not isinstance(output, str) or (invoked is not None and type(invoked) is not bool):
                raise ValueError("회차 결과의 output 또는 invoked 형식이 올바르지 않습니다.")
            results = score_record(cases[case_id], record, skill_source=sources.get(cli),
                                   selected_tree=selected_trees.get(cli))
        rows.append((*key, overall(results), results))
    for key in sorted(expected.keys() - matched):
        rows.append((*key, "MISSING", [("matrix", "MISSING", "회차 파일 없음")]))
    return sorted(rows, key=lambda row: (row[0], row[1], row[2] if type(row[2]) is int else 0))


def exit_status(rows):
    return 0 if rows and all(status == "PASS" for _, _, _, status, _ in rows) else 1


def print_summary(rows):
    for cli, case_id, run, status, results in rows:
        failed = [f"{name}{f' ({detail})' if detail else ''}" for name, s, detail in results if s != "PASS"]
        print(f"{status:7} {cli:6} {case_id:28} #{run}  {'; '.join(failed)}")
    counts = {}
    for _, _, _, status, _ in rows:
        counts[status] = counts.get(status, 0) + 1
    print(" · ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "결과 없음")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results_dir")
    parser.add_argument("--cases", metavar="live|PATH", help="현재 기준이나 지정 파일로 명시적으로 재판정")
    args = parser.parse_args()
    try:
        rows = rescore(args.results_dir, cases_override=args.cases, audit=print)
    except ValueError as exc:
        parser.error(str(exc))
    print_summary(rows)
    return exit_status(rows)


if __name__ == "__main__":
    sys.exit(main())
