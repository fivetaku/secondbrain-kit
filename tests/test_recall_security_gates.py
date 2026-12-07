"""자동 주입 위키 제외 구역과 recalld Host 헤더 검사(DNS rebinding 방어)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
sys.path.insert(0, str(ROOT / 'hooks'))

import sb_recall  # noqa: E402
import sb_recalld  # noqa: E402

PASSING = {'pass': True, 'title_hits': 3, 'title_cov': 0.9}


class WikiInjectExcludeTest(unittest.TestCase):
    def test_agent_written_groups_and_vaults_are_not_injected(self) -> None:
        items = [dict(PASSING, page='canon-page', group='위키'),
                 dict(PASSING, page='notes:a/b', group='노트'),
                 dict(PASSING, page='demo:agent-a/x', group='헤르메스'),
                 dict(PASSING, page='hermes:x', group='기타'),
                 dict(PASSING, page='demo_hermes:agents/y', group='노트')]
        picked = [it['page'] for it in sb_recall.wiki_pick(items)]
        self.assertEqual(picked, ['canon-page', 'notes:a/b'])

    def test_canonical_page_without_vault_prefix_is_kept(self) -> None:
        self.assertFalse(sb_recall.wiki_inject_excluded({'page': 'hermes-like-title-page', 'group': '위키'}))


class HostAllowedTest(unittest.TestCase):
    def test_local_hosts_pass(self) -> None:
        for h in ('127.0.0.1:37791', 'localhost:37791', 'LOCALHOST', '127.0.0.1', None):
            self.assertTrue(sb_recalld.host_allowed(h, 37791), h)

    def test_foreign_or_wrong_port_hosts_are_rejected(self) -> None:
        for h in ('evil.example:37791', 'evil.example', '127.0.0.1:80', 'localhost.evil.example:37791', ''):
            self.assertFalse(sb_recalld.host_allowed(h, 37791), h)


if __name__ == '__main__':
    unittest.main()
