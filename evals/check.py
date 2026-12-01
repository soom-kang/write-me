"""cases.json의 기대 조건으로 실행 결과를 결정적으로 판정합니다.

사용:
    python3 evals/check.py evals/results/<label>
meta.json의 기대 행렬을 기준으로 저장된 결과를 다시 판정합니다.
"""

import argparse
import json
import re
import sys
from pathlib import Path

CASES_PATH = Path(__file__).with_name("cases.json")
CLIS = ("claude", "codex")
SCHEMA = 1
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


def read_object(path, description):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{description}을(를) 읽을 수 없습니다.") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{description}은(는) JSON 객체여야 합니다.")
    return data


def load_cases(path=CASES_PATH):
    data = read_object(Path(path), "cases.json")
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("cases.json에 사례가 필요합니다.")
    indexed = {}
    for case in cases:
        case_id = case.get("id") if isinstance(case, dict) else None
        if not isinstance(case_id, str) or not SAFE_NAME.fullmatch(case_id) or case_id in indexed:
            raise ValueError("cases.json에 잘못되었거나 중복된 사례 ID가 있습니다.")
        expect = case.get("expect")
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
    if status not in ("success", "failed", "missing"):
        return False
    if cli == "claude" and tool == "Skill":
        return target == "write-me"
    if cli == "codex" and tool == "shell":
        return target == "unresolved" and status == "missing"
    tools = ("Read",) if cli == "claude" else CODEX_READ_TOOLS
    return tool in tools and (target in paths or (target == "other_path" and status == "failed"))


def score_record(case, record, *, skill_source=None):
    if not isinstance(record, dict):
        return [("execution", "NOT_RUN", "회차 증거 없음")]
    output, invoked = record.get("output", ""), record.get("invoked")
    if not isinstance(output, str) or (invoked is not None and type(invoked) is not bool):
        return [("execution", "NOT_RUN", "응답 또는 호출 값의 형식 오류")]
    if "schema" not in record:
        return check(case, invoked, output, legacy=True)
    if type(record["schema"]) is not int or record["schema"] != SCHEMA:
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
    if terminal == "failed":
        return [("execution", "FAIL", "CLI 종료 이벤트 실패")]
    if terminal != "success":
        return [("execution", "NOT_RUN", "성공한 CLI 종료 이벤트 없음")]

    reads = record.get("reads")
    cli = record.get("cli")
    if cli not in CLIS or skill_source not in ("project", "installed"):
        return [("read", "NOT_RUN", "CLI 또는 Skill 설치 모드 증거 없음")]
    paths = READ_PATHS[cli][skill_source]
    if not isinstance(reads, list) or any(not valid_read(read, cli, paths) for read in reads):
        return [("read", "NOT_RUN", "읽기 증거가 CLI 또는 Skill 설치 모드와 불일치")]
    verified = {read["target"] for read in reads if read["status"] == "success"}
    if "skill_paths" in record and record["skill_paths"] != sorted(verified - {"write-me"}):
        return [("read", "NOT_RUN", "Skill 경로 목록과 읽기 증거 불일치")]
    if any(read["status"] == "failed" for read in reads):
        return [("read", "FAIL", "읽기 실패 또는 다른 Skill 경로")]
    if any(read["status"] == "missing" for read in reads):
        return [("read", "NOT_RUN", "읽기 완료 증거 없음")]
    if invoked is not bool(verified):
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
    if "schema" in data and (type(data["schema"]) is not int or data["schema"] != SCHEMA):
        raise ValueError("지원하지 않는 결과 schema입니다.")


def rescore(results_dir):
    cases = load_cases()
    directory = Path(results_dir)
    meta_path = directory / "meta.json"
    meta = read_object(meta_path, "meta.json")
    validate_schema(meta)
    clis, case_ids, runs = matrix_values(meta, cases)
    sources = {}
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
        if path == meta_path:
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
            results = score_record(cases[case_id], record, skill_source=sources.get(cli))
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
    args = parser.parse_args()
    try:
        rows = rescore(args.results_dir)
    except ValueError as exc:
        parser.error(str(exc))
    print_summary(rows)
    return exit_status(rows)


if __name__ == "__main__":
    sys.exit(main())
