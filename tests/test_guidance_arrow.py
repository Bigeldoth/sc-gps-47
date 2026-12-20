"""Verify the standalone course indicator without activating a real window."""
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtGui import QImage, QPainter
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QWidget

from ui.guidance_arrow import GuidanceArrow, paint_guidance_arrow


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_hidden_by_default_and_never_activates(app):
    owner = QWidget()
    arrow = GuidanceArrow(owner, locked=True)
    assert arrow.isWindow()
    assert arrow.parent() is owner
    assert not arrow.isVisible()
    assert arrow.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
    assert arrow.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
    assert arrow.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    assert arrow.focusPolicy() == Qt.FocusPolicy.NoFocus
    for unavailable in (None, float('inf'), float('nan')):
        arrow.set_guidance(0.0)
        assert arrow.isVisible()
        arrow.set_guidance(unavailable)
        assert not arrow.isVisible()
    owner.close()


def test_waiting_clears_previous_direction_and_never_claims_a_fix(app, monkeypatch):
    arrow = GuidanceArrow(scale=85, locked=True)
    arrow.set_waiting()
    assert arrow.isVisible() and arrow._waiting
    assert arrow._angle is None and not arrow._signal_lost
    assert arrow.windowFlags() & Qt.WindowType.WindowTransparentForInput
    waiting = arrow.grab().toImage()
    update = Mock(wraps=arrow.update)
    monkeypatch.setattr(arrow, "update", update)
    arrow.set_waiting()
    update.assert_not_called()
    arrow.set_guidance(0)
    assert not arrow._waiting and arrow._angle == 0
    assert arrow.grab().toImage() != waiting
    arrow.set_guidance(-45, signal_lost=True)
    assert arrow._signal_lost and not arrow._waiting
    arrow.set_waiting()
    assert arrow._angle is None and not arrow._signal_lost
    assert arrow.grab().toImage() == waiting
    arrow.set_guidance(None)
    assert arrow.isHidden() and not arrow._waiting
    arrow.close()


@pytest.mark.parametrize("size", [122, 288])
def test_waiting_draws_reticle_and_badge_without_course_marker(size):
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    paint_guidance_arrow(painter, size, None)
    painter.end()

    def at(x, y):
        return image.pixelColor(round((80 + x) * size / 160), round((80 + y) * size / 160))

    assert at(0, 0).red() > 230
    for x, y in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        # All four axes are lit inside the dial, with no directional course dot.
        assert at(x * 35, y * 35).green() > 150
        assert at(x * 72, y * 72).red() < 220
    for x in (-20, -6, 6, 16):
        strokes = [at(x + dx, 66 + dy) for dx in (-1, 0, 1) for dy in range(-4, 5)]
        assert any(c.red() > 200 and c.green() > 145 and c.blue() < 135 for c in strokes)


def test_signal_change_repaints_same_angle_and_restores_normal_style(app, monkeypatch):
    arrow = GuidanceArrow(scale=85, locked=True)
    arrow.set_guidance(-36)
    live = arrow.grab().toImage()
    update = Mock(wraps=arrow.update)
    monkeypatch.setattr(arrow, "update", update)
    arrow.set_guidance(-36, signal_lost=True)
    update.assert_called_once_with()
    assert arrow.isVisible() and arrow._signal_lost
    assert arrow._angle == -36
    assert arrow.windowFlags() & Qt.WindowType.WindowTransparentForInput
    assert arrow.grab().toImage() != live
    arrow.set_guidance(-36, signal_lost=True)
    update.assert_called_once_with()  # No continuous repaint while frozen.
    arrow.set_guidance(-36)
    assert update.call_count == 2
    assert not arrow._signal_lost and arrow.grab().toImage() == live
    arrow.set_guidance(-36, signal_lost=True)
    arrow.set_guidance(None, signal_lost=True)
    assert arrow.isHidden() and arrow._angle is None and not arrow._signal_lost
    arrow.close()


@pytest.mark.parametrize("size", [122, 288])
@pytest.mark.parametrize("heading,side", [(0, -1), (180, 1)])
def test_lost_amber_face_and_badge_leave_course_dot_visible(app, size, heading, side):
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    paint_guidance_arrow(painter, size, heading, signal_lost=True)
    painter.end()

    def at(x, y):
        return image.pixelColor(round((80 + x) * size / 160), round((80 + y) * size / 160))

    face = at(-5, side * 16)
    assert face.red() > face.green() > face.blue()
    dot = at(0, side * 72)
    assert dot.red() > 235 and dot.green() > 190 and dot.blue() < 220
    # Each vector glyph has lit strokes on the side opposite the course dot.
    for x in (-20, -10, 1, 16):
        strokes = [at(x + dx, -side * 66 + dy) for dx in (-1, 0, 1) for dy in range(-4, 5)]
        assert any(c.red() > 200 and c.green() > 145 and c.blue() < 135 for c in strokes)
    assert all(image.pixelColor(size // 2, y).alpha() == 0 for y in (0, size - 1))


@pytest.mark.parametrize("waiting", [False, True])
def test_drag_persists_only_when_unlocked(app, waiting):
    arrow = GuidanceArrow()
    bounds = app.primaryScreen().availableGeometry()
    start = bounds.topLeft() + QPoint(40, 100)
    arrow.set_position(start.x(), start.y())
    if waiting:
        arrow.set_waiting()
    else:
        arrow.set_guidance(38)
    app.processEvents()
    signals = QSignalSpy(arrow.position_changed)
    center = arrow.rect().center()
    step = QPoint(50, -20)
    QTest.mousePress(arrow, Qt.MouseButton.LeftButton, pos=center)
    QTest.mouseMove(arrow, center + step)
    QTest.mouseRelease(arrow, Qt.MouseButton.LeftButton, pos=center)
    moved = start + step
    assert arrow.pos() == moved
    assert len(signals) == 1
    assert signals[0] == [moved.x(), moved.y()]
    arrow.set_locked(True)
    assert arrow.isVisible()
    assert arrow.windowFlags() & Qt.WindowType.WindowTransparentForInput
    assert arrow.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    QTest.mousePress(arrow, Qt.MouseButton.LeftButton, pos=center)
    QTest.mouseMove(arrow, center + step)
    QTest.mouseRelease(arrow, Qt.MouseButton.LeftButton, pos=center)
    assert len(signals) == 1 and arrow.pos() == moved
    arrow.set_locked(False)
    assert not (arrow.windowFlags() & Qt.WindowType.WindowTransparentForInput)
    assert arrow.isVisible() and arrow.pos() == moved
    arrow.close()


def test_restore_and_resize_keep_indicator_on_screen(app):
    arrow = GuidanceArrow()
    screen = app.primaryScreen().availableGeometry()
    for x, y in ((None, None), (-99999, -99999), (99999, 99999)):
        arrow.set_position(x, y)
        for scale in (50, 85, 100, 200):
            arrow.set_scale(scale)
            assert screen.contains(arrow.geometry())
            assert arrow.width() == arrow.height() == round(144 * scale / 100)
    arrow.close()


@pytest.mark.parametrize("heading,x,y", [
    (0, 0, -1), (90, 1, 0), (180, 0, 1), (-90, -1, 0),
])
def test_3d_nose_rotates_clockwise_without_clipping(app, heading, x, y):
    image = QImage(320, 320, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    paint_guidance_arrow(painter, 320, heading)
    painter.end()
    # The ridge light and outer course dot both point in the commanded direction.
    color = image.pixelColor(160 + 144 * x, 160 + 144 * y)
    assert color.green() > 200 and color.blue() > 180
    # Perspective lifts the white spine above the plane of the dial.
    spine = [image.pixelColor(160 + 80 * x, 160 + 80 * y - dy) for dy in range(10)]
    assert any(c.green() > 200 and c.blue() > 180 for c in spine)
    assert image.pixelColor(160 - 80 * x, 160 - 80 * y).green() < 200
    for i in range(320):
        for edge in (0, 319):
            assert image.pixelColor(i, edge).alpha() == 0
            assert image.pixelColor(edge, i).alpha() == 0
