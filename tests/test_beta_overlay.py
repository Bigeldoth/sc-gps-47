"""Exercise the actual overlay with synthetic telemetry and OCR, off screen."""
import os
from pathlib import Path
import sys
import time
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from PyQt6.QtWidgets import QApplication

import app_paths
import main
from sc_telemetry import FlightSample, TelemetrySnapshot


@pytest.fixture
def overlay(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(app_paths, "user_data_dir", lambda: tmp_path)
    monkeypatch.setattr(main, "user_data_dir", lambda: tmp_path)
    monkeypatch.setattr(main, "HotkeyListener", Mock())
    monkeypatch.setattr(main, "TelemetryClient", Mock())
    monkeypatch.setattr(main, "load_passphrase", lambda: "fixture")
    for method in ("_setup_worker_thread", "setup_tray_icon", "_check_incomplete_update"):
        monkeypatch.setattr(main.GPSOverlay, method, lambda self: None)
    main.TelemetryClient.return_value.snapshot.return_value = TelemetrySnapshot()
    view = main.GPSOverlay()
    view.timer.stop()
    view.nav.set_target(-5, 500, 0, "Test", "Daymar", "surface")
    yield view
    view._flight_timer.stop()
    view._color_refresh_timer.stop()
    view._stay_on_top_timer.stop()
    view.deleteLater()
    app.processEvents()


def fix(t, x=0):
    return dict(x=x, y=500., z=0., ooc="Daymar", t_capture=t)


def pilot(view, start, heading=45., speed=0.):
    view.config_manager.config.set("Navigation", "mode", "beta")
    samples = tuple(FlightSample(start + i * .1, speed, heading, True) for i in range(5))
    view._flight.snapshot.return_value = TelemetrySnapshot("connected", samples, 2)
    view._apply_flight_mode()


def test_heading_changes_at_rest_and_falls_back_to_live(overlay):
    assert overlay.flight_label.isHidden()
    overlay._flight.start.assert_not_called()
    t = time.monotonic() - .4
    pilot(overlay, t)
    overlay._flight.start.assert_called_once_with("fixture")
    overlay._on_worker_result(fix(t))
    overlay._refresh_flight()
    assert overlay._live_label.text() == "FRESH"
    assert "HDG 045°" in overlay.flight_label.text()
    assert "BRG 090° →45°" in overlay.flight_label.text()
    sample = FlightSample(t + .4, 0, 120, True)
    overlay._flight.snapshot.return_value = TelemetrySnapshot("connected", (sample,), 2)
    overlay._refresh_flight()
    assert "BRG 090° ←30°" in overlay.flight_label.text()
    overlay._flight.snapshot.return_value = TelemetrySnapshot("stale", (), 3)
    overlay._refresh_flight()
    assert overlay.flight_label.text().startswith("OCR")
    assert not overlay._has_compass_correction
    overlay.config_manager.config.set("Navigation", "mode", "live")
    overlay._on_options_saved()
    assert overlay.flight_label.isHidden()
    assert not overlay._flight_timer.isActive()
    overlay._flight.stop.assert_called()


def test_speed_rejection_does_not_contaminate_next_fix(overlay):
    t = time.monotonic() - .4
    pilot(overlay, t)
    shared = []
    overlay.poi_data_updated.connect(shared.append)
    overlay._on_worker_result(fix(t))
    overlay._on_worker_result(fix(t + .2, .15))
    assert len(shared) == 1
    assert overlay.current_data["x"] == 0
    assert overlay._last_raw_fix[0] == t
    assert len(overlay._pos_buffer) == 1
    overlay._on_worker_result(fix(t + .4, .001))
    assert len(shared) == 2
    assert overlay._last_raw_fix[0] == t + .4


def test_same_displacement_is_allowed_at_speed(overlay):
    t = time.monotonic() - .4
    pilot(overlay, t, speed=800.)
    overlay._on_worker_result(fix(t))
    overlay._on_worker_result(fix(t + .2, .15))
    assert overlay.current_data["x"] == .15


def test_kalman_rejection_cannot_publish_or_cache_bad_fix(overlay, monkeypatch):
    t = time.monotonic() - .4
    pilot(overlay, t)
    overlay._on_worker_result(fix(t))
    monkeypatch.setattr(overlay._velocity_tracker, "add_sample", lambda *args: False)
    overlay._on_worker_result(fix(t + .2, .005))
    assert overlay._last_raw_fix[0] == overlay._last_coord_ts == t
    assert len(overlay._pos_buffer) == 1
