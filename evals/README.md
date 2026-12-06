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

### 저장된 회차 다시 채점하기

`schema: 3`부터 runner는 실행에 사용한 `cases.json`의 원래 bytes를 결과 디렉터리의 `cases.snapshot.json`에 저장합니다. checker는 기본으로 manifest의 파일명과 SHA-256을 대조한 뒤 이 사본으로 채점합니다. `recorded_cases`와 `scored_cases`는 각각 실행 당시와 이번 판정의 기준 해시입니다. `recorded_checker`와 `scoring_checker`도 함께 표시하며, `checker=changed`이면 같은 사례라도 checker 구현은 달라졌습니다.

- 사본이 없거나 해시가 다르면 기본 채점을 중단합니다. 당시 파일이 있으면 `python3 evals/check.py evals/results/<label> --cases /path/to/original.json`으로 해시를 검증해 복구할 수 있습니다.
- 이전 manifest에 기준 해시가 있으면 현재 파일과 일치할 때만 기본 채점을 진행합니다. 해시가 없는 결과는 `criteria=legacy-unverified`로 표시합니다.
- 기준을 의도적으로 바꿀 때는 `--cases live` 또는 `--cases PATH`를 지정합니다. 해시가 다른 기준은 `criteria=reanalysis`로 표시합니다. 검증된 원본이 있으면 실행한 사례의 prompt와 `explicit` 태그를 비교해 입력이 달라진 경우 중단합니다. 원본을 확보할 수 없는 과거 회차는 `inputs=unverified`로 표시합니다. 재채점은 저장된 회차와 manifest를 수정하지 않습니다.

해시는 실행 당시 기록과의 일관성을 검사합니다. manifest와 사본을 함께 바꾼 경우의 진위 확인에는 별도로 보관한 해시가 필요합니다.

- `--case <id>`를 반복해 일부 사례만 실행합니다.
- `--runs`와 `--jobs`에는 양의 정수를 지정합니다. 실행마다 새 `--label`을 쓰세요. 생략하면 Skill 버전과 시작 시각을 사용합니다.
- Claude Code는 기본으로 저장소의 `skills/write-me`를 임시 프로젝트 Skill로 복사하고 `--setting-sources project`로 실행합니다. 따라서 사용자 Skill과의 선택 경쟁은 빠집니다. 과거 검증과 같은 조건이 필요하면 `--claude-skills installed`를 씁니다.
- Codex도 기본으로 저장소 Skill을 임시 git 저장소의 `.agents/skills`에 복사해 실행합니다. 사용자 설치본을 쓰려면 `--codex-skills installed`를 씁니다(저장소와 다르면 경고).
- `--skill-dir <path>`로 프로젝트 모드에 복사할 패키지를 바꿉니다. 모델과 추론 수준을 고정할 때는 CLI별로 실행하고 `--model`과 `--effort`를 지정합니다.
- `evals/baselines/`에는 버전별 실행 요약을 commit합니다.
- 전체 23개 사례를 두 CLI에서 한 번씩 실행하면 46회, 각각 세 번씩 실행하면 138회 요청합니다.

```bash
python3 evals/run.py --cli codex --case already-natural --skill-dir /path/to/skills/write-me \
  --model "$MODEL" --effort "$EFFORT" --label codex-before
```

설치된 Codex Skill의 명시 호출과 미호출을 함께 확인하려면 다음 두 사례를 실행합니다. `explicit` 태그가 있는 사례에서는 runner가 입력 앞에 Codex의 `$write-me` 또는 Claude Code의 `/write-me`를 붙입니다.

```bash
python3 evals/run.py --cli codex --codex-skills installed \
  --case explicit-already-natural --case arithmetic
```

## 판정 범위

새 결과는 프로세스가 종료 코드 `0`을 반환하고 성공 종료 이벤트와 비어 있지 않은 최종 응답이 있어야 통과합니다. Claude Code는 한 CLI 프로세스 안에서 `Skill` 또는 `Read` 요청 ID와 성공 결과를 짝짓습니다. 이벤트에 세션 ID가 둘 이상 나타나면 성공 종료가 있어도 `mixed_session`으로 기록하고 해당 회차를 `NOT_RUN` 처리합니다. 일부 이벤트에 세션 ID가 없는 스트림도 지원합니다. 이름만 있는 `Skill(write-me)` 성공은 그 이름의 호출을 확인합니다. 설치 파일의 동일성은 별도 해시로 검사하며, 해당 회차에서 선택한 경로의 증거는 `Read` 또는 아래의 프로젝트 슬래시 확장에서 확인합니다.

Codex는 `cat`, `sed`, `head`, `tail`, `nl` 직접 실행에서 선택한 패키지의 `SKILL.md` 경로, 명령 ID, 종료 코드 0과 비어 있지 않은 출력을 확인합니다. 여러 파일에 걸친 `sed` 줄 범위와 `head`·`tail`은 다른 파일만 출력해도 성공할 수 있습니다. 이런 실행은 `multifile_range: missing`으로 남기고, 같은 진입점에 대한 별도 읽기나 본문 주입이 있어야 호출을 확인합니다. 지원하는 전체 파일 읽기(예: `cat`, `sed -n '1,$p'`)와 단일 파일 범위 출력은 기존 방식으로 확인합니다. 다른 패키지의 진입점을 읽거나 명령이 실패하면 `FAIL`입니다.

Codex가 Skill 본문을 모델 입력에 직접 넣을 때는 셸 명령이 없어도 호출을 확인할 수 있습니다. runner는 `exec --json`의 thread ID와 작업 디렉터리로 해당 세션을 찾습니다. 그 회차의 원래 프롬프트 뒤, 모델이 응답하거나 도구를 쓰기 전에 들어온 별도의 `<skill>` 메시지에서 이름, 경로, 본문 전체를 선택한 `SKILL.md`와 대조합니다. 입력에 붙은 `$write-me`나 모델의 자기 보고만으로는 호출을 인정하지 않습니다.

Claude Code는 `/write-me`를 처리할 때 도구 호출 없이 Skill을 펼칠 수 있습니다. `schema: 4`부터 프로젝트 모드의 명시 호출에는 새 UUID를 지정하고 해당 임시 프로젝트의 Claude transcript 하나만 확인합니다. 성공 종료 이벤트의 세션 ID, 입력 인자, 명령 메시지와 바로 연결된 `isMeta` 사용자 메시지, Skill 경로와 frontmatter를 제외한 본문, 확장 끝의 인자가 일치해야 `slash_context: success`입니다. checker는 읽은 패키지 해시와 manifest도 대조합니다. 등록 목록, 명령 이름, 응답 문구만으로는 이 증거를 만들 수 없습니다.

이 관측 방식은 Claude Code 2.1.333의 일반 Markdown Skill 확장 형식에서 확인했습니다. CLI가 명시 호출의 합성 transcript를 로컬 Claude 세션 저장소에 남깁니다. runner는 그 본문을 결과 디렉터리에 복사하지 않습니다. 다른 Claude 회차는 세션 저장을 끕니다. transcript가 없거나 지원하는 구조를 확인할 수 없고 별도의 성공한 도구 증거도 없으면 명시 호출은 `NOT_RUN`입니다. 관측한 본문이나 경로가 다르면 `FAIL`입니다. 설치본 모드에서는 도구 증거만 사용합니다.

회차 JSON의 `reads`에서 `tool: "skill_context"`의 `status`는 본문 일치 시 `success`, 완료된 회차에서 주입이 없으면 `absent`입니다. 경로나 본문이 다르면 `failed`로 기록하고 회차를 `FAIL` 처리합니다. 세션이 없거나 불완전하면 `missing`이며, 별도로 성공한 파일 읽기 증거가 없으면 `NOT_RUN`입니다.

`sed -n`은 줄 범위를 출력하는 정적 인자를 확인합니다. 하나의 인자에 `64,82p;125,140p`처럼 그런 범위가 여럿 들어갈 수 있습니다. 파이프, 조건문, 동적 파일 인자 등에서 진입점을 읽었을 가능성이 있어도 각 읽기의 성공을 확인할 수 없으면 `NOT_RUN`으로 표시합니다. 이 규칙은 호출을 기대하지 않는 사례에도 적용됩니다. 검색, 목록 표시, 경로 언급은 읽기 성공의 근거로 쓰지 않습니다. 파서는 알려진 명령 형태에서 증거를 추출하며, 임의의 스크립트나 셸 표현식이 실행한 동작 전체를 판별하는 기능은 없습니다.

`schema: 5`부터 Claude Code 프로젝트 명시 호출의 `execution.session_binding`에는 요청한 UUID, 스트림에서 관측한 UUID 목록, 해석할 수 없는 세션 ID의 관측 여부가 남습니다. checker는 이 값과 회차의 종료 이벤트 UUID를 대조합니다. 다른 UUID가 관측되면 `session_mismatch`, 확인할 수 있는 UUID가 없거나 지원하지 않는 세션 ID가 있으면 `session_unverified`입니다. 두 경우 모두 종료 상태, 응답, 도구와 슬래시 근거를 함께 보류하고 해당 회차를 `NOT_RUN` 처리합니다. 일부 이벤트의 UUID가 빠져도 관측된 UUID가 요청과 일치하면 같은 스트림의 성공한 도구를 인정할 수 있습니다. 슬래시 확장에는 여전히 일치하는 성공 종료 이벤트 UUID가 필요합니다.

`meta.json`에는 실행 행렬, 패키지·평가 파일 해시, Git 상태, CLI 버전, 모델·추론 수준 요청값이 남습니다. 회차 파일에는 확인된 읽기 상태, 프로세스 및 종료 이벤트 상태, 최종 응답과 CLI 이벤트에서 확인한 모델을 기록합니다. Codex는 본문 주입을 관측할 수 있도록 세션을 로컬 `$CODEX_HOME/sessions`(기본 `~/.codex/sessions`)에 저장합니다. 평가 결과 디렉터리에는 원본 세션이나 stderr를 복사하지 않습니다. `schema: 2`부터 Codex의 본문 주입 관측값이 필수입니다. 이전 스키마는 저장 당시의 관측 범위로 채점하며, `schema: 4`의 Claude 회차에서 요청 UUID를 복원할 수 없습니다.

`check.py`는 `meta.json`의 각 CLI·사례·회차에 맞는 결과 파일을 확인합니다. 새 스키마에서는 CLI와 `skill_source`에 맞는 도구·경로인지, 읽기 상태가 `invoked`와 일치하는지 확인합니다. 빠진 회차는 `MISSING`, 중복 ID·경로 불일치·행렬 밖 결과는 `UNEXPECTED`로 표시합니다. `schema`가 없는 과거 파일에는 당시 판정 규칙을 적용합니다. 콘솔에는 검사 이름, 조건 번호, 줄 번호 등 판정 메타데이터만 표시합니다. 최종 응답은 회차 JSON에서 확인할 수 있습니다. 두 명령의 종료 코드는 전부 통과하면 `0`, 실패하거나 증거가 불완전하면 `1`, 잘못된 옵션이나 입력 파일이면 `2`입니다.

`unchanged`는 원문과 최종 응답을 직접 비교하며 응답 끝에 전송용 개행 한 개(`LF` 또는 `CRLF`)를 허용합니다. 본문 공백과 빈 줄, 원문에 있는 Markdown을 그대로 비교합니다. 불릿 분리, 산문 유지, 보호 정보, 금지 표현은 사례별 조건을 적용합니다. 의미 보존과 새 인과관계는 `rubric`을 보고 사람이 확인하거나 별도 문맥의 모델로 검토합니다.

사례를 추가할 때는 실패를 재현하는 입력을 먼저 넣고, 지침을 고친 뒤 같은 사례로 확인합니다. 실패한 출력은 `test_check.py`에 넣어 판정 기준이 그 실패를 잡는지 고정합니다.

기술 문서 사례는 날짜·수치·환경 이름과 몇 가지 명백한 상태 격상을 결정적으로 확인합니다. 어느 결정에 날짜가 적용되는지, 연결 실패와 기능 검증 결과를 잘 구분했는지처럼 문맥이 필요한 판단은 rubric으로 확인합니다. [0.4.1 비교 결과](baselines/0.4.1.md)
