import unittest

from models.flagging import FlaggingRules
from services.flagging_service import exceeds_discrepancy


class MeterToleranceTest(unittest.TestCase):
    rules = FlaggingRules()  # 5 % and 0.05 L

    def test_honest_small_pour_is_not_fraud(self):
        # Field pour 2026-12-31 after removing the noise burst: 0.133 vs 0.116.
        self.assertFalse(exceeds_discrepancy(0.133, 0.116, self.rules))

    def test_tampered_small_pour_is_fraud(self):
        # Field pour 2026-12-26 with the tamper wire: 0.018 vs 0.116.
        self.assertTrue(exceeds_discrepancy(0.018, 0.116, self.rules))

    def test_large_pour_uses_percentage(self):
        self.assertFalse(exceeds_discrepancy(20.0, 20.5, self.rules))  # 2.5 %
        self.assertTrue(exceeds_discrepancy(20.0, 21.2, self.rules))   # 6 %

    def test_dispenser_without_flow(self):
        self.assertFalse(exceeds_discrepancy(0.0, 0.02, self.rules))
        self.assertTrue(exceeds_discrepancy(0.0, 0.5, self.rules))

    def test_tolerance_is_configurable(self):
        strict = FlaggingRules(discrepancy_tolerance_litres=0)
        self.assertTrue(exceeds_discrepancy(0.133, 0.116, strict))


if __name__ == "__main__":
    unittest.main()
