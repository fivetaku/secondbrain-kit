# 상태층 조건 필터 (sb_filter)

검색(키워드·벡터)이 올린 후보 관측을 상태층 조건으로 한 번 거른다. 자동 주입·`sb recall`·`sb search`가 같은 `sb_filter.apply()`를 부른다.
질의 때는 미리 만든 조건 색인(`$SB_HOME/index/filter_index.sqlite`)을 조회만 한다.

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

`sb filter mode [off|shadow|on]`로 본다·바꾼다(기본 `shadow`). `config/filter.json`에 저장되고 데몬 재시작 없이 다음 조회부터 반영된다. 환경변수 `SB_FILTER`가 있으면 그것이 먼저다.
- `off` C1·C7만 / `shadow` C1·C7만 적용하고 나머지가 했을 일을 `logs/sb-filter.jsonl`에 기록 / `on` 전부 적용
- 색인을 못 읽으면 통과시키고 응답의 `filter.status`가 `degraded`가 된다(C1만 닫힌다).

## 명령

```bash
sb filter build [--full] [--no-derive]   # 색인 생성. 야간 배치(filter-index 단계)와 sb state accept·link 뒤에 자동 실행
sb filter stats                          # 색인 시각·연결 수·대응 못 찾은 프로젝트(관측 많은 순)
sb filter explain <관측id> [--scope S]    # 목적별(주입·recall·검색) 판정
sb state link --state <id> --obs 1,2 --relation invalidates|evidence
sb search '<질의>' --no-filter           # 필터 없이 비교
```

`state_link` 표는 `sb state migrate`로 생긴다(운영 DB는 승인 플래그 필요). 표가 없어도 필터와 색인 생성은 동작하고 `sb state link`만 막힌다.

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
