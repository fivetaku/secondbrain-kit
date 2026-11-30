import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'bin'))
sys.path.insert(0, str(ROOT / 'hooks'))
import sb_scope  # noqa: E402
import sb_recall  # noqa: E402


class MemoryProjectTest(unittest.TestCase):
    def test_subfolder_resolves_to_marker_root(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / 'demo-ws'
            sub = ws / '60-work' / 'topic'
            sub.mkdir(parents=True)
            (ws / 'CLAUDE.md').write_text('x', encoding='utf-8')
            self.assertEqual(sb_scope.memory_project(str(sub), aliases={}), 'demo-ws')
            self.assertEqual(sb_scope.memory_project(str(ws), aliases={}), 'demo-ws')

    def test_alias_path_wins(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / 'folder'
            sub = ws / 'dash'
            sub.mkdir(parents=True)
            self.assertEqual(sb_scope.memory_project(str(sub), aliases={'demo': [str(ws)]}), 'demo')

    def test_no_marker_falls_back_to_basename(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / 'plain' / 'leaf'
            d.mkdir(parents=True)
            self.assertEqual(sb_scope.memory_project(str(d), aliases={}), 'leaf')


class RootProjectFlagTest(unittest.TestCase):
    def test_root_project_only_when_flag_on(self):
        # 기본은 지금 규칙(claude-mem 꼬리표·git 루트·폴더 이름), SB_RECALL_ROOT_PROJECT=1 일 때만 워크스페이스 루트
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {'SB_CLAUDE_MEM_DB': str(Path(td) / 'none.db')}):
            ws = Path(td) / 'demo-ws'
            sub = ws / 'topic'
            sub.mkdir(parents=True)
            (ws / 'CLAUDE.md').write_text('x', encoding='utf-8')
            os.environ.pop('SB_RECALL_ROOT_PROJECT', None)
            self.assertEqual(sb_recall.claude_mem_project('s-none', str(sub)), 'topic')
            os.environ['SB_RECALL_ROOT_PROJECT'] = '1'
            self.assertEqual(sb_recall.claude_mem_project('s-none', str(sub)), 'demo-ws')


class RefineOrderTest(unittest.TestCase):
    def setUp(self):
        self._sup = sb_recall.superseded_ids
        sb_recall.superseded_ids = lambda: set()

    def tearDown(self):
        sb_recall.superseded_ids = self._sup

    def test_relevance_order_kept_current_project_first(self):
        items = [{'id': 1, 'title': 'a', 'project': 'other', '_d': '2026-11-10'},
                 {'id': 2, 'title': 'b', 'project': 'demo', '_d': '2026-09-01'},
                 {'id': 3, 'title': 'c', 'project': 'demo', '_d': '2026-11-14'}]
        old = sb_recall.ORDER
        try:
            sb_recall.ORDER = 'relevance'
            out = sb_recall.refine([dict(i) for i in items], 'b c 질문입니다', 'demo')
            self.assertEqual([i['id'] for i in out if i['project'] == 'demo'], [2, 3])
            sb_recall.ORDER = 'date'
            out = sb_recall.refine([dict(i) for i in items], 'b c 질문입니다', 'demo')
            self.assertEqual([i['id'] for i in out if i['project'] == 'demo'], [3, 2])
        finally:
            sb_recall.ORDER = old


if __name__ == '__main__':
    unittest.main()
