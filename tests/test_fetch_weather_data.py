"""Regression tests for the Open-Meteo forecast integration."""
from datetime import date, datetime, timedelta
from unittest.mock import Mock, patch

import fetch_weather_data as weather


def test_forecast_window_is_limited_to_the_supported_16_days() -> None:
    today = date(2026, 7, 13)

    assert weather._is_within_forecast_window("2026-07-13", today)
    assert weather._is_within_forecast_window("2026-07-28", today)
    assert not weather._is_within_forecast_window("2026-07-29", today)
    assert not weather._is_within_forecast_window("not-a-date", today)


def test_out_of_range_fixture_does_not_call_open_meteo() -> None:
    today = datetime.now(weather.FORECAST_TIMEZONE).date()
    match_date = (today + timedelta(days=weather.MAX_FORECAST_DAYS)).isoformat()

    with patch("fetch_weather_data.request_with_retry") as request:
        result = weather.fetch_fixture_weather("Paris SG", match_date)

    request.assert_not_called()
    assert result == weather._empty_weather()


def test_weather_request_uses_current_open_meteo_daily_variable_names() -> None:
    response = Mock()
    response.json.return_value = {
        "daily": {
            "weather_code": [61],
            "temperature_2m_max": [23.4],
            "precipitation_sum": [1.8],
            "wind_speed_10m_max": [17.2],
        }
    }

    match_date = datetime.now(weather.FORECAST_TIMEZONE).date().isoformat()
    with patch("fetch_weather_data.request_with_retry", return_value=response) as request:
        result = weather.fetch_fixture_weather("Paris SG", match_date)

    assert request.call_args.kwargs["params"]["daily"] == weather.DAILY_PARAMS
    assert request.call_args.kwargs["params"]["hourly"] == weather.HOURLY_PARAMS
    assert result == {
        "WeatherDesc": "Rainy",
        "TempMaxC": 23.4,
        "PrecipMM": 1.8,
        "WindKmh": 17.2,
        "HumidityPct": None,
    }


def test_humidity_prefers_the_16h_hourly_sample() -> None:
    hourly = {
        "time": ["2026-12-20T00:00", "2026-12-20T12:00", "2026-12-20T16:00", "2026-12-20T23:00"],
        "relative_humidity_2m": [90.0, 62.5, 58.2, 88.8],
    }

    assert weather._humidity_at_16h(hourly) == 58.2
    # Missing hourly series falls back to the day's mean.
    assert weather._humidity_at_16h({"relative_humidity_2m": [60.0, 80.0]}) == 70.0
    assert weather._humidity_at_16h({}) is None


def test_promoted_clubs_have_stadium_coordinates() -> None:
    # Le Mans and Paris FC joined in 2026-27; weather lookups must not
    # silently return the unavailable placeholder for their fixtures.
    assert "Le Mans" in weather.STADIUM_COORDS
    assert "Paris FC" in weather.STADIUM_COORDS
