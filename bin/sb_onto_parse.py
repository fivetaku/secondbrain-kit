"""sb onto 읽기 계층 — 스키마(ontology.md 표)·페이지 frontmatter·본문 링크를 읽는다. 볼트에 쓰지 않는다.

스키마가 이상하면(표 행 하나라도 못 읽음·모르는 유형·중복 관계·잘못된 메타) OntoError 로 멈춘다 —
조용히 일부만 읽고 통과하면 검사 전체가 거짓 통과가 되기 때문이다.
페이지가 이상하면 그 페이지의 오류로 기록하고 나머지 페이지는 계속 읽는다.
"""
import json
import os
import re
from collections import Counter
from pathlib import Path

SCHEMA_FILE = 'ontology.md'
WIKI_DIR = 'wiki'
ALL = 'ALL'
SAME = 'SAME'
STATUSES = ('draft', 'complete')
_FM_OPEN = '---\n'
_FM = re.compile(r'\A---\n(.*?)\n---[ \t]*(?:\n|\Z)', re.S)
_FM_EMPTY = re.compile(r'\A---\n---[ \t]*(?:\n|\Z)')
_LINK = re.compile(r'^\[\[([^\[\]|#^]+)\]\]$')
_BODY_LINK = re.compile(r'\[\[([^\[\]|#^\n]+)(?:[#^][^\[\]|\n]*)?(?:\|[^\[\]\n]*)?\]\]')
_TICK_FULL = re.compile(r'`([a-z][a-z-]*)`')
_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')


class OntoError(Exception):
    pass


# ---------- YAML ----------

def _yaml():
    try:
        import yaml
    except ImportError as e:  # PyYAML 은 키트 venv 에 chromadb 의존성으로 들어와 있다
        raise OntoError('PyYAML 이 필요함(키트 venv 의 python 으로 실행): %s' % e)
    return yaml


def _loader():
    yaml = _yaml()

    class Loader(yaml.SafeLoader):
        pass

    def no_dup(loader, node, deep=False):
        keys = [loader.construct_object(k, deep=deep) for k, _ in node.value]
        try:
            dup = [k for k, n in Counter(keys).items() if n > 1]
        except TypeError:
            raise yaml.constructor.ConstructorError(None, None, '키가 텍스트가 아님', node.start_mark)
        if dup:
            raise yaml.constructor.ConstructorError(None, None, f'중복 키 {dup}', node.start_mark)
        return loader.construct_mapping(node, deep)

    Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, no_dup)
    return Loader


def split_frontmatter(text: str):
    """(yaml 원문|None, 본문, 오류|None). 여는 --- 만 있고 닫히지 않으면 오류."""
    if _FM_EMPTY.match(text):
        return '', text[_FM_EMPTY.match(text).end():], None
    m = _FM.match(text)
    if m:
        return m.group(1), text[m.end():], None
    if text.startswith(_FM_OPEN):
        return None, text, 'frontmatter 가 닫히지 않음(--- 없음)'
    return None, text, None


def parse_yaml(src: str):
    """(dict|None, 오류|None, 따옴표 여부 {키: [bool…]}). 어떤 YAML 이 와도 예외를 밖으로 내지 않는다."""
    yaml = _yaml()
    if not src.strip():
        return {}, None, {}
    Loader = _loader()
    try:
        data = yaml.load(src, Loader=Loader)  # noqa: S506 — SafeLoader 파생(임의 객체 생성 없음)
        node = yaml.compose(src, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, ValueError, TypeError, OverflowError) as e:
        return None, f'YAML 오류: {str(e).splitlines()[0]}', {}
    if not isinstance(data, dict):
        return None, 'frontmatter 가 키-값 형태가 아님', {}
    bad_keys = [k for k in data if not isinstance(k, str)]
    if bad_keys:  # 키가 전부 텍스트·중복 없음이어야 노드 원문 키로 따옴표 여부를 맞출 수 있다
        return None, f'frontmatter 키가 텍스트가 아님: {bad_keys!r}', {}
    quoted = {}
    for k, v in getattr(node, 'value', []):
        if isinstance(v, yaml.SequenceNode):
            quoted[k.value] = [isinstance(i, yaml.ScalarNode) and i.style in ('"', "'") for i in v.value]
    return data, None, quoted


# ---------- 스키마 ----------

def _cells(line: str) -> list:
    return [c.strip() for c in re.split(r'(?<!\\)\|', line.strip().strip('|'))]


def _is_sep(line: str) -> bool:
    return set(line.replace('|', '').strip()) <= set('-: ')


def _type_set(cell: str, types: set, where: str):
    if cell == '전체':
        return ALL
    if cell == 'A와 같은 유형':
        return SAME
    names = [w.strip().strip('`') for w in re.split(r'[·,]', cell) if w.strip()]
    unknown = [n for n in names if n not in types]
    if not names or unknown:
        raise OntoError(f'ontology.md {where}: 허용 유형을 읽을 수 없음 {cell!r} (모르는 유형 {unknown})')
    return set(names)


def _table_rows(text: str, section: str, ncols: int) -> list:
    """해당 절의 첫 표에서 머리행·구분행을 뺀 데이터 행들.
    표는 빈 줄·제목에서만 끝난다 — 표 안에 '|' 로 시작하지 않는 줄이 끼거나 칸 수가 다르면 OntoError
    (중간 행 하나가 깨져 그 뒤 행이 조용히 빠지는 일을 막는다)."""
    rows, cur, state = [], None, 'before'   # before → header → body → done
    for line in text.splitlines():
        if line.startswith('## '):
            cur = line[3:].split('.', 1)[0].strip()
            continue
        if cur != section or state == 'done':
            continue
        if not line.strip():
            if state == 'body':
                state = 'done'
            continue
        if state == 'before':
            if line.startswith('|'):
                state = 'header'
            continue
        if not line.startswith('|'):
            raise OntoError(f'ontology.md §{section}: 표 안에 표 행이 아닌 줄 {line!r}')
        if state == 'header':
            if not _is_sep(line):
                raise OntoError(f'ontology.md §{section}: 머리행 다음에 구분행이 없음')
            state = 'body'
            continue
        if len(_cells(line)) != ncols:
            raise OntoError(f'ontology.md §{section}: 칸 수가 {ncols}개가 아닌 행 {line!r}')
        rows.append(line)
    return rows


def load_schema(root: Path) -> dict:
    path = root / SCHEMA_FILE
    try:
        text = path.read_text()
    except OSError as e:
        raise OntoError(f'스키마 파일을 읽을 수 없음: {path}: {e}')
    src, _, err = split_frontmatter(text)
    if err or src is None:
        raise OntoError(f'{path}: frontmatter 없음 또는 깨짐 {err or ""}')
    meta, err, _ = parse_yaml(src)
    if err:
        raise OntoError(f'{path}: {err}')
    version, status = meta.get('version'), meta.get('migration_status')
    if not isinstance(version, int) or isinstance(version, bool):
        raise OntoError(f'{path}: version 은 정수여야 함 ({version!r})')
    if status not in STATUSES:
        raise OntoError(f'{path}: migration_status 는 {"|".join(STATUSES)} 중 하나여야 함 ({status!r})')
    types = []
    for line in _table_rows(text, '1', 4):
        c = _cells(line)
        m = _TICK_FULL.fullmatch(c[1]) if len(c) >= 2 else None
        if not m:
            raise OntoError(f'{path} §1: 유형 행을 읽을 수 없음 {line!r}')
        types.append(m.group(1))
    if not types or len(set(types)) != len(types):
        raise OntoError(f'{path} §1: 유형 표가 없거나 중복 유형이 있음')
    tset, rels = set(types), {}
    for line in _table_rows(text, '2', 5):
        c = _cells(line)
        name = _TICK_FULL.fullmatch(c[0]) if len(c) >= 5 else None
        inv = _TICK_FULL.fullmatch(c[4]) if len(c) >= 5 else None
        if not (name and inv):
            raise OntoError(f'{path} §2: 관계 행을 읽을 수 없음 {line!r}')
        if name.group(1) in rels:
            raise OntoError(f'{path} §2: 중복 관계 {name.group(1)}')
        rels[name.group(1)] = {'src': _type_set(c[2], tset, f'§2 {name.group(1)} 허용 A'),
                               'dst': _type_set(c[3], tset, f'§2 {name.group(1)} 허용 B'),
                               'inverse': inv.group(1)}
    if not rels:
        raise OntoError(f'{path} §2: 관계 표가 없음')
    symmetric = {k for k, v in rels.items() if v['inverse'] == k}
    return {'version': version, 'migration_status': status, 'types': types, 'relations': rels,
            'symmetric': symmetric}


# ---------- 본문 링크 ----------

_PARA_END = re.compile(r'\n[ \t]*\n')


def _fence_end(body: str, i: int, marker: str) -> int:
    """i 가 펜스 여는 줄 시작일 때 닫는 줄 다음 위치(닫히지 않으면 끝)."""
    pos = body.find('\n', i)
    while pos >= 0:
        nxt = body.find('\n', pos + 1)
        line = body[pos + 1: nxt if nxt >= 0 else len(body)]
        m = _FENCE.match(line)
        if m and m.group(1)[0] == marker[0] and len(m.group(1)) >= len(marker) and not m.group(2).strip():
            return nxt + 1 if nxt >= 0 else len(body)
        pos = nxt
    return len(body)


def _code_close(body: str, k: int, run: str) -> int:
    """백틱 묶음 run 을 닫는 같은 길이 묶음의 끝 위치. 같은 문단 안에서만 찾는다(없으면 -1)."""
    m = _PARA_END.search(body, k)
    limit = m.start() if m else len(body)
    j = k
    while True:
        j = body.find(run, j, limit)
        if j < 0:
            return -1
        end = j + len(run)
        if body[j - 1] != '`' and (end >= len(body) or body[end] != '`'):
            return end
        while j < limit and body[j] == '`':
            j += 1


def strip_code(body: str) -> str:
    """펜스 코드·인라인 코드·주석(<!-- -->, %% %%)을 한 번에 훑어 지운다 — 먼저 시작한 구간이 이긴다.
    펜스는 줄 처음에서만(들여쓰기 3칸까지, 닫히지 않으면 끝까지), 인라인 코드는 같은 문단 안에서만 닫히며,
    역슬래시로 이스케이프한 백틱은 글자로 본다."""
    out, i, n = [], 0, len(body)
    while i < n:
        if i == 0 or body[i - 1] == '\n':
            eol = body.find('\n', i)
            m = _FENCE.match(body[i: eol if eol >= 0 else n])
            if m and not (m.group(1)[0] == '`' and '`' in m.group(2)):
                i = _fence_end(body, i, m.group(1))
                out.append('\n')
                continue
        ch = body[i]
        if body.startswith('<!--', i) or body.startswith('%%', i):
            close = '-->' if ch == '<' else '%%'
            j = body.find(close, i + (4 if ch == '<' else 2))
            if j < 0:
                break  # 닫히지 않은 주석은 끝까지 주석
            i = j + len(close)
            continue
        if ch == '\\' and i + 1 < n and body[i + 1] == '`':
            out.append('`')
            i += 2
            continue
        if ch == '`':
            k = i
            while k < n and body[k] == '`':
                k += 1
            end = _code_close(body, k, body[i:k])
            if end < 0:
                out.append(body[i:k])  # 짝 없는 백틱은 글자 그대로
                i = k
            else:
                i = end
            continue
        out.append(ch)
        i += 1
    return ''.join(out)


def body_links(body: str) -> list:
    """코드·주석을 뺀 본문의 위키 링크 대상(별칭·제목·블록 참조는 페이지 이름으로)."""
    clean = strip_code(body)
    return [m.group(1).strip() for m in _BODY_LINK.finditer(clean)]


# ---------- 위치·페이지 ----------

def vault_from_config(cfg: Path) -> Path:
    try:
        data = json.loads(cfg.read_text())
    except (OSError, ValueError) as e:
        raise OntoError(f'볼트 위치를 알 수 없음(SB_ONTO_VAULT 또는 {cfg}): {e}')
    vaults = data.get('vaults') if isinstance(data, dict) else None
    if not isinstance(vaults, list):
        raise OntoError(f'{cfg}: vaults 목록이 없음')
    for v in vaults:
        if isinstance(v, dict) and not v.get('group'):
            root = v.get('root')
            if not isinstance(root, str) or not root:
                raise OntoError(f'{cfg}: 정본 위키 볼트의 root 가 텍스트가 아님')
            return Path(root).expanduser()
    raise OntoError(f'{cfg} 에 group 없는 볼트(정본 위키)가 없음')


def load_pages(root: Path, schema: dict) -> dict:
    wiki = root / WIKI_DIR
    if not wiki.is_dir():
        raise OntoError(f'위키 폴더가 없음: {wiki}')
    rel_names = set(schema['relations'])
    pages = {}
    for p in sorted(wiki.glob('*.md')):
        text = p.read_text(errors='replace')
        src, body, err = split_frontmatter(text)
        fm, quoted = {}, {}
        if src is not None and not err:
            fm, err, quoted = parse_yaml(src)
            fm = fm or {}
        pg = {'path': str(p.relative_to(root)), 'fm': fm, 'fm_error': err, 'body_links': body_links(body),
              'has_type': 'type' in fm, 'type': fm.get('type'), 'edges': [], 'value_errors': []}
        for key in sorted(rel_names & set(fm)):
            val = fm[key]
            if not isinstance(val, list):
                pg['value_errors'].append(f'{key}: 따옴표 링크 문자열 목록이 아님')
                continue
            flags = quoted.get(key, [])
            for idx, item in enumerate(val):
                m = _LINK.match(item) if isinstance(item, str) else None
                if not m:
                    pg['value_errors'].append(f'{key}: 링크 형식 아님 {item!r}')
                elif idx >= len(flags) or not flags[idx]:
                    pg['value_errors'].append(f'{key}: 따옴표 없는 링크 {item!r}')
                else:
                    pg['edges'].append((key, m.group(1).strip()))
        pages[p.stem] = pg
    return pages


def inside(path: Path, root: Path) -> bool:
    """심볼릭 링크까지 풀어서 path 가 root 안에 있는가."""
    try:
        Path(os.path.realpath(path)).relative_to(os.path.realpath(root))
        return True
    except ValueError:
        return False
