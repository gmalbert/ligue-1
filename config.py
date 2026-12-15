"""Static-site manifest configuration for the Ligue 1 consumer.

The React exporter only needs the league identity block (key, display_name,
theme).  Ligue 1 is not registered in ``pitch_oracle_core.BUILTIN_LEAGUES``,
so this repo hand-writes a small manifest config instead of deriving one from
the shared core.  Keep the attribute names aligned with the exporter's
``LEAGUE_CONFIG`` usage in ``scripts/export_static_site.py``.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ThemeConfig:
    """Visual fallbacks consumed by the React theme (CSS variables)."""

    primary: str = "#EF0000"        # Ligue 1 red (Streamlit night-theme accent)
    primary_dark: str = "#A50000"
    sidebar: str = "#fbf4f4"
    page: str = "#ffffff"
    border: str = "#ecdcdc"
    muted: str = "#6b7280"


@dataclass(frozen=True)
class Ligue1Manifest:
    key: str = "ligue-1"
    display_name: str = "Ligue 1"
    theme: ThemeConfig = ThemeConfig()


LEAGUE_CONFIG = Ligue1Manifest()