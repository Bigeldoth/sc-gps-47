"""Display choices survive refresh, disconnects and enumeration failures."""

import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PyQt6.QtWidgets import QApplication, QMessageBox
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest

import app_paths
from config_manager import ConfigManager
from ui import options


DISPLAYS = [
    {"id": "primary", "label": "Main display — 2560 × 1440 — Primary",
     "left": 0, "top": 0, "width": 2560, "height": 1440, "is_primary": True},
    {"id": "secondary", "label": "Second display — 2560 × 1600",
     "left": -2560, "top": 0, "width": 2560, "height": 1600, "is_primary": False},
]


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window_factory(app, tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    user = tmp_path / "user"
    bundle.mkdir()
    user.mkdir()
    monkeypatch.setattr(app_paths, "bundle_dir", lambda: bundle)
    monkeypatch.setattr(app_paths, "user_data_dir", lambda: user)
    monkeypatch.setattr(options, "list_capture_monitors", lambda: list(DISPLAYS))
    monkeypatch.setattr(options.OptionsWindow, "_start_gpu_availability_probe", lambda self: None)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    windows = []

    def create(monitor_id=""):
        config = ConfigManager()
        config.set_capture_monitor_id(monitor_id)
        assert config.save()
        hotkeys = SimpleNamespace(update_hotkey=lambda *args: None)
        window = options.OptionsWindow(config, hotkeys)
        windows.append(window)
        return window

    yield create

    for window in windows:
        window.close()
        window.deleteLater()
    app.processEvents()


def test_eye_only_reveals_typed_text_and_resets_on_tab_or_mode_change(window_factory, monkeypatch):
    def forbid_read():
        pytest.fail("The eye button must never read the Windows credential")

    monkeypatch.setattr(options.flight_credentials, "load_passphrase", forbid_read)
    window = window_factory()
    window.show()
    window.tabs.setCurrentIndex(1)
    window.navigation_mode.setCurrentIndex(window.navigation_mode.findData("beta"))
    field = window.game_passphrase
    field.setText("test-phrase")
    assert field.echoMode() == field.EchoMode.Password
    assert not field.toggle.icon().isNull()
    QTest.mouseClick(field.toggle, Qt.MouseButton.LeftButton)
    assert field.displayText() == "test-phrase"
    assert field.toggle.accessibleName() == "Hide passphrase"
    assert not field.toggle.icon().isNull()
    QTest.mouseClick(field.toggle, Qt.MouseButton.LeftButton)
    assert field.displayText() != field.text()
    field.toggle.click()
    window.tabs.setCurrentIndex(0)
    window.tabs.setCurrentIndex(1)
    assert field.echoMode() == field.EchoMode.Password
    field.toggle.click()
    window.navigation_mode.setCurrentIndex(0)
    window.navigation_mode.setCurrentIndex(1)
    assert field.echoMode() == field.EchoMode.Password
    assert field.text() == "test-phrase"


def test_failed_save_remasks_typed_secret(window_factory, monkeypatch):
    window = window_factory()
    window.navigation_mode.setCurrentIndex(1)
    field = window.game_passphrase
    field.setText("fixture")
    field.toggle.click()
    monkeypatch.setattr(options.flight_credentials, "save_passphrase", lambda value: False)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
    window._save_and_close()
    assert field.echoMode() == field.EchoMode.Password
    assert field.text() == "fixture"
    assert not ConfigManager().use_game_telemetry()


def test_saved_passphrase_is_reused_without_reading_or_filling_the_field(window_factory, monkeypatch):
    def forbid(*args):
        pytest.fail("A normal settings save must leave the vault alone")

    monkeypatch.setattr(options.flight_credentials, "load_passphrase", forbid)
    monkeypatch.setattr(options.flight_credentials, "save_passphrase", forbid)
    window = window_factory()
    window.navigation_mode.setCurrentIndex(1)
    window.set_game_status("saved", "connected")
    field = window.game_passphrase
    assert "Saved in Windows" in field.placeholderText()
    assert "connected" in window.game_status.text()
    assert not field.text() and not field.toggle.isEnabled()
    field.setText("temporary")
    field.toggle.click()
    field.clear()
    assert not field.toggle.isChecked() and not field.toggle.isEnabled()
    window.set_game_status("saved", "unauthenticated")
    assert "rejected" in window.game_status.text()
    assert "Saved in Windows" in field.placeholderText()
    window.set_game_status("saved", "connected")
    changed = []
    window.options_saved.connect(changed.append)
    window.arrow_enabled_check.setChecked(True)
    window._save_and_close()
    assert changed == [False]
    assert ConfigManager().get_arrow_enabled()


@pytest.mark.parametrize("typed,changed", [("same", False), ("replacement", True)])
def test_only_new_passphrase_requests_reconnect(window_factory, monkeypatch, typed, changed):
    monkeypatch.setattr(options.flight_credentials, "load_passphrase", lambda: "same")
    writes, signals = [], []
    monkeypatch.setattr(options.flight_credentials, "save_passphrase", lambda v: writes.append(v) or True)
    window = window_factory()
    window.navigation_mode.setCurrentIndex(1)
    window.set_game_status("saved", "connected")
    window.options_saved.connect(signals.append)
    window.game_passphrase.setText(typed)
    window._save_and_close()
    assert writes == ([typed] if changed else [])
    assert signals == [changed]
    assert not window.game_passphrase.text()


def test_oversized_paste_cannot_replace_the_saved_passphrase(window_factory, monkeypatch):
    monkeypatch.setattr(options.flight_credentials, "save_passphrase", lambda _: pytest.fail("vault write"))
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    window = window_factory()
    window.navigation_mode.setCurrentIndex(1)
    window.set_game_status("saved", "connected")
    window.game_passphrase.setText("a" * 160)
    window._save_and_close()
    assert len(warnings) == 1 and "128" in warnings[0]
    assert not ConfigManager().use_game_telemetry()


def test_vault_exception_cannot_expose_user_input(window_factory, monkeypatch, caplog):
    def fail(value):
        raise RuntimeError(value)

    errors = []
    monkeypatch.setattr(options.flight_credentials, "save_passphrase", fail)
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args[2]))
    window = window_factory()
    window.navigation_mode.setCurrentIndex(1)
    window.game_passphrase.setText("sensitive-placeholder")
    window._save_and_close()
    assert errors and "sensitive-placeholder" not in errors[0]
    assert "sensitive-placeholder" not in caplog.text


def test_beta_mode_persists_without_storing_the_passphrase(window_factory, monkeypatch, tmp_path):
    window = window_factory()
    assert window.navigation_mode.currentData() == "live"
    saved = []
    monkeypatch.setattr(options.flight_credentials, "save_passphrase", lambda key: saved.append(key) or True)
    window.navigation_mode.setCurrentIndex(window.navigation_mode.findData("beta"))
    assert not window.game_settings.isHidden()
    window.game_passphrase.setText("test-token-for-local-fixture")
    window._save_and_close()
    assert saved == ["test-token-for-local-fixture"]
    assert not window.game_passphrase.text()
    assert ConfigManager().use_game_telemetry()
    assert saved[0] not in (tmp_path / "user/config.ini").read_text(encoding="utf-8")
    reopened = window_factory()
    assert reopened.navigation_mode.currentData() == "beta"
    assert not reopened.game_passphrase.text()
    reopened.navigation_mode.setCurrentIndex(0)
    reopened._save_and_close()
    assert not ConfigManager().use_game_telemetry()


def test_manual_display_choice_is_available_with_debug_disabled_and_persists(window_factory):
    window = window_factory()
    combo = window.capture_monitor_combo
    assert combo.currentData() == ""
    assert combo.itemText(0) == "Primary display (default)"
    assert combo.isEnabled()
    assert not window.show_capture_region_check.isChecked()

    combo.setCurrentIndex(combo.findData("secondary"))
    window._save_and_close()

    config = ConfigManager()
    assert config.get_capture_monitor_id() == "secondary"
    assert config.get_show_capture_region() is False


def test_refresh_keeps_unsaved_choice_when_display_order_changes(window_factory, monkeypatch):
    window = window_factory("primary")
    combo = window.capture_monitor_combo
    combo.setCurrentIndex(combo.findData("secondary"))
    monkeypatch.setattr(options, "list_capture_monitors", lambda: list(reversed(DISPLAYS)))

    window.refresh_displays_button.click()

    assert combo.currentData() == "secondary"
    assert ConfigManager().get_capture_monitor_id() == "primary"


def test_missing_saved_display_is_visible_and_stays_selected_on_save(window_factory):
    window = window_factory("disconnected")
    assert window.capture_monitor_combo.currentData() == "disconnected"
    assert "Unavailable" in window.capture_monitor_combo.currentText()
    assert "unavailable" in window.capture_monitor_status.text()

    window._save_and_close()

    assert ConfigManager().get_capture_monitor_id() == "disconnected"


def test_selecting_connected_display_clears_unavailable_status(window_factory):
    window = window_factory("disconnected")
    combo = window.capture_monitor_combo

    combo.setCurrentIndex(combo.findData("secondary"))

    assert window.capture_monitor_status.text() == ""
    combo.setCurrentIndex(combo.findData("disconnected"))
    assert "unavailable" in window.capture_monitor_status.text()


def test_disconnect_and_reconnect_keep_the_pending_display_choice(window_factory, monkeypatch):
    window = window_factory()
    combo = window.capture_monitor_combo
    combo.setCurrentIndex(combo.findData("secondary"))
    monkeypatch.setattr(options, "list_capture_monitors", lambda: DISPLAYS[:1])

    window.refresh_displays_button.click()

    assert combo.currentData() == "secondary"
    assert "Unavailable" in combo.currentText()
    monkeypatch.setattr(options, "list_capture_monitors", lambda: list(DISPLAYS))

    window.refresh_displays_button.click()

    assert combo.currentData() == "secondary"
    assert combo.currentText() == DISPLAYS[1]["label"]
    assert window.capture_monitor_status.text() == ""


def test_refresh_failure_preserves_pending_choice_and_shows_status(window_factory, monkeypatch):
    window = window_factory()
    combo = window.capture_monitor_combo
    combo.setCurrentIndex(combo.findData("secondary"))

    def fail():
        raise OSError("Display enumeration failed")

    monkeypatch.setattr(options, "list_capture_monitors", fail)
    window.refresh_displays_button.click()

    assert combo.currentData() == "secondary"
    assert combo.currentText() == DISPLAYS[1]["label"]
    assert "Could not refresh displays" in window.capture_monitor_status.text()


def test_initial_enumeration_failure_preserves_saved_display(window_factory, monkeypatch):
    def fail():
        raise OSError("Display enumeration failed")

    monkeypatch.setattr(options, "list_capture_monitors", fail)

    window = window_factory("disconnected")

    assert window.capture_monitor_combo.currentData() == "disconnected"
    assert "Unavailable" in window.capture_monitor_combo.currentText()
    assert "Could not refresh displays" in window.capture_monitor_status.text()
