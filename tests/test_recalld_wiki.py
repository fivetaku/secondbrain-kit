"""2026-11-14 sb recall 의 위키 구역 계약 — 상주 서버·실제 볼트 없이 가짜 객체로 모양과 폴백만 본다."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
import sb_fts_ko  # noqa: E402
import sb_recalld  # noqa: E402
import sb_wiki  # noqa: E402

RECALL = {'items': [{'id': 7, 'score': 1.0, 'project': 'p', 'title': '관측 제목', 'date': '2026-11-01'}],
          'gate': {'matched': 3, 'coverage': 1.0, 'pass': True}, 'tokens': [], 'filter': {'status': 'ok', 'dropped': 0}}
WIKI = {'enabled': True, 'gate': {'matched': 3, 'coverage': 1.0, 'pass': True}, 'items': [
    {'page': 'filter-design', 'title': '상태조건 필터 설계패턴', 'domain': 'claude-code', 'updated': '2026-11-13', 'pass': True},
    {'page': 'weak', 'title': '약한 일치', 'domain': 'general', 'updated': '2026-01-01', 'pass': False}]}


class FakeEngine:
    def nouns(self, text):
        return sb_fts_ko.ko_query_tokens(text)


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def run_query(wiki_result, **kw):
    """query() 를 돌려 표준 출력을 돌려준다. /recall 응답은 고정, 위키 구역은 wiki_result."""
    out = io.StringIO()
    with patch.object(sb_recalld, 'ensure_running', return_value=True), \
            patch.object(sb_recalld.urllib.request, 'urlopen',
                         return_value=FakeResponse(json.dumps(RECALL).encode('utf-8'))), \
            patch.object(sb_recalld, 'wiki_section', return_value=wiki_result) as section, \
            contextlib.redirect_stdout(out):
        sb_recalld.query('상태조건 필터', 'p', 5, kw.pop('as_json', False), **kw)
    return out.getvalue(), section


class QueryOutputTests(unittest.TestCase):
    def test_wiki_block_lists_only_passing_pages(self) -> None:
        text, _ = run_query(WIKI)
        lines = text.strip().splitlines()
        self.assertTrue(lines[0].startswith('[recall] project=p'))
        self.assertIn('- #7 2026-11-01 p · 관측 제목', lines)
        self.assertEqual(lines[-2], '[위키] 1건 (본문: 볼트 wiki/<이름>.md 읽기 · sb wiki search)')
        self.assertEqual(lines[-1], '- [[filter-design]] 2026-11-13 claude-code · 상태조건 필터 설계패턴')
        self.assertNotIn('weak', text)

    def test_no_block_when_nothing_passes_or_wiki_unavailable(self) -> None:
        nothing = dict(WIKI, items=[WIKI['items'][1]])
        for result in (None, {'enabled': False, 'items': []}, nothing, {'enabled': True, 'items': [], 'error': 'x'}):
            text, _ = run_query(result)
            self.assertNotIn('[위키]', text)
            self.assertIn('- #7', text)

    def test_no_wiki_flag_skips_the_lookup(self) -> None:
        text, section = run_query(WIKI, wiki=False)
        section.assert_not_called()
        self.assertNotIn('[위키]', text)

    def test_json_carries_wiki_key_only_when_available(self) -> None:
        text, _ = run_query(WIKI, as_json=True)
        data = json.loads(text)
        self.assertEqual(data['wiki']['items'][0]['page'], 'filter-design')
        self.assertEqual(data['items'], RECALL['items'])          # 기존 /recall 응답은 그대로
        text, _ = run_query(None, as_json=True)
        self.assertNotIn('wiki', json.loads(text))


class WikiSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        (base / 'vault' / 'wiki').mkdir(parents=True)
        self.cfg = base / 'wiki.json'
        self.env = patch.dict(os.environ, {'SB_WIKI_CONFIG': str(self.cfg), 'SB_WIKI_INDEX': str(base / 'wiki_fts.sqlite'),
                                           'SB_HOME': str(base / 'home'), 'SB_WIKI': '1'})
        self.env.start()
        sb_wiki._df_cache['key'] = None
        sb_wiki._last_check = 0.0
        self.base = base

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_disabled_shape(self) -> None:
        res = sb_recalld.wiki_search(FakeEngine(), '상태조건 필터', 3)
        self.assertEqual(res, {'enabled': False, 'items': [], 'gate': {'matched': 0, 'coverage': 0.0, 'pass': False}})
        self.assertIsNone(sb_recalld.wiki_section('상태조건 필터'))      # 꺼져 있으면 서버에 묻지도 않는다

    def test_enabled_search_uses_recall_gate_and_task_words(self) -> None:
        self.cfg.write_text(json.dumps({'vaults': [{'name': 'v', 'root': str(self.base / 'vault')}]}), encoding='utf-8')
        (self.base / 'vault' / 'wiki' / 'filter-design.md').write_text(
            '---\ntitle: 상태조건 필터 설계패턴\nupdated: 2026-11-13\ndomain: claude-code\n---\n검색은 후보만 올린다\n',
            encoding='utf-8')
        sb_wiki.build()
        res = sb_recalld.wiki_search(FakeEngine(), '상태조건 필터 설계패턴 확인', 3)   # '확인'은 흔한 작업 단어
        self.assertTrue(res['enabled'])
        self.assertEqual(res['items'][0]['page'], 'filter-design')
        self.assertEqual(res['gate']['coverage'], 1.0)
        self.assertTrue(res['gate']['pass'])

    def test_section_swallows_server_failure(self) -> None:
        self.cfg.write_text(json.dumps({'vaults': [{'name': 'v', 'root': str(self.base / 'vault')}]}), encoding='utf-8')
        with patch.object(sb_recalld.urllib.request, 'urlopen', side_effect=OSError('down')):
            self.assertIsNone(sb_recalld.wiki_section('상태조건 필터'))
        with patch.dict(os.environ, {'SB_WIKI': '0'}):
            self.assertIsNone(sb_recalld.wiki_section('상태조건 필터'))


if __name__ == '__main__':
    unittest.main()
