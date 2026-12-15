"""Fetch weather data for upcoming Ligue-1 fixtures.

Uses the Open-Meteo API (free, no API key required).
For each upcoming fixture, looks up the stadium coordinates and fetches
the forecast for that match date.

Outputs:
    data_files/raw/match_weather.csv

Usage:
    python fetch_weather_data.py

Called by: automation/nightly_pipeline.py
"""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from fetch_utils import request_with_retry
from team_name_mapping import normalize_team_name

# ── Stadium Coordinates ────────────────────────────────────────────────────
# (latitude, longitude) for each Ligue-1 club's home stadium
STADIUM_COORDS: dict[str, tuple[float, float]] = {
    "Paris SG":                  (48.8414,  2.2530),   # Parc des Princes
    "Marseille":                 (43.2698,  5.3958),   # Stade Vélodrome
    "Lyon":                      (45.7652,  4.9820),   # Parc Olympique Lyonnais
    "Monaco":                    (43.7275,  7.4156),   # Stade Louis II
    "Lille":                     (50.6119,  3.1304),   # Stade Pierre-Mauroy
    "Nice":                      (43.7051,  7.1926),   # Allianz Riviera
    "Lens":                      (50.4329,  2.8153),   # Stade Bollaert-Delelis
    "Rennes":                    (48.1075, -1.7128),   # Roazhon Park
    "Bordeaux":                  (44.8978, -0.5612),   # Matmut Atlantique
    "Montpellier":               (43.6225,  3.8121),   # Stade de la Mosson
    "Reims":                     (49.2468,  4.0250),   # Stade Auguste-Delaune
    "Nantes":                    (47.2561, -1.5247),   # Stade de la Beaujoire
    "Toulouse":                  (43.5833,  1.4342),   # Stadium de Toulouse
    "Strasbourg":                (48.5601,  7.7551),   # Stade de la Meinau
    "Brest":                     (48.3890, -4.4618),   # Stade Francis-Le Blé
    "Angers":                    (47.4606, -0.5311),   # Stade Raymond Kopa
    "Lorient":                   (47.7482, -3.3680),   # Stade du Moustoir
    "St Etienne":                (45.4608,  4.3900),   # Stade Geoffroy-Guichard
    "Le Havre":                  (49.4979,  0.1619),   # Stade Océane
    "Clermont":                  (45.8000,  3.1167),   # Stade Gabriel-Montpied
    "Metz":                      (49.1099,  6.1603),   # Stade Saint-Symphorien
    "Auxerre":                   (47.7978,  3.5683),   # Stade de l'Abbé-Deschamps
    "Troyes":                    (48.2978,  4.0744),   # Stade de l'Aube
    # 2026-27 promoted clubs
    "Le Mans":                   (47.9591,  0.2234),   # Stade Marie-Marvingt
    "Paris FC":                  (48.8431,  2.2528),   # Stade Jean-Bouin
}

# ── Helpers ────────────────────────────────────────────────────────────────

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
# Open-Meteo's current daily variable names use underscores.  The legacy
# `weathercode` and `windspeed_10m_max` names cause a 400 response.
DAILY_PARAMS = "temperature_2m_max,precipitation_sum,wind_speed_10m_max,weather_code"
HOURLY_PARAMS = "relative_humidity_2m"
OUTPUT_COLUMNS = ["Date", "HomeTeam", "WeatherDesc", "TempMaxC", "PrecipMM", "WindKmh", "HumidityPct"]
# The public Forecast API supports up to 16 days, including today.
MAX_FORECAST_DAYS = 16
FORECAST_TIMEZONE = ZoneInfo("Europe/Paris")


def _empty_weather() -> dict:
    """Return the placeholder used when a forecast is unavailable."""
    return {"WeatherDesc": "N/A", "TempMaxC": None, "PrecipMM": None,
            "WindKmh": None, "HumidityPct": None}


def _is_within_forecast_window(match_date: str, today: date | None = None) -> bool:
    """Return whether match_date is covered by Open-Meteo's forecast range."""
    try:
        fixture_date = date.fromisoformat(match_date)
    except ValueError:
        return False

    today = today or datetime.now(FORECAST_TIMEZONE).date()
    return today <= fixture_date < today + timedelta(days=MAX_FORECAST_DAYS)


def _get_coords(team: str) -> tuple[float, float] | None:
    """Return (lat, lon) for a team, or None if not found."""
    return STADIUM_COORDS.get(team) or STADIUM_COORDS.get(team.split()[0])


def _weather_description(code: int) -> str:
    """Map WMO weather code → human-readable label."""
    if code == 0:
        return "Clear"
    if code in (1, 2, 3):
        return "Partly cloudy"
    if code in (45, 48):
        return "Foggy"
    if code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67):
        return "Rainy"
    if code in (71, 73, 75, 77):
        return "Snowy"
    if code in (80, 81, 82, 85, 86):
        return "Showers"
    if code in (95, 96, 99):
        return "Thunderstorm"
    return "Unknown"


def _humidity_at_16h(hourly: dict) -> float | None:
    """Relative humidity (%) at 16:00 local time, mirroring the shared core.

    Kickoff-weather context matters more than a daily average; fall back to
    the day's mean when the hourly series is missing.
    """
    times = hourly.get("time") or []
    values = hourly.get("relative_humidity_2m") or []
    if not times or not values or len(times) != len(values):
        numeric = [float(v) for v in values if v is not None]
        return round(sum(numeric) / len(numeric), 1) if numeric else None

    target_idx, best_delta = 0, None
    for i, stamp in enumerate(times):
        try:
            hour = int(str(stamp)[11:13])
        except (ValueError, IndexError):
            continue
        delta = abs(hour - 16)
        if best_delta is None or delta < best_delta:
            target_idx, best_delta = i, delta
    value = values[target_idx]
    return round(float(value), 1) if value is not None else None


def fetch_fixture_weather(home_team: str, match_date: str) -> dict:
    """Fetch single-day forecast for a fixture. Returns a weather dict."""
    if not _is_within_forecast_window(match_date):
        return _empty_weather()

    coords = _get_coords(home_team)
    if coords is None:
        return _empty_weather()

    lat, lon = coords
    params = {
        "latitude":         lat,
        "longitude":        lon,
        "daily":            DAILY_PARAMS,
        "hourly":           HOURLY_PARAMS,
        "timezone":         "Europe/Paris",
        "wind_speed_unit":  "kmh",
        "start_date":       match_date,
        "end_date":         match_date,
    }
    try:
        resp = request_with_retry(FORECAST_URL, params=params, timeout=10)
        payload = resp.json()
        data = payload.get("daily", {})
        code = data.get("weather_code", [None])[0]
        return {
            "WeatherDesc": _weather_description(int(code)) if code is not None else "N/A",
            "TempMaxC":    data.get("temperature_2m_max", [None])[0],
            "PrecipMM":    data.get("precipitation_sum", [None])[0],
            "WindKmh":     data.get("wind_speed_10m_max", [None])[0],
            "HumidityPct": _humidity_at_16h(payload.get("hourly", {})),
        }
    except Exception as exc:  # noqa: BLE001
        print(f"  WARNING: weather fetch failed for {home_team} on {match_date}: {exc}")
        return _empty_weather()


def fetch_all_weather(
    fixtures_path: str = "data_files/upcoming_fixtures.csv",
    out_path: str = "data_files/raw/match_weather.csv",
) -> None:
    """Fetch forecast weather for all upcoming fixtures and write CSV."""
    fixtures_p = Path(fixtures_path)
    if not fixtures_p.exists():
        print(f"  ERROR: fixtures file not found: {fixtures_path}")
        return

    df = pd.read_csv(fixtures_path)
    if df.empty:
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(columns=OUTPUT_COLUMNS).to_csv(out_path, index=False)
        print(f"  No upcoming fixtures to fetch weather for. Cleared {out_path}")
        return

    date_col = next((c for c in ["Date", "MatchDate", "date"] if c in df.columns), None)
    home_col = next((c for c in ["HomeTeam", "home_team", "home"] if c in df.columns), None)
    if date_col is None or home_col is None:
        print("  ERROR: could not find Date/HomeTeam columns in fixtures.")
        return

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    fixture_dates = df[date_col].astype(str).str[:10]
    within_window = fixture_dates.map(_is_within_forecast_window)
    print(
        f"  Fetching weather for {within_window.sum()} of {len(df)} fixtures "
        f"within the {MAX_FORECAST_DAYS}-day forecast window..."
    )

    for _, row in df.iterrows():
        match_date = str(row[date_col])[:10]          # YYYY-MM-DD
        home_team  = normalize_team_name(str(row[home_col]))
        weather    = fetch_fixture_weather(home_team, match_date)
        rows.append({
            "Date":      match_date,
            "HomeTeam":  home_team,
            **weather,
        })
        if within_window.iloc[len(rows) - 1]:
            time.sleep(0.05)   # polite rate limiting (Open-Meteo allows 10k/day free)

    out_df = pd.DataFrame(rows, columns=OUTPUT_COLUMNS)
    out_df.to_csv(out_path, index=False)
    print(f"  Saved {len(out_df)} rows -> {out_path}")


if __name__ == "__main__":
    fetch_all_weather()
    print("Weather data fetch complete.")
