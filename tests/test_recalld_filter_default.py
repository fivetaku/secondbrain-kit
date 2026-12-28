"""회수 서버 응답 모양 — 필터 설정이 없으면 필터를 넣기 전과 같고, 켜면 filter 항목이 붙고, 조회 범위는 색인이 없어도 닫힌다."""
import contextlib
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
import sb_recalld  # noqa: E402

Q = '거래처 단가 계약 회신'


class RecallShapeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        db = str(root / 'cm.sqlite')
        with contextlib.closing(sqlite3.connect(db)) as con:
            con.execute('''CREATE TABLE observations (
                id INTEGER PRIMARY KEY, project TEXT, title TEXT, subtitle TEXT, narrative TEXT, text TEXT,
                facts TEXT, concepts TEXT, created_at TEXT, created_at_epoch INTEGER, content_hash TEXT, metadata TEXT)''')
            con.executemany('INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', [
                (1, 'work', '거래처 단가 계약 회신', '', '거래처 단가 계약 회신 발송', '', '[]', '[]',
                 '2026-09-01T00:00:00Z', 1, 'h1', '{}'),
                (2, 'agent-demo', '거래처 단가 계약 회신 초안', '', '거래처 단가 계약 회신 초안 작성', '', '[]', '[]',
                 '2026-09-01T00:00:00Z', 2, 'h2', '{}'),
                (3, '', '거래처 단가 계약 회신 메모', '', '거래처 단가 계약 회신 메모', '', '[]', '[]',
                 '2026-09-01T00:00:00Z', 3, 'h3', '{}'),
            ])
            con.commit()
        env = patch.dict(os.environ, {'SB_CLAUDE_MEM_DB': db, 'SB_KO_INDEX': str(root / 'ko.sqlite'),
                                      'SB_HOME': str(root / 'sb-home'), 'SB_CLAUDE_MEM_DIR': str(root / 'cm'),
                                      'SB_FILTER_CONFIG': str(root / 'filter.json')})
        env.start()
        self.addCleanup(env.stop)
        for key in ('SB_FILTER', 'SB_ALLOWED_SCOPES', 'SB_FILTER_INDEX'):
            os.environ.pop(key, None)
        hyb = patch.object(sb_recalld, 'HYBRID', False)
        hyb.start()
        self.addCleanup(hyb.stop)
        self.engine = sb_recalld.Engine()

    def test_default_response_has_no_filter_fields(self):
        out = self.engine.recall(Q, 'work', 5)
        self.assertEqual(set(out), {'items', 'gate', 'tokens'})
        self.assertEqual(sorted(i['id'] for i in out['items']), [1, 2, 3])   # 이름이 무엇이든, project 가 비어 있든 그대로
        self.assertTrue(all('filter' not in i for i in out['items']))

    def test_empty_query_response_has_no_filter_fields(self):
        self.assertEqual(set(self.engine.recall('', 'work', 5)), {'items', 'gate', 'tokens'})

    def test_shadow_reports_but_returns_the_same_items(self):
        base = self.engine.recall(Q, 'work', 5)
        with patch.dict(os.environ, {'SB_FILTER': 'shadow'}):
            out = self.engine.recall(Q, 'work', 5)
        self.assertEqual(out['filter']['status'], 'shadow')
        self.assertEqual(out['items'], base['items'])

    def test_ranged_request_always_reports_the_filter(self):
        self.assertIn('filter', self.engine.recall('', 'work', 5, None, ['some-scope'], 'inject'))

    def test_range_closes_without_index(self):
        out = self.engine.recall(Q, 'work', 5, None, ['some-scope'], 'inject')
        self.assertEqual(out['items'], [])
        self.assertEqual(out['filter']['by_reason'], {'out_of_range': 3})


if __name__ == '__main__':
    unittest.main()
