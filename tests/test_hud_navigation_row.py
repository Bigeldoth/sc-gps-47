"""All engines receive the same local HUD row even when headers change."""
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ocr import OCRProcessor


def hud_images():
    binary = np.zeros((180, 600), dtype=np.uint8)
    enhanced = np.zeros_like(binary)
    raw = np.zeros((60, 200, 3), dtype=np.uint8)
    for number, (start, end) in enumerate(((21, 45), (60, 84), (99, 123), (138, 162)), 1):
        binary[start:end, 100:100 + number * 50] = 255
        enhanced[start:end, :] = number
        raw[start // 3:end // 3, :, :] = number
    return {'otsu': binary, 'adaptive': binary.copy(), 'enhanced': enhanced, 'raw': raw}


def absolute_rows(local_row):
    """Same XYZ pixels after two different width prefixes, plus an FPS row."""
    rng = np.random.default_rng(42)
    binary = np.zeros(((local_row + 3) * 36, 2100), dtype=np.uint8)
    raw = np.zeros((binary.shape[0] // 3, 700, 3), dtype=np.uint8)
    suffix = rng.integers(0, 2, (24, 900), dtype=np.uint8) * 255
    for row in range(1, local_row + 4):
        y = (row - 1) * 36 + 6
        raw[y // 3:(y + 24) // 3, :] = row
        width = 1680 if row == local_row + 1 else 1200
        binary[y:y + 24, -width:] = rng.integers(0, 2, (24, width), dtype=np.uint8) * 255
        if row in (local_row + 1, local_row + 2):
            binary[y:y + 24, -900:] = suffix
        elif row == local_row:
            # Local Z can match the absolute Z. X and Y must also match.
            binary[y:y + 24, -260:] = suffix[:, -260:]
    return {"otsu": binary, "raw": raw}


@pytest.mark.parametrize("local_row", [2, 3, 4, 5])
def test_header_and_interior_rows_do_not_shift_local_position(local_row):
    images = absolute_rows(local_row)
    selected = OCRProcessor._navigation_row_images(images)
    assert set(np.unique(selected["raw"])) == {0, local_row}


def test_missing_local_row_does_not_promote_cockpit():
    images = absolute_rows(4)
    images["otsu"][108:144] = 0
    assert OCRProcessor._navigation_row_images(images) is None


def test_partially_clipped_root_still_anchors_local_row():
    images = absolute_rows(4)
    images["otsu"] = images["otsu"][:201]
    images["raw"] = images["raw"][:67]
    assert 4 in np.unique(OCRProcessor._navigation_row_images(images)["raw"])


def test_white_text_pass_requires_matching_glyphs():
    raw = np.zeros((16, 200, 3), dtype=np.uint8)
    raw[4:12, 100:180] = 255
    otsu = np.repeat(np.repeat(raw[:, :, 0], 3, axis=0), 3, axis=1)
    assert OCRProcessor._white_text_pass(raw, otsu).shape == otsu.shape
    assert OCRProcessor._white_text_pass(raw[:, ::-1], otsu) is None
    assert OCRProcessor._white_text_pass(np.full_like(raw, 255), otsu) is None


def test_numeric_vote_cannot_restore_excluded_cockpit():
    processor = OCRProcessor.__new__(OCRProcessor)
    processor._frame_ncc_coords = (-.009, -.00296, .00077)
    processor._ocr_image_to_text = lambda _: "Zone:GLSNBasher10082747A043468_Pos:-0.00m-2.95m0.77m"
    with ThreadPoolExecutor(2) as processor._pool:
        result = processor._parse_images_parallel({"otsu": None, "adaptive": None})
    assert result == processor._empty_data()


def test_disputed_first_digit_waits_for_consensus():
    processor = OCRProcessor.__new__(OCRProcessor)
    processor._frame_ncc_coords = None
    processor._ocr_image_to_text = lambda x: f"Zone:nyx1 Pos:{x}km -947.9767km 35.5369km"
    images = {"white": "331.1748", "otsu": "3312.1748"}
    with ThreadPoolExecutor(3) as processor._pool:
        assert processor._parse_images_parallel(images)["x"] is None
        images["adaptive"] = "331.1748"
        assert processor._parse_images_parallel(images)["x"] == pytest.approx(331.1748)


@pytest.mark.parametrize("engine", ["tesseract", "paddle"])
def test_reject_clipped_vehicle_frame_despite_valid_numbers(engine):
    processor = OCRProcessor.__new__(OCRProcessor)
    processor._frame_ncc_coords = None
    line = "7one:GLSnBasher10082747C043468_Pos:-0.00m-2.95m0.77m"
    processor._ocr_image_to_text = lambda _: line
    processor._paddle_adapter = SimpleNamespace(
        recognize_detailed=lambda _: {"texts": [line], "scores": [1.0]},
    )
    processor.paddle_min_confidence = 0.3
    processor._paddle_stats = {"no_text": 0, "below_conf": 0, "regex_fail": 0, "out_of_range": 0}
    read = processor._ocr_single_pass if engine == "tesseract" else processor._paddle_single_pass
    assert read("test", None)[1]["x"] is None


@pytest.mark.parametrize('capture_height', [60, 80, 88, 120])
def test_selection_maps_one_row_to_binary_grayscale_and_native_bgr_without_mutation(capture_height):
    images = hud_images()
    for name, source in images.items():
        scale = 1 if name == 'raw' else 3
        padding = [(0, (capture_height - 60) * scale)] + [(0, 0)] * (source.ndim - 1)
        images[name] = np.pad(source, padding)
    selected = OCRProcessor._navigation_row_images(images)
    assert selected['otsu'].shape == (32, 600)
    assert selected['raw'].shape == (12, 200, 3)
    assert set(np.unique(selected['enhanced'])) == {0, 3}
    assert set(np.unique(selected['raw'])) == {0, 3}
    assert set(np.unique(images['enhanced'])) == {0, 1, 2, 3, 4}


@pytest.mark.parametrize('engine, mode', [
    ('tesseract', 'hybrid'), ('tesseract', 'full_text'),
    ('paddle', 'hybrid'), ('paddle', 'full_text'),
])
def test_every_pipeline_receives_only_navigation_row(engine, mode):
    processor = OCRProcessor.__new__(OCRProcessor)
    processor.engine = engine
    processor.pipeline_mode = mode
    processor.reset_capture_state()
    calls = []

    def glyphs(binary, enhanced):
        assert set(np.unique(enhanced)) == {0, 3}
        assert binary.shape[0] == 32
        calls.append('glyphs')
        return None

    def text(images):
        assert images['otsu'].shape[0] == 32
        calls.append('text')
        return processor._empty_data()

    def paddle(raw, enhanced):
        assert set(np.unique(raw)) == {0, 3}
        assert set(np.unique(enhanced)) == {0, 3}
        calls.append('text')
        return processor._empty_data()

    processor._try_ncc_full_extraction = glyphs
    processor._parse_images_parallel = text
    processor._extract_full_text_paddle = paddle
    processor.extract_data(hud_images())
    assert calls == (['glyphs', 'text'] if mode == 'hybrid' else ['text'])


def test_unavailable_third_row_clears_cached_coordinates_without_reading_another_row():
    processor = OCRProcessor.__new__(OCRProcessor)
    processor.engine = 'tesseract'
    processor.pipeline_mode = 'hybrid'
    processor._last_result = {'x': 4.09056}
    processor._frame_ncc_coords = (4.09056, 12.7720, -36.9037)
    images = hud_images()
    images['otsu'][90:, :] = 0
    assert processor.extract_data(images)['x'] is None
    assert processor._last_result is None
    assert processor._frame_ncc_coords is None


@pytest.mark.parametrize('zone', ['jumppoint_nyx_castra', 'Stanton_1_Hurston', 'Any_New_Zone_42'])
@pytest.mark.parametrize('engine', ['tesseract', 'paddle'])
@pytest.mark.parametrize('values, expected', [
    ('4090.56m 12.7720km -36.9037km', (4.09056, 12.7720, -36.9037)),
    ('3.52m -4.71m 25.97m', (0.00352, -0.00471, 0.02597)),
])
def test_selected_line_accepts_variable_zone_names_and_converts_each_axis(engine, zone, values, expected):
    processor = OCRProcessor.__new__(OCRProcessor)
    processor._frame_ncc_coords = None
    line = f'Zone: {zone} Pos: {values}'
    processor._ocr_image_to_text = lambda _: line
    processor._paddle_adapter = SimpleNamespace(
        recognize_detailed=lambda _: {'texts': [line], 'scores': [1.0]},
    )
    processor.paddle_min_confidence = 0.3
    processor._paddle_stats = {'no_text': 0, 'below_conf': 0, 'regex_fail': 0, 'out_of_range': 0}
    if engine == 'tesseract':
        _, data = processor._ocr_single_pass('test', None)
    else:
        _, data = processor._paddle_single_pass(None, 'test')
    assert (data['x'], data['y'], data['z']) == pytest.approx(expected)
    assert data['ooc'] == f'Zone: {zone}'


@pytest.mark.parametrize('zone', ['Root', 'SolarSystem_802879462060'])
def test_absolute_frame_is_rejected_even_when_its_coordinates_are_small(zone):
    processor = OCRProcessor.__new__(OCRProcessor)
    processor._frame_ncc_coords = None
    processor._ocr_image_to_text = lambda _: f'Zone: {zone} Pos: 1.2345km 2.3456km 3.4567km'
    _, data = processor._ocr_single_pass('test', None)
    assert data['x'] is None
