"""Verify the standalone course indicator without activating a real window."""
import os
from pathlib import Path
import sys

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


def test_hidden_until_valid_correction_and_never_activates(app):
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


def test_drag_persists_only_when_unlocked(app):
    arrow = GuidanceArrow()
    bounds = app.primaryScreen().availableGeometry()
    start = bounds.topLeft() + QPoint(40, 100)
    arrow.set_position(start.x(), start.y())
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
