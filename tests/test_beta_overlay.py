"""Exercise the actual overlay with synthetic telemetry and OCR, off screen."""
import json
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
from telemetry import TelemetryRecorder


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


def test_saving_beta_survives_credential_startup_failure(overlay, monkeypatch, caplog):
    overlay.config_manager.config.set("Navigation", "mode", "beta")
    monkeypatch.setattr(main, "load_passphrase", Mock(side_effect=ModuleNotFoundError("sensitive-placeholder")))
    overlay._on_options_saved()
    overlay._flight.stop.assert_called()
    assert overlay.flight_label.text().startswith("OCR")
    overlay._on_worker_result(fix(time.monotonic()))
    assert overlay.current_data["x"] == 0
    assert "sensitive-placeholder" not in caplog.text


@pytest.fixture
def records(overlay, tmp_path):
    log = tmp_path / "flight.jsonl"
    overlay._telemetry = TelemetryRecorder(log)
    yield lambda: [json.loads(row) for row in log.read_text(encoding="utf-8").splitlines()]
    overlay._telemetry.close()


@pytest.mark.parametrize("status", ["connected", "connecting", "stale", "unavailable"])
def test_arrow_save_keeps_existing_stream_and_timer(overlay, monkeypatch, status):
    pilot(overlay, time.monotonic() - .4)
    overlay._flight.snapshot.return_value = TelemetrySnapshot(status, (), 2)
    overlay._flight.reset_mock()
    timer_id = overlay._flight_timer.timerId()
    overlay.config_manager.config.set("Navigation", "arrow_enabled", "True")
    read = Mock(return_value="replacement")
    monkeypatch.setattr(main, "load_passphrase", read)
    overlay._on_options_saved()
    assert overlay._guidance_arrow is not None
    assert overlay._flight_timer.timerId() == timer_id
    read.assert_not_called()
    overlay._flight.start.assert_not_called()
    overlay._flight.stop.assert_not_called()
    overlay._on_options_saved(passphrase_changed=True)
    overlay._flight.start.assert_called_once_with("replacement")


@pytest.mark.parametrize("value,expected", [("", "Enter passphrase"), (None, "Windows credential unavailable")])
def test_local_credential_problem_is_not_a_game_rejection(overlay, monkeypatch, value, expected):
    overlay.config_manager.config.set("Navigation", "mode", "beta")
    monkeypatch.setattr(main, "load_passphrase", lambda: value)
    overlay._on_options_saved()
    overlay._flight.start.assert_not_called()
    assert expected in overlay.flight_label.text()
    monkeypatch.setattr(main, "load_passphrase", lambda: "fixture")
    overlay._on_options_saved()
    overlay._flight.start.assert_called_once_with("fixture")
    overlay._flight.snapshot.return_value = TelemetrySnapshot("unauthenticated", (), 2)
    overlay._refresh_flight()
    assert "rejected" in overlay.flight_label.text()
    overlay._on_options_saved()
    assert overlay._flight.start.call_count == 2


def test_log_pairs_raw_instruments_with_capture_not_latest_frame(overlay, records):
    t = time.monotonic() - .4
    pilot(overlay, t)
    samples = (FlightSample(t - .05, 0, 0, True), FlightSample(t + .017, 87.125, 359.25, True),
               FlightSample(t + .35, 185., 15., True))
    overlay._flight.snapshot.return_value = TelemetrySnapshot("connected", samples, 2)
    overlay._on_worker_result(fix(t))
    row, = records()
    assert row["mode"] == "beta" and row["telemetry_epoch"] == 2
    assert row["t_telemetry"] == samples[1].t
    assert row["telemetry_offset_ms"] == pytest.approx(17.)
    assert row["hdg_deg"] == 359.25
    assert row["brg_deg"] == pytest.approx(90)
    assert row["heading_correction_deg"] == pytest.approx(90.75)
    assert row["ship_speed_m_s"] == 87.125
    assert row["speed_km_s"] == 0  # First OCR fix only seeds the tracker.
    assert "fixture" not in json.dumps(row)


def test_logged_rejection_and_dropout_keep_zero_readings_without_old_bearing(overlay, records):
    t = time.monotonic() - .4
    pilot(overlay, t, heading=0, speed=0)
    overlay._on_worker_result(fix(t))
    overlay._on_worker_result(fix(t + .2, .15))
    overlay._on_worker_result(fix(t + .3, None))
    overlay._on_worker_result(fix(t + .4, .001))
    first, rejected, missing, recovered = records()
    assert first["brg_deg"] == 90 and first["travel_limit_m"] is None
    assert rejected["reason"] == "telemetry_speed"
    assert rejected["ocr_displacement_m"] == pytest.approx(150)
    assert rejected["travel_limit_m"] == pytest.approx(3)
    assert missing["status"] == "no_read"
    for row in (rejected, missing):
        assert row["hdg_deg"] == row["ship_speed_m_s"] == 0
        assert row["brg_deg"] is row["heading_correction_deg"] is None
    assert recovered["fix_interval_s"] == pytest.approx(.4)
    assert recovered["ocr_displacement_m"] == pytest.approx(1)
    assert recovered["brg_deg"] is not None


def test_log_never_substitutes_old_instruments_or_live_speed(overlay, records):
    t = time.monotonic() - .8
    overlay._on_worker_result(fix(t))
    pilot(overlay, t + .1)
    overlay._on_worker_result(fix(t + .7))
    overlay._flight.snapshot.return_value = TelemetrySnapshot("stale", (), 3)
    overlay._on_worker_result(dict(error="test", t_capture=t + .8))
    rows = records()
    assert [r["telemetry_status"] for r in rows] == ["off", "connected", "stale"]
    for row in rows:
        for field in ("t_telemetry", "telemetry_offset_ms", "ship_speed_m_s", "hdg_deg",
                      "brg_deg", "heading_correction_deg"):
            assert row[field] is None


def test_space_target_logs_instruments_without_surface_bearing(overlay, records):
    t = time.monotonic() - .4
    pilot(overlay, t)
    overlay.nav.set_target(-5, 500, 0, "Test", "Daymar", "space")
    overlay._on_worker_result(fix(t))
    row, = records()
    assert row["hdg_deg"] == 45 and row["ship_speed_m_s"] == 0
    assert row["brg_deg"] is row["heading_correction_deg"] is None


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


def test_nyx_coordinate_digit_insertion_is_rejected_across_hud_spelling_changes(overlay, records):
    t = time.monotonic() - .4
    pilot(overlay, t)
    overlay.nav.set_target(332, -948, 36, "Test", "nyx1", "surface")
    for offset, x, zone in [(0, 331.1746, "7one:nvxi"), (.2, 3312.1746, "Zone:_nvxil"),
                            (.4, 331.1746, "Zone:nyx1")]:
        overlay._on_worker_result(dict(x=x, y=-947.9768, z=35.537, ooc=zone, t_capture=t + offset))
    first, rejected, recovered = records()
    assert first["brg_deg"] is not None
    assert rejected["reason"] == "telemetry_speed"
    assert recovered["brg_deg"] == pytest.approx(first["brg_deg"])
    assert overlay.current_data["x"] == 331.1746


def test_kalman_rejection_cannot_publish_or_cache_bad_fix(overlay, monkeypatch):
    t = time.monotonic() - .4
    pilot(overlay, t)
    overlay._on_worker_result(fix(t))
    monkeypatch.setattr(overlay._velocity_tracker, "add_sample", lambda *args: False)
    overlay._on_worker_result(fix(t + .2, .005))
    assert overlay._last_raw_fix[0] == overlay._last_coord_ts == t
    assert len(overlay._pos_buffer) == 1


def test_zone_change_requires_two_consistent_positions_and_resets_history(overlay, records):
    t = time.monotonic() - .4
    pilot(overlay, t)
    overlay._on_worker_result(fix(t))
    for offset, x in [(.1, 2000), (.2, 100), (.3, 100.001)]:
        overlay._on_worker_result(dict(fix(t + offset, x), ooc="NewMoon"))
        if offset < .3:
            assert overlay.current_data["ooc"] == "Daymar"
            assert overlay._last_raw_fix[0] == t
    first, bad, candidate, confirmed = records()
    assert bad["zone_pending"] and candidate["zone_pending"]
    assert confirmed["status"] == "ok" and not confirmed["zone_pending"]
    assert confirmed["filtered_x"] == pytest.approx(100.001)
    assert confirmed["brg_deg"] is None
    assert len(overlay._pos_buffer) == 1


def test_spurious_zone_and_metres_do_not_move_nyx_fix(overlay, records):
    t = time.monotonic() - .4
    pilot(overlay, t)
    overlay.nav.set_target(331.1774, -947.976, 35.5365, "Test", "nyx1", "surface")
    for i, (zone, x) in enumerate([("7Zone:nyxl", 331.142), ("Zone:_nvs.2", 332.162),
                                   (".    7Zone:nyxl", 331.142), ("Zone:nvxi", 331.147),
                                   ("7Zone:nyxl", 331.142)]):
        overlay._on_worker_result(dict(x=x, y=-948.0147, z=35.476, ooc=zone, t_capture=t+i*.1))
    first, jump, same, extra, recovered = records()
    assert jump["reason"] == extra["reason"] == "telemetry_speed"
    assert jump["zone_pending"] and not extra["zone_pending"]
    assert extra["ocr_displacement_m"] == pytest.approx(5.)
    assert all(r["brg_deg"] == first["brg_deg"] for r in (same, recovered))
    assert overlay._pending_zone is None


def test_surface_go_shows_waiting_dial_before_first_fix(overlay, records, caplog):
    overlay.nav.clear_target()
    overlay.config_manager.config.set("Navigation", "arrow_enabled", "True")
    t = time.monotonic() - .4
    pilot(overlay, t)
    arrow = overlay._guidance_arrow
    assert arrow.isHidden()
    poi = dict(x=-5., y=500., z=0., name="Surface", ooc="Daymar", kind="surface")
    with caplog.at_level("INFO"):
        overlay._on_goto_requested(poi)
        assert arrow.isVisible() and arrow._waiting and arrow._angle is None
        assert "WAIT GPS" in overlay.flight_label.text()
        overlay._refresh_flight()
        assert caplog.text.count("Guidance dial: WAIT") == 1
        overlay._on_worker_result(fix(t, None))
        assert records()[-1]["heading_correction_deg"] is None
        overlay._on_worker_result(fix(t + .1))
        assert arrow.isVisible() and arrow._angle == pytest.approx(45)
        assert not arrow._waiting and not arrow._signal_lost
        # Lose the stream before the next timer tick. The fix still counts.
        overlay._flight.snapshot.return_value = TelemetrySnapshot("stale", (), 3)
        overlay._refresh_flight()
        assert arrow.isVisible() and arrow._signal_lost and arrow._angle == pytest.approx(45)
        assert "Guidance dial: active" in caplog.text and "Guidance dial: LOST" in caplog.text
        overlay._on_goto_requested(dict(poi, kind="space"))
        assert arrow.isHidden() and overlay._last_arrow_turn is None


@pytest.mark.parametrize("reason", ["GPS", "HDG", "ALT", "ZONE", "SYNC", None])
def test_go_uses_only_a_current_paired_fix(overlay, monkeypatch, reason):
    overlay.nav.clear_target()
    overlay.config_manager.config.set("Navigation", "arrow_enabled", "True")
    t = time.monotonic() - .4
    pilot(overlay, t)
    sample = FlightSample(t + (.3 if reason == "SYNC" else 0), 0.,
                          None if reason == "HDG" else 45., reason != "ALT")
    overlay._flight.snapshot.return_value = TelemetrySnapshot("connected", (sample,), 2)
    overlay._on_worker_result(fix(t))
    if reason == "GPS":
        monkeypatch.setattr(overlay, "_coord_age_s", lambda: 5.)
    zone = "Other" if reason == "ZONE" else "Daymar"
    overlay._on_goto_requested(dict(x=-5., y=500., z=0., name="Test", ooc=zone, kind="surface"))
    arrow = overlay._guidance_arrow
    assert arrow.isVisible()
    if reason:
        assert arrow._waiting and arrow._angle is None
        assert f"WAIT {reason}" in overlay.flight_label.text()
    else:
        assert not arrow._waiting and arrow._angle == pytest.approx(45)
        assert "BRG 090" in overlay.flight_label.text()


def test_arrow_follows_latest_hdg_without_waiting_for_ocr(overlay, monkeypatch):
    t = time.monotonic() - .4
    assert overlay._guidance_arrow is None
    overlay.config_manager.config.set("Navigation", "arrow_enabled", "True")
    pilot(overlay, t)
    arrow = overlay._guidance_arrow
    assert arrow.isVisible() and arrow._waiting
    overlay._on_worker_result(fix(t))
    overlay._refresh_flight()
    assert arrow.isVisible() and arrow._angle == pytest.approx(45)
    arrow.position_changed.emit(90, 75)
    assert overlay.config_manager.get_arrow_position() == (90, 75)
    first = overlay._bearing.timestamp
    for hdg in (359, 0, 90, 120):
        current = FlightSample(t + .4, 0., hdg, True)
        overlay._flight.snapshot.return_value = TelemetrySnapshot("connected", (current,), 2)
        overlay._refresh_flight()
        assert arrow._angle == pytest.approx((90 - hdg + 180) % 360 - 180)
        assert f"HDG {hdg:03d}°" in overlay.flight_label.text()
        assert overlay._bearing.timestamp == first
    overlay.is_visible = False
    overlay._refresh_flight()
    assert arrow.isHidden()
    overlay.is_visible = True
    overlay._refresh_flight()
    assert arrow.isVisible()
    overlay._on_worker_result(fix(t + .1, None))
    overlay._refresh_flight()
    assert arrow.isVisible()  # A single missing frame at rest.
    monkeypatch.setattr(overlay, "_coord_age_s", lambda: 1.4)
    overlay._refresh_flight()
    assert arrow.isVisible() and arrow._signal_lost
    assert arrow._angle == pytest.approx(-30)
    assert "BRG" not in overlay.flight_label.text()
    # HDG is still live but the old direction must stay frozen until a new fix.
    current = FlightSample(t + .5, 0., 250, True)
    overlay._flight.snapshot.return_value = TelemetrySnapshot("connected", (current,), 2)
    overlay._refresh_flight()
    assert "HDG 250" in overlay.flight_label.text() and arrow._angle == pytest.approx(-30)
    overlay._flight.snapshot.return_value = TelemetrySnapshot("stale", (), 3)
    overlay._refresh_flight()
    assert arrow.isVisible() and arrow._signal_lost
    assert arrow._angle == pytest.approx(-30)
    overlay.config_manager.config.set("Navigation", "mode", "live")
    overlay._apply_flight_mode()
    assert overlay._guidance_arrow is None
    assert overlay._last_arrow_turn is None


def test_arrow_holds_through_missing_instruments_and_recovers_on_a_new_fix(overlay, records):
    t = time.monotonic() - .4
    overlay.config_manager.config.set("Navigation", "arrow_enabled", "True")
    pilot(overlay, t, heading=90.)
    arrow = overlay._guidance_arrow
    overlay._on_worker_result(fix(t))
    overlay._refresh_flight()
    assert arrow._angle == pytest.approx(0) and not arrow._signal_lost
    overlay._flight.snapshot.return_value = TelemetrySnapshot("unavailable", (), 3)
    # Position scans can continue after a disconnect. A stream epoch change
    # must clear the filter but preserve the amber display.
    overlay._on_worker_result(fix(t + .1))
    overlay._refresh_flight()
    assert arrow.isVisible() and arrow._signal_lost and arrow._angle == pytest.approx(0)
    assert overlay._bearing.value is None
    assert records()[-1]["heading_correction_deg"] is None
    overlay.is_visible = False
    overlay._refresh_flight()
    assert arrow.isHidden()
    overlay.is_visible = True
    overlay._flight.snapshot.return_value = TelemetrySnapshot(
        "connected", (FlightSample(t + .3, 0., 125., True),), 4)
    overlay._refresh_flight()
    assert arrow.isVisible() and arrow._signal_lost and arrow._angle == pytest.approx(0)
    overlay._on_worker_result(fix(t + .3))
    overlay._refresh_flight()
    assert arrow.isVisible() and not arrow._signal_lost and arrow._angle == pytest.approx(-35)
    assert records()[-1]["heading_correction_deg"] == pytest.approx(-35)


@pytest.mark.parametrize("event", ["arrival", "retarget", "reset", "zone", "disabled"])
def test_held_arrow_is_cleared_on_navigation_end(overlay, event):
    t = time.monotonic() - .4
    overlay.config_manager.config.set("Navigation", "arrow_enabled", "True")
    pilot(overlay, t)
    arrow = overlay._guidance_arrow
    overlay._on_worker_result(fix(t))
    overlay._refresh_flight()
    overlay._flight.snapshot.return_value = TelemetrySnapshot("stale", (), 3)
    overlay._refresh_flight()
    assert arrow.isVisible() and arrow._signal_lost
    if event == "arrival":
        overlay._arrival_radius_m = 6000
        overlay._on_worker_result(fix(t + .1))
    elif event == "retarget":
        overlay._on_goto_requested(dict(x=-1., y=500., z=0., name="New POI", ooc="Daymar", kind="surface"))
    elif event == "reset":
        overlay.tray_icon = Mock()
        overlay.reset_velocity_tracker()
    elif event == "zone":
        for i in (1, 2):
            overlay._on_worker_result(dict(fix(t + .1 * i), ooc="Other"))
    else:
        overlay.config_manager.config.set("Navigation", "arrow_enabled", "False")
        overlay._configure_guidance_arrow()
    overlay._refresh_flight()
    if event in ("retarget", "zone"):
        assert arrow.isVisible() and arrow._waiting and arrow._angle is None
    else:
        assert not arrow.isVisible()
    assert overlay._last_arrow_turn is None
