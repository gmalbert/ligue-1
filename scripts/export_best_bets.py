"""
scripts/export_best_bets.py — Ligue 1 (ligue-1)
Identical logic to la-liga/scripts/export_best_bets.py with SPORT = "Ligue1".
"""
import json
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

from utils import prediction_value_to_probability

from math import isfinite
import re

SCHEDULE_PATH = Path("data_files/upcoming_fixtures.csv")

SPORT = "Ligue1"
LEAGUE = "Ligue 1"
MODEL_VERSION = "1.0.0"
SEASON = str(date.today().year)
OUT_PATH = Path("data_files/best_bets_today.json")
PREDS_PATH = Path("data_files/predictions_log.csv")
ODDS_PATH  = Path("data_files/raw/odds.csv")
EV_THRESHOLD = 0.03


def _write(bets: list, notes: str = "") -> None:
    payload: dict = {
        "meta": {
            "sport": SPORT,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "model_version": MODEL_VERSION,
            "season": SEASON,
        },
        "bets": bets,
        "status": "release_hold" if notes.startswith("release_hold:") else "research_only",
    }
    if notes:
        payload["meta"]["notes"] = notes
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    print(f"[{SPORT}] Wrote {len(bets)} bets -> {OUT_PATH}")


def _tier_from_edge(edge: float) -> str:
    if edge >= 0.08:
        return "Elite"
    elif edge >= 0.04:
        return "Strong"
    elif edge >= EV_THRESHOLD:
        return "Good"
    return "Standard"


def _decimal_to_american(dec) -> int | None:
    try:
        dec = float(dec)
        if dec >= 2.0:
            return round((dec - 1) * 100)
        return round(-100 / (dec - 1))
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _safe_float(val) -> float | None:
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _validate_distribution(row: pd.Series) -> dict[str, float]:
    """Return a complete model-specific 1X2 distribution or fail closed."""
    columns = {"Home Win": "PredHomeWin", "Draw": "PredDraw", "Away Win": "PredAwayWin"}
    probabilities = {}
    for outcome, column in columns.items():
        raw = _safe_float(row.get(column))
        if raw is None:
            raise ValueError(f"Missing {column} in prediction row")
        probability = prediction_value_to_probability(raw)
        if not isfinite(probability) or not 0 <= probability <= 1:
            raise ValueError(f"Out-of-range {column} in prediction row: {raw}")
        probabilities[outcome] = probability
    total = sum(probabilities.values())
    if abs(total - 1.0) > 0.002:
        raise ValueError(
            f"Invalid 1X2 distribution for {row.get('HomeTeam')} vs {row.get('AwayTeam')} "
            f"model={row.get('ModelVersion')}: sum={total:.4f}"
        )
    return probabilities


def _slug(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value).strip().lower()).strip("-")


def main() -> None:
    # Neither current model has passed production validation. Preserve research logs.
    _write([], "release_hold: no validated production model; quote timestamps unverified")
    return


def _research_export() -> None:
    today = date.today()

    if not PREDS_PATH.exists():
        _write([], f"No predictions_log.csv — run automation/generate_predictions.py first")
        return

    preds = pd.read_csv(PREDS_PATH)
    date_col = "MatchDate" if "MatchDate" in preds.columns else "Date"
    if date_col not in preds.columns:
        _write([], "No date column in predictions log")
        return

    preds[date_col] = pd.to_datetime(preds[date_col], errors="coerce").dt.date
    today_preds = preds[preds[date_col] == today].copy()

    if today_preds.empty:
        _write([], f"No {SPORT} predictions for {today}")
        return

    required = {"PredHomeWin", "PredDraw", "PredAwayWin", "ModelVersion", "HomeTeam", "AwayTeam"}
    missing = required - set(today_preds.columns)
    if missing:
        raise ValueError(f"Prediction export missing required fields: {sorted(missing)}")

    # Validate each model's complete 1X2 distribution before joining quote rows.
    today_preds["_outcome_probabilities"] = [
        _validate_distribution(row)
        for _, row in today_preds.iterrows()
    ]

    # Join only scheduled fixtures so old prediction-log rows cannot be relabeled as current.
    if not SCHEDULE_PATH.exists():
        raise FileNotFoundError(f"Missing scheduled fixture source: {SCHEDULE_PATH}")
    fixtures = pd.read_csv(SCHEDULE_PATH)
    fixture_fields = {"Date", "Time", "HomeTeam", "AwayTeam", "Status"}
    if not fixture_fields.issubset(fixtures.columns):
        raise ValueError(f"Upcoming fixture source missing fields: {sorted(fixture_fields - set(fixtures.columns))}")
    fixtures["Date"] = pd.to_datetime(fixtures["Date"], errors="coerce").dt.date
    fixtures = fixtures[
        (fixtures["Date"] == today)
        & fixtures["Status"].astype(str).str.upper().eq("TIMED")
    ].copy()
    if fixtures.empty:
        _write([], f"No scheduled {SPORT} fixtures for {today}")
        return
    today_preds = today_preds.merge(
        fixtures[["Date", "Time", "HomeTeam", "AwayTeam", "Status"]],
        left_on=[date_col, "HomeTeam", "AwayTeam"],
        right_on=["Date", "HomeTeam", "AwayTeam"],
        how="inner",
        validate="many_to_one",
    )
    if today_preds.empty:
        _write([], f"No scheduled predictions for {today}")
        return
    def _kickoff_utc(row):
        time_text = str(row.get("Time", "")).replace(" ET", "").strip()
        parsed = pd.to_datetime(f"{row[date_col]} {time_text}", format="%Y-%m-%d %I:%M %p", errors="coerce")
        if pd.isna(parsed):
            return None
        return parsed.tz_localize("America/New_York").tz_convert("UTC").isoformat()
    today_preds["game_time_utc"] = today_preds.apply(_kickoff_utc, axis=1)
    if today_preds["game_time_utc"].isna().any():
        raise ValueError("Scheduled fixture has no parseable kickoff time")
    now_utc = datetime.now(timezone.utc)
    today_preds = today_preds[
        pd.to_datetime(today_preds["game_time_utc"], utc=True) > now_utc
    ].copy()
    if today_preds.empty:
        _write([], f"All {SPORT} fixtures for {today} have started")
        return

    if ODDS_PATH.exists():
        try:
            odds = pd.read_csv(ODDS_PATH)
            if date_col != "Date" and "Date" in odds.columns:
                odds = odds.rename(columns={"Date": date_col})
            merge_cols = [c for c in ["HomeTeam", "AwayTeam", date_col] if c in odds.columns]
            if merge_cols:
                if date_col in odds.columns:
                    odds[date_col] = pd.to_datetime(odds[date_col], errors="coerce").dt.date
                today_preds = today_preds.merge(odds, on=merge_cols, how="left", suffixes=("", "_odds"))
        except Exception:
            pass

    outcome_cols = [
        ("Home Win",  "PredHomeWin",  "HomeWinOdds", "OddsHome"),
        ("Draw",      "PredDraw",     "DrawOdds",    "OddsDraw"),
        ("Away Win",  "PredAwayWin",  "AwayWinOdds", "OddsAway"),
    ]

    bets = []
    for _, row in today_preds.iterrows():
        home = str(row.get("HomeTeam", ""))
        away = str(row.get("AwayTeam", ""))
        game = f"{away} @ {home}"

        for outcome, pred_col, odds_col1, odds_col2 in outcome_cols:
            pred_raw = _safe_float(row.get(pred_col))
            if pred_raw is None:
                continue
            pred_p = prediction_value_to_probability(pred_raw)

            odds_val = None
            for oc in (odds_col1, odds_col2):
                v = _safe_float(row.get(oc))
                if v and v > 1:
                    odds_val = v
                    break

            edge = (pred_p - 1.0 / odds_val) if odds_val else 0.0
            if edge < EV_THRESHOLD:
                continue

            model_version = str(row.get("ModelVersion", "")).strip()
            if not model_version:
                raise ValueError("Prediction row has no ModelVersion")
            event_id = f"ligue1:{today}:{_slug(home)}:{_slug(away)}"
            prediction_id = f"{event_id}:match-result:{model_version}:{_slug(outcome)}"
            bookmaker = str(row.get("Bookmaker", "")).strip() or None
            quote_id = f"{prediction_id}:{_slug(bookmaker or 'unknown')}:{odds_val}"
            bet: dict = {
                "event_id": event_id,
                "prediction_id": prediction_id,
                "model_id": f"ligue1:{model_version}",
                "model_version": model_version,
                "market_id": "match-result-full-time",
                "selection_id": _slug(outcome),
                "outcome_probabilities": row["_outcome_probabilities"],
                "quote_id": quote_id,
                "bookmaker": bookmaker,
                "quote_observed_at": None,
                "quote_timestamp_utc": None,
                "quote_status": "unverified_timestamp_missing",
                "scheduled_start": row["game_time_utc"],
                "scheduled_start_utc": row["game_time_utc"],
                "event_status": "scheduled",
                "game_date": str(today),
                "game_time": row["game_time_utc"],
                "game": game,
                "home_team": home,
                "away_team": away,
                "bet_type": "Match Result",
                "pick": outcome,
                "confidence": round(pred_p, 4),
                "edge": round(edge, 4),
                "tier": _tier_from_edge(edge),
                "odds": _decimal_to_american(odds_val),
                "line": None,
                "league": LEAGUE,
            }
            bets.append(bet)

    _write(bets, "" if bets else f"No qualifying {SPORT} picks for {today}")


if __name__ == "__main__":
    main()
