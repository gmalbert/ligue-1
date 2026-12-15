"""Freeze the upcoming-match predictions for the static React site.

Reproduces the Streamlit app's live prediction path (``predictions.py`` →
``utils.predict_for_upcoming``) fully offline so the exporter never needs a
model or an API call at request time:

  1. Load the trained ensemble (``models/ensemble_model.pkl``) and the
     combined historical CSV.
  2. Score every upcoming fixture with the repo's own feature builder.
  3. Merge the nightly Open-Meteo forecast (``data_files/raw/match_weather.csv``)
     using the exporter's weather column names.
  4. Attach Dixon-Coles expected goals (fresh team strengths over the combined
     history) so the shared goal-market enrichment can run.
  5. Shape everything into the family's ``upcoming_predictions.csv`` contract
     via ``pitch_oracle_core.build_prediction_frame`` (probabilities, model
     lean, risk assessment, guidance) plus odds-based bet recommendations from
     the provider's wide ``data_files/raw/odds.csv`` and the append-only 1X2
     rows of ``data_files/raw/market_odds_snapshots.csv`` when market prices
     are available.

Usage::

    python scripts/precompute_predictions.py
"""

from __future__ import annotations

import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pitch_oracle_core import build_prediction_frame  # noqa: E402
from pitch_oracle_core.best_bets import MIN_EDGE, MIN_EXPECTED_VALUE, market_metrics  # noqa: E402

from models.poisson_predictor import compute_team_strengths, predict_match_poisson  # noqa: E402
from team_name_mapping import normalize_team_name  # noqa: E402
from utils import FEATURE_COLS, predict_for_upcoming  # noqa: E402

HIST_PATH = ROOT / "data_files" / "combined_historical_data.csv"
FIXTURES_PATH = ROOT / "data_files" / "upcoming_fixtures.csv"
MODEL_PATH = ROOT / "models" / "ensemble_model.pkl"
WEATHER_PATH = ROOT / "data_files" / "raw" / "match_weather.csv"
ODDS_PATH = ROOT / "data_files" / "raw" / "odds.csv"
SNAPSHOT_PATH = ROOT / "data_files" / "raw" / "market_odds_snapshots.csv"
OUTPUT_PATH = ROOT / "data_files" / "upcoming_predictions.csv"

# Own fetcher column names → the exporter's shared weather contract.
WEATHER_COLUMN_MAP = {
    "WeatherDesc": "WeatherDescription",
    "TempMaxC": "Temperature",
    "PrecipMM": "Precipitation",
    "HumidityPct": "Humidity",
}

# Snapshot outcome labels → the shared wide odds contract.
SNAPSHOT_PRICE_COLUMNS = {"Home": "HomeWinOdds", "Draw": "DrawOdds", "Away": "AwayWinOdds"}


def clear_unavailable_weather_defaults(frame: pd.DataFrame) -> pd.DataFrame:
    """Do not present the weather fallback's zero rain as a real forecast."""
    required = {"Temperature", "Humidity", "WindSpeed", "Precipitation"}
    if not required.issubset(frame.columns):
        return frame
    result = frame.copy()
    missing_measurements = result[["Temperature", "Humidity", "WindSpeed"]].isna().all(axis=1)
    description = result.get(
        "WeatherDescription", pd.Series("", index=result.index, dtype=str)
    ).fillna("").astype(str).str.strip()
    unavailable = missing_measurements & description.isin(("", "Unknown", "N/A"))
    result.loc[unavailable, "Precipitation"] = pd.NA
    return result


def load_weather_frame() -> pd.DataFrame:
    """Normalized fixture weather keyed by canonical team names and date."""
    if not WEATHER_PATH.exists():
        return pd.DataFrame()
    weather = pd.read_csv(WEATHER_PATH)
    if weather.empty:
        return pd.DataFrame()
    weather = weather.rename(columns=WEATHER_COLUMN_MAP)
    if "WindKmh" in weather.columns:
        # The React layer labels wind in m/s; convert the fetcher's km/h.
        weather["WindSpeed"] = pd.to_numeric(weather["WindKmh"], errors="coerce") / 3.6
        weather = weather.drop(columns=["WindKmh"])
    weather["HomeTeam"] = weather["HomeTeam"].map(normalize_team_name)
    # "N/A" is the fetcher's failure sentinel; the exporter renders a missing
    # description through its forecast-horizon fallback instead.
    weather["WeatherDescription"] = (
        weather.get("WeatherDescription", pd.Series(dtype=str))
        .fillna("")
        .replace({"N/A": ""})
    )
    keep = ["Date", "HomeTeam", "WeatherDescription", "Temperature", "Precipitation", "Humidity", "WindSpeed"]
    return weather[[column for column in keep if column in weather.columns]]


def load_snapshot_odds() -> pd.DataFrame:
    """Pivot the append-only 1X2 snapshots into the shared wide odds contract.

    ``fetch_market_odds.py`` stores one row per (snapshot, bookmaker, market,
    outcome); the React bet recommendations only need the current 1X2 price
    per fixture, so each outcome is pivoted back to a column.
    """
    if not SNAPSHOT_PATH.exists():
        return pd.DataFrame()
    snapshots = pd.read_csv(SNAPSHOT_PATH, low_memory=False)
    if snapshots.empty or not {
        "Date", "HomeTeam", "AwayTeam", "Market", "Outcome", "Odds"
    }.issubset(snapshots.columns):
        return pd.DataFrame()
    snapshots = snapshots[
        snapshots["Market"].astype(str).str.strip().str.casefold() == "1x2"
    ].copy()
    if snapshots.empty:
        return pd.DataFrame()
    snapshots["Outcome"] = snapshots["Outcome"].astype(str).str.strip().str.title()
    snapshots = snapshots[snapshots["Outcome"].isin(SNAPSHOT_PRICE_COLUMNS)]
    if snapshots.empty:
        return pd.DataFrame()
    snapshots["Odds"] = pd.to_numeric(snapshots["Odds"], errors="coerce")
    pivoted = snapshots.pivot_table(
        index=["Date", "HomeTeam", "AwayTeam", "Bookmaker"],
        columns="Outcome",
        values="Odds",
        aggfunc="mean",
    ).rename(columns=SNAPSHOT_PRICE_COLUMNS).reset_index()
    keep = ["Date", "HomeTeam", "AwayTeam", "Bookmaker", *SNAPSHOT_PRICE_COLUMNS.values()]
    return pivoted[[column for column in keep if column in pivoted.columns]]


def load_market_odds() -> pd.DataFrame:
    """One averaged price row per fixture in the shared odds contract.

    Ligue 1 keeps two market artifacts: the provider's current wide-format
    ``odds.csv`` and the append-only long-format ``market_odds_snapshots.csv``
    (1X2 rows pivoted above).  Both feed the same averaging step so any
    bookmaker quote covering an upcoming fixture can price a bet.
    """
    frames = []
    if ODDS_PATH.exists():
        wide = pd.read_csv(ODDS_PATH)
        if not wide.empty and {"Date", "HomeTeam", "AwayTeam"}.issubset(wide.columns):
            frames.append(wide)
    snapshots = load_snapshot_odds()
    if not snapshots.empty:
        frames.append(snapshots)
    if not frames:
        return pd.DataFrame()

    odds = pd.concat(frames, ignore_index=True)
    odds["HomeTeam"] = odds["HomeTeam"].map(normalize_team_name)
    odds["AwayTeam"] = odds["AwayTeam"].map(normalize_team_name)
    odds["Date"] = pd.to_datetime(odds["Date"], errors="coerce").dt.strftime("%Y-%m-%d")
    price_columns = ["HomeWinOdds", "DrawOdds", "AwayWinOdds"]
    for column in price_columns:
        if column not in odds.columns:
            odds[column] = pd.NA
        odds[column] = pd.to_numeric(odds[column], errors="coerce")
    grouped = odds.groupby(["Date", "HomeTeam", "AwayTeam"], as_index=False).agg(
        OddsHome=("HomeWinOdds", "mean"),
        OddsDraw=("DrawOdds", "mean"),
        OddsAway=("AwayWinOdds", "mean"),
        OddsBookCount=("HomeWinOdds", "count"),
    )
    grouped["OddsHomeBookmaker"] = "average of " + grouped["OddsBookCount"].astype(int).astype(str) + " bookmakers"
    grouped["OddsDrawBookmaker"] = grouped["OddsHomeBookmaker"]
    grouped["OddsAwayBookmaker"] = grouped["OddsHomeBookmaker"]
    return grouped


def add_market_recommendations(predictions: pd.DataFrame, odds: pd.DataFrame) -> pd.DataFrame:
    """Label only bets that clear the core value thresholds (family recipe)."""
    if odds.empty:
        return predictions
    keys = ["Date", "HomeTeam", "AwayTeam"]
    merged = predictions.merge(odds, on=keys, how="left", validate="one_to_one")
    outcomes = (
        ("Home Win", "HomeWin_Prob", "OddsHome", "OddsHomeBookmaker"),
        ("Draw", "Draw_Prob", "OddsDraw", "OddsDrawBookmaker"),
        ("Away Win", "AwayWin_Prob", "OddsAway", "OddsAwayBookmaker"),
    )
    for index, row in merged.iterrows():
        prices = [row.get("OddsHome"), row.get("OddsDraw"), row.get("OddsAway")]
        if any(pd.isna(price) or float(price) <= 1 for price in prices):
            continue
        candidates = []
        for label, probability_column, odds_column, bookmaker_column in outcomes:
            market_probability, edge, expected_value = market_metrics(
                float(row[probability_column]), float(row[odds_column]),
                [float(price) for price in prices],
            )
            candidates.append((expected_value, edge, market_probability, label, odds_column, bookmaker_column))
        qualifying = [item for item in candidates if item[0] >= MIN_EXPECTED_VALUE and item[1] >= MIN_EDGE]
        if not qualifying:
            merged.at[index, "BetReason"] = "Market available, but no outcome clears the value thresholds."
            continue
        expected_value, edge, market_probability, label, odds_column, bookmaker_column = max(qualifying)
        bookmaker = row.get(bookmaker_column) or "available bookmaker"
        merged.at[index, "BetRecommendation"] = f"Bet {label}"
        merged.at[index, "BetReason"] = (
            f"{label} at {float(row[odds_column]):.2f} ({bookmaker}); "
            f"model edge {edge:.1%}, expected value {expected_value:.1%}, "
            f"no-vig market probability {market_probability:.1%}."
        )
    return merged


def generate() -> Path:
    for artifact, hint in (
        (HIST_PATH, "run fetch_historical_csvs.py first"),
        (FIXTURES_PATH, "run fetch_upcoming_fixtures.py first"),
        (MODEL_PATH, "run train_models.py first"),
    ):
        if not artifact.exists():
            raise SystemExit(f"Missing {artifact}; {hint}")

    historical = pd.read_csv(HIST_PATH, low_memory=False)
    historical["MatchDate"] = pd.to_datetime(historical.get("MatchDate"), errors="coerce")
    fixtures = pd.read_csv(FIXTURES_PATH)

    # predict_for_upcoming skips blank team rows; pre-filter so its output
    # aligns one-to-one with the fixtures we keep (for the Status column).
    fixtures = fixtures[
        fixtures["HomeTeam"].notna() & fixtures["AwayTeam"].notna()
    ].reset_index(drop=True)
    if fixtures.empty:
        raise SystemExit("No upcoming fixtures to predict.")

    with MODEL_PATH.open("rb") as stream:
        model = pickle.load(stream)
    predictions = predict_for_upcoming(fixtures, historical, model, FEATURE_COLS)
    if predictions.empty:
        raise SystemExit("Ensemble scoring produced no rows.")
    if len(predictions) != len(fixtures):
        raise SystemExit(
            f"Prediction/fixture row mismatch ({len(predictions)} vs {len(fixtures)}); "
            "refusing to write a misaligned artifact."
        )

    # Canonical co.uk short names keep standings, deep dives, weather, odds,
    # and Poisson strengths keyed identically across pages.
    predictions["HomeTeam"] = predictions["HomeTeam"].map(normalize_team_name)
    predictions["AwayTeam"] = predictions["AwayTeam"].map(normalize_team_name)
    predictions["Status"] = fixtures["Status"].values

    weather = load_weather_frame()
    if not weather.empty:
        predictions = predictions.merge(weather, on=["Date", "HomeTeam"], how="left")

    strengths = compute_team_strengths(historical)
    expected = [
        predict_match_poisson(row["HomeTeam"], row["AwayTeam"], strengths)
        for _, row in predictions.iterrows()
    ]
    predictions["ExpectedHomeGoals"] = [item["ExpectedHomeGoals"] for item in expected]
    predictions["ExpectedAwayGoals"] = [item["ExpectedAwayGoals"] for item in expected]

    upcoming = predictions[
        ["Date", "Time", "HomeTeam", "AwayTeam", "Status",
         "ExpectedHomeGoals", "ExpectedAwayGoals"]
        + [column for column in predictions.columns
           if column in ("WeatherDescription", "Temperature", "Precipitation", "Humidity", "WindSpeed")]
    ].copy()
    probability_matrix = predictions[["_ph", "_pd", "_pa"]].to_numpy(dtype=float)

    frame = build_prediction_frame(upcoming, probability_matrix)
    frame = clear_unavailable_weather_defaults(frame)
    frame = add_market_recommendations(frame, load_market_odds())

    frame.to_csv(OUTPUT_PATH, index=False)
    print(f"Wrote {len(frame)} predictions -> {OUTPUT_PATH}")
    return OUTPUT_PATH


if __name__ == "__main__":
    generate()