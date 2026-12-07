import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'bin'))
import sb_intent  # noqa: E402

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None


@unittest.skipIf(np is None, 'numpy 없음')
class IntentTrainTest(unittest.TestCase):
    def data(self):
        rng = np.random.default_rng(1)
        a, b = np.zeros(16), np.zeros(16)
        a[0], b[1] = 1.0, 1.0
        pos = a + 0.3 * rng.standard_normal((300, 16))
        neg = b + 0.3 * rng.standard_normal((120, 16))
        return pos, neg, a, b

    def test_separates_and_threshold_keeps_most_positives(self):
        pos, neg, a, b = self.data()
        m = sb_intent.train(pos, neg, quantile=0.04)
        self.assertGreater(sb_intent.score(m, a), m['threshold'])
        self.assertLess(sb_intent.score(m, b), m['threshold'])
        kept = np.mean([sb_intent.score(m, v) >= m['threshold'] for v in pos])
        self.assertGreater(kept, 0.9)
        self.assertEqual(m['dim'], 16)

    def test_load_roundtrip_and_missing(self):
        pos, neg, a, _ = self.data()
        m = sb_intent.train(pos, neg)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, 'm.json')
            with open(p, 'w', encoding='utf-8') as f:
                json.dump(m, f)
            got = sb_intent.load(p)
            self.assertAlmostEqual(sb_intent.score(got, a), sb_intent.score(m, a), places=4)
            self.assertIsNone(sb_intent.load(os.path.join(td, 'none.json')))

    def test_negatives_bundle_has_enough_lines(self):
        with patch.object(sb_intent.sb_config, 'sb_path', return_value=os.path.join(tempfile.gettempdir(), 'no-such-sbkit-file.txt')):
            self.assertGreaterEqual(len(sb_intent.negatives()), sb_intent.MIN_NEG)


if __name__ == '__main__':
    unittest.main()
