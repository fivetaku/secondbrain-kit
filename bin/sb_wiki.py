#!/usr/bin/env python3
"""sb wiki — 마크다운 위키 볼트(LLM Wiki)를 읽기 전용으로 색인해 sb recall 에서 함께 찾는다.

왜: sb recall 은 claude-mem 관측만 찾는다. 두고두고 쓰는 정본 지식은 위키 볼트에 있어서 따로 물어야 했다.
    볼트에는 한 글자도 쓰지 않는다 — 색인은 SB_HOME/index/wiki_fts.sqlite 에 두는 생성물이다(지워도 다시 만든다).
    임베딩·벡터는 쓰지 않는다(형태소 키워드 색인만).

설정 SB_HOME/config/wiki.json — 없거나 vaults 가 비면 기능 전체가 꺼진다:
  {"vaults": [{"name": "demo", "root": "~/vaults/demo", "include": ["wiki"], "exclude": ["wiki/digests"]}]}
  볼트마다 "group"(구역 이름, 기본 위키)과 "inject"(false 면 프롬프트 자동 주입에서 뺀다 — 찾기·읽기는 그대로)를 적을 수 있다.

  sb wiki search '<질의>' [--limit N] [--json]   위키만 검색
  sb wiki read '<이름>' [--json]                 색인된 페이지 본문(이름, '볼트:경로', 볼트 기준 상대경로)
  sb wiki build [--full] [--json]                색인 갱신(바뀐 파일만, --full 은 전부 다시)
  sb wiki status [--json]                        색인 상태

끄기: 설정 파일을 치우거나 SB_WIKI=0.
"""
import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sb_config  # noqa: E402
import sb_fts_ko  # noqa: E402
import sb_lock  # noqa: E402

TITLE_WEIGHT = 6.0          # 제목에 걸린 단어를 본문보다 크게 본다(개념 1개 = 파일 1개라 제목이 곧 주제)
RARE_DF = 0.10              # 위키 페이지의 이 비율 미만에만 나오는 단어를 '드문 단어'로 본다
# 위키 페이지는 길고(중앙값 수백 단어) 주제가 비슷해 본문 기준으로는 주제 단어 대부분이 '흔한 단어'가 된다
# (실측 2026-11-14, 177쪽: '설계' 56%, '상태' 49%, '필터' 15%). 그래서 제목에 걸린 단어는 제목 기준 빈도로 따로 본다.
BODY_ONLY_MATCHED = 3       # 제목에 안 걸리고 본문에만 걸린 경우 필요한 겹친 단어 수
SNIPPET = 160
MAX_READ = 2_000_000        # 이보다 큰 파일은 색인하지 않는다(위키 페이지가 아니다)
_FM_KEYS = ('title', 'domain', 'updated', 'tags')
# 파일 이름이 날짜·일련번호뿐이면(내보낸 대화 기록 등) 제목 단어로 치지 않는다 — 제목 덮음 비율이 번호 토큰만큼 깎여 주입에서 빠졌다
_ID_STEM = re.compile(r'^[0-9a-fA-F_\-]+$')
DEFAULT_GROUP = '위키'      # 볼트 설정에 group 이 없으면 여기에 든다. 구역([위키]·[노트]·…)은 group 마다 따로 찾고 따로 보여 준다
_last_check = 0.0
_check_lock = threading.Lock()
_df_cache = {'key': None, 'df': {}, 'tdf': {}, 'n': 1}


def enabled() -> bool:
    return os.environ.get('SB_WIKI', '1') != '0' and bool(load_config())


def config_path() -> Path:
    return Path(os.environ.get('SB_WIKI_CONFIG') or sb_config.sb_path('config', 'wiki.json')).expanduser()


def index_path() -> Path:
    return Path(os.environ.get('SB_WIKI_INDEX') or sb_config.sb_path('index', 'wiki_fts.sqlite')).expanduser()


def load_config() -> list:
    """설정의 볼트 목록. 파일이 없거나 깨졌으면 빈 목록(= 꺼짐)."""
    try:
        data = json.loads(config_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    vaults = []
    for v in data.get('vaults') or []:
        root = Path(str(v.get('root') or '')).expanduser()
        if not v.get('root') or not root.is_dir():
            continue
        vaults.append({'name': str(v.get('name') or root.name), 'root': root.resolve(),
                       'include': [str(p).strip('/') for p in (v.get('include') or ['wiki'])],
                       'exclude': [str(p).strip('/') for p in (v.get('exclude') or [])],
                       'group': str(v.get('group') or DEFAULT_GROUP),
                       # 자동 주입은 inject 를 안 적었거나 true 일 때만 — 그 밖의 값("false"·0 등 잘못 적은 것 포함)은 끈다
                       'inject': v.get('inject', True) is True})
    return vaults


def groups(items=None) -> list:
    """구역 이름(설정에 적힌 순서). items 를 주면 그 결과에 실제로 나온 구역만."""
    if items is not None:
        return list(dict.fromkeys(it.get('group') or DEFAULT_GROUP for it in items))
    return list(dict.fromkeys(v['group'] for v in load_config()))


def _config_hash(vaults: list) -> str:
    key = [(v['name'], str(v['root']), v['include'], v['exclude']) for v in vaults]
    return hashlib.sha256(json.dumps(key, ensure_ascii=False).encode('utf-8')).hexdigest()[:16]


def _nfc(text: str) -> str:
    """경로 비교용 — 맥은 한글 파일 이름을 풀어 쓴 꼴(NFD)로 돌려줄 수 있어, 설정에 적은 이름과 글자가 달라 보인다."""
    return unicodedata.normalize('NFC', text)


def _under(rel: str, folders) -> bool:
    """rel(볼트 기준 경로)이 folders 중 하나이거나 그 아래인가. '.' 은 볼트 전체."""
    rel = _nfc(rel)
    return any(f in ('', '.') or rel == f or rel.startswith(f + '/') for f in (_nfc(x) for x in folders))


def _wanted(vault: dict, rel: str) -> bool:
    """색인 대상인가 — include 아래이고, exclude 아래가 아니고, 숨김 폴더·파일이 아니고, .md 다."""
    parts = rel.split('/')
    return (rel.endswith('.md') and _under(rel, vault['include']) and not _under(rel, [e for e in vault['exclude'] if e])
            and not any(part.startswith('.') for part in parts))


def _files(vault: dict):
    """볼트의 색인 대상 .md 파일 (상대경로, 절대경로). 같은 규칙(_wanted)을 보이는 경로와 링크가 가리키는 진짜 경로에
    모두 건다 — 색인 폴더 안의 링크로 볼트 밖, 색인 대상이 아닌 폴더, 제외한 폴더, 숨김 폴더를 읽지 않게."""
    root = vault['root']
    for inc in vault['include']:
        base = (root / inc)
        if not base.is_dir():
            continue
        for p in sorted(base.rglob('*.md')):
            rel = p.relative_to(root).as_posix()
            if not _wanted(vault, rel):
                continue
            try:
                real = p.resolve()
                real_rel = real.relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
            if _wanted(vault, real_rel) and real.is_file():
                yield rel, real


def _split(text: str):
    """(frontmatter dict, 본문). frontmatter 는 첫 '---' 블록에서 필요한 키만 줄 단위로 읽는다."""
    meta = {}
    if text.startswith('---'):
        end = text.find('\n---', 3)
        if end != -1:
            for line in text[3:end].splitlines():
                m = re.match(r'^([A-Za-z_]+):\s*(.*)$', line)
                if m and m.group(1) in _FM_KEYS:
                    meta[m.group(1)] = m.group(2).strip().strip('"\'')
            nl = text.find('\n', end + 1)
            text = text[nl + 1:] if nl != -1 else ''
    return meta, text


def _plain(body: str) -> str:
    # 길이를 묶고 '['·줄바꿈을 건너지 않게 한다 — 닫히지 않은 '[[' 가 많은 파일에서 느려지지 않게
    body = re.sub(r'\[\[([^\[\]|\n]{1,300})\|([^\[\]\n]{1,300})\]\]', r'\1 \2', body)   # [[대상|표시]] → 둘 다 남긴다
    body = re.sub(r'\[\[([^\[\]\n]{1,300})\]\]', r'\1', body)
    return re.sub(r'[`*_>#|]+', ' ', body)


def _open(create: bool) -> 'sqlite3.Connection':
    path = index_path()
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path.resolve().as_uri() + ('?mode=rwc' if create else '?mode=ro'), uri=True)
    if create:
        with conn:
            conn.execute('CREATE TABLE IF NOT EXISTS wiki_docs (path TEXT PRIMARY KEY, vault TEXT, title TEXT, '
                         'domain TEXT, updated TEXT, tags TEXT, mtime REAL, size INTEGER, content_hash TEXT, '
                         'tokenizer TEXT, indexed_at INTEGER)')
            conn.execute('CREATE VIRTUAL TABLE IF NOT EXISTS wiki_fts USING fts5(path UNINDEXED, title, body)')
            conn.execute('CREATE TABLE IF NOT EXISTS wiki_meta (key TEXT PRIMARY KEY, value TEXT)')
    return conn


def _key(vault: dict, rel: str) -> str:
    return vault['name'] + ':' + rel


def build(full: bool = False) -> dict:
    """바뀐 파일만 다시 토큰화한다. (mtime,size) 가 같으면 건너뛰고, 디스크에서 사라진 파일은 색인에서 뺀다."""
    start = time.monotonic()
    vaults = load_config()
    if not vaults or os.environ.get('SB_WIKI', '1') == '0':
        return {'enabled': False, 'indexed': 0, 'skipped': 0, 'removed': 0, 'documents': 0}
    target = index_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tokenizer = sb_fts_ko._tokenizer()
    cfg = _config_hash(vaults)
    indexed = skipped = removed = 0
    with (target.parent / (target.name + '.lock')).open('a') as lock:
        sb_lock.lock_with_timeout(lock, sb_lock.LOCK_EX, 20.0)
        with closing(_open(True)) as conn:
            meta = dict(conn.execute('SELECT key, value FROM wiki_meta'))
            if full or meta.get('tokenizer') != tokenizer or meta.get('config_hash') != cfg:
                with conn:
                    conn.execute('DELETE FROM wiki_fts')
                    conn.execute('DELETE FROM wiki_docs')
            known = {r[0]: (r[1], r[2], r[3]) for r in
                     conn.execute('SELECT path, mtime, size, content_hash FROM wiki_docs')}
            seen = set()
            with conn:
                for vault in vaults:
                    for rel, real in _files(vault):
                        key = _key(vault, rel)
                        seen.add(key)
                        try:
                            st = real.stat()
                        except OSError:
                            continue
                        old = known.get(key)
                        if old and abs(old[0] - st.st_mtime) < 1e-6 and old[1] == st.st_size:
                            skipped += 1
                            continue
                        if st.st_size > MAX_READ:
                            continue
                        try:
                            text = real.read_text(encoding='utf-8', errors='replace')
                        except OSError:
                            continue
                        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
                        fm, body = _split(text)
                        title = fm.get('title') or real.stem
                        if old and old[2] == digest:   # 내용은 같고 시각만 바뀜(동기화) — 재토큰화 없이 시각만 맞춘다
                            conn.execute('UPDATE wiki_docs SET mtime=?, size=? WHERE path=?',
                                         (st.st_mtime, st.st_size, key))
                            skipped += 1
                            continue
                        conn.execute('DELETE FROM wiki_fts WHERE path = ?', (key,))
                        conn.execute('INSERT INTO wiki_fts (path, title, body) VALUES (?,?,?)',
                                     (key, ' '.join(sb_fts_ko.tokenize_ko(title if _ID_STEM.match(real.stem) and fm.get('title')
                                                                           else title + ' ' + real.stem)),
                                      ' '.join(sb_fts_ko.tokenize_ko(_plain(body)))))
                        conn.execute('INSERT OR REPLACE INTO wiki_docs VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                                     (key, vault['name'], title, fm.get('domain', ''), fm.get('updated', ''),
                                      fm.get('tags', ''), st.st_mtime, st.st_size, digest, tokenizer, int(time.time())))
                        indexed += 1
                for key in set(known) - seen:
                    conn.execute('DELETE FROM wiki_fts WHERE path = ?', (key,))
                    conn.execute('DELETE FROM wiki_docs WHERE path = ?', (key,))
                    removed += 1
                conn.executemany('INSERT OR REPLACE INTO wiki_meta (key, value) VALUES (?,?)',
                                 [('tokenizer', tokenizer), ('config_hash', cfg), ('last_build', str(int(time.time())))])
            docs = conn.execute('SELECT COUNT(*) FROM wiki_docs').fetchone()[0]
    if indexed or removed:
        _df_cache.update(key=None, groups={})
    return {'enabled': True, 'indexed': indexed, 'skipped': skipped, 'removed': removed, 'documents': docs,
            'took_ms': round((time.monotonic() - start) * 1000)}


def ensure_current(min_interval: float = 60.0, background: bool = True) -> None:
    """min_interval 초에 한 번만 파일 변경을 점검한다. 상주 서버에서는 요청을 막지 않게 백그라운드로 돈다."""
    global _last_check
    if not enabled():
        return
    with _check_lock:
        if time.time() - _last_check < min_interval and index_path().exists():
            return
        _last_check = time.time()

    def run():
        try:
            build()
        except Exception:  # noqa: BLE001 — 색인 실패가 회수를 막으면 안 된다
            pass
    if background and index_path().exists():
        threading.Thread(target=run, daemon=True).start()
    else:
        run()


def status() -> dict:
    vaults = load_config()
    out = {'enabled': bool(vaults) and os.environ.get('SB_WIKI', '1') != '0', 'config': str(config_path()),
           'index': str(index_path()), 'vaults': [{'name': v['name'], 'root': str(v['root']), 'group': v['group']} for v in vaults],
           'documents': 0, 'last_build': None, 'tokenizer': None}
    if index_path().exists():
        try:
            with closing(_open(False)) as conn:
                meta = dict(conn.execute('SELECT key, value FROM wiki_meta'))
                out['documents'] = conn.execute('SELECT COUNT(*) FROM wiki_docs').fetchone()[0]
                out['last_build'] = int(meta['last_build']) if meta.get('last_build') else None
                out['tokenizer'] = meta.get('tokenizer')
        except sqlite3.Error as exc:
            out['error'] = str(exc)[:120]
    return out


def _df(conn, names: list) -> tuple:
    """단어별 문서 빈도(드문 단어 판정용) — 구역(볼트 묶음)마다 따로 센다. 색인이 다시 만들어질 때만 새로 센다.
    구역을 나누는 이유: 노트 수천 건이 섞이면 위키 페이지의 '드문 단어' 기준이 달라져 판정이 흔들린다."""
    key = (str(index_path()), (conn.execute("SELECT value FROM wiki_meta WHERE key='last_build'").fetchone() or [''])[0])
    if _df_cache['key'] != key:
        _df_cache.update(key=key, groups={})
    gkey = tuple(sorted(names))
    if gkey not in _df_cache.setdefault('groups', {}):
        from collections import Counter
        df, tdf, n = Counter(), Counter(), 0
        for title, body in conn.execute('SELECT f.title, f.body FROM wiki_fts f JOIN wiki_docs d ON d.path = f.path '
                                        'WHERE d.vault IN (%s)' % ','.join('?' * len(gkey)), gkey):
            n += 1
            df.update(set((title + ' ' + body).split()))
            tdf.update(set(title.split()))
        _df_cache['groups'][gkey] = (df, tdf, max(1, n))
    return _df_cache['groups'][gkey]


def _has(token: str, words: set) -> bool:
    """단어 집합에 token 이 있거나(같은 꼴), 2글자 이상이면 token 으로 시작하는 단어가 있는가."""
    return token in words or (len(token) >= 2 and any(w.startswith(token) for w in words))


def _snippet(vault_root: Path, rel: str, tokens: list) -> str:
    try:
        real = (vault_root / rel).resolve()
        real.relative_to(vault_root)      # 색인 뒤에 링크로 바뀐 파일이 볼트 밖을 가리키면 읽지 않는다
        if real.stat().st_size > MAX_READ:
            return ''
        _fm, body = _split(real.read_text(encoding='utf-8', errors='replace'))
    except (OSError, ValueError):
        return ''
    body = re.sub(r'\s+', ' ', _plain(body)).strip()
    low = body.lower()
    pos = min((p for p in (low.find(t) for t in tokens) if p >= 0), default=0)
    start = max(0, pos - 40)
    return ('…' if start else '') + body[start:start + SNIPPET] + ('…' if len(body) > start + SNIPPET else '')


_UNSAFE_NAME = re.compile(r"""['"`$;|&<>\\\n\r]""")


def name_safe(page) -> bool:
    """이 이름을 "sb wiki read '<이름>'" 안내에 그대로 넣어도 되는가 — 따옴표·셸 기호가 있으면 안 된다."""
    page = str(page or '')
    return bool(page) and not _UNSAFE_NAME.search(page)


def _one_line(value, cap: int = 200) -> str:
    """결과에 실어 보낼 글자열 — 줄바꿈·제어 문자를 공백으로 접고 길이를 자른다(제목·파일 이름은 볼트 내용이라 믿지 않는다)."""
    return ' '.join(''.join(c if c.isprintable() else ' ' for c in str(value or '')).split())[:cap]


def search(tokens: list, limit: int = 3, stop=frozenset(), gate=None, snippets: bool = True) -> dict:
    """tokens(질의 명사) 로 위키를 찾는다. 판정은 문서마다 따로 한다 — 통과한 것만 'pass': True.
    stop: 판정에서 세지 않을 흔한 단어, gate(matched, coverage, rare) -> bool: 관련도 판정 함수."""
    out = {'enabled': enabled(), 'items': [], 'gate': {'matched': 0, 'coverage': 0.0, 'pass': False}}
    tokens = [t for t in dict.fromkeys(t.lower() for t in tokens) if t]
    if not out['enabled'] or not tokens or not index_path().exists():
        return out
    cfg = load_config()
    roots = {v['name']: v['root'] for v in cfg}
    injectable = {}
    for v in cfg:   # 이름이 같은 볼트가 둘이면 하나라도 껐을 때 끈 것으로 본다
        injectable[v['name']] = injectable.get(v['name'], True) and v['inject']
    by_group = {}
    for v in cfg:
        by_group.setdefault(v['group'], []).append(v['name'])
    counted = [t for t in tokens if t not in stop] or tokens
    # 2글자 이상은 앞부분 일치도 찾는다 — 형태소 분석은 문맥에 따라 '생산성'을 '생산'+접미사로도, 한 단어로도 쪼갠다
    match = ' OR '.join('"' + t.replace('"', '""') + '"' + ('*' if len(t) >= 2 else '') for t in tokens)
    found = []
    with closing(_open(False)) as conn:
        for group, names in by_group.items():   # 구역마다 따로 찾는다 — 큰 볼트가 작은 볼트 결과를 밀어내지 않게
            rows = conn.execute('SELECT f.path, f.title, f.body, bm25(wiki_fts, 0.0, ?, 1.0) AS s, d.vault, d.title, d.domain, '
                                'd.updated, d.mtime FROM wiki_fts f JOIN wiki_docs d ON d.path = f.path WHERE wiki_fts MATCH ? '
                                'AND d.vault IN (%s) ORDER BY s, f.path LIMIT ?' % ','.join('?' * len(names)),
                                (TITLE_WEIGHT, match, *names, max(limit * 4, 8))).fetchall()
            found.append((group, rows, _df(conn, names)))
    for group, rows, (df, tdf, n) in found:
        for key, ttoks, btoks, score, vault, title, domain, updated, mtime in rows:
            twords = set(ttoks.split())
            words = twords | set(btoks.split())
            in_t = {t for t in counted if _has(t, twords)}
            hit = [t for t in counted if t in in_t or _has(t, words)]
            matched = len(hit)
            coverage = matched / len(counted)
            # 드문 단어 근거는 둘 중 하나다.
            #  ① 이 페이지 제목에 있으면서 제목 기준으로 드문 단어(개념 1개 = 파일 1개라 제목이 곧 주제)
            #  ② 제목 근거가 없으면 본문에서 드문 단어가 2개 이상이고 겹친 단어가 3개 이상일 때만
            #     — 긴 페이지는 일반 단어 두 개쯤은 우연히 품는다(실측: '점심 메뉴 추천'이 '메뉴'·'추천'으로 통과하던 오탐)
            if n >= 50:
                rare = sum(1 for t in hit if t in in_t and tdf.get(t, 0) / n < RARE_DF)
                if not rare:
                    body_rare = sum(1 for t in hit if df.get(t, 0) / n < RARE_DF)
                    rare = body_rare if matched >= BODY_ONLY_MATCHED and body_rare >= 2 else 0
            else:
                rare = matched
            # 정본이 아닌 구역(노트·대화 기록)은 제목에 질의 단어가 하나도 안 걸리면 탈락시킨다 — 통화 녹취·회의록처럼 긴 글은
            # 아무 질의와도 본문 단어 서너 개쯤은 겹친다(실측 2026-11-16: 무관 질의 10건 중 4건에 노트가 붙었다).
            if group != DEFAULT_GROUP and not in_t:
                rare = 0
            in_title = len(in_t)
            # 제목 덮음 비율: 이 페이지 제목 단어 가운데 질의가 짚은 몫(드문 단어일수록 무겁게). 자동 주입 판정에 쓴다 —
            # 긴 프롬프트는 긴 본문과 쉽게 겹치므로 '제목을 얼마나 짚었나'가 훨씬 믿을 만한 신호다.
            weight = {w: math.log(1.0 + n / (1.0 + tdf.get(w, 0))) for w in twords}
            covered = sum(v for w, v in weight.items() if any(w == t or (len(t) >= 2 and w.startswith(t)) for t in counted))
            title_cov = covered / sum(weight.values()) if weight else 0.0
            ok = bool(gate(matched, coverage, rare)) if gate else matched >= 2
            rel = key.split(':', 1)[1]
            # page: 위키 구역은 파일 이름(개념 1개 = 파일 1개), 다른 구역은 이름이 겹치므로 '볼트:경로'(read_page 가 둘 다 받는다)
            page = Path(rel).stem if group == DEFAULT_GROUP else vault + ':' + (rel[:-3] if rel.endswith('.md') else rel)
            title, domain, updated = _one_line(title), _one_line(domain, 60), _one_line(updated, 20)
            out['items'].append({'path': rel, 'vault': vault, 'group': group, 'page': _one_line(page, 300), 'title': title,
                                 'domain': domain, 'inject': injectable.get(vault, True),
                                 'updated': updated, 'date': updated or time.strftime('%Y-%m-%d', time.localtime(mtime or 0)),
                                 'score': round(-score, 3), 'matched': matched,
                                 'coverage': round(coverage, 2), 'title_hits': in_title, 'title_cov': round(title_cov, 2), 'pass': ok,
                                 'snippet': _snippet(roots[vault], rel, tokens) if snippets and ok and vault in roots else ''})
    best = next((it for it in out['items'] if it['pass']), out['items'][0] if out['items'] else None)
    if best:
        out['gate'] = {'matched': best['matched'], 'coverage': best['coverage'], 'pass': best['pass']}
    return out


def read_page(name: str) -> dict:
    """위키 페이지 본문. 색인된 페이지만 읽는다 — 이름(확장자·[[ ]] 없이도 됨)이나 볼트 기준 상대경로."""
    want = name.strip().strip('[]').split('|')[0].strip()
    if not want or '\x00' in want:
        raise ValueError('page name required')
    stem = Path(want).name[:-3] if want.endswith('.md') else Path(want).name
    roots = {v['name']: v for v in load_config()}
    if not roots or not index_path().exists():
        raise ValueError('wiki is not enabled')
    with closing(_open(False)) as conn:
        rows = conn.execute('SELECT path, vault, title FROM wiki_docs').fetchall()
    rel_want = want if want.endswith('.md') else want + '.md'
    # '볼트:경로' 꼴이면 그 볼트의 그 파일만. 아니면 상대경로 → 파일 이름 순으로 찾되 위키 구역을 먼저 본다(이름이 겹칠 때)
    exact = [r for r in rows if r[0] == rel_want] if want.split(':', 1)[0] in roots else []
    # 이름이 겹치면 정본 구역을 먼저, 그 안에서는 자동 주입을 켠 볼트를 먼저 — 주입된 이름을 읽었는데 주입을 끈 볼트의 글이 나오지 않게
    order = lambda r: ((roots[r[1]]['group'] != DEFAULT_GROUP, not roots[r[1]]['inject'])   # noqa: E731
                       if r[1] in roots else (True, True))
    hit = exact or sorted([r for r in rows if r[0].split(':', 1)[1] == rel_want], key=order) \
        or sorted([r for r in rows if Path(r[0].split(':', 1)[1]).stem == stem], key=order)
    if not hit:
        raise ValueError('page not found in wiki index: ' + want[:80])
    key, vault, title = hit[0]
    rel = key.split(':', 1)[1]
    root = roots[vault]['root']
    real = (root / rel).resolve()
    real.relative_to(root)    # 색인에 있더라도 볼트 밖을 가리키면 거부(ValueError)
    return {'path': rel, 'vault': vault, 'title': title, 'text': real.read_text(encoding='utf-8', errors='replace')}


def format_lines(items: list, limit: int = 3, group: str = DEFAULT_GROUP) -> list:
    """sb recall 의 구역 한 개([위키]·[노트]·…) — 그 구역에서 판정을 통과한 것만."""
    mine = [i for i in items if i.get('pass') and (i.get('group') or DEFAULT_GROUP) == group][:limit]
    # 이름에 따옴표·셸 기호가 든 페이지는 읽기 명령에 넣지 말라고 줄 끝에 적는다(머리줄이 sb wiki read 를 안내한다)
    warn = lambda it: '' if name_safe(it['page']) else ' (이름에 특수 문자 — sb wiki read 에 넣지 말고 볼트에서 파일을 직접 연다)'   # noqa: E731
    if group == DEFAULT_GROUP:
        return ['- [[%s]] %s %s · %s%s' % (it['page'], it.get('updated') or '-', it.get('domain') or '-',
                                           (it.get('title') or '')[:90], warn(it)) for it in mine]
    return ['- [[%s]] %s · %s%s' % (it['page'], it.get('date') or it.get('updated') or '-', (it.get('title') or '')[:90], warn(it))
            for it in mine]


def header(group: str, count: int) -> str:
    """구역 머리줄."""
    if group == DEFAULT_GROUP:
        return "[위키] %d건 (본문: sb wiki read '<이름>')" % count
    return "[%s] %d건 (이름은 '볼트:경로' — 본문: sb wiki read '<이름>')" % (group, count)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='sb wiki', description='위키 볼트 읽기 전용 색인·검색')
    ap.add_argument('cmd', choices=('search', 'read', 'build', 'status'))
    ap.add_argument('text', nargs='?', default='')
    ap.add_argument('--limit', type=int, default=5)
    ap.add_argument('--full', action='store_true')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    if a.cmd == 'build':
        res = build(full=a.full)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if a.cmd == 'status':
        st = status()
        if a.json:
            print(json.dumps(st, ensure_ascii=False))
        elif not st['enabled']:
            print('[wiki] 꺼짐 — 설정 없음: %s' % st['config'])
        else:
            when = time.strftime('%Y-%m-%d %H:%M', time.localtime(st['last_build'])) if st['last_build'] else '없음'
            print('[wiki] 켜짐 · 문서 %d · 마지막 갱신 %s · 볼트 %s'
                  % (st['documents'], when, ', '.join(v['name'] for v in st['vaults'])))
        return 0
    if not enabled():
        print(json.dumps({'enabled': False, 'items': []}) if a.json else '[wiki] 꺼짐 — 설정 없음: %s' % config_path())
        return 0
    ensure_current(background=False)
    if a.cmd == 'read':
        try:
            page = read_page(a.text)
        except (ValueError, OSError) as exc:
            print(json.dumps({'error': str(exc)}, ensure_ascii=False) if a.json else '[wiki] ' + str(exc), file=sys.stderr)
            return 1
        print(json.dumps(page, ensure_ascii=False) if a.json else page['text'])
        return 0
    import sb_recalld   # 판정 문턱·흔한 단어 목록을 회수 서버와 같게 쓴다
    res = search(sb_fts_ko.ko_query_tokens(a.text), a.limit, sb_recalld.TASK_WORDS, sb_recalld.gate_pass)
    if a.json:
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if not any(it['pass'] for it in res['items']):
        print('[위키] 관련 페이지 없음(표현을 바꿔 다시)')
        return 0
    for grp in groups(res['items']):
        shown = [it for it in res['items'] if it['pass'] and it['group'] == grp][:a.limit]
        if not shown:
            continue
        print(header(grp, len(shown)))
        for it, line in zip(shown, format_lines(shown, a.limit, grp)):
            print(line)
            if it['snippet']:
                print('    ' + it['snippet'][:SNIPPET])
    return 0


if __name__ == '__main__':
    sys.exit(main())
