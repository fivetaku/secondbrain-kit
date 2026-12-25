#!/usr/bin/env python3
"""회수 서버용 1비트 벡터 색인 — Chroma 색인을 메모리에 통째로 올리지 않고 찾는다(SB_RECALLD_VECTOR_BACKEND=bit).

Chroma 는 벡터 전부(1024차원이면 하나에 4KB)를 메모리에 올린다. 여기서는 차원마다 부호 1비트만 남긴 것(128바이트)을 올리고,
질의와 부호가 많이 같은 RESCORE 개만 스냅샷 파일에서 원래 벡터를 읽어 다시 채점한다. 새 벡터 파일은 만들지 않는다.

Chroma 의 로컬 색인 파일(hnswlib 형식)을 직접 읽는다. 공개된 형식이 아니라서 머리말·크기·표본을 확인하고, 하나라도 다르면
ValueError 로 끝낸다. 부르는 쪽(sb_recalld)은 그때 지금 방식(Chroma)으로 돌아간다.

색인 만들기는 대응표가 커서 자식 프로세스로 돌린다: python sb_bitvec.py <스냅샷 폴더>
"""
from __future__ import annotations

import json
import os
import pickle
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import numpy as np

COLLECTION = 'cm__claude-mem'
FORMAT = 1
RESCORE = int(os.environ.get('SB_RECALLD_BIT_RESCORE', '2000'))   # 원래 벡터로 다시 채점할 후보 수
THREADS = 4
SCAN = 1 << 18            # 한 번에 비교할 부호 수(스레드당)
READ = 1 << 14            # 만들 때 한 번에 읽을 벡터 수
OBSERVATION = re.compile(r'obs_(\d+)_')   # claude-mem 이 관측 조각에 붙이는 id
ADD, DELETE = 0, 3        # embeddings_queue.operation
DELETED = 1 << 16         # hnswlib: 첫 4바이트의 셋째 바이트가 삭제 표시


def _bits(vectors: np.ndarray) -> np.ndarray:
    """부호만 남긴다. 64차원마다 uint64 하나."""
    packed = np.packbits(vectors > 0, axis=1)
    short = -packed.shape[1] % 8
    if short:
        packed = np.pad(packed, ((0, 0), (0, short)))
    return packed.view(np.uint64)


def _unit(vectors: np.ndarray) -> np.ndarray:
    length = np.linalg.norm(vectors, axis=-1, keepdims=True)
    return vectors / np.where(length == 0, 1, length)


def _need(ok: bool, what: str) -> None:
    if not ok:
        raise ValueError('unexpected Chroma index: ' + what)


def _records(segment: Path, dim: int) -> np.ndarray:
    """data_level0.bin 을 (이웃, 벡터, 라벨) 표로 연다. 자리는 header.bin 에 적힌 값을 쓴다."""
    head = (segment / 'header.bin').read_bytes()
    _need(len(head) >= 52, 'header')
    version, start, _capacity, count, size, label_at, vector_at = struct.unpack_from('<i6Q', head)
    _need(version == 1 and start == 0, 'version %d' % version)
    _need(label_at == vector_at + dim * 4 and size == label_at + 8 and vector_at >= 4 and vector_at % 4 == 0, 'layout')
    data = segment / 'data_level0.bin'
    _need(data.stat().st_size >= count * size, 'truncated data')
    kind = np.dtype({'names': ['head', 'vector', 'label'], 'formats': ['<u4', ('<f4', (dim,)), '<u8'],
                     'offsets': [0, vector_at, label_at], 'itemsize': size})
    if not count:
        return np.empty(0, kind)
    return np.memmap(data, dtype=kind, mode='r', shape=(count,))


def _catalog(con: sqlite3.Connection):
    row = con.execute('SELECT id, dimension FROM collections WHERE name = ?', (COLLECTION,)).fetchone()
    _need(bool(row and row[1]), 'collection')
    segments = dict(con.execute('SELECT scope, id FROM segments WHERE collection = ?', (row[0],)))
    _need({'VECTOR', 'METADATA'} <= set(segments), 'segments')
    return row[0], int(row[1]), segments['VECTOR'], segments['METADATA']


def _pending(con: sqlite3.Connection, collection: str, segment: str, known, dim: int):
    """아직 색인 파일에 쓰이지 않은 변경. {id: 벡터(지웠으면 None)}"""
    row = con.execute('SELECT seq_id FROM max_seq_id WHERE segment_id = ?', (segment,)).fetchone()
    done = row[0] if row else 0
    done = int.from_bytes(done, 'big') if isinstance(done, bytes) else int(done)
    out = {}
    for op, key, blob, encoding in con.execute(
            "SELECT operation, id, vector, encoding FROM embeddings_queue WHERE seq_id > ? AND topic LIKE '%' || ? ORDER BY seq_id",
            (done, collection)):
        exists = out[key] is not None if key in out else key in known
        if op == DELETE:
            out[key] = None
        elif blob is not None and not (op == ADD and exists):   # 벡터 없는 갱신은 그대로 두고, 이미 있는 id 의 추가는 Chroma 도 버린다
            _need(encoding == 'FLOAT32' and len(blob) == dim * 4, 'queue vector')
            out[key] = np.frombuffer(blob, '<f4')
    return out


def _check_sample(con: sqlite3.Connection, metadata: str, ids) -> None:
    """id 에서 읽은 관측 번호가 저장된 메타데이터와 같은지 표본으로 확인한다."""
    for key in ids:
        row = con.execute("SELECT max(CASE WHEN m.key = 'doc_type' THEN m.string_value END), max(CASE WHEN m.key = 'sqlite_id' THEN m.int_value END) "
                          'FROM embeddings e JOIN embedding_metadata m ON m.id = e.id WHERE e.segment_id = ? AND e.embedding_id = ?',
                          (metadata, key)).fetchone()
        _need(row == ('observation', int(OBSERVATION.match(key).group(1))), 'metadata of ' + key)


def build(snapshot) -> Path:
    """스냅샷 폴더 안의 bitvec/ 에 부호·자리·관측 번호를 만든다. 다 만든 뒤에만 이름을 바꿔 넣는다."""
    snapshot = Path(snapshot)
    out, tmp = snapshot / 'bitvec', snapshot / 'bitvec.tmp'
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    with closing(sqlite3.connect((snapshot / 'chroma.sqlite3').resolve().as_uri() + '?mode=ro', uri=True)) as con:
        collection, dim, segment, metadata = _catalog(con)
        with (snapshot / segment / 'index_metadata.pickle').open('rb') as fh:
            labels = pickle.load(fh)['id_to_label']
        changed = _pending(con, collection, segment, labels, dim)
        names = [k for k in labels if OBSERVATION.match(k) and k not in changed]
        _need(bool(names or changed), 'no observations')
        _check_sample(con, metadata, names[::max(1, len(names) // 50)])
    owner = np.zeros(max(labels.values(), default=0) + 1, np.int64)   # 라벨 → 관측 번호(0 = 관측이 아니거나 바뀐 것)
    for key in names:
        owner[labels[key]] = int(OBSERVATION.match(key).group(1))
    del labels, names
    records = _records(snapshot / segment, dim)
    codes, rows, owners = [], [], []
    for at in range(0, len(records), READ):
        part = records[at:at + READ]
        label = part['label'].astype(np.int64)
        _need(int(label.max()) < len(owner), 'label')
        keep = np.flatnonzero((owner[label] > 0) & (part['head'] & DELETED == 0))
        vectors = part['vector'][keep]
        if len(keep):
            _need(bool(abs(float(np.linalg.norm(vectors[0])) - 1) < 1e-3), 'vectors are not unit length')
        codes.append(_bits(vectors))
        rows.append(keep + at)
        owners.append(owner[label[keep]])
    extra = {k: v for k, v in changed.items() if v is not None and OBSERVATION.match(k)}
    vectors = _unit(np.stack(list(extra.values()))) if extra else np.empty((0, dim), np.float32)
    codes.append(_bits(vectors))
    rows.append(-1 - np.arange(len(extra)))          # 음수 = extra.npy 의 자리
    owners.append(np.array([int(OBSERVATION.match(k).group(1)) for k in extra], np.int64))
    np.save(tmp / 'codes.npy', np.concatenate(codes))
    np.save(tmp / 'rows.npy', np.concatenate(rows).astype(np.int64))
    np.save(tmp / 'owners.npy', np.concatenate(owners))
    np.save(tmp / 'extra.npy', vectors.astype(np.float32))
    (tmp / 'meta.json').write_text(json.dumps({'format': FORMAT, 'dim': dim, 'segment': segment,
                                               'data_bytes': (snapshot / segment / 'data_level0.bin').stat().st_size}), encoding='utf-8')
    shutil.rmtree(out, ignore_errors=True)
    tmp.rename(out)
    return out


class BitCollection:
    """chromadb Collection 에서 sb_recalld 가 쓰는 부분(query·configuration)만 같은 모양으로 답한다."""
    backend = 'bit'

    def __init__(self, snapshot, embedding_function):
        folder = Path(snapshot) / 'bitvec'
        meta = json.loads((folder / 'meta.json').read_text(encoding='utf-8'))
        self.dim = meta['dim']
        self.records = _records(Path(snapshot) / meta['segment'], self.dim)
        self.codes, self.rows, self.owners = (np.load(folder / (n + '.npy')) for n in ('codes', 'rows', 'owners'))
        self.extra = np.load(folder / 'extra.npy', mmap_mode='r')
        _need(len(self.codes) == len(self.rows) == len(self.owners) > 0, 'bitvec size')
        self.configuration = {'embedding_function': embedding_function}
        self.pool = ThreadPoolExecutor(THREADS, thread_name_prefix='bitvec')

    def close(self) -> None:
        self.pool.shutdown(wait=True)
        self.records = self.extra = None   # 파일을 놓아야 윈도우에서 옛 스냅샷을 지울 수 있다

    def _spread(self, work, total, step) -> None:
        list(self.pool.map(lambda at: work(slice(at, min(at + step, total))), range(0, total, step)))

    def _nearest_codes(self, q: np.ndarray) -> np.ndarray:
        code, apart = _bits(q[None])[0], np.empty(len(self.codes), np.uint16)

        def scan(part):
            apart[part] = np.bitwise_count(self.codes[part] ^ code).sum(1, dtype=np.uint16)
        self._spread(scan, len(apart), SCAN)
        count = min(RESCORE, len(apart))
        return np.argpartition(apart, count - 1)[:count]

    def _scores(self, picked: np.ndarray, q: np.ndarray) -> np.ndarray:
        """후보의 원래 벡터를 파일에서 읽어 코사인 유사도를 낸다. picked 는 파일 자리 순서로 들어와야 읽기가 빠르다."""
        rows, scores = self.rows[picked], np.empty(len(picked), np.float32)

        def read(part):
            at = rows[part]
            vectors = np.empty((len(at), self.dim), np.float32)
            stored = at >= 0
            vectors[stored] = self.records['vector'][at[stored]]
            vectors[~stored] = self.extra[-1 - at[~stored]]
            scores[part] = vectors @ q
        self._spread(read, len(picked), 256)
        return scores

    def query(self, query_embeddings=None, query_texts=None, n_results=10, include=None):
        if query_embeddings is None:
            query_embeddings = self.configuration['embedding_function'].embed_query(input=query_texts)
        q = _unit(np.asarray(query_embeddings[0], np.float32))
        _need(q.shape == (self.dim,), 'query dimension')
        picked = self._nearest_codes(q)
        picked = picked[np.argsort(self.rows[picked])]
        scores = self._scores(picked, q)
        best = np.lexsort((self.owners[picked], -scores))[:n_results]
        return {'metadatas': [[{'doc_type': 'observation', 'sqlite_id': int(self.owners[picked[i]])} for i in best]],
                'distances': [[1.0 - float(scores[i]) for i in best]]}


def _current(snapshot: Path) -> bool:
    """이 스냅샷으로 만든 색인이 있는가. Chroma 로 열었던 스냅샷은 벡터 파일이 늘어 있을 수 있어 크기도 본다."""
    try:
        meta = json.loads((snapshot / 'bitvec' / 'meta.json').read_text(encoding='utf-8'))
        return meta['format'] == FORMAT and meta['data_bytes'] == (snapshot / meta['segment'] / 'data_level0.bin').stat().st_size
    except (OSError, ValueError, KeyError, TypeError):
        return False


def open_snapshot(snapshot, embedding_function, timeout: float = 900.0) -> BitCollection:
    """스냅샷의 1비트 색인을 연다. 없으면 자식 프로세스로 만든다(대응표 수백 MB 가 서버에 남지 않게)."""
    _need(hasattr(np, 'bitwise_count'), 'numpy 2 is required')
    if not _current(Path(snapshot)):
        done = subprocess.run([sys.executable, os.path.abspath(__file__), str(snapshot)], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout)
        if done.returncode:
            raise RuntimeError('bitvec build failed: ' + (done.stderr.strip().splitlines() or ['?'])[-1][:200])
    return BitCollection(snapshot, embedding_function)


if __name__ == '__main__':
    print(build(sys.argv[1]))
