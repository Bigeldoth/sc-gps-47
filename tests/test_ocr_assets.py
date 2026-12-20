"""Verify that launching from another directory still finds the OCR assets."""
from pathlib import Path
import sys
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import ocr


def test_bundled_ocr_supports_relative_paths_and_absolute_overrides(tmp_path, monkeypatch):
    root = tmp_path / "assets"
    custom = tmp_path / "custom.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ocr, "bundle_dir", lambda: root)
    monkeypatch.setattr(ocr.OCRProcessor, "_init_tesseract", Mock())
    templates = Mock()
    templates.return_value.has_templates.return_value = False
    monkeypatch.setattr(ocr, "TemplateLibrary", templates)
    build = Mock()
    monkeypatch.setattr(ocr.OCRProcessor, "_build_glyph_classifier", build)
    processor = ocr.OCRProcessor(glyph_engine="onnx", onnx_classes_path=str(custom))
    processor._pool.shutdown()
    templates.assert_called_once_with(str(root / "data" / "templates"))
    assert build.call_args.args[:2] == (str(root / "models" / "spacedrive_ocr.onnx"), str(custom))
