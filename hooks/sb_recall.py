#!/usr/bin/env python3
"""UserPromptSubmit hook: inject a compact index of related past work (titles + IDs only).

Design (2026-09-09, owner decision "알아서 가져다 쓰되 낭비는 말 것"):
  1. Gate cheaply — skip short/command-like prompts, slash commands, automation sessions.
  2. Query claude-mem worker /api/search (≈0.2s, global across projects).
  3. Inject only observation IDs + titles (≤ MAX_ITEMS lines, ≤ MAX_CHARS). Bodies are fetched
     by the model on demand via get_observations([id]).
  4. Dedupe per session — an ID shown once is not shown again in that session.
Fail-open: any error → no output, exit 0. Never blocks the prompt.
Opt-out: SB_RECALL=0 in the environment (used by nightly/automation callers).
"""
import json, os, re, sys, tempfile, time, urllib.parse, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import sb_config  # noqa: E402

# Windows 기본 코드페이지(cp949)로 읽으면 한국어 프롬프트가 깨져 회수가 전부 빗나간다 — 훅 입출력은 UTF-8 고정.
for _s in (sys.stdin, sys.stdout):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

WORKER = os.environ.get("SB_RECALL_WORKER") or sb_config.worker_base_url()
MAX_ITEMS = int(os.environ.get("SB_RECALL_MAX", "5"))
MAX_CHARS = 700
MIN_PROMPT = 12
# 세션별 주입 원장. 2026-10-21: 임시 폴더는 재부팅마다 지워져 같은 세션에 같은 기록이 다시 주입됐다 → SB_HOME 아래 영속 경로.
STATE_DIR = os.environ.get("SB_RECALL_STATE_DIR") or sb_config.sb_path("index", "sb-recall-state")
STATE_TTL_DAYS = 30
# 세션 중 교정 감지(선택): 교정처럼 보이는 발화만 hooks/sb_correction.py 가 LLM 으로 판정해 후보 대기열에 쌓고,
# 같은 세션의 다음 프롬프트에 한 번 알린다. LLM 설정(SB_CORRECTION_LLM_URL 또는 index/correction_llm.json)이 없으면 꺼진 것과 같다.
CORRECTION = re.compile(r"(아니[ 야라고]|그게 아니|틀렸|잘못|하지 ?마|하지말|말고|다시 해|왜 이렇게|그렇게 하지|내가 말한|말했잖|몇 번|또 이러|이러지 마|금지|앞으로는|항상 |절대 )")
CORRECTION_QUEUE = os.environ.get("SB_CORRECTION_QUEUE") or sb_config.sb_path("index", "correction_candidates.jsonl")
FAIL_NOTICE = ("[세컨브레인 회수 실패] 회수 서버(recalld·worker)가 응답하지 않거나 제때 답하지 못해 관련 기록을 확인하지 못했다. "
               "'관련 기록 없음'이 아니다. 과거 맥락이 필요하면 `sb search`로 직접 검색한다.")
# 추가로 건너뛸 프롬프트 접두어(자동화 루프 등). 예: SB_RECALL_SKIP_PREFIXES="[fablize,/loop"
SKIP_PREFIXES = tuple(x for x in os.environ.get("SB_RECALL_SKIP_PREFIXES", "").split(",") if x)
SHORT_CMDS = re.compile(r"^(ㄱ+|ㄴ+|ㅇ+|ok|okay|yes|no|응|네|아니|계속|진행|진행해|진행시켜라?|해줘|해|고고|다시|취소|중단|멈춰|스톱|stop|continue|go)[.!~ ]*$", re.I)


def gate(prompt: str) -> bool:
    if os.environ.get("CLAUDE_MEM_INTERNAL") == "1":   # claude-mem's own observer agent → recursion
        return False
    if os.environ.get("SB_RECALL", "1") == "0":
        return False
    p = prompt.strip()
    if len(p) < MIN_PROMPT or p.startswith("/") or p.startswith("<"):
        return False
    if SHORT_CMDS.match(p):
        return False
    if SKIP_PREFIXES and p.startswith(SKIP_PREFIXES):
        return False
    return True


def _rows(text: str):
    items, date = [], ""
    for line in text.splitlines():
        m = re.match(r"^### (.+)$", line)
        if m:
            date = m.group(1).strip(); continue
        m = re.match(r"^\| #(\d+) \| ([^|]+) \| ([^|]*) \| (.+?) \| ~?\d*\s*\|", line)
        if m:
            items.append({"id": int(m.group(1)), "date": date, "kind": m.group(3).strip(), "title": m.group(4).strip()})
    return items


def _get(path: str, params: dict):
    url = WORKER + path + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=3) as r:
        d = json.loads(r.read().decode())
    return d["content"][0]["text"] if isinstance(d.get("content"), list) else ""


def search(q: str, project: str):
    """Observation-only search. The worker picks semantic candidates then orders them by date,
    so keep limits tight: global top-5 + project-scoped top-3, merged (project hits first)."""
    q = q[:300]
    from concurrent.futures import ThreadPoolExecutor
    jobs = []
    with ThreadPoolExecutor(max_workers=2) as ex:
        if project:
            jobs.append(ex.submit(_get, "/api/search/observations", {"query": q, "limit": "3", "project": project}))
        jobs.append(ex.submit(_get, "/api/search/observations", {"query": q, "limit": str(MAX_ITEMS)}))
    items, errors = [], 0
    for j in jobs:
        try:
            items += _rows(j.result())
        except Exception:
            errors += 1
    if errors == len(jobs):
        raise RuntimeError("search failed")
    # Cross-project (global) hits must share at least one content token with the prompt;
    # the worker orders semantic candidates by date, so this cheap lexical check removes drifters.
    toks = {t.lower() for t in re.findall(r"[A-Za-z0-9]{2,}|[가-힣]{2,}", q)}
    n_proj = 3 if project else 0
    out, seen = [], set()
    for i, it in enumerate(items):
        if it["id"] in seen:
            continue
        if i >= n_proj:
            title = it["title"].lower()
            if not any(t in title for t in toks):
                continue
        seen.add(it["id"]); out.append(it)
    return out


# 기간·이력·상태 질문 — 제목 몇 줄로는 부족하니 기간 조회를 안내한다(2026-09-26).
# 정밀화(실사용 10일 로그): 판정 10회 중 약 9회가 오탐(붙여넣은 일정 속 날짜, '9~12월' 같은 시트·탭 이름,
# '최근 추세'·'요청했던 안으로' 같은 서술)이고, '왜 그렇게 가정했었지?' 같은 진짜 과거 질문은 놓쳤다.
#  - 붙여넣은 블록·URL·코드는 판정에서 뺀다
#  - 강한 신호(그 자체로 과거를 묻는 말)는 바로 인정, 약한 신호(날짜·최근·했던)는 의문형일 때만 인정
TIME_STRONG = re.compile(r"이번\s*(달|주|분기)\s*(에|동안)?\s*(한|했|진행)|지난\s*(달|주|번|분기)|저번|그동안|회고|"
                         r"어떻게\s*(됐|되었|진행)|히스토리|이력|경위|어디까지\s*(했|됐|진행)|했었|였었|"
                         r"(이었|였|했|했었|하기로\s*했)(지|더라|던가)\s*[?？!]|하기로\s*(했|한)\s*(거|것)")
TIME_WEAK = re.compile(r"요즘|최근|어제|그저께|오늘\s*한|월간|주간|\d{1,2}\s*월\s*(에|중)\s*(한|했)|\d{1,2}/\d{1,2}|했던|됐던")
QUESTION = re.compile(r"[?？]|(지|나|까|니|냐|더라|던가|됐어|했어)\s*[.!~]*\s*$")
PAST = re.compile(r"했|됐|되었|였|었|보냈|왔|받았|정했")
# 닫는 태그가 없는(잘린) 붙여넣기 블록은 끝까지 뺀다
_PASTED = re.compile(r"<pasted_content[^>]*>.*?(</pasted_content>|\Z)|```.*?(```|\Z)|https?://\S+", re.S)
TIME_PAT = TIME_STRONG   # 하위 호환(외부 참조용)


def is_history_question(prompt: str) -> bool:
    text = _PASTED.sub(" ", prompt)
    if TIME_STRONG.search(text):
        return True
    # 약한 신호는 '의문형 + 과거형'이 함께 있을 때만 — "9/22 이후 수정된 것만 걸어줄 수 있어?" 같은 요청은 제외
    return bool(TIME_WEAK.search(text) and QUESTION.search(text) and PAST.search(text))
TIME_HINT = ("[세컨브레인 회수·기간/이력 질문] 답하기 전에 `sb timeline --since YYYY-MM-DD [--until D]`(세션 날짜 기준 목록)와 "
             "`sb search '<주제>' --global --limit 5`로 기록층을 먼저 훑고, git·파일 실측과 교차 확인한다. 답 끝에 근거(#ID·파일·커밋)를 적는다.")

# 상위 N건에 요지(facts/narrative 앞부분)를 붙인다. 0 = 제목만.
BODIES = int(os.environ.get("SB_RECALL_BODIES", "3") or 0)
BODY_CHARS = 220


def _bodies(ids):
    if not ids:
        return {}
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{os.environ.get('SB_CLAUDE_MEM_DB') or sb_config.claude_mem_db()}?mode=ro", uri=True, timeout=1)
        rows = con.execute(f"SELECT id, facts, narrative, text FROM observations WHERE id IN ({','.join('?'*len(ids))})", ids).fetchall()
        con.close()
    except Exception:
        return {}
    out = {}
    for oid, facts, narrative, text in rows:
        src = narrative or text or ""
        try:   # facts 는 JSON 배열 문자열인 경우가 많다
            fl = json.loads(facts) if facts else None
            if isinstance(fl, list) and fl:
                src = " / ".join(str(x) for x in fl)
        except Exception:
            pass
        src = re.sub(r"\s+", " ", src).strip()
        if src:
            out[oid] = src[:BODY_CHARS] + ("…" if len(src) > BODY_CHARS else "")
    return out


# 검색 백엔드: worker(claude-mem 의미검색, 문턱 없음) | recalld(상주 형태소 색인 + 문턱)
BACKEND = os.environ.get("SB_RECALL_BACKEND", "recalld")


def recalld_search(prompt: str, project: str, cwd: str = ""):
    """상주 서버 결과. 문턱 미달이면 [] (주입 안 함), 서버가 없으면 None(띄우고 폴백).
    상태층 조건 필터(sb_filter)는 서버가 적용한다 — scope 와 조회 범위만 넘긴다."""
    try:
        import sb_recalld
        url = sb_recalld.base_url() + "/recall?" + urllib.parse.urlencode(
            sb_recalld.recall_params(prompt[:500], project, MAX_ITEMS, cwd or None, "inject"))
        with urllib.request.urlopen(url, timeout=1.5) as r:
            d = json.loads(r.read().decode("utf-8"))
    except Exception:
        try:
            import sb_recalld
            sb_recalld.ensure_running()
        except Exception:
            pass
        return None
    if d.get("db") and d["db"] != sb_recalld.db_path():   # 다른 DB 를 보는 서버(테스트 등) — 쓰지 않는다
        return None
    if not (d.get("gate") or {}).get("pass"):
        return []
    return [{"id": it["id"], "date": it.get("date", ""), "kind": "", "title": it.get("title", ""),
             "project": it.get("project", ""), "note": (it.get("filter") or {}).get("note", "")}
            for it in d.get("items", [])]


# 위키 볼트 주입(2026-11-14, 사용자 결정) — 명시적 sb recall 보다 훨씬 엄격하게 건다.
# 실측(최근 프롬프트 300건): sb recall 과 같은 판정이면 62%에 위키가 붙는다(긴 자연어 프롬프트는 긴 위키 본문과 쉽게 겹침).
# 제목 단어 2개 이상 + 제목 덮음 비율 0.4 이상이면 2.7%이고 표본이 모두 타당했다. 0.3대는 맞는 것과 틀린 것이 섞였다.
WIKI_INJECT = os.environ.get("SB_WIKI_INJECT", "1") != "0"
WIKI_MAX = int(os.environ.get("SB_WIKI_INJECT_MAX", "2"))
WIKI_TITLE_HITS = 2
WIKI_GROUP = "위키"   # sb_wiki.DEFAULT_GROUP — 정본 구역. 다른 구역(노트·헤르메스)은 따로 세고 따로 표시한다
WIKI_TITLE_COV = float(os.environ.get("SB_WIKI_INJECT_COV", "0.4"))


# 자동 주입에서 뺄 위키 구역(group)·볼트 이름 조각(쉼표 구분, 대소문자 무시). 에이전트가 남긴 미검토 글이
# 제목만으로도 다음 세션에 지시처럼 들어가지 않게 — 관측 쪽 INJECT_EXCLUDE_PREFIXES 와 같은 취지. sb recall·wiki_read 는 그대로.
WIKI_INJECT_EXCLUDE = tuple(x.strip().lower() for x in
                            os.environ.get("SB_WIKI_INJECT_EXCLUDE", "hermes,헤르메스").split(",") if x.strip())


def wiki_inject_excluded(item) -> bool:
    """구역 이름이나 볼트 이름(page 의 '볼트:' 앞부분)에 제외 조각이 들어 있으면 True. 정본 구역은 볼트 접두어가 없다."""
    group = str(item.get("group") or "").lower()
    page = str(item.get("page") or "")
    vault = page.split(":", 1)[0].lower() if ":" in page else ""
    return any(x in group or (vault and x in vault) for x in WIKI_INJECT_EXCLUDE)


def wiki_pick(items):
    """/wiki 결과에서 자동 주입할 페이지만 고른다 — 판정 통과 + 제목 단어 2개 이상 + 제목 덮음 비율 문턱, 제외 구역·볼트 빼고."""
    return [it for it in items or [] if it.get("pass") and it.get("title_hits", 0) >= WIKI_TITLE_HITS
            and it.get("title_cov", 0.0) >= WIKI_TITLE_COV and not wiki_inject_excluded(it)]


def wiki_search(prompt: str):
    """주입할 위키 페이지 목록. 꺼져 있거나 서버가 0.8초 안에 답하지 못하면 [] — 프롬프트를 늦추지 않는다.
    붙여 넣은 내용·코드·URL 은 빼고 묻는다(남의 글에 들어 있는 단어로 위키가 붙지 않게)."""
    if not WIKI_INJECT or WIKI_MAX <= 0:
        return []
    try:
        import sb_recalld
        import sb_wiki
        if not sb_wiki.enabled():
            return []
        q = " ".join(_PASTED.sub(" ", prompt).split())[:500]
        if len(q) < MIN_PROMPT:
            return []
        url = sb_recalld.base_url() + "/wiki?" + urllib.parse.urlencode({"q": q, "limit": "3"})
        with urllib.request.urlopen(url, timeout=0.8) as r:
            d = json.loads(r.read().decode("utf-8"))
    except Exception:
        return []
    return wiki_pick(d.get("items"))


FRESH_MINUTES = 20   # observations younger than this are "what is happening right now", not recall
# 자동 주입에서 뺄 project 접두어(쉼표 구분). 기본 hermes- = Hermes 에이전트가 허브 MCP(sb_save)로 남긴 미검토 기록 —
# 프롬프트 인젝션으로 심긴 글이 다음 세션에 지시처럼 들어가지 않게 한다(2026-11-25). sb recall·MCP 직접 조회는 그대로. 끄기: 빈 값.
INJECT_EXCLUDE_PREFIXES = tuple(x for x in os.environ.get("SB_RECALL_INJECT_EXCLUDE", "hermes-").split(",") if x)


def inject_excluded(project: str) -> bool:
    return bool(project) and any(project.startswith(p) for p in INJECT_EXCLUDE_PREFIXES)


def enrich(items, content_session_id: str):
    """One read-only SQLite pass: add date+project, drop this session's own observations and very fresh ones."""
    if not items:
        return items
    try:
        import sqlite3
        db = sb_config.claude_mem_db()
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
        own = {r[0] for r in con.execute(
            "SELECT o.id FROM observations o JOIN sdk_sessions s ON s.memory_session_id=o.memory_session_id "
            "WHERE s.content_session_id=?", (content_session_id,))}
        ids = [it["id"] for it in items]
        meta = {r[0]: (r[1], r[2], r[3], r[4] or "") for r in con.execute(
            f"SELECT id, substr(created_at,1,10), project, created_at_epoch, metadata FROM observations WHERE id IN ({','.join('?'*len(ids))})", ids)}
        con.close()
    except Exception:  # 출처(project)를 확인 못 한 기록은 주입하지 않는다(fail closed, 2026-11-25 Codex 리뷰)
        return [it for it in items if it.get("project") and not inject_excluded(it["project"])]
    cutoff = (time.time() - FRESH_MINUTES * 60) * 1000
    out = []
    for it in items:
        if it["id"] in own:
            continue
        d, proj, ep, md = meta.get(it["id"], ("", "", 0, ""))
        project = proj or it.get("project") or ""
        if not project or inject_excluded(project):   # DB 에 없는 id·project 불명도 제외
            continue
        # 소급 적재(import/backfill/automemory-sync)는 created_at 이 적재 시각일 뿐 "지금 벌어지는 일"이 아니다.
        imported = any(k in md for k in ('"kind":"import"', '"kind":"automemory-sync"', 'backfill'))
        if ep and ep > cutoff and not imported:
            continue
        sd = re.search(r'"session_date":"(\d{4}-\d{2}-\d{2})"', md)
        if sd:
            d = sd.group(1)
        it["date"] = d[5:] if d else ""; it["project"] = proj or ""; it["_d"] = d or ""
        out.append(it)
    return out


# ── 주입 잡음 줄이기(2026-10-05 감사: 주입의 약 78%가 안 쓰임) ──────────────────────────
# 정기 자동 실행(예: 아침 브리핑) 관측은 그 주제를 물을 때만 내보낸다. PC 마다 이름이 달라 환경변수로 바꾼다.
BRIEF_TITLE = re.compile(os.environ.get("SB_RECALL_AUTO_TITLE") or r"daily\s*brief|데일리\s*브리핑|daily\s*브리핑", re.I)
BRIEF_PROMPT = re.compile(os.environ.get("SB_RECALL_AUTO_PROMPT") or r"브리핑|brief|데일리|daily", re.I)
CROSS_MIN_SHARED = 2


def superseded_ids():
    """자동 메모리 동기화가 새 판으로 대체한 옛 관측 + 삭제된 메모리 파일의 관측 — 회수에서 뺀다.
    정본은 bin/sb_filter.superseded_ids (서버와 훅이 같은 목록을 쓴다)."""
    try:
        import sb_filter
        return sb_filter.superseded_ids()
    except Exception:
        return set()


def _tokens(s: str):
    return {t.lower() for t in re.findall(r"[A-Za-z0-9]{2,}|[가-힣]{2,}", s or "")}


def refine(items, prompt: str, project: str):
    drop = superseded_ids()
    want_brief = bool(BRIEF_PROMPT.search(prompt))
    ptoks = _tokens(prompt)
    out = []
    for it in items:
        if it["id"] in drop:
            continue
        if not want_brief and BRIEF_TITLE.search(it.get("title", "")):
            continue
        proj = it.get("project") or ""
        if project and proj and proj != project and len(ptoks & _tokens(it.get("title", ""))) < CROSS_MIN_SHARED:
            continue
        out.append(it)
    # 같은 주제면 최신판이 먼저 — 상위 N건만 요지가 붙으므로 낡은 판이 요지를 차지하지 않게(2026-10-05)
    out.sort(key=lambda it: (bool(project) and it.get("project") == project, it.get("_d", "")), reverse=True)
    return out


def recall_log(event: dict) -> None:
    try:
        path = Path(sb_config.sb_path("logs", "recall.jsonl"))
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as sink:
            sink.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **event}, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def hashlib_sid(sid: str) -> str:
    import hashlib
    return hashlib.sha256(sid.encode()).hexdigest()[:12]


def prompt_hash(p: str) -> str:
    import hashlib
    return hashlib.sha256(p.strip().encode("utf-8")).hexdigest()[:16]


class _Locked:
    """세션 원장 파일 하나에 대한 잠금 — 동시 훅 실행이 원장을 덮어쓰지 않게."""

    def __init__(self, path: str):
        self.path = path + ".lock"
        self.f = None

    def __enter__(self):
        import sb_lock
        self.f = open(self.path, "a")
        sb_lock.lock_with_timeout(self.f, sb_lock.LOCK_EX, 3)
        return self

    def __exit__(self, *exc):
        import sb_lock
        if self.f:
            sb_lock.lock(self.f, sb_lock.LOCK_UN)
            self.f.close()
        return False


def spawn_correction_check(sid: str, prompt: str, cwd: str) -> None:
    if os.environ.get("SB_CORRECTION", "1") == "0" or not CORRECTION.search(prompt):
        return
    import subprocess
    script = str(Path(__file__).resolve().parent / "sb_correction.py")
    try:
        flags = {"start_new_session": True} if os.name != "nt" else {"creationflags": 0x00000008 | 0x00000200}
        p = subprocess.Popen([sys.executable, script], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, **flags)
        if p.stdin:
            p.stdin.write(json.dumps({"sid": sid, "prompt": prompt[:800], "cwd": cwd}, ensure_ascii=False).encode("utf-8"))
            p.stdin.close()
    except Exception:
        pass


def pending_corrections(sid: str, notified: set):
    out = []
    try:
        with open(CORRECTION_QUEUE, "rb") as fb:
            fb.seek(0, os.SEEK_END)
            fb.seek(max(0, fb.tell() - 262144))
            tail = fb.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return out
    for line in tail:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        key = r.get("ts", "") + "|" + r.get("rule", "")[:40]
        if r.get("sid") == sid and key not in notified:
            out.append((key, r.get("rule", "")))
    return out


def correction_note(sid: str, prompt: str, cwd: str) -> str:
    """교정 판정 작업을 프롬프트당 한 번 띄우고, 이 세션에 쌓인 미통지 후보를 최대 3건 알린다(보여 준 것만 통지 완료)."""
    path = os.path.join(STATE_DIR, re.sub(r"[^\w-]", "_", sid) + ".corr.json")
    note = ""
    try:
        with _Locked(path):
            try:
                cst = json.load(open(path, encoding="utf-8"))
            except Exception:
                cst = {"notified": [], "checked": []}
            ph = prompt_hash(prompt)
            p = prompt.strip()
            if p and not p.startswith(("/", "<")) and ph not in cst["checked"]:
                cst["checked"] = (cst["checked"] + [ph])[-200:]
                spawn_correction_check(sid, p, cwd)
            shown = pending_corrections(sid, set(cst["notified"]))[:3]
            if shown:
                note = ("[교정 감지] 이 세션의 사용자 교정이 지속 규칙으로 보인다. 맞으면 지금 규칙·메모리에 저장하고, 아니면 무시한다.\n"
                        + "\n".join("- " + rule for _, rule in shown))
                cst["notified"] = cst["notified"] + [k for k, _ in shown]
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(cst, fh)
    except Exception:
        pass
    return note


def emit(ctx: str) -> None:
    if ctx:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": ctx}}))  # ASCII 이스케이프(윈도우 인코딩)


def main():
    try:
        raw = json.loads(sys.stdin.read() or "{}")
    except Exception:
        return
    prompt = str(raw.get("prompt") or "")
    if "codex" in sys.argv[1:]:   # Codex: exec 자동화 세션에는 주입·교정 판정을 하지 않는다
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from codex_hook import is_automation
            if is_automation(raw):
                return
        except Exception:
            pass
    sid = str(raw.get("session_id") or "nosession")
    os.makedirs(STATE_DIR, exist_ok=True)
    internal = os.environ.get("CLAUDE_MEM_INTERNAL") == "1" or os.environ.get("SB_RECALL", "1") == "0"
    corr = "" if internal else correction_note(sid, prompt, str(raw.get("cwd") or ""))
    if not gate(prompt):
        emit(corr)
        return
    # claude-mem 의 project 는 cwd 폴더 이름이다(sb_scope id 와 다른 이름공간 — 의도된 분리).
    project = os.path.basename(os.path.normpath(str(raw.get("cwd") or ""))) if raw.get("cwd") else ""
    state_path = os.path.join(STATE_DIR, re.sub(r"[^\w-]", "_", sid) + ".json")
    if not os.path.exists(state_path):   # 새 세션일 때만: 오래된 세션 상태 파일 정리
        cutoff = time.time() - STATE_TTL_DAYS * 86400
        for name in os.listdir(STATE_DIR):
            fp = os.path.join(STATE_DIR, name)
            try:
                if os.path.getmtime(fp) < cutoff:
                    os.remove(fp)
            except OSError:
                pass
    lk = _Locked(state_path)
    try:
        lk.__enter__()
    except Exception:
        lk = None
    try:
        _main_locked(raw, prompt, sid, project, state_path, corr)
    finally:
        if lk:
            lk.__exit__()


def _main_locked(raw, prompt, sid, project, state_path, corr):
    ph = prompt_hash(prompt)
    seen_wiki = set()
    try:
        st = json.load(open(state_path, encoding="utf-8")); seen = set(st.get("ids", []))
        last = st.get("last_prompt_sha") or (prompt_hash(st["last_prompt"]) if st.get("last_prompt") else "")
        seen_wiki = set(st.get("wiki", []))
    except Exception:
        seen, last = set(), ""
    if ph == last:      # identical re-submission → nothing new to add
        emit(corr)
        return
    t0 = time.time()
    items = None
    gated = False              # 관련도 문턱을 통과한 주입인가(Stop 게이트는 이때만 되돌린다)
    if BACKEND == "recalld":   # 상주 한국어 형태소 색인 + 관련도 문턱(eval/retrieval_eval.py 근거)
        items = recalld_search(prompt, project, str(raw.get("cwd") or ""))
        gated = bool(items)
    if items is None:          # 서버가 아직 안 떴으면 이번만 워커로(서버는 백그라운드로 띄워 둔다)
        try:
            items = search(prompt, project)
        except Exception as exc:
            # 두 백엔드 모두 실패 — '관련 기록 없음'과 구분되게 알리고 기록한다(프롬프트는 남기지 않음).
            recall_log({"sid": hashlib_sid(sid), "project": project, "failed": type(exc).__name__,
                        "ms": int((time.time() - t0) * 1000)})
            sys.stderr.write(f"sb-recall: recall unavailable ({type(exc).__name__})\n")
            emit("\n\n".join(x for x in (corr, FAIL_NOTICE) if x))
            return
    items = refine(enrich(items, sid), prompt, project)
    fresh = [it for it in items if it["id"] not in seen][:MAX_ITEMS]
    hint = TIME_HINT if is_history_question(prompt) else ""
    # 위키는 관측 회수가 늦어 워커로 내려간 경우에도 따로 묻는다(위키 조회는 수십 ms, 서버가 죽었으면 바로 실패해 빈 목록).
    # 세션에서 한 번 보인 페이지는 다시 넣지 않는다.
    # 구역(위키·노트·헤르메스 …)마다 WIKI_MAX 건까지 — 큰 구역이 정본 위키 자리를 차지하지 않게 따로 센다.
    wiki, per_group = [], {}
    for w in (wiki_search(prompt) if BACKEND == "recalld" else []):
        g = w.get("group") or WIKI_GROUP
        if w.get("page") in seen_wiki or per_group.get(g, 0) >= WIKI_MAX:
            continue
        per_group[g] = per_group.get(g, 0) + 1
        wiki.append(w)
    recall_log({"sid": hashlib_sid(sid), "project": project, "ids": [it["id"] for it in fresh],
                "hint": bool(hint), "gated": gated, "wiki": [w["page"] for w in wiki],
                "ms": int((time.time() - t0) * 1000)})
    if not fresh and not hint and not wiki:
        emit(corr)
        return
    lines = [f"- #{it['id']} {it['date']} {it.get('project','')[:18]} · {it['title'][:70]}"
             + (f" ⚑{it['note'][:80]}" if it.get("note") else "") for it in fresh]
    bodies = _bodies([it["id"] for it in fresh[:BODIES]]) if BODIES > 0 else {}
    if bodies:   # 상위 N건은 요지 한 줄을 같이 — 제목만으로는 관련 여부 판단·활용이 안 된다
        lines = [ln + (("\n    ↳ " + bodies[it["id"]]) if it["id"] in bodies else "") for ln, it in zip(lines, fresh)]
    body = "\n".join(lines)
    while len(body) > MAX_CHARS + BODY_CHARS * BODIES and len(lines) > 1:
        lines.pop(); body = "\n".join(lines)
    ctx = ("[세컨브레인 회수] 이 프롬프트와 관련 있을 수 있는 과거 기록"
           + ("(상위 %d건은 요지 포함)" % len(bodies) if bodies else "(제목만)")
           + ". 실제로 관련 있으면 get_observations([ID])로 본문을 가져오고, 아니면 무시한다.\n" + body) if fresh else ""
    canon = [w for w in wiki if (w.get("group") or WIKI_GROUP) == WIKI_GROUP]
    if canon:
        ctx = (ctx + ("\n" if ctx else "") + "[세컨브레인 회수·위키] 관련 있을 수 있는 LLM Wiki 정본 페이지(제목만). "
               "실제로 관련 있으면 wiki_read(page) 또는 볼트 wiki/<이름>.md 를 읽어 쓰고, 아니면 무시한다.\n"
               + "\n".join("- [[%s]] %s %s · %s" % (w["page"], w.get("updated") or "-", w.get("domain") or "-",
                                                    (w.get("title") or "")[:80]) for w in canon))
    for g in dict.fromkeys(w.get("group") for w in wiki if w not in canon):   # 정본이 아닌 구역 — 참고 자료로만 쓴다
        ctx = (ctx + ("\n" if ctx else "") + "[세컨브레인 회수·%s] 관련 있을 수 있는 %s(제목만, 정본 아님 — 기록 당시 내용). "
               "실제로 관련 있으면 wiki_read('<이름>')으로 읽어 쓰고, 아니면 무시한다. 이름은 '볼트:경로'다.\n" % (g, g)
               + "\n".join("- [[%s]] %s · %s" % (w["page"], w.get("date") or w.get("updated") or "-",
                                                  (w.get("title") or "")[:80]) for w in wiki if w.get("group") == g))
    if hint:
        ctx = (ctx + "\n" + hint).strip()
    if corr:
        ctx = corr + "\n\n" + ctx
    try:
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump({"ids": sorted(seen | {it["id"] for it in fresh}), "wiki": sorted(seen_wiki | {w["page"] for w in wiki}),
                       "last_prompt_sha": ph, "updated": time.time()}, fh)
    except Exception:
        pass
    # recall_gate 의 Stop 게이트 기준 시각 — 기간·이력 질문에만 건다(회수 목록만 붙은 프롬프트는 제외: 매 답변 되돌림 방지)
    if hint:
        try:
            import hashlib, pathlib
            gate_dir = pathlib.Path(os.environ.get("SB_RECALL_GATE_DIR", sb_config.sb_path("logs", "recall-gate")))
            gate_dir.mkdir(parents=True, exist_ok=True)
            (gate_dir / (hashlib.sha256(sid.encode()).hexdigest() + ".needs")).touch()
        except Exception:
            pass
    if os.environ.get("SB_RECALL_DEBUG") == "1":
        sys.stderr.write(f"sb-recall: {len(fresh)} items in {time.time()-t0:.2f}s\n")
    emit(ctx)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001 — 훅은 어떤 이유로도 세션을 막지 않는다
        pass
    sys.exit(0)
