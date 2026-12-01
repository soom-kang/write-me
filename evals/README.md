# 회귀 평가

`docs/design.md`의 버전별 검증 입력을 저장소에 고정해, 지침을 바꾼 뒤 같은 입력으로 다시 확인합니다.

| 파일 | 역할 |
|---|---|
| `cases.json` | 사례별 입력, 호출 기대값, 형식(`bullets`·`prose`·`unchanged`·`any`), 필수·금지 정규식, 사람이 판단할 rubric |
| `check.py` | 저장된 결과를 결정적으로 다시 판정 |
| `run.py` | Claude Code·Codex CLI로 사례를 실행하고 결과를 `results/<label>/`에 저장 |
| `test_check.py` | 과거 판정을 재현하고 합성 기술 문서의 정상 출력과 상태를 격상한 출력을 구분하는지 확인 |
| `test_run.py` | 합성 JSONL과 로컬 가짜 CLI로 실행 증거와 종료 코드를 검증 |

## 실행

Python 3.10 이상의 표준 라이브러리만 사용합니다. 각 회차는 빈 임시 디렉터리와 새 세션에서 실행합니다.

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s evals -p 'test_*.py' -v
```

```bash
python3 evals/run.py --cli claude,codex --runs 3
```

```bash
python3 evals/check.py evals/results/<label>
```

- `--case <id>`를 반복해 일부 사례만 실행합니다.
- `--runs`와 `--jobs`에는 양의 정수를 지정합니다. 실행마다 새 `--label`을 쓰세요. 생략하면 Skill 버전과 시작 시각을 사용합니다.
- Claude Code는 기본으로 저장소의 `skills/write-me`를 임시 프로젝트 Skill로 복사하고 `--setting-sources project`로 실행합니다. 따라서 사용자 Skill과의 선택 경쟁은 빠집니다. 과거 검증과 같은 조건이 필요하면 `--claude-skills installed`를 씁니다.
- Codex도 기본으로 저장소 Skill을 임시 git 저장소의 `.agents/skills`에 복사해 실행합니다. 사용자 설치본을 쓰려면 `--codex-skills installed`를 씁니다(저장소와 다르면 경고).
- `--skill-dir <path>`로 프로젝트 모드에 복사할 패키지를 바꿉니다. 모델과 추론 수준을 고정할 때는 CLI별로 실행하고 `--model`과 `--effort`를 지정합니다.
- `evals/baselines/`에는 버전별 실행 요약을 commit합니다.
- 실행에는 모델 사용량이 듭니다. 전체 17개 사례를 두 CLI에서 한 번씩 돌리면 34회 요청입니다. 변경 전후를 각각 실행하면 68회 요청입니다.

```bash
python3 evals/run.py --cli codex --case already-natural --skill-dir /path/to/skills/write-me \
  --model "$MODEL" --effort "$EFFORT" --label codex-before
```

## 판정 범위

새 결과는 프로세스가 종료 코드 `0`을 반환하고 성공 종료 이벤트와 비어 있지 않은 최종 응답이 있어야 통과합니다. Claude Code는 `Skill` 또는 `Read`의 요청 ID와 성공 결과를 맞춥니다. `Skill` 호출에는 파일 경로가 없을 수 있습니다. Codex는 `cat`, `sed`, `head`, `tail`, `nl`을 직접 실행한 명령에서 정적으로 지정한 파일을 각각 확인합니다. 호출 성공을 확인하려면 선택한 패키지의 `SKILL.md`가 파일 목록에 있고 명령의 완료 이벤트에 종료 코드 `0`과 출력이 있어야 합니다. 선택한 패키지 외의 `write-me/SKILL.md`를 읽거나 읽기에 실패하면 `FAIL`입니다.

파이프, 조건문, 동적 파일 인자 등에서 진입점을 읽었을 가능성이 있어도 각 읽기의 성공을 확인할 수 없으면 `NOT_RUN`으로 표시합니다. 이 규칙은 호출을 기대하지 않는 사례에도 적용됩니다. 검색, 목록 표시, 경로 언급은 읽기 성공의 근거로 쓰지 않습니다. 파서는 알려진 명령 형태에서 증거를 추출하며, 임의의 스크립트나 셸 표현식이 실행한 동작 전체를 판별하는 기능은 없습니다.

`meta.json`에는 실행 행렬, 패키지·평가 파일 해시, Git 상태, CLI 버전, 모델·추론 수준 요청값이 남습니다. 회차 파일에는 확인된 읽기 상태, 프로세스 및 종료 이벤트 상태, 최종 응답과 CLI 이벤트에서 확인한 모델을 기록합니다. 모델이 관측되지 않으면 배열을 비워 둡니다. CLI 원본 로그와 stderr는 저장 대상에서 제외합니다.

`check.py`는 `meta.json`의 각 CLI·사례·회차에 맞는 결과 파일을 확인합니다. 새 스키마에서는 CLI와 `skill_source`에 맞는 도구·경로인지, 읽기 상태가 `invoked`와 일치하는지 확인합니다. 빠진 회차는 `MISSING`, 중복 ID·경로 불일치·행렬 밖 결과는 `UNEXPECTED`로 표시합니다. `schema`가 없는 과거 파일에는 당시 판정 규칙을 적용합니다. 콘솔에는 검사 이름, 조건 번호, 줄 번호 등 판정 메타데이터만 표시합니다. 최종 응답은 회차 JSON에서 확인할 수 있습니다. 두 명령의 종료 코드는 전부 통과하면 `0`, 실패하거나 증거가 불완전하면 `1`, 잘못된 옵션이나 입력 파일이면 `2`입니다.

`unchanged`는 원문과 최종 응답을 직접 비교하며 응답 끝에 전송용 개행 한 개(`LF` 또는 `CRLF`)를 허용합니다. 본문 공백과 빈 줄, 원문에 있는 Markdown을 그대로 비교합니다. 불릿 분리, 산문 유지, 보호 정보, 금지 표현은 사례별 조건을 적용합니다. 의미 보존과 새 인과관계는 `rubric`을 보고 사람이 확인하거나 별도 문맥의 모델로 검토합니다.

사례를 추가할 때는 실패를 재현하는 입력을 먼저 넣고, 지침을 고친 뒤 같은 사례로 확인합니다. 실패한 출력은 `test_check.py`에 넣어 판정 기준이 그 실패를 잡는지 고정합니다.

기술 문서 사례는 날짜·수치·환경 이름과 몇 가지 명백한 상태 격상을 결정적으로 확인합니다. 어느 결정에 날짜가 적용되는지, 연결 실패와 기능 검증 결과를 잘 구분했는지처럼 문맥이 필요한 판단은 rubric으로 확인합니다. [0.4.1 비교 결과](baselines/0.4.1.md)
