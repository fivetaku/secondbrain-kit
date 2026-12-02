"""bin/sb_task.py — 윈도우 작업 스케줄러용 창 없는 실행기(이슈 #12)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
import sb_task  # noqa: E402


class SbTaskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = mock.patch.dict(os.environ, {'SB_HOME': str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.script = self.home / 'job.py'
        self.script.write_text('import sys\nprint("한국어 출력")\nsys.exit(3)\n', encoding='utf-8')

    def test_logs_output_and_returns_exit_code(self):
        self.assertEqual(sb_task.main(['koindex', str(self.script)]), 3)
        lines = (self.home / 'logs' / 'koindex.task.log').read_text(encoding='utf-8').splitlines()
        self.assertTrue(lines[0].startswith('== ') and lines[0].endswith(' koindex'))
        self.assertIn('한국어 출력', lines)

    def test_rotates_large_log(self):
        log = self.home / 'logs' / 'nightly.task.log'
        log.parent.mkdir(parents=True)
        log.write_text('old\n' * 10, encoding='utf-8')
        with mock.patch.object(sb_task, 'LOG_MAX', 10):
            sb_task.main(['nightly', str(self.script)])
        self.assertEqual(Path(str(log) + '.1').read_text(encoding='utf-8'), 'old\n' * 10)
        self.assertNotIn('old', log.read_text(encoding='utf-8'))

    def test_missing_arguments(self):
        self.assertEqual(sb_task.main(['koindex']), 2)

    def test_pythonw_runs_job_with_console_python(self):
        scripts = self.home / 'Scripts'
        scripts.mkdir()
        (scripts / 'python.exe').write_text('')
        with mock.patch.object(sb_task.sys, 'executable', str(scripts / 'pythonw.exe')):
            self.assertEqual(sb_task.console_python(), str(scripts / 'python.exe'))


if __name__ == '__main__':
    unittest.main()
