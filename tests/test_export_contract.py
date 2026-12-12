import unittest

import json
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from scripts import export_best_bets as exporter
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


class FixedDate:
    @classmethod
    def today(cls):
        return date(2026, 12, 12)


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        value = cls(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        return value if tz is None else value.astimezone(tz)


class ExportPathTests(unittest.TestCase):
    def test_production_is_held(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "best_bets_today.json"
            with patch.object(exporter, "OUT_PATH", output):
                exporter.main()
            payload = json.loads(output.read_text())
            self.assertEqual(payload["status"], "release_hold")
            self.assertEqual(payload["bets"], [])

    def run_export(self, predictions):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            preds_path = root / "predictions_log.csv"
            odds_path = root / "odds.csv"
            schedule_path = root / "upcoming_fixtures.csv"
            output_path = root / "best_bets_today.json"
            predictions.to_csv(preds_path, index=False)
            pd.DataFrame([{
                "Date": "2026-12-12", "HomeTeam": "Auxerre", "AwayTeam": "Toulouse",
                "Time": "6:00 PM ET", "Status": "TIMED",
            }]).to_csv(schedule_path, index=False)
            pd.DataFrame([
                {"Date": "2026-12-12", "HomeTeam": "Auxerre", "AwayTeam": "Toulouse",
                 "Bookmaker": "BetMGM", "HomeWinOdds": 4.0, "DrawOdds": 3.7, "AwayWinOdds": 1.85},
                {"Date": "2026-12-12", "HomeTeam": "Auxerre", "AwayTeam": "Toulouse",
                 "Bookmaker": "DraftKings", "HomeWinOdds": 3.95, "DrawOdds": 3.8, "AwayWinOdds": 1.87},
            ]).to_csv(odds_path, index=False)
            with patch.object(exporter, "PREDS_PATH", preds_path), patch.object(exporter, "ODDS_PATH", odds_path), \
                 patch.object(exporter, "SCHEDULE_PATH", schedule_path), patch.object(exporter, "OUT_PATH", output_path), \
                 patch.object(exporter, "date", FixedDate), patch.object(exporter, "datetime", FixedDateTime):
                exporter._research_export()
            return json.loads(output_path.read_text(encoding="utf-8"))

    def test_two_models_and_two_bookmakers_keep_provenance(self):
        predictions = pd.DataFrame([
            {"MatchDate": "2026-12-12", "HomeTeam": "Auxerre", "AwayTeam": "Toulouse",
             "PredHomeWin": 44.6, "PredDraw": 27.7, "PredAwayWin": 27.7, "ModelVersion": "ensemble_v1"},
            {"MatchDate": "2026-12-12", "HomeTeam": "Auxerre", "AwayTeam": "Toulouse",
             "PredHomeWin": 21.2, "PredDraw": 60.5, "PredAwayWin": 18.3, "ModelVersion": "nn_v1"},
        ])
        payload = self.run_export(predictions)
        self.assertEqual(len(payload["bets"]), 4)
        self.assertEqual({row["model_version"] for row in payload["bets"]}, {"ensemble_v1", "nn_v1"})
        self.assertEqual({row["bookmaker"] for row in payload["bets"]}, {"BetMGM", "DraftKings"})
        self.assertTrue(all(row["quote_id"] and row["prediction_id"] for row in payload["bets"]))
        self.assertTrue(all(row["scheduled_start"] == "2026-12-12T23:00:00+00:00" for row in payload["bets"]))
        self.assertTrue(all(row["quote_observed_at"] is None for row in payload["bets"]))

    def test_invalid_model_distribution_does_not_replace_prior_export(self):
        predictions = pd.DataFrame([{
            "MatchDate": "2026-12-12", "HomeTeam": "Auxerre", "AwayTeam": "Toulouse",
            "PredHomeWin": 44.6, "PredDraw": 60.5, "PredAwayWin": 27.7, "ModelVersion": "ensemble_v1",
        }])
        with tempfile.TemporaryDirectory() as folder:
            sentinel = Path(folder) / "prior.json"
            sentinel.write_text('{"meta":{"generated_at":"prior"},"bets":[]}', encoding="utf-8")
            with patch.object(exporter, "PREDS_PATH", Path(folder) / "preds.csv"), \
                 patch.object(exporter, "ODDS_PATH", Path(folder) / "odds.csv"), \
                 patch.object(exporter, "SCHEDULE_PATH", Path(folder) / "schedule.csv"), \
                 patch.object(exporter, "OUT_PATH", sentinel), patch.object(exporter, "date", FixedDate), \
                 patch.object(exporter, "datetime", FixedDateTime):
                predictions.to_csv(exporter.PREDS_PATH, index=False)
                pd.DataFrame([{"Date": "2026-12-12", "Time": "6:00 PM ET", "HomeTeam": "Auxerre",
                               "AwayTeam": "Toulouse", "Status": "TIMED"}]).to_csv(exporter.SCHEDULE_PATH, index=False)
                with self.assertRaisesRegex(ValueError, "Invalid 1X2 distribution"):
                    exporter._research_export()
            self.assertEqual(sentinel.read_text(encoding="utf-8"), '{"meta":{"generated_at":"prior"},"bets":[]}')

if __name__ == "__main__":
    unittest.main()
