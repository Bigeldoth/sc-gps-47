"""Upgrade old OCR profiles and edit Tesseract without touching a real installation."""
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from PyQt6.QtWidgets import QApplication, QMessageBox

import app_paths
import config_manager
from config_manager import ConfigManager
import ocr
from ui import options


@pytest.fixture
def profile(tmp_path, monkeypatch):
    monkeypatch.setattr(app_paths, "bundle_dir", lambda: tmp_path)
    monkeypatch.setattr(app_paths, "user_data_dir", lambda: tmp_path)
    return tmp_path / "config.ini"


def test_legacy_text_settings_removed_without_resetting_ocr_or_navigation(profile, monkeypatch):
    profile.write_text(r"""[OCR]
engine = paddle
text_engine = paddle
paddle_device = gpu
paddle_lang = en
paddle_model_dir = D:\legacy
paddle_min_confidence = 0.6
tesseract_path = %LOCALAPPDATA%\Tools\tesseract.exe
tesseract_lang = eng
tesseract_tessdata_dir = D:\Custom data
pipeline_mode = hybrid
glyph_engine = onnx
onnx_model_path = personal.onnx
onnx_classes_path = labels.json
onnx_confidence_threshold = 0.91
scan_interval_ms = 350
[Navigation]
mode = beta
arrow_enabled = True
arrival_radius_m = 50
[Debug]
save_glyph_crops = True
record_telemetry = True
[Custom]
engine = test
""", encoding="utf-8-sig")
    cfg = ConfigManager()
    assert cfg.get_tesseract_path() == r"%LOCALAPPDATA%\Tools\tesseract.exe"
    assert cfg.get_tesseract_tessdata_dir() == r"D:\Custom data"
    assert cfg.get_glyph_engine() == "onnx"
    assert cfg.get_onnx_model_path() == "personal.onnx"
    assert cfg.get_onnx_classes_path() == "labels.json"
    assert cfg.get_onnx_confidence_threshold() == pytest.approx(0.91)
    assert cfg.get_scan_interval() == 350
    assert cfg.get_pipeline_mode() == "hybrid"
    assert cfg.use_game_telemetry() and cfg.get_arrow_enabled()
    assert cfg.get_arrival_radius_m() == 50
    assert cfg.config.getboolean("Debug", "record_telemetry")
    assert cfg.config.getboolean("Debug", "save_glyph_crops")
    assert cfg.get("Custom", "engine") == "test"
    assert "engine" not in cfg.config["OCR"]
    assert "text_engine" not in cfg.config["OCR"]
    assert "paddle" not in profile.read_text(encoding="utf-8")
    monkeypatch.setattr(ConfigManager, "save", lambda self: pytest.fail("unnecessary migration"))
    ConfigManager()


def test_windows_migrates_an_old_macos_default_to_auto_detect(profile, monkeypatch):
    monkeypatch.setattr(config_manager, "sys", SimpleNamespace(platform="win32"))
    profile.write_text("[OCR]\ntesseract_path = /opt/homebrew/bin/tesseract\n", encoding="utf-8")
    cfg = ConfigManager()
    assert cfg.get_tesseract_path() == ""
    assert "/opt/homebrew/" not in profile.read_text(encoding="utf-8")


def test_ocr_settings_keep_both_glyph_modes_and_save_a_custom_path(profile, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(options, "list_capture_monitors", lambda: [])
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    path = str(profile.parent / "OCR 100%" / "tesseract.exe")
    monkeypatch.setattr(options.QFileDialog, "getOpenFileName", lambda *args: (path, ""))
    monkeypatch.setattr(ocr, "resolve_tesseract_path", lambda value: value or None)
    window = options.OptionsWindow(ConfigManager(), SimpleNamespace(update_hotkey=lambda *args: None))
    try:
        window.show()
        window.tabs.setCurrentIndex(2)
        assert "not found" in window.tesseract_status.text()
        assert window.onnx_threshold_spin.isVisible()
        window.glyph_engine_combo.setCurrentText("ncc")
        assert not window.onnx_threshold_spin.isVisible()
        window.pipeline_mode_combo.setCurrentText("full_text")
        assert not window.glyph_engine_combo.isVisible()
        window.pipeline_mode_combo.setCurrentText("hybrid")
        assert window.glyph_engine_combo.isVisible()
        window.locate_tesseract_button.click()
        assert path in window.tesseract_status.text()
        assert ConfigManager().get_tesseract_path() == ""
        window._save_and_close()
        stored = ConfigManager()
        assert stored.get_tesseract_path() == path
        assert stored.get_glyph_engine() == "ncc"
        assert stored.get_pipeline_mode() == "hybrid"
        assert "paddle" not in profile.read_text(encoding="utf-8")
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()
