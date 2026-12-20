"""Find Tesseract without depending on the test machine's installed tools."""
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import ocr


@pytest.fixture
def windows(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ocr, "install_dir", lambda: tmp_path)
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path / key))
    monkeypatch.setattr(ocr.shutil, "which", lambda name: None)
    return tmp_path


def executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return str(path)


def test_explicit_path_wins_over_portable_installation(windows):
    custom = executable(windows / "Custom OCR" / "tesseract.exe")
    portable = executable(windows / "tesseract" / "tesseract.exe")
    assert ocr.resolve_tesseract_path(f'"{custom}"') == custom
    assert ocr.resolve_tesseract_path() == portable


@pytest.mark.parametrize("root", ["ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"])
def test_old_profile_does_not_block_windows_detection(windows, root):
    installed = executable(windows / root / "Tesseract-OCR" / "tesseract.exe")
    assert ocr.resolve_tesseract_path(windows / "missing" / "tesseract") == installed


def test_missing_configured_path_falls_back_to_path(windows, monkeypatch):
    installed = executable(windows / "bin" / "tesseract.exe")
    monkeypatch.setattr(ocr.shutil, "which", lambda name: installed if name == "tesseract" else None)
    assert ocr.resolve_tesseract_path(windows / "missing.exe") == installed


@pytest.mark.parametrize("error", [RuntimeError, ValueError, OSError])
def test_invalid_override_does_not_interrupt_auto_detection(windows, monkeypatch, error):
    def broken_home(path):
        raise error()

    installed = executable(windows / "tesseract" / "tesseract.exe")
    monkeypatch.setattr(ocr.Path, "expanduser", broken_home)
    assert ocr.resolve_tesseract_path("~unknown_user/bin/tesseract") == installed


def test_missing_binary_is_reported_at_startup(windows, caplog):
    assert ocr.resolve_tesseract_path() is None
    with pytest.raises(ocr.pytesseract.TesseractNotFoundError):
        ocr.OCRProcessor()
    assert "tesseract_path" in caplog.text
