"""Regression checks for the native Tesseract training pair format."""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_tesseract_ncc_dataset as dataset


@pytest.mark.parametrize("coords", [
    "337.0308km -948.8590km 38.5574km",
    "-5156.60m 12.345km -0.07m",
])
def test_training_crop_starts_at_first_digit_or_sign_and_preserves_units(monkeypatch, coords):
    prefix = "Zone:nyx1Pos:_"
    text = prefix + coords.replace(" ", "_")
    boxes = "\n".join(f"{c} {i * 12} 0 {i * 12 + 10} 16 0" for i, c in enumerate(text))
    monkeypatch.setattr(dataset.pytesseract, "image_to_boxes", lambda *a, **k: boxes)
    assert dataset._tesseract_row(None, "") == (coords, len(prefix) * 12)


def test_incomplete_training_rows_are_skipped(monkeypatch):
    text = "Pos:337.0308km_-948.8590km_38.5"
    boxes = "\n".join(f"{c} 12 0 20 16 0" for c in text)
    monkeypatch.setattr(dataset.pytesseract, "image_to_boxes", lambda *a, **k: boxes)
    assert dataset._tesseract_row(None, "") is None
