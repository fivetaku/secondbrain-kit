"""자동 주입 제외(SB_RECALL_INJECT_EXCLUDE) — 사람이 검토하지 않은 기록이 쌓이는 project 접두어를 적어 두면
그 기록을 세션에 자동 주입하지 않는다. 기본은 비어 있어 아무것도 빼지 않는다. sb recall 로 직접 찾는 것은 그대로."""

import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
sys.path.insert(0, str(ROOT / 'hooks'))
import sb_recall  # noqa: E402

OLD_MS = (time.time() - 86400) * 1000


def make_db(rows):
    fd, path = tempfile.mkstemp(suffix='.db')
    os.close(fd)
    con = sqlite3.connect(path)
    con.execute('CREATE TABLE observations (id INTEGER, created_at TEXT, project TEXT, created_at_epoch REAL, '
                'metadata TEXT, memory_session_id TEXT)')
    con.execute('CREATE TABLE sdk_sessions (memory_session_id TEXT, content_session_id TEXT)')
    con.executemany('INSERT INTO observations VALUES (?,?,?,?,?,?)', rows)
    con.commit()
    con.close()
    return path


PREFIXES = ('agent-',)


class InjectExcludeTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(sb_recall, 'INJECT_EXCLUDE_PREFIXES', PREFIXES)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_listed_projects_are_dropped_from_injection(self) -> None:
        db = make_db([(1, '2026-11-20T00:00:00Z', 'demo-hub', OLD_MS, '', 'm1'),
                      (2, '2026-11-20T00:00:00Z', 'agent-demo', OLD_MS, '', 'm2'),
                      (3, '2026-11-20T00:00:00Z', 'agent-demo2', OLD_MS, '', 'm3')])
        self.addCleanup(os.unlink, db)
        with mock.patch.object(sb_recall.sb_config, 'claude_mem_db', return_value=db):
            out = sb_recall.enrich([{'id': 1}, {'id': 2}, {'id': 3}], 'sid')
        self.assertEqual([it['id'] for it in out], [1])

    def test_exclusion_also_applies_when_db_lookup_fails(self) -> None:
        items = [{'id': 1, 'project': 'a'}, {'id': 2, 'project': 'agent-demo'}]
        with mock.patch.object(sb_recall.sb_config, 'claude_mem_db', return_value='/nonexistent/x.db'):
            out = sb_recall.enrich(items, 'sid')
        self.assertEqual(out, [])   # DB 를 못 읽으면 거르지 않은 후보는 하나도 내보내지 않는다(fail closed)

    def test_id_missing_from_db_is_dropped(self) -> None:
        db = make_db([(1, '2026-11-20T00:00:00Z', 'demo-hub', OLD_MS, '', 'm1')])
        self.addCleanup(os.unlink, db)
        with mock.patch.object(sb_recall.sb_config, 'claude_mem_db', return_value=db):
            out = sb_recall.enrich([{'id': 1}, {'id': 99}], 'sid')
        self.assertEqual([it['id'] for it in out], [1])   # 제외 목록을 걸었으면 출처를 모르는 기록도 넣지 않는다

    def test_prefix_match(self) -> None:
        self.assertTrue(sb_recall.inject_excluded('agent-x'))
        self.assertFalse(sb_recall.inject_excluded('agentx'))
        self.assertFalse(sb_recall.inject_excluded(''))


class DefaultTests(unittest.TestCase):
    """설정이 없으면 아무것도 빼지 않는다 — 이름이 무엇이든, project 가 비어 있든 예전과 같다."""

    def test_default_list_is_empty(self) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop('SB_RECALL_INJECT_EXCLUDE', None)
            import importlib
            fresh = importlib.reload(sb_recall)
            self.assertEqual(fresh.INJECT_EXCLUDE_PREFIXES, ())

    def test_nothing_is_dropped_by_name_or_missing_project(self) -> None:
        db = make_db([(1, '2026-11-20T00:00:00Z', 'hermes-agent', OLD_MS, '', 'm1'),
                      (2, '2026-11-20T00:00:00Z', '', OLD_MS, '', 'm2'),
                      (3, '2026-11-20T00:00:00Z', None, OLD_MS, '', 'm3')])
        self.addCleanup(os.unlink, db)
        with mock.patch.object(sb_recall, 'INJECT_EXCLUDE_PREFIXES', ()), \
                mock.patch.object(sb_recall.sb_config, 'claude_mem_db', return_value=db):
            out = sb_recall.enrich([{'id': 1}, {'id': 2}, {'id': 3}, {'id': 99}], 'sid')
        self.assertEqual([it['id'] for it in out], [1, 2, 3, 99])


if __name__ == '__main__':
    unittest.main()
