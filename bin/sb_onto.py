#!/usr/bin/env python3
"""sb onto — 위키 볼트 온톨로지(유형·이름 붙은 관계)를 읽기 전용으로 검사·색인·조회한다.

왜: 위키 페이지 frontmatter 에 `type` 과 관계 키(uses·applied-in …)를 적기로 했다(볼트 루트 ontology.md).
    어휘·허용 조합은 ontology.md 표에서 읽는다 — 이 파일에 어휘를 복사하지 않는다(정본 1개).
    볼트에는 한 글자도 쓰지 않는다. 그래프 색인은 SB_HOME/index/ontology.sqlite 생성물이고, 볼트 안 경로는 거부한다.

  sb onto check [--json] [--page 이름]   스키마 위반 검사(ERROR 있으면 종료 1, 설정·스키마 오류는 2)
  sb onto build [--json]                 그래프 색인 다시 만들기
  sb onto show <페이지> [--json]         한 페이지의 유형·나가는/들어오는 관계(역방향 이름 포함)·본문 링크
  sb onto stats [--json]                 유형·관계 개수

볼트 위치: SB_ONTO_VAULT, 없으면 config/wiki.json 의 group 없는 첫 볼트(정본 위키).
"""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sb_config  # noqa: E402
from sb_onto_parse import (ALL, SAME, OntoError, body_links, inside, load_pages, load_schema,  # noqa: E402,F401
                           vault_from_config)

MAX_EDGES = 8


def vault_root() -> Path:
    env = os.environ.get('SB_ONTO_VAULT')
    if env:
        return Path(env).expanduser()
    return vault_from_config(Path(os.environ.get('SB_WIKI_CONFIG') or sb_config.sb_path('config', 'wiki.json')).expanduser())


def index_path(root: Path = None) -> Path:
    p = Path(os.environ.get('SB_ONTO_INDEX') or sb_config.sb_path('index', 'ontology.sqlite')).expanduser()
    if root is None:
        return p
    # 실제로 쓰는 곳은 '부모 폴더(링크 해석) + 파일 이름' — 임시 파일도 여기 생기고 os.replace 도 링크 자체를 바꾼다.
    # 그래서 최종 목적지(링크를 따라간 곳)와 실제 교체 위치를 둘 다 본다. 색인 경로가 링크면 거부한다.
    real_target = Path(os.path.realpath(p.parent)) / p.name
    if p.is_symlink() or inside(real_target, root) or inside(p, root):
        raise OntoError(f'색인 경로가 볼트 안이거나 링크임(볼트에는 쓰지 않는다): {p}')
    return p


# ---------- 검사 ----------

def _allowed(spec, t, src_type=None) -> bool:
    if spec == ALL:
        return True
    if spec == SAME:
        return t == src_type
    return t in spec


def _valid_type(t, types: set) -> bool:
    return isinstance(t, str) and t in types


def check(root: Path = None, only: str = None) -> dict:
    root = root or vault_root()
    schema = load_schema(root)
    pages = load_pages(root, schema)
    types, rels = set(schema['types']), schema['relations']
    complete = schema['migration_status'] == 'complete'
    findings = []

    def add(level, page, msg):
        findings.append({'level': level, 'page': page, 'msg': msg})

    edges = {(s, r, d) for s, pg in pages.items() for r, d in pg['edges']}
    for stem, pg in pages.items():
        if pg['fm_error']:
            add('ERROR', stem, pg['fm_error'])
        for e in pg['value_errors']:
            add('ERROR', stem, e)
        t = pg['type']
        if not pg['has_type']:
            if not pg['fm_error']:
                add('ERROR' if complete else 'INFO', stem, 'type 없음')
        elif not isinstance(t, str):
            add('ERROR', stem, f'type 이 텍스트 1개가 아님: {t!r}')
        elif t not in types:
            add('ERROR', stem, f'어휘 밖 type: {t!r}')
        if len(pg['edges']) > MAX_EDGES:
            add('WARN', stem, f'관계 {len(pg["edges"])}개(>{MAX_EDGES})')
        for r, d in pg['edges']:
            if d not in pages:
                add('ERROR', stem, f'없는 페이지를 가리킴 {r}→{d}')
                continue
            if d == stem:
                add('ERROR', stem, f'자기 참조 {r}')
                continue
            dt = pages[d]['type']
            if _valid_type(t, types) and not _allowed(rels[r]['src'], t):
                add('WARN', stem, f'허용 밖 출발 유형 {t} {r}→{d}')
            if _valid_type(t, types) and _valid_type(dt, types) and not _allowed(rels[r]['dst'], dt, t):
                add('WARN', stem, f'허용 밖 도착 유형 {r}→{d}({dt})')
            if r in schema['symmetric'] and (d, r, stem) in edges and stem < d:
                add('WARN', stem, f'{r} 양쪽 중복 선언 ↔ {d}')
        for link in pg['body_links']:
            if link not in pages:
                add('INFO', stem, f'본문 링크가 위키 페이지가 아님 [[{link}]]')
    for stem in _supersedes_cycles(edges):
        add('ERROR', stem, 'supersedes 순환')
    if only:
        findings = [f for f in findings if f['page'] == only]
    count = Counter(f['level'] for f in findings)
    return {'vault': str(root), 'schema_version': schema['version'], 'migration_status': schema['migration_status'],
            'pages': len(pages), 'edges': len(_canonical(edges, schema['symmetric'])),
            'errors': count['ERROR'], 'warnings': count['WARN'], 'infos': count['INFO'], 'findings': findings}


def _canonical(edges, symmetric: set) -> set:
    """대칭 관계는 정렬한 쌍 하나로."""
    return {(min(s, d), r, max(s, d)) if r in symmetric else (s, r, d) for s, r, d in edges}


def _supersedes_cycles(edges: set) -> list:
    nxt = defaultdict(set)
    for s, r, d in edges:
        if r == 'supersedes':
            nxt[s].add(d)
    bad = []
    for start in list(nxt):
        stack, seen = list(nxt[start]), set()
        while stack:
            n = stack.pop()
            if n == start:
                bad.append(start)
                break
            if n not in seen:
                seen.add(n)
                stack.extend(nxt[n])
    return bad


# ---------- 색인·조회 ----------

_DDL = ('CREATE TABLE page(stem TEXT PRIMARY KEY, type TEXT, title TEXT, domain TEXT, path TEXT);'
        'CREATE TABLE edge(src TEXT, rel TEXT, dst TEXT, origin TEXT, PRIMARY KEY(src, rel, dst, origin));'
        'CREATE TABLE rel(name TEXT PRIMARY KEY, inverse TEXT, symmetric INTEGER);'
        'CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);'
        'CREATE INDEX edge_dst ON edge(dst);')


def _fill(db, root: Path, schema: dict, pages: dict) -> None:
    db.executescript(_DDL)
    types = set(schema['types'])
    typed = {(s, r, d) for s, pg in pages.items() for r, d in pg['edges'] if d in pages and d != s}
    for stem, pg in pages.items():
        fm = pg['fm']
        db.execute('INSERT INTO page VALUES(?,?,?,?,?)', (stem, pg['type'] if _valid_type(pg['type'], types) else None,
                                                          str(fm.get('title') or stem), str(fm.get('domain') or ''), pg['path']))
        for d in set(pg['body_links']):
            if d in pages and d != stem:
                db.execute('INSERT OR IGNORE INTO edge VALUES(?,?,?,?)', (stem, 'related', d, 'body'))
    db.executemany('INSERT OR IGNORE INTO edge VALUES(?,?,?,?)',
                   [(s, r, d, 'frontmatter') for s, r, d in _canonical(typed, schema['symmetric'])])
    for name, r in schema['relations'].items():
        db.execute('INSERT INTO rel VALUES(?,?,?)', (name, r['inverse'], int(name in schema['symmetric'])))
    db.executemany('INSERT INTO meta VALUES(?,?)', [('vault', str(root)), ('schema_version', str(schema['version'])),
                                                    ('migration_status', schema['migration_status'])])
    db.commit()


def build(root: Path = None) -> dict:
    root = root or vault_root()
    out = index_path(root)
    schema = load_schema(root)
    pages = load_pages(root, schema)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.ontology-', suffix='.tmp', dir=out.parent)  # 빌드마다 고유 — 동시 빌드가 서로 지우지 않는다
    os.close(fd)
    try:
        with closing(sqlite3.connect(tmp)) as db:
            _fill(db, root, schema, pages)
            n_page = db.execute('SELECT count(*) FROM page').fetchone()[0]
            typed = db.execute("SELECT count(*) FROM edge WHERE origin='frontmatter'").fetchone()[0]
            body = db.execute("SELECT count(*) FROM edge WHERE origin='body'").fetchone()[0]
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return {'index': str(out), 'pages': n_page, 'typed_edges': typed, 'body_edges': body}


def _db() -> sqlite3.Connection:
    p = index_path(vault_root())
    if not p.exists():
        build()
    db = sqlite3.connect(f'file:{p}?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    return db


def show(stem: str) -> dict:
    with closing(_db()) as db:
        pg = db.execute('SELECT * FROM page WHERE stem=?', (stem,)).fetchone()
        if not pg:
            raise OntoError(f'페이지 없음: {stem}')
        inv = {r['name']: (r['inverse'], r['symmetric']) for r in db.execute('SELECT * FROM rel')}
        q = ("SELECT e.rel, e.{other} AS page, p.type FROM edge e JOIN page p ON p.stem=e.{other} "
             "WHERE e.{me}=? AND e.origin='frontmatter' ORDER BY e.rel, e.{other}")
        out_e = [dict(r) for r in db.execute(q.format(other='dst', me='src'), (stem,))]
        in_e = []
        for r in db.execute(q.format(other='src', me='dst'), (stem,)):
            name, sym = inv.get(r['rel'], (r['rel'], 0))
            if sym:  # 대칭 관계는 양쪽 모두 '나가는' 쪽으로 보여 준다
                out_e.append({'rel': r['rel'], 'page': r['page'], 'type': r['type']})
            else:
                in_e.append({'rel': name, 'page': r['page'], 'type': r['type'], 'stored_as': r['rel']})
        related = sorted({r[0] for r in db.execute(
            "SELECT dst FROM edge WHERE src=? AND origin='body' UNION SELECT src FROM edge WHERE dst=? AND origin='body'",
            (stem, stem))})
    return {'page': stem, 'type': pg['type'], 'title': pg['title'], 'domain': pg['domain'],
            'out': sorted(out_e, key=lambda e: (e['rel'], e['page'])), 'in': in_e, 'related': related}


def stats() -> dict:
    with closing(_db()) as db:
        types = dict(db.execute("SELECT coalesce(type,'(없음)'), count(*) FROM page GROUP BY 1 ORDER BY 2 DESC").fetchall())
        rels = dict(db.execute("SELECT rel, count(*) FROM edge WHERE origin='frontmatter' GROUP BY 1 ORDER BY 2 DESC").fetchall())
        body = db.execute("SELECT count(*) FROM edge WHERE origin='body'").fetchone()[0]
        meta = dict(db.execute('SELECT k, v FROM meta').fetchall())
    return {**meta, 'types': types, 'relations': rels, 'body_links': body}


# ---------- CLI ----------

def _print_check(r: dict) -> None:
    print(f"온톨로지 검사 — 볼트 {r['vault']} · 스키마 v{r['schema_version']} ({r['migration_status']}) · "
          f"페이지 {r['pages']} · 관계 {r['edges']}")
    print(f"ERROR {r['errors']} · WARN {r['warnings']} · INFO {r['infos']}")
    for f in r['findings']:
        if f['level'] != 'INFO':
            print(f"  {f['level']:5} {f['page']}: {f['msg']}")
    if r['infos']:
        print(f"  (INFO {r['infos']}건은 --json 으로)")


def _print_show(r: dict) -> None:
    print(f"{r['page']} [{r['type'] or '유형 없음'}] {r['title']}")
    for e in r['out']:
        print(f"  → {e['rel']:15} {e['page']} [{e['type'] or '?'}]")
    for e in r['in']:
        print(f"  ← {e['rel']:15} {e['page']} [{e['type'] or '?'}]")
    if r['related']:
        print(f"  ~ related {len(r['related'])}: " + ', '.join(r['related'][:12]) + (' …' if len(r['related']) > 12 else ''))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='sb onto', description='위키 온톨로지 읽기 전용 검사·색인·조회')
    sub = ap.add_subparsers(dest='cmd', required=True)
    c = sub.add_parser('check'); c.add_argument('--json', action='store_true'); c.add_argument('--page')
    b = sub.add_parser('build'); b.add_argument('--json', action='store_true')
    s = sub.add_parser('show'); s.add_argument('page'); s.add_argument('--json', action='store_true')
    t = sub.add_parser('stats'); t.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    try:
        if a.cmd == 'check':
            r = check(only=a.page)
            print(json.dumps(r, ensure_ascii=False, indent=1, default=str)) if a.json else _print_check(r)
            return 1 if r['errors'] else 0
        if a.cmd == 'show':
            r = show(a.page)
            if not a.json:
                _print_show(r)
                return 0
        else:
            r = build() if a.cmd == 'build' else stats()
        print(json.dumps(r, ensure_ascii=False, indent=1, default=str))
        return 0
    except OntoError as e:
        print(f'sb onto: {e}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
