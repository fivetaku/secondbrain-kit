"""2026-11-25 자동 주입 제외 — Hermes 에이전트가 허브 MCP(sb_save)로 남긴 기록(project hermes-*)은
사람이 검토하지 않은 글이라 Claude Code 세션에 자동 주입하지 않는다. sb recall·MCP 직접 조회에는 그대로 나온다."""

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


class InjectExcludeTests(unittest.TestCase):
    def test_hermes_projects_are_dropped_from_injection(self) -> None:
        db = make_db([(1, '2026-11-20T00:00:00Z', 'secondbrain-hub', OLD_MS, '', 'm1'),
                      (2, '2026-11-20T00:00:00Z', 'hermes-demo', OLD_MS, '', 'm2'),
                      (3, '2026-11-20T00:00:00Z', 'hermes-demo2', OLD_MS, '', 'm3')])
        self.addCleanup(os.unlink, db)
        with mock.patch.object(sb_recall.sb_config, 'claude_mem_db', return_value=db):
            out = sb_recall.enrich([{'id': 1}, {'id': 2}, {'id': 3}], 'sid')
        self.assertEqual([it['id'] for it in out], [1])

    def test_exclusion_also_applies_when_db_lookup_fails(self) -> None:
        items = [{'id': 1, 'project': 'a'}, {'id': 2, 'project': 'hermes-demo'}]
        with mock.patch.object(sb_recall.sb_config, 'claude_mem_db', return_value='/nonexistent/x.db'):
            out = sb_recall.enrich(items, 'sid')
        self.assertEqual(out, [])   # DB 를 못 읽으면 거르지 않은 후보는 하나도 내보내지 않는다(fail closed)

    def test_unknown_project_dropped_when_db_lookup_fails(self) -> None:
        # 워커 폴백 결과(_rows)는 project 가 없다 — DB 까지 실패하면 출처를 모르므로 주입하지 않는다(fail closed)
        items = [{'id': 1, 'project': 'a'}, {'id': 2}, {'id': 3, 'project': ''}]
        with mock.patch.object(sb_recall.sb_config, 'claude_mem_db', return_value='/nonexistent/x.db'):
            out = sb_recall.enrich(items, 'sid')
        self.assertEqual(out, [])

    def test_id_missing_from_db_is_dropped(self) -> None:
        db = make_db([(1, '2026-11-20T00:00:00Z', 'secondbrain-hub', OLD_MS, '', 'm1')])
        self.addCleanup(os.unlink, db)
        with mock.patch.object(sb_recall.sb_config, 'claude_mem_db', return_value=db):
            out = sb_recall.enrich([{'id': 1}, {'id': 99}], 'sid')
        self.assertEqual([it['id'] for it in out], [1])

    def test_prefixes_configurable_and_can_be_disabled(self) -> None:
        self.assertTrue(sb_recall.inject_excluded('hermes-x'))
        self.assertFalse(sb_recall.inject_excluded('hermesx'))
        self.assertFalse(sb_recall.inject_excluded(''))
        with mock.patch.object(sb_recall, 'INJECT_EXCLUDE_PREFIXES', ()):
            self.assertFalse(sb_recall.inject_excluded('hermes-x'))


if __name__ == '__main__':
    unittest.main()
