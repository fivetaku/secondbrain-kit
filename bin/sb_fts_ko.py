#!/usr/bin/env python3
"""Derived Korean FTS index. Run with .venv/bin/python bin/sb_fts_ko.py."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import List, Tuple, Optional, Dict, Any, Iterable, IO

import sb_config
import sb_lock

TOKENIZER_VERSION = 'kiwi-1'
_kiwi = None
_kiwi_release = ''
_loaded = False


def _tokenizer() -> str:
    """Cache Kiwi availability; an unavailable import keeps using bigram-1.

    The id carries the kiwipiepy release (major.minor): segmentation changes between releases
    (0.24/0.25 split unknown compounds differently in a short query than in a long body), so an index
    built by another release must be rebuilt instead of being queried with mismatched tokens.
    """
    global _kiwi, _kiwi_release, _loaded
    if not _loaded:
        try:
            import kiwipiepy
            from kiwipiepy import Kiwi
        except ImportError:
            _kiwi = None
        else:
            _kiwi = Kiwi()
            _kiwi_release = '.'.join(str(getattr(kiwipiepy, '__version__', '')).split('.')[:2])
        _loaded = True
    return '%s+%s' % (TOKENIZER_VERSION, _kiwi_release) if _kiwi is not None else 'bigram-1'


def tokenize_ko(text: str) -> List[str]:
    """Keep content morphemes and lowercase intact ASCII identifiers/paths."""
    identifiers = re.findall(
        r'(?:[A-Za-z]:[\\/]|[~/]|\.{1,2}/)?[A-Za-z0-9_]+'
        r'(?:[._/\\:+-][A-Za-z0-9_]+)*', text)
    tokens = [word.lower() for word in identifiers]
    _tokenizer()
    if _kiwi is None:
        for word in re.findall(r'[가-힣]+', text):
            tokens.extend(word[i:i + 2] for i in range(max(1, len(word) - 1)))
    else:
        tokens.extend(token.form.lower() for token in _kiwi.tokenize(text)
                      if token.tag.startswith('NN')
                      or token.tag in {'VV', 'VA', 'SL', 'SN', 'SH'})
    return tokens


def ko_query_tokens(text: str) -> List[str]:
    """Deduplicate query terms while preserving their order."""
    return list(dict.fromkeys(tokenize_ko(text)))


def _path(index_path: Optional[str] = None) -> Path:
    return Path(index_path or os.environ.get('SB_KO_INDEX')
                or sb_config.sb_path('index', 'ko_fts.sqlite')).expanduser().resolve()


def _source_path(db_path: Optional[str] = None) -> Path:
    return Path(db_path or os.environ.get('SB_CLAUDE_MEM_DB')
                or sb_config.claude_mem_db()).expanduser().resolve()


def open_index(index_path: str = None, create: bool = True) -> "sqlite3.Connection":
    """Open a derived index; inspection mode never creates or writes it."""
    path = _path(index_path)
    source = _source_path()
    if path == source or (path.exists() and source.exists() and path.samefile(source)):
        raise ValueError('Source and index must be different files')
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path.as_uri() + ('?mode=rwc' if create else '?mode=ro'), uri=True)
    if create:
        # WAL: 색인 쓰기(시간당 build·recalld sync) 중에도 회수 읽기가 막히지 않게 한다(2026-12-05, delete 모드에서 FTS 5~70초 대기)
        conn.execute('PRAGMA journal_mode=WAL')
        with conn:
            conn.execute('CREATE TABLE IF NOT EXISTS ko_docs (obs_id INTEGER PRIMARY KEY, project TEXT, content_hash TEXT, tokenizer TEXT, indexed_at INTEGER)')
            conn.execute('CREATE VIRTUAL TABLE IF NOT EXISTS ko_fts USING fts5(obs_id UNINDEXED, project UNINDEXED, body)')
            conn.execute('CREATE TABLE IF NOT EXISTS ko_meta (key TEXT PRIMARY KEY, value TEXT)')
    return conn


def _body(row: sqlite3.Row) -> str:
    parts = [row[key] or '' for key in ('title', 'subtitle', 'narrative', 'text')]
    for key in ('facts', 'concepts'):
        raw = row[key]
        if raw:
            try:
                values = json.loads(raw)
            except (ValueError, TypeError):
                values = [raw]
            if isinstance(values, list):
                parts.extend(value for value in values if isinstance(value, str))
    return ' '.join(tokenize_ko('\n'.join(parts)))


def _remove(conn: sqlite3.Connection, ids: Iterable[int]) -> None:
    for obs_id in ids:
        conn.execute('DELETE FROM ko_fts WHERE rowid = ?', (obs_id,))
        conn.execute('DELETE FROM ko_docs WHERE obs_id = ?', (obs_id,))


# 잠금 대기 상한은 부르는 쪽 성격으로 나눈다. 회수 경로(ensure_current·append_new: 회수 훅·recalld·검색)는 프롬프트를 붙잡지 않게
# 10초에 포기한다. 배치 build(매시간 koindex·야간 ko-index·health 복구·pii 정리)는 늦어도 되므로 다른 작성자가 끝날 때까지
# 기다린다 — PC 가 깨어나면 작업 스케줄러가 놓친 koindex 와 nightly 를 함께 시작하고, 한쪽이 밀린 색인을 만드는 동안
# 다른 쪽이 10초 만에 'freshness lock timed out'으로 실패했다(Windows 2026-11-28·29 야간 배치 연속 실패, 이슈 #12).
QUERY_LOCK_TIMEOUT = 10.0
BUILD_LOCK_TIMEOUT = 600.0   # 야간 ko-index 단계 제한(900초) 안에서 기다렸다 이어서 돈다


def _flock(stream: IO[str], operation: int, timeout: float = QUERY_LOCK_TIMEOUT) -> None:
    """Bound lock contention; callers close the file to release it.

    operation uses sb_lock constants (LOCK_SH/LOCK_EX). On Windows SH is EX.
    """
    try:
        sb_lock.lock_with_timeout(stream, operation, timeout)
    except TimeoutError:
        raise TimeoutError('freshness lock timed out: ' + str(stream.name)) from None


def _synchronize(index_path: Optional[str], db_path: Optional[str], full: bool,
                 batch: int, check_source: bool, lock_timeout: float) -> Dict[str, Any]:
    start = time.monotonic()
    if batch <= 0:
        raise ValueError('batch must be positive')
    source = _source_path(db_path)
    target = _path(index_path)
    if source == target or (source.exists() and target.exists() and source.samefile(target)):
        raise ValueError('Source and index must be different files')
    target.parent.mkdir(parents=True, exist_ok=True)
    with (target.parent / (target.name + '.lock')).open('a') as lock:
        _flock(lock, sb_lock.LOCK_EX, lock_timeout)
        # Read the source only after acquiring the lock, including on cache hits.
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src, \
                closing(open_index(str(target))) as dst:
            return _build_snapshot(src, dst, source, full, batch, check_source, start)


def _build_snapshot(src: sqlite3.Connection, dst: sqlite3.Connection, source: Path,
                    full: bool, batch: int, check_source: bool, start: float) -> Dict[str, Any]:
    tokenizer = _tokenizer()
    indexed = skipped = removed = max_id = 0
    src.row_factory = sqlite3.Row
    src.execute('BEGIN')
    meta = dict(dst.execute('SELECT key, value FROM ko_meta'))
    if check_source and meta.get('source_path', str(source)) != str(source):
        raise ValueError('Korean index belongs to a different source')
    previous = {row[0]: (row[1], row[2]) for row in dst.execute('SELECT obs_id, content_hash, tokenizer FROM ko_docs')}
    reset = full or meta.get('tokenizer') != tokenizer or meta.get('source_path') != str(source)
    # One derived transaction: failed or concurrent refreshes never expose a
    # partially refreshed index. batch controls fetch size, not publication.
    with dst:
        if reset:
            dst.execute('DELETE FROM ko_fts')
            dst.execute('DELETE FROM ko_docs')
            dst.execute('DELETE FROM ko_meta')
            previous = {}
        cursor = src.execute(f'SELECT {_COLUMNS} FROM observations ORDER BY id')
        while rows := cursor.fetchmany(batch):
            for row in rows:
                obs_id = row['id']
                max_id = max(max_id, obs_id)
                digest = _digest(row)
                if previous.pop(obs_id, None) == (digest, tokenizer):
                    skipped += 1
                    continue
                _write(dst, row, digest, tokenizer)
                indexed += 1
        removed = len(previous)
        _remove(dst, previous)
        if reset or indexed or removed:
            dst.executemany('INSERT OR REPLACE INTO ko_meta VALUES (?, ?)',
                            [('max_id', str(max_id)), ('tokenizer', tokenizer),
                             ('source_path', str(source)), ('last_build', str(int(time.time())))])
    return {'indexed': indexed, 'skipped': skipped, 'removed': removed,
            'max_id': max_id, 'took_ms': round((time.monotonic() - start) * 1000)}


_COLUMNS = 'id, project, title, subtitle, narrative, text, facts, concepts'


def _digest(row: sqlite3.Row) -> str:
    # Source hashes can be null or omit project/subtitle/facts. Hash
    # actual indexed fields instead; unchanged rows need no Kiwi work.
    return hashlib.sha256(json.dumps(tuple(row), ensure_ascii=False).encode()).hexdigest()


def _write(dst: sqlite3.Connection, row: sqlite3.Row, digest: str, tokenizer: str) -> None:
    obs_id = row['id']
    body = _body(row)
    _remove(dst, [obs_id])
    dst.execute('INSERT INTO ko_docs VALUES (?, ?, ?, ?, ?)',
                (obs_id, row['project'], digest, tokenizer, int(time.time())))
    dst.execute('INSERT INTO ko_fts(rowid, obs_id, project, body) VALUES (?, ?, ?, ?)',
                (obs_id, obs_id, row['project'], body))


def append_new(index_path: Optional[str] = None, db_path: Optional[str] = None) -> Dict[str, Any]:
    """Index only source rows above the index's highest id; seconds cheaper than ensure_current.

    Updates and deletes stay with the full pass (ensure_current/build: the hourly job and
    sb_recalld's periodic full sync). A missing index, another tokenizer or another source
    falls back to the full pass; the result then carries full=True so callers rebuild
    anything derived from the whole index.
    """
    start = time.monotonic()
    source = _source_path(db_path)
    target = _path(index_path)
    if not target.exists() or not source.exists() or source.samefile(target):
        return dict(_synchronize(index_path, db_path, False, 500, True, QUERY_LOCK_TIMEOUT), full=True)
    tokenizer = _tokenizer()
    with (target.parent / (target.name + '.lock')).open('a') as lock:
        _flock(lock, sb_lock.LOCK_EX)
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src, \
                closing(open_index(str(target))) as dst:
            meta = dict(dst.execute('SELECT key, value FROM ko_meta'))
            if meta.get('tokenizer') == tokenizer and meta.get('source_path') == str(source):
                after = dst.execute('SELECT coalesce(max(obs_id), 0) FROM ko_docs').fetchone()[0]
                src.row_factory = sqlite3.Row
                rows = src.execute(f'SELECT {_COLUMNS} FROM observations WHERE id > ? ORDER BY id', (after,)).fetchall()
                with dst:
                    for row in rows:
                        _write(dst, row, _digest(row), tokenizer)
                    if rows:
                        dst.executemany('INSERT OR REPLACE INTO ko_meta VALUES (?, ?)',
                                        [('max_id', str(max(int(meta.get('max_id', 0)), rows[-1]['id']))),
                                         ('last_build', str(int(time.time())))])
                return {'indexed': len(rows), 'max_id': rows[-1]['id'] if rows else after,
                        'took_ms': round((time.monotonic() - start) * 1000), 'full': False}
    return dict(_synchronize(index_path, db_path, False, 500, True, QUERY_LOCK_TIMEOUT), full=True)


def build(index_path: str = None, db_path: str = None, full: bool = False, batch: int = 500) -> Dict[str, Any]:
    """Synchronize a read-only source snapshot, serializing with integrated search."""
    return _synchronize(index_path, db_path, full, batch, False, BUILD_LOCK_TIMEOUT)


def ensure_current(index_path: Optional[str] = None, db_path: Optional[str] = None) -> Dict[str, Any]:
    """Verify every indexed field at the first source read, without a TTL.

    The ledger has no durable change sequence. A read-only scan is deliberate:
    neither max(id), nullable producer hashes nor a new connection's data_version
    can detect all updates/deletes. Only changed rows are retokenized/written.
    Standalone search_ko/status remain pure read-only inspection operations.
    """
    return _synchronize(index_path, db_path, False, 500, True, QUERY_LOCK_TIMEOUT)


def search_ko(query: str, limit: int, projects: Optional[List[str]] = None, index_path: str = None) -> List[Tuple[int, float]]:
    """Return observation IDs and ascending FTS5 bm25 scores."""
    if limit <= 0 or not _path(index_path).exists():
        return []
    tokens = ko_query_tokens(query)
    if not tokens:
        return []
    match = ' OR '.join('"' + token.replace('"', '""') + '"' for token in tokens)
    params = [match]
    sql = 'SELECT obs_id, bm25(ko_fts) FROM ko_fts WHERE ko_fts MATCH ?'
    if projects:
        sql += ' AND project IN (' + ','.join('?' for _ in projects) + ')'
        params.extend(projects)
    sql += ' ORDER BY bm25(ko_fts), obs_id LIMIT ?'
    with closing(open_index(index_path, create=False)) as conn:
        return [(int(row[0]), float(row[1])) for row in conn.execute(sql, [*params, limit])]


def status(index_path: str = None) -> Dict[str, Any]:
    """Inspect index metadata without creating a missing database."""
    if not _path(index_path).exists():
        return {'exists': False, 'documents': 0, 'max_id': 0, 'tokenizer': None, 'last_build': None}
    with closing(open_index(index_path, create=False)) as conn:
        meta = dict(conn.execute('SELECT key, value FROM ko_meta'))
        return {'exists': True, 'documents': conn.execute('SELECT count(*) FROM ko_docs').fetchone()[0],
                'max_id': int(meta.get('max_id', 0)), 'tokenizer': meta.get('tokenizer'),
                'last_build': int(meta['last_build']) if 'last_build' in meta else None}


def main(argv: List[str] = None) -> int:
    """Expose build, status, search and tokens commands as JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    builder = commands.add_parser('build')
    builder.add_argument('--full', action='store_true')
    commands.add_parser('status')
    search = commands.add_parser('search')
    search.add_argument('query')
    search.add_argument('--limit', type=int, default=20)
    search.add_argument('--projects')
    commands.add_parser('tokens').add_argument('text')
    args = parser.parse_args(argv)
    try:
        if args.command == 'build':
            result = build(full=args.full)
        elif args.command == 'status':
            result = status()
        elif args.command == 'search':
            result = search_ko(args.query, args.limit, [p for p in (args.projects or '').split(',') if p])
        else:
            result = tokenize_ko(args.text)
        print(json.dumps(result, ensure_ascii=False))
    except (sqlite3.Error, OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
