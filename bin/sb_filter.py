#!/usr/bin/env python3
"""상태층 조건 필터 — 검색(키워드·벡터)이 올린 후보 관측을 세컨브레인 상태층 조건으로 거른다.

검색은 후보만 대고 판정은 여기서 한다. 자동 주입(sb_recalld)·sb recall·sb search 가 같은 apply() 를 부른다.
질의 시점에는 미리 만든 조건 색인(index/filter_index.sqlite)을 조회만 한다 — LLM·임베딩 호출 없음.

조건(적용 순서):
  C1 조회 범위   호출자가 넘긴 허용 scope 밖은 제외. 색인이 없어도 닫힌다(유일한 fail-closed)
  C7 기존 조건   대체된 자동 메모리, 20분 내 실시간 관측 제외(이전과 같은 동작, 위치만 여기로)
  C6 scope 정책  config/recall_policy.json 의 제외 프로젝트·유형·기간·scope 밖 주입 차단
  C3 명시 폐기   사람이 연결한 invalidates → 주입에서 제외, 검색에서는 표시
  C4 버전 대체   대체된 상태 버전의 evidence 관측 → 뒤로 내리고 표시
  C5 이후 확정   추정 연결 covers(같은 주제의 더 오래된 기록) → 표시만
  C2 scope 귀속  현재 scope 밖으로 확인된 관측 → 뒤로 내림(대응을 모르면 건드리지 않는다)

추정(derived) 연결은 제외 근거가 되지 못한다 — 표시까지만 한다. 원본(관측·벡터)은 아무것도 지우지 않는다.

SB_FILTER = off | shadow | on (기본 off). 환경변수가 없으면 config/filter.json 의 mode 를 쓴다(`sb filter mode on`)
  off     C1·C7 만 적용 — 설정이 없는 PC 는 필터를 넣기 전과 똑같이 동작한다(조회 범위를 안 걸었으면 C1 도 없다)
  shadow  C1·C7 만 적용하고, 나머지 조건이 했을 일을 logs/sb-filter.jsonl 에 남긴다
  on      전부 적용

  sb filter build [--full] [--no-derive] [--if-enabled]
                                           조건 색인 생성(파생 연결은 새 사실만, --full 이면 전부 다시).
                                           --if-enabled: 모드가 off 이고 색인 파일도 없으면 아무것도 하지 않는다(야간 배치용)
  sb filter explain <관측 id> [--scope S]  이 관측이 왜 통과·표시·제외되는지
  sb filter stats                          색인 시각·건수·대응 못 찾은 프로젝트 수
  sb filter mode [off|shadow|on]           모드 보기·바꾸기
"""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sb_config  # noqa: E402
import sb_scope  # noqa: E402

RULE_VERSION = 1


def _env_float(name: str, default: float) -> float:
    """숫자 환경변수. 값이 잘못돼도 이 모듈을 불러오는 쪽(회수 서버·훅)이 죽지 않게 기본값으로 내려간다."""
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


FRESH_MINUTES = 20            # 이보다 새 실시간 관측은 회상이 아니라 진행 중인 작업이다(sb_recalld 와 같은 기준)
COVERS_TOP = 20               # 사실 본문으로 벡터 검색해 볼 후보 수
COVERS_MAX = 30               # 사실 하나에 붙일 수 있는 파생 연결 상한
COVERS_MIN_SIM = _env_float('SB_FILTER_COVERS_MIN', 0.65)   # 벡터 유사도 문턱(1 - 거리)
COVERS_MIN_SHARED = 2         # 사실 본문의 드문 명사가 이만큼 관측에도 있어야 한다
RARE_DF = 0.10                # 전체 기록의 이 비율 미만에만 나오는 단어를 드문 단어로 본다(sb_recalld 와 같은 값)
PRE_FILTER_MAX = 20           # 허용 project 가 이 수 이하면 벡터 검색을 where 로 미리 좁힐 수 있다(호출자 참고용)
DROP_PURPOSES = ('inject', 'context')     # 명시 폐기를 '제외'로 처리하는 목적. recall·search 는 표시만 한다
FRESH_PURPOSES = ('inject', 'recall', 'context')
MODES = ('off', 'shadow', 'on')
MAX_LOG_BYTES = 2_000_000     # logs/sb-filter.jsonl 상한(판정 기록만 — 사실 본문은 남기지 않는다)
DEFAULT_MODE = 'off'          # 설정이 없으면 꺼짐 — 켜는 것은 사용자가 고른다(`sb filter mode shadow|on`)
CHECKPOINT_SECONDS = _env_float('SB_FILTER_CHECKPOINT_S', 60.0)   # 색인 생성 중 중간 저장 간격


def mode_path() -> Path:
    return Path(os.environ.get('SB_FILTER_CONFIG') or sb_config.sb_path('config', 'filter.json')).expanduser()


def mode() -> str:
    """SB_FILTER 환경변수 > config/filter.json 의 mode > off. 파일은 호출마다 읽어 데몬 재시작 없이 반영된다."""
    value = (os.environ.get('SB_FILTER') or '').strip().lower()
    if not value:
        try:
            with open(mode_path(), encoding='utf-8') as f:
                value = str((json.load(f) or {}).get('mode') or '').strip().lower()
        except (OSError, ValueError, AttributeError):
            value = ''
    return value if value in MODES else DEFAULT_MODE


def set_mode(value: str) -> Dict[str, Any]:
    if value not in MODES:
        raise ValueError('mode must be one of %s' % (MODES,))
    path = mode_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    previous = data.get('mode')
    data.update(mode=value, changed_at=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    os.replace(tmp, path)
    out = {'status': 'ok', 'mode': value, 'previous': previous, 'config': str(path), 'effective': mode()}
    if os.environ.get('SB_FILTER'):
        out['warning'] = 'SB_FILTER 환경변수(%s)가 설정 파일보다 먼저 적용된다' % os.environ['SB_FILTER']
    return out


def index_path() -> Path:
    return Path(os.environ.get('SB_FILTER_INDEX') or sb_config.sb_path('index', 'filter_index.sqlite')).expanduser()


def policy_path() -> Path:
    return Path(os.environ.get('SB_RECALL_POLICY') or sb_config.sb_path('config', 'recall_policy.json')).expanduser()


def log_path() -> Path:
    return Path(os.environ.get('SB_FILTER_LOG') or sb_config.sb_path('logs', 'sb-filter.jsonl')).expanduser()


def state_db() -> Path:
    return Path(os.environ.get('SB_STATE_DB') or sb_config.sb_path('state.db')).expanduser()


def claude_mem_db() -> Path:
    return Path(os.environ.get('SB_CLAUDE_MEM_DB') or sb_config.claude_mem_db()).expanduser()


def allowed_scopes_env() -> Optional[List[str]]:
    """SB_ALLOWED_SCOPES — 쉼표 구분. 비어 있으면 제한 없음(None).
    값은 있는데 scope 가 하나도 안 나오면(',' 등) 빈 목록 = 아무것도 허용하지 않는다(닫힘)."""
    raw = os.environ.get('SB_ALLOWED_SCOPES')
    if raw is None or not raw.strip():
        return None
    return [s.strip() for s in raw.split(',') if s.strip()]


ALLOW_NONE = '-'              # 요청 인자에서 '허용 scope 없음'을 나타내는 값 — 빈 문자열은 인자 해석에서 사라질 수 있다


def encode_allowed(allowed: List[str]) -> str:
    return ','.join(allowed) if allowed else ALLOW_NONE


def decode_allowed(value: Optional[str]) -> Optional[List[str]]:
    """요청 인자 allowed → 허용 scope 목록. 인자가 없으면 None(제한 없음), 있으면 비어 있어도 목록(닫힘)."""
    if value is None:
        return None
    return [s.strip() for s in value.split(',') if s.strip() and s.strip() != ALLOW_NONE]


def inject_exclude_prefixes() -> Tuple[str, ...]:
    """자동 주입에서 뺄 project 접두어(SB_RECALL_INJECT_EXCLUDE, 쉼표 구분, 기본 없음)."""
    return tuple(x.strip() for x in os.environ.get('SB_RECALL_INJECT_EXCLUDE', '').split(',') if x.strip())


def inject_excluded(project: Optional[str], prefixes: Optional[Tuple[str, ...]] = None) -> bool:
    """제외 목록이 걸려 있을 때 이 project 의 기록을 자동 주입에서 빼야 하나. project 를 모르는 기록도 뺀다."""
    prefixes = inject_exclude_prefixes() if prefixes is None else prefixes
    if not prefixes:
        return False
    return not project or any(project.startswith(p) for p in prefixes)


def enabled() -> bool:
    """색인을 만들어 둘 이유가 있는가 — 모드가 off 가 아니거나, 색인 파일이 이미 있다(조회 범위 C1 용으로 직접 만든 경우 포함)."""
    return mode() != 'off' or index_path().exists()


def request_params(purpose: str, scope_id: Optional[str] = None) -> Dict[str, str]:
    """회수 서버 /recall 요청에 덧붙일 필터 인자. 필터가 꺼져 있고 조회 범위도 없으면 {} — 요청이 예전과 같다."""
    allowed = allowed_scopes_env()
    if allowed is None and mode() == 'off':
        return {}
    out = {'purpose': purpose}
    if scope_id:
        out['scope'] = scope_id
    if allowed is not None:
        out['allowed'] = encode_allowed(allowed)
    return out


def range_enforced(params: Dict[str, Any], response: Dict[str, Any]) -> bool:
    """조회 범위를 건 요청에 서버가 실제로 범위를 걸었나. 필터를 모르는 옛 서버(갱신 뒤 아직 다시 띄우지 않은 것)는
    allowed 인자를 무시하고 전부 돌려준다 — 응답에 filter 항목이 없으면 걸지 않은 것으로 보고 결과를 쓰지 않는다."""
    return 'allowed' not in params or isinstance(response.get('filter'), dict)


def _ro(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return db


def _norm(scope: Optional[str]) -> str:
    return sb_scope._norm_name(scope or '')


def _scope_key(scope: Optional[str]) -> str:
    """scope 비교 키. 이름형 scope 는 이름 규칙(_norm: 대소문자·'_'/'-'·공백을 같게 본다)으로 맞추고,
    경로형·git 주소형은 글자 그대로 비교한다(경로는 끝 구분자와 OS 의 대소문자 규칙만 정리).
    이름 규칙을 경로에 쓰면 'my_app' 과 'my-app' 처럼 서로 다른 폴더가 같은 scope 로 읽힌다."""
    value = (scope or '').strip()
    if not value:
        return ''
    if sb_config.is_abs_like(value):
        return os.path.normcase(os.path.normpath(os.path.expanduser(value)))
    if '/' in value or ':' in value:
        return value
    return _norm(value)


# ---------------------------------------------------------------------------
# 대체된 자동 메모리 (sb_recalld·hooks/sb_recall 이 따로 갖고 있던 것을 한 곳으로)
# ---------------------------------------------------------------------------
def superseded_ids() -> Set[int]:
    """automemory_state.json 의 supersedes(옛 판) + 삭제된 메모리 파일의 관측 id."""
    try:
        with open(sb_config.sb_path('index', 'automemory_state.json'), encoding='utf-8') as f:
            st = json.load(f)
    except (OSError, ValueError):
        return set()
    out: Set[int] = set()
    for entry in (st.values() if isinstance(st, dict) else []):
        if isinstance(entry, dict):
            out.update(i for i in entry.get('supersedes', []) if isinstance(i, int) and not isinstance(i, bool))
            if entry.get('deleted_at'):   # 조각 분할된 메모리는 obs_ids 에 조각 관측이 모두 있다
                out.update(i for i in entry.get('obs_ids', [entry.get('obs_id')])
                           if isinstance(i, int) and not isinstance(i, bool))
    return out


# ---------------------------------------------------------------------------
# 조건 색인 (조회 전용, 메모리 적재)
# ---------------------------------------------------------------------------
class Index:
    """filter_index.sqlite 를 통째로 읽어 둔 것. 파일 mtime 이 바뀌면 다음 조회에서 다시 읽는다."""

    def __init__(self, path: Path):
        self.path = path
        self.ok = False
        self.error: Optional[str] = None
        self.built_at: Optional[str] = None
        self.facts: Dict[int, Dict[str, Any]] = {}
        self.links: Dict[int, List[Tuple[str, str, int, Optional[float]]]] = {}   # obs → [(관계, 출처, state_id, 점수)]
        self.project_scopes: Dict[str, Set[str]] = {}                              # project → {정규화한 scope}
        try:
            with closing(_ro(path)) as db:
                meta = dict(db.execute('SELECT key, value FROM meta').fetchall())
                if int(meta.get('rule_version') or 0) != RULE_VERSION:
                    raise ValueError('rule_version mismatch (rebuild with `sb filter build --full`)')
                self.built_at = meta.get('built_at')
                for r in db.execute('SELECT * FROM fact'):
                    self.facts[r['state_id']] = dict(r)
                for r in db.execute('SELECT obs_id, relation, origin, state_id, score FROM link'):
                    self.links.setdefault(r['obs_id'], []).append((r['relation'], r['origin'], r['state_id'], r['score']))
                for r in db.execute('SELECT project, scope_id FROM project_scope'):
                    self.project_scopes.setdefault(r['project'], set()).add(_scope_key(r['scope_id']))
            self.ok = True
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            self.error = str(exc)[:200]

    def scopes_of(self, project: Optional[str]) -> Optional[Set[str]]:
        """이 claude-mem project 가 속한 scope 들. 대응을 모르면 None."""
        if not project:
            return None
        return self.project_scopes.get(project)


_cache: Dict[str, Any] = {'key': None, 'index': None}
_cache_lock = threading.Lock()


def load_index() -> Index:
    path = index_path()
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        key = (str(path), None, None)
    with _cache_lock:
        if _cache['key'] != key or _cache['index'] is None:
            _cache['key'], _cache['index'] = key, Index(path)
        return _cache['index']


def load_policy(scope_id: Optional[str]) -> Dict[str, Any]:
    if not scope_id:
        return {}
    try:
        with open(policy_path(), encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    for key, value in data.items():
        if _scope_key(key) == _scope_key(scope_id) and isinstance(value, dict):
            return value
    return {}


# ---------------------------------------------------------------------------
# 판정
# ---------------------------------------------------------------------------
@dataclass
class Ctx:
    purpose: str = 'recall'                       # inject | recall | search | context
    scope_id: Optional[str] = None
    project: Optional[str] = None                 # claude-mem project(폴더 이름). scope 를 못 받았을 때의 보조
    allowed_scopes: Optional[List[str]] = None    # None = 제한 없음


@dataclass
class Result:
    kept: List[int] = field(default_factory=list)                 # 내보낼 순서(뒤로 내린 것은 끝)
    notes: Dict[int, Dict[str, Any]] = field(default_factory=dict)   # id → {verdict, reason, note, fact_key}
    dropped: List[Tuple[int, str]] = field(default_factory=list)
    status: str = 'ok'                                            # ok | degraded | off | shadow
    index_built_at: Optional[str] = None

    def meta(self) -> Dict[str, Any]:
        by_reason: Dict[str, int] = {}
        for _, reason in self.dropped:
            by_reason[reason] = by_reason.get(reason, 0) + 1
        return {'status': self.status, 'dropped': len(self.dropped), 'by_reason': by_reason,
                'annotated': sum(1 for n in self.notes.values() if n.get('note')),
                'index_built_at': self.index_built_at}


def _fact_note(prefix: str, fact: Dict[str, Any]) -> str:
    date = (fact.get('observed_at') or fact.get('recorded_at') or '')[5:10]
    body = ' '.join(str(fact.get('body') or '').split())
    return '%s(%s): %s' % (prefix, date, body[:60]) if date else '%s: %s' % (prefix, body[:60])


def _judge(obs_id: int, m: Dict[str, Any], ctx: Ctx, index: Index, policy: Dict[str, Any],
           scope_norm: str, now_ms: float) -> Tuple[str, str, Optional[Dict[str, Any]], bool]:
    """C6·C3·C4·C5·C2 판정 → (verdict, reason, fact, demote). verdict: pass | drop | annotate."""
    project = m.get('project') or ''
    scopes = index.scopes_of(project) if index.ok else None
    in_scope = None if (not scope_norm or scopes is None) else (scope_norm in scopes)
    if ctx.project and project and _norm(project) == _norm(ctx.project):
        in_scope = True                          # 호출자와 같은 project 는 대응표와 무관하게 안쪽이다
    # C6 scope 정책
    if policy:
        if project and project in (policy.get('exclude_projects') or []):
            return 'drop', 'policy_project', None, False
        if m.get('type') and m.get('type') in (policy.get('exclude_types') or []):
            return 'drop', 'policy_type', None, False
        age = policy.get('max_age_days')
        if isinstance(age, (int, float)) and not isinstance(age, bool) and age > 0 and m.get('epoch'):
            if now_ms - float(m['epoch']) > age * 86_400_000:
                return 'drop', 'policy_age', None, False
        if policy.get('inject_cross_scope') is False and ctx.purpose in DROP_PURPOSES and in_scope is False:
            return 'drop', 'policy_cross_scope', None, False
    demote = in_scope is False                   # C2
    best: Optional[Tuple[float, str, str, Dict[str, Any]]] = None    # (강도, verdict, reason, fact)
    for relation, origin, state_id, score in (index.links.get(obs_id, []) if index.ok else []):
        fact = index.facts.get(state_id)
        if not fact:
            continue
        if relation == 'invalidates' and origin == 'explicit':       # C3 — 추정 연결은 여기로 못 온다
            cand = (3, 'drop' if ctx.purpose in DROP_PURPOSES else 'annotate', 'invalidates', fact)
        elif relation == 'evidence' and not fact.get('is_head'):     # C4
            cand = (2, 'annotate', 'superseded_fact', fact)
        elif relation == 'covers' and fact.get('is_head'):           # C5
            cand = (1 + min(0.99, max(0.0, float(score or 0))), 'annotate', 'covers', fact)   # 같은 강도면 더 닮은 사실
        else:
            continue
        if best is None or cand[0] > best[0]:
            best = cand
    if best is None:
        return 'pass', 'out_of_scope' if demote else '', None, demote
    return best[1], best[2], best[3], demote or best[2] == 'superseded_fact'


def apply(obs_ids: Iterable[int], meta: Dict[int, Dict[str, Any]], ctx: Ctx,
          dead: Optional[Set[int]] = None, log: bool = True, limit: Optional[int] = None) -> Result:
    """후보 관측을 조건으로 거른다. meta[id] = {'project', 'epoch'(ms), 'live', 'type'} — 없는 키는 그 조건을 건너뛴다.
    순서는 들어온 대로 두고, 뒤로 내릴 것만 끝으로 보낸다.
    limit 을 주면 제외하고 남은 것 중 앞의 limit 개를 먼저 고른 뒤 그 안에서만 뒤로 내린다 — '뒤로 내림'이
    내보낼 개수 밖으로 밀어내 사실상 제외가 되지 않게 한다(추정·강등은 버리는 근거가 아니다)."""
    ids = list(dict.fromkeys(obs_ids))
    current = mode()
    index = load_index()
    result = Result(index_built_at=index.built_at)
    now_ms = time.time() * 1000
    cutoff = now_ms - FRESH_MINUTES * 60_000
    dead = superseded_ids() if dead is None else dead
    allowed = None if ctx.allowed_scopes is None else {_scope_key(s) for s in ctx.allowed_scopes}
    scope_norm = _scope_key(ctx.scope_id)
    policy = load_policy(ctx.scope_id)

    survivors: List[int] = []
    for obs_id in ids:
        m = meta.get(obs_id) or {}
        # C1 조회 범위 — 대응을 모르는 관측도 내보내지 않는다(닫힘). 모드와 무관하게 적용.
        # 판정 단위는 project 이름이다(관측은 project 이름만 갖고 있다) — 한계는 docs/state-filter.md '조회 범위' 절.
        if allowed is not None:
            scopes = index.scopes_of(m.get('project')) if index.ok else None
            if not scopes or not (scopes & allowed):
                result.dropped.append((obs_id, 'out_of_range'))
                continue
        # C7 기존 조건 — 모드와 무관하게 적용(이전부터 하던 동작).
        if obs_id in dead:
            result.dropped.append((obs_id, 'superseded_memory'))
            continue
        if ctx.purpose in FRESH_PURPOSES and m.get('live') and float(m.get('epoch') or 0) > cutoff:
            result.dropped.append((obs_id, 'fresh'))
            continue
        survivors.append(obs_id)

    if current == 'off':
        result.kept, result.status = survivors, 'off'
        return result

    front: List[int] = []
    back: List[int] = []
    would_drop: List[Tuple[int, str]] = []
    notes: Dict[int, Dict[str, Any]] = {}
    for obs_id in survivors:
        if limit is not None and len(front) + len(back) >= limit:
            break                                   # 내보낼 개수를 채웠다 — 나머지는 판정하지 않는다
        verdict, reason, fact, demote = _judge(obs_id, meta.get(obs_id) or {}, ctx, index, policy, scope_norm, now_ms)
        if verdict == 'drop':
            would_drop.append((obs_id, reason))
            continue
        if verdict == 'annotate' and fact:
            prefix = {'invalidates': '폐기됨', 'superseded_fact': '이후 대체됨', 'covers': '이후 확정'}[reason]
            notes[obs_id] = {'verdict': 'demoted' if demote else 'annotated', 'reason': reason}
            # 조회 범위가 걸렸으면 범위 밖 scope 의 사실은 본문·키를 붙이지 않는다(판정만 적용)
            if allowed is None or _scope_key(fact.get('scope_id')) in allowed:
                notes[obs_id].update(fact_key=fact.get('fact_key'), note=_fact_note(prefix, fact))
        elif demote:
            notes[obs_id] = {'verdict': 'demoted', 'reason': reason}
        (back if demote else front).append(obs_id)

    if current == 'shadow':
        result.kept, result.status = survivors, 'shadow'
        if log and (would_drop or notes):
            _log({'mode': 'shadow', 'purpose': ctx.purpose, 'scope': ctx.scope_id, 'n': len(survivors),
                  'would_drop': would_drop,
                  'would_note': {str(k): {'verdict': v.get('verdict'), 'reason': v.get('reason')} for k, v in notes.items()},
                  'would_order': front + back})
        return result

    result.kept, result.notes = front + back, notes
    result.dropped.extend(would_drop)
    result.status = 'ok' if index.ok else 'degraded'
    if log and (would_drop or notes):
        _log({'mode': 'on', 'purpose': ctx.purpose, 'scope': ctx.scope_id, 'n': len(survivors),
              'dropped': would_drop, 'noted': {str(k): v.get('reason') for k, v in notes.items()}})
    return result


def _log(event: Dict[str, Any]) -> None:
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        event = dict(event, ts=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
        if path.exists() and path.stat().st_size > MAX_LOG_BYTES:   # 다른 훅 로그와 같은 방식: 한 벌만 남기고 새로 쓴다
            os.replace(path, str(path) + '.1')
        with open(path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(event, ensure_ascii=False) + '\n')
    except OSError:
        pass   # 기록 실패가 회수를 막으면 안 된다


def projects_for_scopes(scopes: Iterable[str]) -> Optional[List[str]]:
    """허용 scope 에 속한 claude-mem project 목록 — 벡터 검색을 미리 좁힐 때 쓴다. 색인이 없으면 None."""
    index = load_index()
    if not index.ok:
        return None
    wanted = {_scope_key(s) for s in scopes}
    return sorted(p for p, sc in index.project_scopes.items() if sc & wanted)


# ---------------------------------------------------------------------------
# 색인 생성
# ---------------------------------------------------------------------------
_INDEX_SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE fact(state_id INTEGER PRIMARY KEY, scope_id TEXT NOT NULL, fact_key TEXT NOT NULL, body TEXT NOT NULL,
                  label TEXT, observed_at TEXT, recorded_at TEXT, is_head INTEGER NOT NULL, superseded_by INTEGER);
CREATE TABLE link(obs_id INTEGER NOT NULL, state_id INTEGER NOT NULL, relation TEXT NOT NULL, origin TEXT NOT NULL,
                  score REAL, PRIMARY KEY(obs_id, state_id, relation));
CREATE TABLE project_scope(project TEXT NOT NULL, scope_id TEXT NOT NULL, method TEXT, PRIMARY KEY(project, scope_id));
CREATE TABLE derived_done(state_id INTEGER PRIMARY KEY, rule_version INTEGER NOT NULL, at TEXT NOT NULL, links INTEGER);
"""


def _tables(db: sqlite3.Connection) -> Set[str]:
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _read_facts() -> Tuple[List[Dict[str, Any]], List[Tuple[int, int, str, str]]]:
    """state.db → (사실 목록, 명시·검증 연결). state.db 가 없으면 빈 목록."""
    path = state_db()
    if not path.exists():
        return [], []
    with closing(_ro(path)) as db:
        names = _tables(db)
        if 'state' not in names:
            return [], []
        labels = {}
        if 'state_acceptance' in names:
            labels = dict(db.execute('SELECT state_id, label FROM state_acceptance').fetchall())
        facts = [dict(r, label=labels.get(r['id'])) for r in db.execute(
            'SELECT id, scope_id, fact_key, body, observed_at, recorded_at, is_head, superseded_by, observation_ref '
            'FROM state')]
        links: List[Tuple[int, int, str, str]] = []
        if 'state_link' in names:
            links = [(r['obs_id'], r['state_id'], r['relation'], r['origin']) for r in db.execute(
                "SELECT obs_id, state_id, relation, origin FROM state_link WHERE origin IN ('explicit','verification')")]
        # 관측을 근거로 채택된 사실은 state_link 가 없어도 evidence 로 본다(이전 판에서 채택된 것 포함).
        seen = {(o, s, rel) for o, s, rel, _ in links}
        for fact in facts:
            ref = str(fact.get('observation_ref') or '')
            if ref.startswith('observation:') and ref[12:].isdigit() and (int(ref[12:]), fact['id'], 'evidence') not in seen:
                links.append((int(ref[12:]), fact['id'], 'evidence', 'verification'))
    return facts, links


def _project_scopes(state_scopes: Iterable[str] = ()) -> Tuple[List[Tuple[str, str, str]], List[Tuple[str, int]]]:
    """claude-mem project ↔ sb scope 대응(다대다). claude-mem 의 project 는 세션 cwd 의 폴더 이름이다.

    출처(앞의 것이 먼저 기록된다):
      alias        project_aliases.json 의 이름 항목(경로 항목이 없는 프로젝트만 — sb_scope 와 같은 규칙)
      alias_path   별칭 파일의 경로 항목 → 그 폴더 이름
      session_cwd  세션에 남은 실제 cwd 를 sb_scope 로 푼 값. 이 기기에 없는 경로(병합된 세션)는 건너뛴다
      scope_path   상태층에 있는 경로형 scope → 그 폴더 이름
      scope_name   상태층에 있는 이름형 scope 와 이름이 같은 project
    git 주소형 scope 의 끝 이름으로 맞추는 추측은 하지 않는다 — 별칭 파일에 등록해야 이어진다.
    반환: (대응 목록, 대응 못 찾은 project 와 관측 수 — 많은 순)."""
    rows: Dict[Tuple[str, str], str] = {}
    aliases = sb_scope._load_aliases()
    for key, entries in aliases.items():
        paths = [e for e in entries if sb_scope.is_path_entry(e)]
        for entry in entries:
            if not isinstance(entry, str):
                continue
            if sb_scope.is_path_entry(entry):
                name = os.path.basename(os.path.normpath(os.path.expanduser(entry)))
                if name:
                    rows.setdefault((name, key), 'alias_path')
            elif not paths:
                rows.setdefault((entry, key), 'alias')
    counts: Dict[str, int] = {}
    path = claude_mem_db()
    if path.exists():
        with closing(_ro(path)) as db:
            counts = {r[0]: r[1] for r in db.execute('SELECT project, count(*) FROM observations GROUP BY project') if r[0]}
            cols = {r[1] for r in db.execute('PRAGMA table_info(sdk_sessions)')}
            pairs = db.execute('SELECT DISTINCT project, cwd FROM sdk_sessions WHERE cwd IS NOT NULL AND cwd != ""'
                               ).fetchall() if 'cwd' in cols else []
        resolved: Dict[str, Optional[str]] = {}
        for project, cwd in pairs:
            if not project:
                continue
            if cwd not in resolved:
                try:
                    resolved[cwd] = sb_scope.resolve_scope_id(cwd, aliases)[0] if os.path.isdir(cwd) else None
                except Exception:  # noqa: BLE001 — 한 경로의 실패가 색인 전체를 막지 않게
                    resolved[cwd] = None
            if resolved[cwd]:
                rows.setdefault((project, resolved[cwd]), 'session_cwd')
    by_name = {_norm(p): p for p in counts}
    for scope_id in dict.fromkeys(state_scopes):
        if not scope_id or scope_id == sb_scope.GLOBAL_SCOPE:
            continue
        if sb_config.is_abs_like(scope_id):
            name = os.path.basename(os.path.normpath(scope_id))
            if name:
                rows.setdefault((by_name.get(_norm(name), name), scope_id), 'scope_path')
        elif '/' not in scope_id and _norm(scope_id) in by_name:
            rows.setdefault((by_name[_norm(scope_id)], scope_id), 'scope_name')
    mapped = {p for p, _ in rows}
    unmapped = sorted(((p, n) for p, n in counts.items() if p not in mapped), key=lambda kv: (-kv[1], kv[0]))
    return [(p, s, m) for (p, s), m in sorted(rows.items())], unmapped


def _derive_covers(fact: Dict[str, Any], projects: List[str]) -> Optional[List[Tuple[int, float]]]:
    """같은 주제의 더 오래된 기록 찾기 — 벡터 유사도와 드문 명사 겹침을 둘 다 요구한다.
    벡터나 한국어 색인을 못 쓰면 None(다음 생성 때 다시 시도). 사실 이후에 생긴 관측은 붙이지 않는다."""
    if not projects or not fact.get('observed_at'):
        return []
    try:
        fact_ms = datetime.fromisoformat(str(fact['observed_at']).replace('Z', '+00:00')).timestamp() * 1000
    except ValueError:
        return []
    import sb_fts_ko
    import sb_search
    scope = sb_search.Scope('project' if len(projects) == 1 else 'multi', projects)
    hits, vmeta = sb_search.vector_search(fact['body'], scope, COVERS_TOP)
    if not vmeta.get('ok'):
        return None
    hits = [h for h in hits if h.score >= COVERS_MIN_SIM]
    if not hits:
        return []
    tokens = [t for t in dict.fromkeys(sb_fts_ko.ko_query_tokens(fact['body'])) if len(t) >= 2]
    try:
        with closing(sb_fts_ko.open_index(create=False)) as conn:
            total = max(1, conn.execute('SELECT count(*) FROM ko_fts').fetchone()[0])
            rare = set()
            for token in tokens:
                df = conn.execute('SELECT count(*) FROM ko_fts WHERE ko_fts MATCH ?',
                                  ('"' + token.replace('"', '""') + '"',)).fetchone()[0]
                if total < 50 or df / total < RARE_DF:
                    rare.add(token)
            ids = [h.obs_id for h in hits]
            bodies = {r[0]: set((r[1] or '').lower().split()) for r in conn.execute(
                'SELECT obs_id, body FROM ko_fts WHERE obs_id IN (%s)' % ','.join('?' * len(ids)), ids)}
    except (OSError, sqlite3.Error):
        return None
    with closing(_ro(claude_mem_db())) as db:
        epochs = dict(db.execute('SELECT id, created_at_epoch FROM observations WHERE id IN (%s)'
                                 % ','.join('?' * len(ids)), ids).fetchall())
    out = []
    for hit in hits:
        if len(rare & bodies.get(hit.obs_id, set())) < COVERS_MIN_SHARED:
            continue
        if not epochs.get(hit.obs_id) or float(epochs[hit.obs_id]) >= fact_ms:
            continue
        out.append((hit.obs_id, round(hit.score, 4)))
    return out[:COVERS_MAX]


def build(full: bool = False, derive: bool = True) -> Dict[str, Any]:
    """조건 색인을 새 파일로 만든 뒤 한 번에 바꿔 끼운다(생성물 — 언제든 다시 만들 수 있다)."""
    started = time.time()
    target = index_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    facts, links = _read_facts()
    scopes, unmapped_list = _project_scopes(f['scope_id'] for f in facts)
    unmapped = len(unmapped_list)
    by_scope: Dict[str, List[str]] = {}
    for project, scope_id, _ in scopes:
        by_scope.setdefault(_scope_key(scope_id), []).append(project)

    # 이전 색인의 파생 연결은 이어 쓴다(사실보다 오래된 기록만 붙이므로 한 번 계산하면 바뀌지 않는다).
    prev_done: Dict[int, Tuple[str, int]] = {}
    prev_links: Dict[int, List[Tuple[int, float]]] = {}
    if not full and target.exists():
        try:
            with closing(_ro(target)) as db:
                meta = dict(db.execute('SELECT key, value FROM meta').fetchall())
                if int(meta.get('rule_version') or 0) == RULE_VERSION:
                    prev_done = {r[0]: (r[1], r[2]) for r in db.execute(
                        'SELECT state_id, at, links FROM derived_done WHERE rule_version=?', (RULE_VERSION,))}
                    for r in db.execute("SELECT state_id, obs_id, score FROM link WHERE origin='derived'"):
                        prev_links.setdefault(r[0], []).append((r[1], r[2]))
        except (sqlite3.Error, ValueError, TypeError):
            prev_done, prev_links = {}, {}

    derived: Dict[int, List[Tuple[int, float]]] = {}
    done: Dict[int, Tuple[str, int]] = {}
    derive_errors = 0
    checkpoints = 0
    now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    def write(partial: bool) -> None:
        _write_index(target, facts, links, derived, done, scopes, [
            ('rule_version', str(RULE_VERSION)), ('built_at', now), ('unmapped_projects', str(unmapped)),
            ('unmapped_top', json.dumps(unmapped_list[:15], ensure_ascii=False)),
            ('derive_errors', str(derive_errors)), ('partial', '1' if partial else '0')])

    pending = []
    for fact in facts:
        if not fact['is_head']:
            continue
        if fact['id'] in prev_done:
            derived[fact['id']] = prev_links.get(fact['id'], [])
            done[fact['id']] = prev_done[fact['id']]
            continue
        projects = by_scope.get(_scope_key(fact['scope_id']), [])
        if not derive or not projects:
            continue          # 프로젝트 대응이 없는 scope 는 '계산함'으로 남기지 않는다 — 별칭을 등록하면 다음 생성 때 계산된다
        pending.append((fact, projects))
    # 파생 연결 계산(사실마다 벡터 검색)이 오래 걸리는 부분이다. 야간 배치의 시간 제한에 끊겨도 계산한 것이 남도록
    # 일정 간격으로 지금까지의 색인을 저장한다 — 계산을 마친 사실은 derived_done 에 남아 다음 생성이 이어서 한다.
    saved_at = time.monotonic()
    for fact, projects in pending:
        try:
            found = _derive_covers(fact, projects)
        except Exception:  # noqa: BLE001 — 파생 연결은 선택 기능: 실패해도 나머지 색인은 만든다
            found = None
        if found is None:
            derive_errors += 1
            continue
        derived[fact['id']] = found
        done[fact['id']] = (now, len(found))
        if CHECKPOINT_SECONDS > 0 and time.monotonic() - saved_at >= CHECKPOINT_SECONDS:
            write(partial=True)
            checkpoints += 1
            saved_at = time.monotonic()
    write(partial=False)
    return {'status': 'ok', 'index': str(target), 'facts': len(facts), 'explicit_links': len(links),
            'derived_links': sum(len(v) for v in derived.values()),
            'derived_facts_new': sum(1 for sid in done if sid not in prev_done), 'derive_errors': derive_errors,
            'checkpoints': checkpoints,
            'project_scopes': len(scopes), 'unmapped_projects': unmapped, 'took_s': round(time.time() - started, 2)}


def _write_index(target: Path, facts, links, derived, done, scopes, meta) -> None:
    """색인을 새 파일로 쓴 뒤 한 번에 바꿔 끼운다. 중간 저장과 마지막 저장이 같은 길을 쓴다."""
    fd, tmp_name = tempfile.mkstemp(prefix='filter_index.', suffix='.tmp', dir=str(target.parent))
    os.close(fd)
    try:
        with closing(sqlite3.connect(tmp_name)) as db:
            db.executescript(_INDEX_SCHEMA)
            db.executemany('INSERT INTO fact VALUES (?,?,?,?,?,?,?,?,?)', [
                (f['id'], f['scope_id'], f['fact_key'], f['body'], f.get('label'), f.get('observed_at'),
                 f.get('recorded_at'), int(bool(f['is_head'])), f.get('superseded_by')) for f in facts])
            db.executemany('INSERT OR IGNORE INTO link VALUES (?,?,?,?,NULL)', links)
            db.executemany('INSERT OR IGNORE INTO link VALUES (?,?,?,?,?)', [
                (obs_id, state_id, 'covers', 'derived', score)
                for state_id, pairs in derived.items() for obs_id, score in pairs])
            db.executemany('INSERT INTO project_scope VALUES (?,?,?)', scopes)
            db.executemany('INSERT INTO derived_done VALUES (?,?,?,?)',
                           [(sid, RULE_VERSION, at, n) for sid, (at, n) in done.items()])
            db.executemany('INSERT INTO meta VALUES (?,?)', meta)
            db.commit()
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)   # 바꿔 끼우기에 실패했을 때 남은 임시 파일(방금 이 함수가 만든 것)만 치운다


def stats() -> Dict[str, Any]:
    index = load_index()
    if not index.ok:
        return {'status': 'unavailable', 'index': str(index.path), 'error': index.error, 'mode': mode()}
    relations: Dict[str, int] = {}
    for items in index.links.values():
        for relation, origin, _, _ in items:
            key = relation + ('' if origin != 'derived' else '(추정)')
            relations[key] = relations.get(key, 0) + 1
    with closing(_ro(index.path)) as db:
        meta = dict(db.execute('SELECT key, value FROM meta').fetchall())
    return {'status': 'ok', 'mode': mode(), 'index': str(index.path), 'built_at': index.built_at,
            'facts': len(index.facts), 'head_facts': sum(1 for f in index.facts.values() if f.get('is_head')),
            'links': relations, 'linked_observations': len(index.links),
            'mapped_projects': len(index.project_scopes), 'unmapped_projects': int(meta.get('unmapped_projects') or 0),
            'unmapped_top': json.loads(meta.get('unmapped_top') or '[]'),
            'derive_errors': int(meta.get('derive_errors') or 0), 'policy': str(policy_path()),
            'policy_exists': policy_path().exists()}


def explain(obs_id: int, scope_id: Optional[str]) -> Dict[str, Any]:
    index = load_index()
    m: Dict[str, Any] = {}
    if claude_mem_db().exists():
        with closing(_ro(claude_mem_db())) as db:
            row = db.execute('SELECT project, type, title, created_at_epoch, metadata FROM observations WHERE id=?',
                             (obs_id,)).fetchone()
        if row:
            md = row['metadata'] or ''
            imported = any(k in md for k in ('"kind":"import"', '"kind":"automemory-sync"', 'backfill'))
            m = {'project': row['project'], 'type': row['type'], 'title': row['title'],
                 'epoch': row['created_at_epoch'] or 0, 'live': not imported}
    out: Dict[str, Any] = {'obs_id': obs_id, 'found': bool(m), 'project': m.get('project'), 'title': m.get('title'),
                           'scope': scope_id, 'index_ok': index.ok, 'mode': mode(),
                           'project_scopes': sorted(index.scopes_of(m.get('project')) or []) if index.ok else None,
                           'links': [{'relation': rel, 'origin': origin, 'state_id': sid, 'score': score,
                                      'fact_key': (index.facts.get(sid) or {}).get('fact_key'),
                                      'is_head': bool((index.facts.get(sid) or {}).get('is_head'))}
                                     for rel, origin, sid, score in index.links.get(obs_id, [])], 'by_purpose': {}}
    saved = os.environ.get('SB_FILTER')
    os.environ['SB_FILTER'] = 'on'          # '켰다면 어떻게 되는가'를 보여 준다
    try:
        for purpose in ('inject', 'recall', 'search'):
            r = apply([obs_id], {obs_id: m}, Ctx(purpose=purpose, scope_id=scope_id, allowed_scopes=allowed_scopes_env()))
            out['by_purpose'][purpose] = ({'verdict': 'drop', 'reason': r.dropped[0][1]} if r.dropped
                                          else r.notes.get(obs_id) or {'verdict': 'pass'})
    finally:
        if saved is None:
            os.environ.pop('SB_FILTER', None)
        else:
            os.environ['SB_FILTER'] = saved
    # 조회 범위가 걸린 세션에서 범위 밖 관측을 물으면 판정만 돌려준다 — 진단 명령이 제목·연결 사실을 내주는 길이 되지 않게
    if any(v.get('reason') == 'out_of_range' for v in out['by_purpose'].values()):
        return {'obs_id': obs_id, 'found': out['found'], 'scope': scope_id, 'mode': out['mode'],
                'by_purpose': out['by_purpose']}
    return out


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    ap = argparse.ArgumentParser(prog='sb filter', description='상태층 조건 필터')
    sub = ap.add_subparsers(dest='cmd', required=True)
    b = sub.add_parser('build')
    b.add_argument('--full', action='store_true', help='파생 연결을 전부 다시 계산')
    b.add_argument('--no-derive', action='store_true', help='파생 연결 계산을 건너뛴다(벡터 미사용)')
    b.add_argument('--if-enabled', action='store_true',
                   help='모드가 off 이고 색인 파일도 없으면 만들지 않는다(야간 배치·채택 뒤 자동 갱신용)')
    e = sub.add_parser('explain')
    e.add_argument('obs_id', type=int)
    e.add_argument('--scope', help='기본: 현재 폴더의 scope')
    sub.add_parser('stats')
    m = sub.add_parser('mode', help='모드 보기·바꾸기(config/filter.json — 데몬 재시작 없이 반영)')
    m.add_argument('value', nargs='?', choices=MODES)
    ns = ap.parse_args(argv)
    if ns.cmd == 'build':
        if ns.if_enabled and not enabled():
            out = {'status': 'ok', 'skipped': 'filter off and no index', 'mode': mode()}
        else:
            out = build(full=ns.full, derive=not ns.no_derive)
    elif ns.cmd == 'explain':
        out = explain(ns.obs_id, ns.scope or sb_scope.resolve_scope_id(os.getcwd())[0])
    elif ns.cmd == 'mode':
        out = set_mode(ns.value) if ns.value else {'status': 'ok', 'mode': mode(), 'config': str(mode_path()),
                                                  'env': os.environ.get('SB_FILTER')}
    else:
        out = stats()
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out.get('status', 'ok') == 'ok' else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
