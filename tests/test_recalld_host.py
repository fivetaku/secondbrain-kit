"""recalld Host 헤더 검사(DNS rebinding 방어)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))

import sb_recalld  # noqa: E402


class HostAllowedTest(unittest.TestCase):
    def test_local_hosts_pass(self) -> None:
        for h in ('127.0.0.1:37791', 'localhost:37791', 'LOCALHOST', '127.0.0.1', None):
            self.assertTrue(sb_recalld.host_allowed(h, 37791), h)

    def test_foreign_or_wrong_port_hosts_are_rejected(self) -> None:
        for h in ('evil.example:37791', 'evil.example', '127.0.0.1:80', 'localhost.evil.example:37791', ''):
            self.assertFalse(sb_recalld.host_allowed(h, 37791), h)


if __name__ == '__main__':
    unittest.main()
