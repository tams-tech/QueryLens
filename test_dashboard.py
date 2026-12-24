"""Smoke test to ensure the Streamlit dashboard runs as a top-level script."""

from pathlib import Path

from streamlit.testing.v1 import AppTest


def test_dashboard_loads_without_exceptions():
    dashboard = Path(__file__).resolve().parents[1] / "querylens" / "dashboard.py"
    at = AppTest.from_file(str(dashboard), default_timeout=60).run()
    assert not at.exception
    assert not at.error
    assert len(at.tabs) == 5
