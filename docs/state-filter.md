# 상태층 조건 필터 (sb_filter)

검색(키워드·벡터)이 올린 후보 관측을 상태층 조건으로 한 번 거른다. 자동 주입·`sb recall`·`sb search`가 같은 `sb_filter.apply()`를 부른다.
질의 때는 미리 만든 조건 색인(`$SB_HOME/index/filter_index.sqlite`)을 조회만 한다.

**기본은 꺼져 있다.** 환경변수도 `config/filter.json`도 없는 PC는 필터를 넣기 전과 똑같이 동작한다 — 회수·검색 결과와 출력,
회수 서버 요청 인자, 야간 배치가 하는 일이 그대로다. 켜려면 `sb filter mode shadow`(기록만) 또는 `sb filter mode on`.

## 조건

| # | 조건 | 처리 |
|---|---|---|
| C1 | 조회 범위 `SB_ALLOWED_SCOPES` | 범위 밖·대응 모름 제외. 색인이 없어도 닫힌다. 모드와 무관 |
| C7 | 대체된 자동 메모리, 20분 내 실시간 관측 | 제외(이전부터 하던 동작). 모드와 무관 |
| C6 | `config/recall_policy.json` | 프로젝트·유형·기간 제외, scope 밖 주입 차단 |
| C3 | 사람이 연결한 `invalidates` | 주입에서 제외, 검색·recall 에서는 `⚑폐기됨` 표시 |
| C4 | 대체된 사실의 근거 관측 | 뒤로 내리고 `⚑이후 대체됨` 표시 |
| C5 | 추정 연결 `covers`(같은 주제의 더 오래된 기록) | `⚑이후 확정` 표시만 |
| C2 | 현재 scope 밖으로 확인된 관측 | 뒤로 내림. 대응을 모르면 건드리지 않는다 |

추정 연결은 제외 근거가 되지 못한다. `invalidates`는 `origin='explicit'`만 받도록 `state_link` 트리거가 막는다.

## 모드

`sb filter mode [off|shadow|on]`로 본다·바꾼다(기본 `off`). `config/filter.json`에 저장되고 데몬 재시작 없이 다음 조회부터 반영된다. 환경변수 `SB_FILTER`가 있으면 그것이 먼저다.
- `off` C1·C7만(조회 범위를 걸지 않았으면 C7뿐 — 이전부터 하던 동작) / `shadow` C1·C7만 적용하고 나머지가 했을 일(판정·사유만, 사실 본문은 남기지 않음)을 `logs/sb-filter.jsonl`에 기록 / `on` 전부 적용
- `off`에서는 응답·출력에 `filter` 항목과 `[필터]` 줄, `⚑` 표시가 붙지 않는다.
- 색인을 못 읽으면 통과시키고 응답의 `filter.status`가 `degraded`가 된다(C1만 닫힌다).

## 명령

```bash
sb filter build [--full] [--no-derive]   # 색인 생성
sb filter stats                          # 색인 시각·연결 수·대응 못 찾은 프로젝트(관측 많은 순)
sb filter explain <관측id> [--scope S]    # 목적별(주입·recall·검색) 판정
sb state link --state <id> --obs 1,2 --relation invalidates|evidence
sb search '<질의>' --no-filter           # 필터 없이 비교
```

색인은 야간 배치(`filter-index` 단계)와 `sb state accept`·`link` 뒤에 자동으로 다시 만든다 — **모드가 `off`가 아니거나 색인 파일이 이미 있을 때만**이다.
꺼 둔 PC에서는 아무것도 만들지 않는다(`sb filter build --if-enabled`).

파생 연결 계산이 오래 걸리면 60초마다(`SB_FILTER_CHECKPOINT_S`) 지금까지의 색인을 저장한다. 야간 배치의 시간 제한(900초)에 끊겨도
계산을 마친 사실은 남고, 다음 생성이 남은 사실부터 이어서 한다. 중간 저장본에는 `meta.partial=1`이 남는다.

`state_link` 표는 `sb state migrate`로 생긴다(운영 DB는 승인 플래그 필요). 표가 없어도 필터와 색인 생성은 동작하고 `sb state link`만 막힌다.

## 조회 범위 (`SB_ALLOWED_SCOPES`)

쉼표로 구분한 scope 목록. 걸려 있으면 그 scope에 속한 project의 관측만 내보낸다(모드와 무관, 대응을 모르는 관측도 제외).
값은 있는데 scope가 하나도 없으면(`,` 등) 아무것도 내보내지 않는다.

- scope 비교: 이름형 scope는 이름 규칙(대소문자·`_`/`-`·공백을 같게 봄)으로, 경로형·git 주소형은 글자 그대로 비교한다.
  경로는 상태층에 적힌 것과 같은 꼴(`sb scope`가 보여 주는 값)로 적는다.
- 범위 밖 scope의 사실이 연결된 관측은 판정(표시·뒤로 내림)만 적용하고 그 사실의 본문·키는 붙이지 않는다.
- 조회 범위를 건 요청에는 회수 서버가 늘 `filter` 항목으로 답한다. 이 항목이 없는 응답(필터를 모르는 옛 서버 — 갱신 뒤
  아직 다시 띄우지 않은 것)은 훅·`sb recall`·`sb context`가 쓰지 않는다. 갱신한 뒤에는 `sb_recalld.py stop` → `ensure`.

**한계 — 판정 단위는 project 이름이다.** 관측은 claude-mem project(세션 cwd의 폴더 이름)만 갖고 있어, 색인의 project ↔ scope
대응표로 판정한다. 그래서 다음 경우에는 범위 밖 기록이 섞여 나올 수 있다.
- 이름이 같은 폴더가 서로 다른 scope에 있을 때: 그 project가 속한 scope 중 하나라도 허용되면 통과한다.
- 경로형 scope를 project에 잇는 단계(`scope_path`)는 폴더 이름을 이름 규칙으로 맞춘다 — `my_app`과 `my-app`은 같은 project로 본다.
- 한 project에 이 기기에 없는 경로의 세션(다른 기기에서 병합된 것, 옮기거나 지운 폴더)이나 cwd가 비어 있는 세션이 섞여 있을 때:
  그 세션들은 대응표에 반영되지 않아, 같은 이름의 project가 허용 scope에 대응되면 함께 통과한다.

엄격한 격리가 필요하면 범위에 넣을 폴더 이름이 다른 곳과 겹치지 않게 하고, `sb filter stats`·`sb filter explain <id>`의
`project_scopes`로 대응을 확인한다. 관측마다 세션 cwd로 scope를 판정하는 방식은 아직 넣지 않았다.

project ↔ scope 대응은 색인에 있으므로 **조회 범위를 쓰려면 `sb filter build`를 한 번 돌려 색인을 만들어 둔다** — 색인이 없으면 모두 닫힌다.
색인 파일이 생긴 뒤로는 야간 배치가 갱신한다.

| 경로 | 적용 |
|---|---|
| 자동 주입(`hooks/sb_recall.py` → 회수 서버) | 서버가 적용 |
| 자동 주입의 워커 폴백(회수 서버가 답하지 못할 때) | 훅이 같은 필터를 건다. 필터를 못 쓰면 넣지 않는다 |
| 오류 회수(`hooks/sb_error_recall.py`) | 서버에 범위를 넘긴다. 인자를 못 만들면 회수하지 않는다 |
| `sb context`의 관련 기록 | 서버에 범위를 넘긴다. 인자를 못 만들면 그 구역을 내지 않는다 |
| `sb recall`, `sb search '<질의>'` | 적용 |

적용되지 않는 것: scope를 직접 지정해 상태층을 읽는 조회(`sb search --mode …`, `sb state head|history`, `sb context`의 사실·미결·규칙 구역)와
`sb timeline`. 이들은 관측 후보를 검색하는 길이 아니라 지정한 scope·기간을 그대로 읽는다.

## 자동 주입 제외 (`SB_RECALL_INJECT_EXCLUDE`)

project 접두어 목록(쉼표 구분, 기본 없음). 사람이 검토하지 않은 기록이 쌓이는 project를 적어 두면 그 기록은 자동 주입에서 빠진다
(`sb recall`로 직접 찾는 것은 그대로). 목록을 건 PC에서는 project를 알 수 없는 기록도 함께 빠진다.
프롬프트 자동 주입(회수 서버·워커 폴백)과 오류 회수 훅에 같이 걸린다.

## 프로젝트 ↔ scope 대응

관측은 claude-mem project(세션 cwd의 폴더 이름)만 갖고 있어, 색인이 project ↔ scope 대응표를 만든다.
출처: 별칭 파일(이름·경로 항목), 세션에 남은 실제 cwd, 상태층의 경로형·이름형 scope.
git 주소형 scope를 끝 이름으로 맞추는 추측은 하지 않는다 — `config/project_aliases.json`에 등록해야 이어진다.
다른 기기에서 병합된 세션은 cwd가 이 기기에 없어 대응이 안 생긴다(`sb filter stats`의 `unmapped_top` 참고). 별칭을 등록한 뒤 `sb filter build`를 돌리면 새로 이어진 scope의 사실만 파생 연결을 계산한다.

## 파생 연결(covers) 규칙

사실 본문으로 같은 scope의 프로젝트를 벡터 검색한 상위 20건 중, 유사도 0.65 이상(`SB_FILTER_COVERS_MIN`)이고
사실 본문의 드문 명사가 2개 이상 겹치며 사실보다 먼저 생긴 관측만 연결한다(사실당 최대 30건).
한 번 계산한 사실은 다시 계산하지 않는다(`--full`로 전부 다시).

## scope 정책 파일

```json
{ "<scope_id>": { "exclude_projects": ["test"], "exclude_types": ["discovery"], "max_age_days": 180, "inject_cross_scope": false } }
```

## 아직 훅에 남아 있는 조건

자기 세션 기록 제외와 "다른 프로젝트 기록은 제목 단어 2개 이상 겹칠 때만"은 프롬프트·세션 정보가 필요해 `hooks/sb_recall.py`에 그대로 있다.
