"""Cross-check the player's cut/duplicate gate against the motion benchmark scenes."""
import unittest

from bench_motion import classify_pair, frames


class MotionGateTests(unittest.TestCase):
    def test_continuous_motion_and_cuts(self):
        expected = {
            "static": "duplicate",
            "slow_pan": "unique",
            "fast_pan": "unique",
            "driving": "unique",
            "occlusion": "unique",
            "hud": "unique",
            "highlight": "unique",
            "nearblack": "unique",
            "cut": "cut",
        }
        for case, label in expected.items():
            with self.subTest(case=case):
                a, b = frames(case, 640, 360, [0, 1])
                self.assertEqual(classify_pair(a, b), label)


if __name__ == "__main__":
    unittest.main()
