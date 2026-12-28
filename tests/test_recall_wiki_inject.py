"""2026-11-14 자동 주입 훅의 위키 구역 계약 — 상주 서버·실제 볼트 없이 가짜 결과로 고르는 기준과 출력만 본다."""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
sys.path.insert(0, str(ROOT / 'hooks'))
import sb_recall  # noqa: E402


def page(name, hits=3, cov=0.6, ok=True):
    return {'page': name, 'title': name + ' 제목', 'updated': '2026-11-13', 'domain': 'claude-code',
            'pass': ok, 'title_hits': hits, 'title_cov': cov}


OBS = [{'id': 7, 'date': '11-01', 'kind': '', 'title': '관측 제목', 'project': 'p', 'note': ''}]


class PickTests(unittest.TestCase):
    def test_only_title_backed_pages_are_injected(self) -> None:
        items = [page('strong'), page('one-title-word', hits=1, cov=0.9), page('low-cover', hits=3, cov=0.39),
                 page('not-passed', ok=False), page('edge', hits=2, cov=0.4)]
        self.assertEqual([it['page'] for it in sb_recall.wiki_pick(items)], ['strong', 'edge'])
        self.assertEqual(sb_recall.wiki_pick(None), [])

    def test_vault_with_inject_off_is_never_injected(self) -> None:
        """볼트별 끄기(config/wiki.json 의 inject:false). 구역을 따로 적지 않은 볼트도 빠진다 — 이름과 무관하다."""
        items = [dict(page('canon'), vault='v', group='위키', inject=True),
                 dict(page('agent-note'), vault='agent-log', group='위키', inject=False),
                 dict(page('n:memo/x'), vault='n', group='노트', inject=False),
                 dict(page('legacy'), vault='old', group='위키')]            # inject 항목이 없는 응답은 켜진 것으로 본다
        self.assertEqual([it['page'] for it in sb_recall.wiki_pick(items)], ['canon', 'legacy'])

    def test_nothing_is_excluded_by_name_unless_listed(self) -> None:
        items = [dict(page('a'), vault='hermes', group='위키'), dict(page('hermes:b'), vault='hermes', group='헤르메스')]
        with mock.patch.object(sb_recall, 'WIKI_INJECT_EXCLUDE', ()):
            self.assertEqual(len(sb_recall.wiki_pick(items)), 2)

    def test_env_list_matches_vault_or_group_name_exactly(self) -> None:
        items = [dict(page('a'), vault='Agent-Log', group='위키'),          # 구역을 안 적은 볼트 — page 에 볼트 접두어가 없다
                 dict(page('n:b'), vault='n', group='노트'),
                 dict(page('agent-log-guide'), vault='v', group='위키'),     # 제목이 닮았을 뿐인 정본 페이지
                 dict(page('x:c'), vault='agent-log-archive', group='기타')]
        with mock.patch.object(sb_recall, 'WIKI_INJECT_EXCLUDE', ('agent-log', '노트')):
            self.assertEqual([it['page'] for it in sb_recall.wiki_pick(items)], ['agent-log-guide', 'x:c'])

    def test_page_names_that_could_break_out_of_the_read_command_are_not_injected(self) -> None:
        names = ["ok-page", "n:memo/회의 노트", "a'; touch x; '", 'b"c', "d`e`", "f$(g)", "h|i", "j\nk"]
        items = [dict(page(n), vault='v', group='위키') for n in names]
        self.assertEqual([it['page'] for it in sb_recall.wiki_pick(items)], ["ok-page", "n:memo/회의 노트"])

    def test_search_is_silent_when_off_or_down(self) -> None:
        with mock.patch.object(sb_recall, 'WIKI_INJECT', False):
            self.assertEqual(sb_recall.wiki_search('커밋하고 메인에 배포해 줘'), [])
        import sb_wiki
        with mock.patch.object(sb_wiki, 'enabled', return_value=False):
            self.assertEqual(sb_recall.wiki_search('커밋하고 메인에 배포해 줘'), [])
        with mock.patch.object(sb_wiki, 'enabled', return_value=True), \
                mock.patch.object(sb_recall.urllib.request, 'urlopen', side_effect=OSError('down')):
            self.assertEqual(sb_recall.wiki_search('커밋하고 메인에 배포해 줘'), [])

    def test_pasted_content_is_not_used_as_query(self) -> None:
        import sb_wiki
        seen = {}

        def fake(url, timeout=0):
            seen['url'] = url
            return io.BytesIO(json.dumps({'items': [page('strong')]}).encode('utf-8'))
        prompt = '이 로그 봐줘 커밋 배포 원칙 <pasted_content id="x">상태조건 필터 설계패턴 비밀문서</pasted_content> https://a.b/필터'
        with mock.patch.object(sb_wiki, 'enabled', return_value=True), \
                mock.patch.object(sb_recall.urllib.request, 'urlopen', side_effect=fake):
            got = sb_recall.wiki_search(prompt)
        self.assertEqual([g['page'] for g in got], ['strong'])
        q = sb_recall.urllib.parse.parse_qs(sb_recall.urllib.parse.urlparse(seen['url']).query)['q'][0]
        self.assertIn('커밋 배포 원칙', q)
        self.assertNotIn('비밀문서', q)
        self.assertNotIn('https', q)
        with mock.patch.object(sb_wiki, 'enabled', return_value=True), \
                mock.patch.object(sb_recall.urllib.request, 'urlopen', side_effect=fake) as op:
            self.assertEqual(sb_recall.wiki_search('<pasted_content id="y">긴 붙여넣기만 있는 프롬프트</pasted_content>'), [])
            op.assert_not_called()      # 붙여 넣은 것 말고 남는 말이 없으면 묻지 않는다


class HookOutputTests(unittest.TestCase):
    def run_hook(self, state, prompt, obs, wiki, recalld_up=True):
        out = io.StringIO()
        with mock.patch.object(sb_recall, 'STATE_DIR', state), \
                mock.patch.dict(os.environ, {'SB_RECALL_GATE_DIR': state}), \
                mock.patch.object(sb_recall, 'gate', return_value=True), \
                mock.patch.object(sb_recall, 'correction_note', return_value=''), \
                mock.patch.object(sb_recall, 'recalld_search', return_value=obs if recalld_up else None), \
                mock.patch.object(sb_recall, 'search', return_value=obs or []), \
                mock.patch.object(sb_recall, 'enrich', side_effect=lambda items, sid: items), \
                mock.patch.object(sb_recall, 'refine', side_effect=lambda items, p, proj: items), \
                mock.patch.object(sb_recall, '_bodies', return_value={}), \
                mock.patch.object(sb_recall, 'recall_log') as log, \
                mock.patch.object(sb_recall, 'wiki_search', return_value=wiki) as ws, \
                mock.patch('sys.stdin', io.StringIO(json.dumps({'prompt': prompt, 'session_id': 's1', 'cwd': '/work/demo/p'}))), \
                mock.patch('sys.stdout', out):
            sb_recall.main()
        text = out.getvalue().strip()
        ctx = json.loads(text)['hookSpecificOutput']['additionalContext'] if text else ''
        return ctx, ws, log

    def test_wiki_block_follows_observations(self) -> None:
        with tempfile.TemporaryDirectory() as state:
            ctx, _, log = self.run_hook(state, '커밋하고 메인에 배포해 줘', OBS, [page('커밋-배포-분리-원칙'), page('b'), page('c')])
        lines = ctx.splitlines()
        self.assertTrue(lines[0].startswith('[세컨브레인 회수] '))
        self.assertIn('- #7 11-01 p · 관측 제목', lines)
        i = next(n for n, ln in enumerate(lines) if ln.startswith('[세컨브레인 회수·위키]'))
        self.assertEqual(lines[i + 1], '- [[커밋-배포-분리-원칙]] 2026-11-13 claude-code · 커밋-배포-분리-원칙 제목')
        self.assertEqual(len([ln for ln in lines if ln.startswith('- [[')]), 2)      # 최대 2건
        self.assertEqual(log.call_args[0][0]['wiki'], ['커밋-배포-분리-원칙', 'b'])

    def test_wiki_alone_is_injected_and_not_repeated_in_session(self) -> None:
        with tempfile.TemporaryDirectory() as state:
            first, _, _ = self.run_hook(state, '커밋하고 메인에 배포해 줘', [], [page('커밋-배포-분리-원칙')])
            self.assertTrue(first.startswith('[세컨브레인 회수·위키]'))
            self.assertNotIn('[세컨브레인 회수] ', first)
            second, _, _ = self.run_hook(state, '그럼 커밋만 먼저 하고 배포는 나중에 하자', [], [page('커밋-배포-분리-원칙')])
            self.assertEqual(second, '')                                             # 같은 세션에서 한 번 보인 페이지
            third, _, _ = self.run_hook(state, '배포 원칙 다른 것도 있나 확인해 보자', [], [page('커밋-배포-분리-원칙'), page('새-페이지')])
            self.assertIn('[[새-페이지]]', third)
            self.assertNotIn('[[커밋-배포-분리-원칙]]', third)

    def test_nothing_changes_without_wiki_hits(self) -> None:
        with tempfile.TemporaryDirectory() as state:
            ctx, _, log = self.run_hook(state, '배포 스크립트 고쳐줘 지금 바로', OBS, [])
        self.assertNotIn('위키', ctx)
        self.assertIn('- #7 11-01 p · 관측 제목', ctx)
        self.assertNotIn('wiki', log.call_args[0][0])   # 위키가 없으면 기록 모양도 예전 그대로
        with tempfile.TemporaryDirectory() as state:
            ctx, _, _ = self.run_hook(state, '배포 스크립트 고쳐줘 지금 바로', [], [])
        self.assertEqual(ctx, '')

    def test_wiki_is_still_asked_when_observation_recall_fell_back(self) -> None:
        # 관측 회수가 1.5초를 넘겨 워커로 내려가도 위키는 따로 묻는다(실측: 새 프롬프트의 /recall 이 1초 안팎).
        with tempfile.TemporaryDirectory() as state:
            ctx, ws, _ = self.run_hook(state, '커밋하고 메인에 배포해 줘', OBS, [page('커밋-배포-분리-원칙')], recalld_up=False)
        ws.assert_called_once()
        self.assertIn('[[커밋-배포-분리-원칙]]', ctx)
        self.assertIn('- #7 11-01 p · 관측 제목', ctx)

    def test_wiki_is_not_asked_on_worker_backend(self) -> None:
        with tempfile.TemporaryDirectory() as state, mock.patch.object(sb_recall, 'BACKEND', 'worker'):
            ctx, ws, _ = self.run_hook(state, '커밋하고 메인에 배포해 줘', OBS, [page('커밋-배포-분리-원칙')])
        ws.assert_not_called()
        self.assertNotIn('위키', ctx)


if __name__ == '__main__':
    unittest.main()
