import unittest

import pandas as pd

from scripts.export_best_bets import _validate_distribution


class DistributionContractTests(unittest.TestCase):
    def row(self, home, draw, away, model):
        return pd.Series({
            "PredHomeWin": home,
            "PredDraw": draw,
            "PredAwayWin": away,
            "HomeTeam": "Auxerre",
            "AwayTeam": "Toulouse",
            "ModelVersion": model,
        })

    def test_two_model_distributions_are_validated_independently(self):
        ensemble = _validate_distribution(self.row(44.6, 27.7, 27.7, "ensemble_v1"))
        neural = _validate_distribution(self.row(21.2, 60.5, 18.3, "nn_v1"))
        self.assertAlmostEqual(sum(ensemble.values()), 1.0)
        self.assertAlmostEqual(sum(neural.values()), 1.0)
        # Combining selections from separate models is not a distribution check.
        self.assertGreater(ensemble["Home Win"] + neural["Draw"], 1.0)

    def test_rejects_invalid_distribution_within_one_model(self):
        with self.assertRaisesRegex(ValueError, "Invalid 1X2 distribution"):
            _validate_distribution(self.row(44.6, 60.5, 27.7, "ensemble_v1"))

    def test_accepts_one_decimal_rounding(self):
        result = _validate_distribution(self.row(44.6, 27.7, 27.6, "ensemble_v1"))
        self.assertAlmostEqual(sum(result.values()), 0.999)


if __name__ == "__main__":
    unittest.main()
