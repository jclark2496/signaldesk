import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from generate_signals import score_candidate


class ScoreComponentScaleTests(unittest.TestCase):
    def _score(self, **overrides):
        score_inputs = {
            "trend": 0,
            "volume": 0,
            "catalyst": 0,
            "technical": 0,
            "risk_reward": 0,
            "timing": 0,
            "market_fit": 0,
            "smart_context": 0,
            "trap_risk": 0,
        }
        score_inputs.update(overrides)
        return score_candidate(
            {
                "score_inputs": score_inputs,
                "lists": ["day", "swing"],
                "candidate_type": "day",
                "recClass_seed": "wait",
                "recLine_seed": "Wait for confirmation",
                "recText_seed": "Test candidate",
            }
        )

    def test_risk_reward_uses_its_real_fifteen_point_ceiling(self):
        result = self._score(risk_reward=15)
        self.assertEqual(result.day_score, 27)  # 15 weighted points + 12 calibration
        self.assertEqual(result.swing_score, 24)  # 16 weighted points + 8 calibration

    def test_catalyst_remains_on_twenty_point_scale(self):
        result = self._score(catalyst=20)
        self.assertEqual(result.day_score, 29)  # 17 weighted points + 12 calibration
        self.assertEqual(result.swing_score, 20)  # 12 weighted points + 8 calibration


if __name__ == "__main__":
    unittest.main()
