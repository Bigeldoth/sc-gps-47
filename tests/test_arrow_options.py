"""Optional Beta guidance controls, isolated from the user's profile and vault."""
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from PyQt6.QtWidgets import QApplication, QMessageBox

import app_paths
from config_manager import ConfigManager
from ui import options


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(app_paths, "bundle_dir", lambda: tmp_path)
    monkeypatch.setattr(app_paths, "user_data_dir", lambda: tmp_path)
    (tmp_path / "config.ini").write_text("[Navigation]\narrival_radius_m = 50\n", encoding="utf-8")
    return ConfigManager()


@pytest.fixture
def dialog(cfg, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(options, "list_capture_monitors", lambda: [])
    monkeypatch.setattr(options.OptionsWindow, "_start_gpu_availability_probe", lambda self: None)
    monkeypatch.setattr(options.flight_credentials, "load_passphrase", lambda: "fixture")
    monkeypatch.setattr(options.flight_credentials, "save_passphrase", lambda _: pytest.fail("unexpected write"))
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: pytest.fail(str(args[2])))
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: pytest.fail(str(args[2])))
    window = options.OptionsWindow(cfg, Mock())
    window.tabs.setCurrentIndex(1)
    window.show()
    app.processEvents()
    yield window
    window.close()
    window.deleteLater()
    app.processEvents()


def test_arrow_config_migration_and_drag_persistence(cfg):
    assert not cfg.get_arrow_enabled()
    assert not cfg.get_arrow_locked()
    assert cfg.get_arrow_scale() == 85
    assert cfg.get_arrow_position() == (None, None)
    assert cfg.set_arrow_position(-1200, 0)
    assert ConfigManager().get_arrow_position() == (-1200, 0)
    assert ConfigManager().get_arrival_radius_m() == 50
    cfg.config["Navigation"].update(arrow_x="invalid", arrow_scale="500", arrow_enabled="bad")
    assert cfg.get_arrow_position() == (None, None)
    assert cfg.get_arrow_scale() == 200
    assert not cfg.get_arrow_enabled()
    cfg.config["Navigation"].update(arrow_scale="bad", arrow_locked="bad")
    assert cfg.get_arrow_scale() == 85
    assert not cfg.get_arrow_locked()
    cfg.config["Navigation"]["arrow_x"] = str(2**31)
    assert cfg.get_arrow_position() == (None, None)


def test_beta_arrow_is_opt_in_and_saves_without_overwriting_a_drag(dialog, cfg):
    assert not dialog.arrow_enabled_check.isVisible()
    dialog.navigation_mode.setCurrentIndex(dialog.navigation_mode.findData("beta"))
    assert dialog.arrow_enabled_check.isVisible()
    assert not dialog.arrow_enabled_check.isChecked()
    assert not dialog.arrow_locked_check.isEnabled()
    assert not dialog.arrow_scale_spin.isEnabled()
    assert not dialog.arrow_recenter_button.isEnabled()
    dialog.arrow_enabled_check.click()
    dialog.arrow_locked_check.click()
    dialog.arrow_scale_spin.setValue(115)
    cfg.set_arrow_position(0, -235)
    dialog._save_and_close()
    saved = ConfigManager()
    assert saved.use_game_telemetry() and saved.get_arrow_enabled()
    assert saved.get_arrow_locked()
    assert saved.get_arrow_scale() == 115
    assert saved.get_arrow_position() == (0, -235)


def test_recenter_is_staged_until_saved(dialog, cfg):
    cfg.set_arrow_position(-44, 100)
    dialog.navigation_mode.setCurrentIndex(dialog.navigation_mode.findData("beta"))
    dialog.arrow_enabled_check.click()
    dialog.arrow_recenter_button.click()
    assert cfg.get_arrow_position() == (-44, 100)
    assert ConfigManager().get_arrow_position() == (-44, 100)
    dialog._save_and_close()
    assert ConfigManager().get_arrow_position() == (None, None)
