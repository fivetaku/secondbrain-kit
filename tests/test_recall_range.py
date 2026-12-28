"""조회 범위(SB_ALLOWED_SCOPES)가 회수 서버를 거치지 않는 길에도 걸리는가 — 워커 폴백, 오류 회수 훅, sb context.
그리고 범위·필터 설정이 없으면 요청 인자가 예전과 같은가."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
sys.path.insert(0, str(ROOT / 'hooks'))
import sb_context  # noqa: E402
import sb_error_recall  # noqa: E402
import sb_filter  # noqa: E402
import sb_recall  # noqa: E402
import sb_recalld  # noqa: E402

CLEAN = ('SB_ALLOWED_SCOPES', 'SB_FILTER', 'SB_FILTER_CONFIG', 'SB_RECALLD_URL', 'SB_RECALL_INJECT_EXCLUDE')


class _Response:
    def __init__(self, body=b'{"gate": {"pass": false}, "items": []}'):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body


class RangeCase(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in CLEAN:
            os.environ.pop(key, None)
        os.environ['SB_FILTER_CONFIG'] = '/nonexistent/filter.json'   # 이 PC 의 설정 파일을 읽지 않게

    def urls(self, call, body=None):
        seen = []

        def fake(url, timeout=None):
            seen.append(url)
            return _Response(body) if body else _Response()
        with mock.patch('urllib.request.urlopen', side_effect=fake):
            call()
        return seen


class DefaultRequests(RangeCase):
    def test_recall_params_are_unchanged(self) -> None:
        self.assertEqual(sb_recalld.recall_params('질의', 'demo', 5, '/tmp', 'inject'),
                         {'q': '질의', 'project': 'demo', 'limit': '5'})

    def test_error_recall_request_is_unchanged(self) -> None:
        (url,) = self.urls(lambda: sb_error_recall.recall('Bash error'))
        self.assertNotIn('allowed', url)
        self.assertNotIn('purpose', url)

    def test_context_request_is_unchanged(self) -> None:
        (url,) = self.urls(lambda: sb_context.recall('질의'))
        self.assertNotIn('allowed', url)
        self.assertNotIn('purpose', url)

    def test_worker_fallback_is_not_filtered(self) -> None:
        self.assertFalse(sb_recall.scope_restricted())


class RestrictedRequests(RangeCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ['SB_ALLOWED_SCOPES'] = 'alpha,beta'

    def test_recall_params_carry_the_range(self) -> None:
        params = sb_recalld.recall_params('질의', 'demo', 5, None, 'inject')
        self.assertEqual((params['allowed'], params['purpose']), ('alpha,beta', 'inject'))

    def test_error_recall_sends_the_range(self) -> None:
        (url,) = self.urls(lambda: sb_error_recall.recall('Bash error'))
        self.assertIn('allowed=alpha%2Cbeta', url)

    def test_error_recall_closes_when_params_cannot_be_built(self) -> None:
        with mock.patch.object(sb_filter, 'request_params', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                sb_error_recall.recall('Bash error')

    def test_context_sends_the_range(self) -> None:
        (url,) = self.urls(lambda: sb_context.recall('질의', 'demo'))
        self.assertIn('allowed=alpha%2Cbeta', url)
        self.assertIn('purpose=context', url)

    def test_context_closes_when_params_cannot_be_built(self) -> None:
        with mock.patch.object(sb_filter, 'request_params', side_effect=RuntimeError('boom')):
            self.assertEqual(self.urls(lambda: self.assertIsNone(sb_context.recall('질의'))), [])

    def test_worker_fallback_goes_through_the_filter(self) -> None:
        self.assertTrue(sb_recall.scope_restricted())
        items = [{'id': 1, 'title': 'a'}, {'id': 2, 'title': 'b'}]
        meta = {1: {'project': 'p1'}, 2: {'project': 'p2'}}
        kept = sb_filter.Result(kept=[2])
        with mock.patch.object(sb_recalld.Engine, '_meta', return_value=meta), \
                mock.patch.object(sb_filter, 'apply', return_value=kept) as apply:
            out = sb_recall.range_filter(items, 'demo', '')
        self.assertEqual([it['id'] for it in out], [2])
        ctx = apply.call_args[0][2]
        self.assertEqual((ctx.purpose, ctx.allowed_scopes), ('inject', ['alpha', 'beta']))

    def test_worker_fallback_closes_when_filter_fails(self) -> None:
        with mock.patch.object(sb_recalld.Engine, '_meta', side_effect=RuntimeError('boom')):
            self.assertEqual(sb_recall.range_filter([{'id': 1}], 'demo', ''), [])

    # 갱신 뒤 아직 다시 띄우지 않은 옛 회수 서버는 allowed 인자를 모르고 전부 돌려준다 — 그 결과는 쓰지 않는다
    OLD_SERVER = ('{"gate": {"pass": true}, "items": [{"id": 7, "title": "t", "date": "2026-01-01", "project": "secret"}]}'
                  ).encode()
    NEW_SERVER = OLD_SERVER[:-1] + b', "filter": {"status": "off", "dropped": 0}}'

    def test_error_recall_ignores_a_server_that_did_not_filter(self) -> None:
        got = []
        self.urls(lambda: got.append(sb_error_recall.recall('Bash error')), self.OLD_SERVER)
        self.assertEqual(got, [[]])
        self.urls(lambda: got.append(sb_error_recall.recall('Bash error')), self.NEW_SERVER)
        self.assertEqual([it['id'] for it in got[1]], [7])

    def test_context_ignores_a_server_that_did_not_filter(self) -> None:
        got = []
        self.urls(lambda: got.append(sb_context.recall('질의')), self.OLD_SERVER)
        self.urls(lambda: got.append(sb_context.recall('질의')), self.NEW_SERVER)
        self.assertEqual((got[0], [it['id'] for it in got[1]]), (None, [7]))

    def test_injection_ignores_a_server_that_did_not_filter(self) -> None:
        got = []
        with mock.patch.object(sb_recalld, 'db_path', return_value=''):
            self.urls(lambda: got.append(sb_recall.recalld_search('거래처 단가 계약', 'demo')), self.OLD_SERVER)
            self.urls(lambda: got.append(sb_recall.recalld_search('거래처 단가 계약', 'demo')), self.NEW_SERVER)
        self.assertEqual((got[0], [it['id'] for it in got[1]]), ([], [7]))

    def test_range_without_index_drops_everything(self) -> None:
        os.environ['SB_FILTER_INDEX'] = '/nonexistent/filter_index.sqlite'
        ctx = sb_filter.Ctx(purpose='inject', allowed_scopes=['alpha'])
        res = sb_filter.apply([1, 2], {1: {'project': 'p1'}, 2: {'project': 'p2'}}, ctx, dead=set())
        self.assertEqual(res.kept, [])


class ErrorRecallExclude(RangeCase):
    """자동 주입 제외 목록은 오류 회수에도 걸린다 — project 를 모르는 기록도 함께 뺀다."""

    BODY = ('{"gate": {"pass": true}, "items": [{"id": 1, "project": "work"}, {"id": 2, "project": "agent-demo"}, '
            '{"id": 3, "project": ""}]}').encode()

    def ids(self):
        got = []
        self.urls(lambda: got.append(sb_error_recall.recall('Bash error')), self.BODY)
        return [it['id'] for it in got[0]]

    def test_default_keeps_everything(self) -> None:
        with mock.patch.object(sb_error_recall, 'MAX_ITEMS', 5):
            self.assertEqual(self.ids(), [1, 2, 3])

    def test_listed_prefix_and_unknown_project_are_dropped(self) -> None:
        os.environ['SB_RECALL_INJECT_EXCLUDE'] = 'agent-'
        with mock.patch.object(sb_error_recall, 'MAX_ITEMS', 5):
            self.assertEqual(self.ids(), [1])


if __name__ == '__main__':
    unittest.main()
