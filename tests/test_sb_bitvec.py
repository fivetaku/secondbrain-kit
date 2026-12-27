"""1비트 벡터 색인(sb_bitvec) — 진짜 Chroma 로 만든 작은 색인을 읽어, 저장된 벡터 전부와 직접 비교한 답과 같은지 본다."""

import contextlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
import sb_bitvec  # noqa: E402
import sb_recalld  # noqa: E402

DIM = 96   # 64의 배수가 아닌 차원도 되는지 함께 본다


def unit(rng, n):
    v = rng.normal(size=(n, DIM)).astype(np.float32)
    return v / np.linalg.norm(v, axis=1, keepdims=True)


class Embedding:
    """질의 글마다 정해진 벡터를 주는 가짜 임베딩 함수."""

    def embed_query(self, input):
        return [unit(np.random.default_rng(len(text)), 1)[0] for text in input]


class BitvecTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        """관측 300개(조각 2~3개씩)와 프롬프트 200개. 앞의 700개는 색인 파일에, 나머지 변경은 아직 큐에 있다."""
        import chromadb
        from chromadb.config import Settings
        cls.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(cls.temp.cleanup)
        cls.source = Path(cls.temp.name) / 'chroma'
        client = chromadb.PersistentClient(path=str(cls.source), settings=Settings(anonymized_telemetry=False))
        col = client.create_collection(sb_bitvec.COLLECTION, embedding_function=None,
                                       configuration={'hnsw': {'space': 'cosine', 'batch_size': 100, 'sync_threshold': 100}})
        rng = np.random.default_rng(3)
        ids, metas = [], []
        for i in range(1, 251):
            for part in ('narrative', 'fact_0'):
                ids.append(f'obs_{i}_{part}')
                metas.append({'doc_type': 'observation', 'sqlite_id': i})
        for i in range(1, 201):
            ids.append(f'prompt_{i}')
            metas.append({'doc_type': 'user_prompt', 'sqlite_id': i})
        order = rng.permutation(len(ids))
        for at in range(0, len(ids), 100):
            part = order[at:at + 100]
            col.add(ids=[ids[k] for k in part], metadatas=[metas[k] for k in part], embeddings=unit(rng, len(part)))
        # 여기부터는 100건이 안 되어 파일에 쓰이지 않는다
        col.add(ids=[f'obs_{i}_narrative' for i in range(251, 281)], metadatas=[{'doc_type': 'observation', 'sqlite_id': i} for i in range(251, 281)],
                embeddings=unit(rng, 30))
        col.add(ids=['obs_1_narrative'], metadatas=[{'doc_type': 'observation', 'sqlite_id': 1}], embeddings=unit(rng, 1))   # 이미 있는 id — 버려진다
        col.update(ids=['obs_2_narrative', 'obs_251_narrative'], embeddings=unit(rng, 2))
        col.upsert(ids=['obs_3_fact_0', 'obs_290_fact_0'], metadatas=[{'doc_type': 'observation', 'sqlite_id': i} for i in (3, 290)], embeddings=unit(rng, 2))
        col.delete(ids=['obs_4_narrative', 'obs_4_fact_0', 'obs_252_narrative', 'prompt_7'])
        col.update(ids=['obs_5_narrative'], metadatas=[{'doc_type': 'observation', 'sqlite_id': 5}])   # 벡터는 그대로
        got = col.get(include=['embeddings', 'metadatas'])
        keep = [k for k, m in enumerate(got['metadatas']) if m['doc_type'] == 'observation']
        cls.vectors = np.asarray([got['embeddings'][k] for k in keep], np.float32)
        cls.owners = [got['metadatas'][k]['sqlite_id'] for k in keep]
        client.close()

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.snapshot = Path(temp.name) / 'copy'
        shutil.copytree(self.source, self.snapshot)

    def open(self) -> sb_bitvec.BitCollection:
        bits = sb_bitvec.open_snapshot(self.snapshot, Embedding())
        self.addCleanup(bits.close)
        return bits

    def segment(self) -> Path:
        return next(p for p in self.snapshot.iterdir() if (p / 'header.bin').is_file())

    def test_fixture_has_rows_both_in_the_files_and_in_the_queue(self) -> None:
        bits = self.open()
        self.assertGreater(int((bits.rows >= 0).sum()), 400)
        self.assertGreater(int((bits.rows < 0).sum()), 20)

    def test_same_answer_as_comparing_every_stored_vector(self) -> None:
        bits = self.open()
        self.assertEqual(sorted(bits.owners.tolist()), sorted(self.owners))   # 지운 것은 없고, 더하고 고친 것은 한 번씩만 있다
        for q in unit(np.random.default_rng(11), 25):
            scores = self.vectors @ q
            want = sorted(zip((-scores).tolist(), self.owners))[:20]
            got = bits.query(query_embeddings=[q.tolist()], n_results=20)
            self.assertEqual([m['sqlite_id'] for m in got['metadatas'][0]], [o for _s, o in want])
            np.testing.assert_allclose(got['distances'][0], [1 + s for s, _o in want], atol=1e-5)

    def test_rescoring_a_part_still_finds_near_duplicates(self) -> None:
        bits = self.open()
        with patch.object(sb_bitvec, 'RESCORE', 40):
            for k in range(0, len(self.vectors), 37):
                got = bits.query(query_embeddings=[self.vectors[k].tolist()], n_results=1)
                self.assertEqual(got['metadatas'][0][0], {'doc_type': 'observation', 'sqlite_id': self.owners[k]})
                self.assertAlmostEqual(got['distances'][0][0], 0, places=5)

    def test_text_query_uses_the_collection_embedding_function(self) -> None:
        bits = self.open()
        self.assertEqual(bits.query(query_texts=['배포 절차'], n_results=5),
                         bits.query(query_embeddings=Embedding().embed_query(['배포 절차']), n_results=5))

    def test_built_once_and_again_only_when_the_vector_file_grew(self) -> None:
        self.open()
        with patch.object(sb_bitvec.subprocess, 'run', side_effect=AssertionError('rebuilt')):
            self.open()
        with (self.segment() / 'data_level0.bin').open('ab') as fh:
            fh.write(b'\0' * 64)
        with patch.object(sb_bitvec.subprocess, 'run', side_effect=AssertionError('rebuilt')), self.assertRaisesRegex(AssertionError, 'rebuilt'):
            self.open()

    def test_unexpected_files_are_refused_and_leave_nothing_behind(self) -> None:
        def header(change):
            path = self.segment() / 'header.bin'
            data = bytearray(path.read_bytes())
            change(data)
            path.write_bytes(bytes(data))

        def sql(text):
            with contextlib.closing(sqlite3.connect(self.snapshot / 'chroma.sqlite3')) as con, con:
                con.execute(text)
        damage = {
            'version': lambda: header(lambda d: d.__setitem__(0, 9)),
            'layout': lambda: header(lambda d: d.__setitem__(28, d[28] ^ 8)),
            'truncated': lambda: os.truncate(self.segment() / 'data_level0.bin', 1000),
            'collection': lambda: sql("UPDATE collections SET name = 'other'"),
            'metadata': lambda: sql("UPDATE embedding_metadata SET int_value = int_value + 1 WHERE key = 'sqlite_id'"),
        }
        for what, break_it in damage.items():
            with self.subTest(what):
                shutil.rmtree(self.snapshot)
                shutil.copytree(self.source, self.snapshot)
                break_it()
                with self.assertRaisesRegex(ValueError, 'unexpected Chroma index: .*' + what):
                    sb_bitvec.build(self.snapshot)
                self.assertFalse((self.snapshot / 'bitvec').exists())


class RecalldBackendTests(unittest.TestCase):
    """회수 서버는 SB_RECALLD_VECTOR_BACKEND=bit 일 때만 이 색인을 쓰고, 안 되면 Chroma 로 돌아간다."""

    class Chroma:
        configuration = {'embedding_function': Embedding()}

        def __init__(self):
            self.queries = 0

        def query(self, **kwargs):
            self.queries += 1
            return {'metadatas': [[{'doc_type': 'observation', 'sqlite_id': 7}]], 'distances': [[0.2]]}

        def get(self, **kwargs):
            return {'embeddings': [[0.0] * DIM]}

    def load(self, backend, bits):
        """Vectors._load 를 가짜 Chroma 로 부른다. bits 는 열린 1비트 색인이거나 예외."""
        import types
        chroma, closed = self.Chroma(), []
        client = types.SimpleNamespace(get_collection=lambda name: chroma, close=lambda: closed.append(True))
        chromadb, config = types.ModuleType('chromadb'), types.ModuleType('chromadb.config')
        chromadb.PersistentClient, config.Settings = (lambda **kw: client), dict
        with patch.object(sb_recalld.Vectors, 'refresh'):
            v = sb_recalld.Vectors()
        opened = patch.object(sb_bitvec, 'open_snapshot', side_effect=bits if isinstance(bits, Exception) else [bits])
        with patch.dict(sys.modules, {'chromadb': chromadb, 'chromadb.config': config}), opened as spy, \
                patch.object(sb_recalld, 'VECTOR_BACKEND', backend), patch.object(sys, 'stderr', io.StringIO()) as err:
            v.stack, v.client, v.col, v.dim, v.slot, v.opened = v._load(None, 'copy', Path('copy'), time.time())
        return v, chroma, closed, spy, err.getvalue()

    class Bits:
        dim, backend, closed = DIM, 'bit', False

        def query(self, **kwargs):
            return {'metadatas': [[{'doc_type': 'observation', 'sqlite_id': 9}]], 'distances': [[0.1]]}

        def close(self):
            self.closed = True

    def test_default_backend_never_touches_the_bit_index(self) -> None:
        self.assertEqual(sb_recalld.VECTOR_BACKEND, os.environ.get('SB_RECALLD_VECTOR_BACKEND', 'hnsw'))
        v, chroma, closed, spy, _ = self.load('hnsw', self.Bits())
        spy.assert_not_called()
        self.assertIs(v.col, chroma)
        self.assertEqual((v.search('q', 3), v.health()['vectors_backend'], closed), ([(7, 0.8)], 'hnsw', []))

    def test_bit_backend_closes_chroma_before_it_loads_vectors(self) -> None:
        bits = self.Bits()
        v, chroma, closed, _, _ = self.load('bit', bits)
        self.assertEqual((chroma.queries, closed), (0, [True]))
        self.assertEqual((v.search('q', 3), v.health()['vectors_backend'], v.dim), ([(9, 0.9)], 'bit', DIM))
        v._close(v.client, None)
        self.assertTrue(bits.closed)

    def test_failure_falls_back_to_chroma_and_says_so(self) -> None:
        v, chroma, closed, _, err = self.load('bit', ValueError('unexpected Chroma index: layout'))
        self.assertIs(v.col, chroma)
        self.assertEqual((v.search('q', 3), v.health()['vectors_backend'], closed), ([(7, 0.8)], 'hnsw', []))
        self.assertIn('using Chroma: ValueError: unexpected Chroma index: layout', err)

    def test_only_the_bit_backend_waits_for_a_running_search(self) -> None:
        v = self.load('bit', self.Bits())[0]
        v.lock.acquire()
        self.assertIsNone(v.search('q', 3))                       # 지금 방식: 바쁘면 바로 키워드로
        threading.Timer(0.1, v.lock.release).start()
        with patch.object(sb_recalld, 'VECTOR_BACKEND', 'bit'):
            self.assertEqual(v.search('q', 3), [(9, 0.9)])


if __name__ == '__main__':
    unittest.main()
