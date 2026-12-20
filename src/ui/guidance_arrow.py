"""Compact, movable 3D course indicator. Angles are clockwise from straight ahead."""

import math

from PyQt6.QtCore import QPoint, QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import (
    QColor, QGuiApplication, QLinearGradient, QPainter, QPen, QPolygonF,
    QRadialGradient, QVector3D,
)
from PyQt6.QtWidgets import QWidget


_SIZE = 144
_ELEVATION = math.radians(61)
_SIN, _COS = math.sin(_ELEVATION), math.cos(_ELEVATION)
_EYE = QVector3D(0, -340 * _COS, 340 * _SIN)
_LIGHT = QVector3D(-0.74, 0.46, 0.55).normalized()


def _draw_dial(painter, angle):
    """Fixed reference marks and the shortest turn from the nose of the ship."""
    glass = QRadialGradient(-12, -16, 92)
    glass.setColorAt(0, QColor(16, 54, 68, 182))
    glass.setColorAt(0.8, QColor(4, 17, 26, 217))
    glass.setColorAt(1, QColor(1, 10, 19, 232))
    painter.setBrush(glass)
    painter.setPen(QPen(QColor(3, 10, 19, 180), 4))
    painter.drawEllipse(QPointF(), 72, 72)
    painter.setPen(QPen(QColor(195, 234, 255, 164), 1.3))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawEllipse(QPointF(), 72, 72)
    painter.setPen(QPen(QColor(153, 215, 232, 46), 0.9))
    painter.drawEllipse(QPointF(), 58, 58)

    painter.save()
    for tick in range(24):
        major = tick % 6 == 0
        shade = QColor("#ecffff") if major else QColor(165, 221, 240, 150)
        painter.setPen(QPen(shade, 2 if major else 1.2))
        painter.drawLine(0, -68, 0, -61 if major else -65)
        painter.rotate(15)
    painter.restore()

    arc = QRectF(-72, -72, 144, 144)
    painter.setPen(QPen(QColor("#5fffe3"), 3.2, cap=Qt.PenCapStyle.RoundCap))
    painter.drawArc(arc, 90 * 16, -round(angle * 16))
    painter.save()
    painter.rotate(angle)
    painter.setBrush(QColor("#dafffb"))
    painter.setPen(QPen(QColor("#084452"), 1.5))
    painter.drawEllipse(QPointF(0, -72), 3.9, 3.9)
    painter.restore()


def _draw_arrow(painter, angle):
    """Project a bevelled chevron with a raised spine into a tilted camera."""
    # Compensate for foreshortening. The projected nose always lines up
    # with the exact heading indicated on the surrounding circular scale.
    theta = math.radians(angle)
    yaw = math.atan2(_SIN * math.sin(theta), math.cos(theta))
    c, s = math.cos(yaw), math.sin(yaw)

    def vertex(x, y, z):
        return QVector3D(c*x + s*y, c*y - s*x, z)

    def project(v):
        depth = 340 + _COS*v.y() - _SIN*v.z()
        return QPointF(v.x(), -_SIN*v.y() - _COS*v.z()) * (340 / depth)

    # Counterclockwise rim in model space. The keel is slightly inset.
    def rim(scale, z):
        return [vertex(x * scale, y * scale, z)
                for x, y in ((0, 56), (-34, -33), (0, -18), (34, -33))]

    lip, keel = rim(1, 0), rim(.96, -9)
    footprint = QPolygonF([project(v) for v in keel])
    painter.save()
    painter.translate(2, 4)
    for width in range(13, 0, -2):
        shadow = QColor(0, 4, 12, 4 + 3 * (13 - width))
        painter.setBrush(shadow)
        painter.setPen(QPen(shadow, width, join=Qt.PenJoinStyle.RoundJoin))
        painter.drawPolygon(footprint)
    painter.restore()

    def face(points, color, edge):
        a, b, d = points[:3]
        normal = QVector3D.normal(b - a, d - a)
        if QVector3D.dotProduct(normal, _EYE - a) <= 0:
            return
        diffuse = max(0.0, QVector3D.dotProduct(normal, _LIGHT))
        base = QColor(color)
        gradient = QLinearGradient(project(a), project(d))
        gradient.setColorAt(0, base.lighter(int(110 + 32*diffuse)))
        gradient.setColorAt(1, base.darker(int(151 - 50*diffuse)))
        painter.setBrush(gradient)
        painter.setPen(QPen(QColor(edge), 1.1, join=Qt.PenJoinStyle.RoundJoin))
        painter.drawPolygon(QPolygonF([project(v) for v in points]))

    # Back-face culling keeps the far side of the notch out of view.
    for i in range(4):
        j = (i + 1) % 4
        face([lip[i], keel[i], keel[j], lip[j]], "#086281", "#052d45")

    bevel = rim(.92, 1.8)
    for i in range(4):
        j = (i + 1) % 4
        face([bevel[i], lip[i], lip[j], bevel[j]], "#3dd2d7", "#99ffed")
    nose, left, notch, right = bevel
    crest = vertex(0, -10, 14)
    face([nose, left, crest], "#49fadb", "#b7fff6")
    face([nose, crest, right], "#15b9c9", "#81fff0")
    face([left, notch, crest], "#069fab", "#62e7ea")
    face([right, crest, notch], "#046385", "#48d3da")
    painter.setPen(QPen(QColor("#edffff"), 1.7, cap=Qt.PenCapStyle.RoundCap))
    painter.drawLine(project(nose), project(crest))

    # Two short running lights follow the back edge of the solid.
    painter.setPen(QPen(QColor("#acfff1"), 2, cap=Qt.PenCapStyle.RoundCap))
    for side in (-1, 1):
        painter.drawLine(project(vertex(3*side, -29, -7)),
                         project(vertex(17*side, -35, -7)))


def paint_guidance_arrow(painter: QPainter, size: int, angle: float) -> None:
    """Draw a square indicator in logical pixels, independent of screen DPI."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.translate(size / 2, size / 2)
    painter.scale(size / 160, size / 160)
    _draw_dial(painter, angle)
    _draw_arrow(painter, angle)
    painter.restore()


class GuidanceArrow(QWidget):
    """Independent tool window with an optional click-through input mode."""

    position_changed = pyqtSignal(int, int)

    def __init__(self, parent: QWidget | None = None, *, scale=100, locked=False):
        super().__init__(parent, (
            Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.NoDropShadowWindowHint
        ))
        self.setWindowTitle("SpaceDrive guidance")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._angle = None
        self._drag_offset = None
        self._locked = False
        self.set_scale(scale)
        self.set_position(None, None)
        self.set_locked(locked)
        QGuiApplication.instance().screenRemoved.connect(self._keep_on_screen)

    def set_position(self, x: int | None, y: int | None) -> None:
        """Restore global Qt coordinates or start low on the owning display."""
        if x is None or y is None:
            owner = self.parentWidget()
            screen = owner.screen() if owner else QGuiApplication.primaryScreen()
            bounds = screen.availableGeometry()
            x = bounds.center().x() - self.width() // 2
            y = bounds.y() + round(bounds.height() * 0.88) - self.height() // 2
        center = QPoint(x + self.width() // 2, y + self.height() // 2)
        screen = QGuiApplication.screenAt(center) or QGuiApplication.primaryScreen()
        bounds = screen.availableGeometry()
        self.move(max(bounds.left(), min(x, bounds.right() + 1 - self.width())),
                  max(bounds.top(), min(y, bounds.bottom() + 1 - self.height())))

    def _keep_on_screen(self):
        self.set_position(self.x(), self.y())

    def set_scale(self, percent: int) -> None:
        center = self.geometry().center()
        side = round(_SIZE * max(50, min(200, int(percent))) / 100)
        self.setFixedSize(side, side)
        self.set_position(center.x() - (side - 1) // 2, center.y() - (side - 1) // 2)

    def set_locked(self, locked: bool) -> None:
        """Switch native pass-through without activating or moving the window."""
        self._finish_drag()
        self._locked = bool(locked)
        pos = self.pos()
        visible = self.isVisible()
        # Qt derives the native flag from the widget attribute during
        # reparenting, so clear the attribute *before* removing the flag.
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, self._locked)
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, self._locked)
        self.setCursor(Qt.CursorShape.ArrowCursor if self._locked else Qt.CursorShape.OpenHandCursor)
        self.move(pos)
        if visible:
            self.show()

    def set_guidance(self, angle_deg: float | None) -> None:
        """Use the latest heading directly. Never retain an invalid direction."""
        if angle_deg is None or not math.isfinite(angle_deg):
            self._angle = None
            self._finish_drag()
            self.hide()
            return
        angle = math.remainder(angle_deg, 360)
        if angle != self._angle:
            self._angle = angle
            self.update()
        if not self.isVisible():
            self._keep_on_screen()
            self.show()

    def paintEvent(self, event):
        if self._angle is not None:
            painter = QPainter(self)
            paint_guidance_arrow(painter, self.width(), self._angle)
            painter.end()

    def mousePressEvent(self, event):
        if not self._locked and event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
        else:
            event.ignore()

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            pos = event.globalPosition().toPoint() - self._drag_offset
            self.set_position(pos.x(), pos.y())
            event.accept()
        else:
            event.ignore()

    def _finish_drag(self):
        # A telemetry dropout can hide the arrow before a mouse release.
        if self._drag_offset is not None:
            self._drag_offset = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            self.position_changed.emit(self.x(), self.y())

    def mouseReleaseEvent(self, event):
        if self._drag_offset is not None and event.button() == Qt.MouseButton.LeftButton:
            self._finish_drag()
            event.accept()
        else:
            event.ignore()
