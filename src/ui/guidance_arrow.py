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


def _draw_dial(painter, angle, signal_lost):
    """Fixed reference marks and the shortest turn from the nose of the ship."""
    glass = QRadialGradient(-12, -16, 92)
    glass.setColorAt(0, QColor(75, 43, 21, 182) if signal_lost else QColor(16, 54, 68, 182))
    glass.setColorAt(0.8, QColor(34, 20, 12, 217) if signal_lost else QColor(4, 17, 26, 217))
    glass.setColorAt(1, QColor(21, 12, 7, 232) if signal_lost else QColor(1, 10, 19, 232))
    painter.setBrush(glass)
    painter.setPen(QPen(QColor(3, 10, 19, 180), 4))
    painter.drawEllipse(QPointF(), 72, 72)
    painter.setPen(QPen(QColor(255, 207, 135, 164) if signal_lost else QColor(195, 234, 255, 164), 1.3))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawEllipse(QPointF(), 72, 72)
    painter.setPen(QPen(QColor(255, 193, 109, 46) if signal_lost else QColor(153, 215, 232, 46), 0.9))
    painter.drawEllipse(QPointF(), 58, 58)

    painter.save()
    major_color = QColor("#fff2cf" if signal_lost else "#ecffff")
    minor_color = QColor(255, 199, 116, 150) if signal_lost else QColor(165, 221, 240, 150)
    for tick in range(24):
        major = tick % 6 == 0
        shade = major_color if major else minor_color
        painter.setPen(QPen(shade, 2 if major else 1.2))
        painter.drawLine(0, -68, 0, -61 if major else -65)
        painter.rotate(15)
    painter.restore()

    if angle is None:
        return  # Acquisition has neither a turn arc nor a course dot.
    arc = QRectF(-72, -72, 144, 144)
    painter.setPen(QPen(QColor("#ffaf36" if signal_lost else "#5fffe3"), 3.2, cap=Qt.PenCapStyle.RoundCap))
    painter.drawArc(arc, 90 * 16, -round(angle * 16))
    painter.save()
    painter.rotate(angle)
    painter.setBrush(QColor("#fff1c7" if signal_lost else "#dafffb"))
    painter.setPen(QPen(QColor("#743514" if signal_lost else "#084452"), 1.5))
    painter.drawEllipse(QPointF(0, -72), 3.9, 3.9)
    painter.restore()


def _draw_arrow(painter, angle, signal_lost):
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

    # Each face has a base colour and a brighter edge for the bevel.
    if signal_lost:
        wall, rim_light = ("#a84211", "#53210b"), ("#ff9328", "#ffd16a")
        port, starboard = ("#ffca44", "#fff1bd"), ("#f77614", "#ffcb68")
        aft_port, aft_starboard = ("#eb6513", "#ffa632"), ("#af3e0a", "#ff8c2c")
    else:
        wall, rim_light = ("#086281", "#052d45"), ("#3dd2d7", "#99ffed")
        port, starboard = ("#49fadb", "#b7fff6"), ("#15b9c9", "#81fff0")
        aft_port, aft_starboard = ("#069fab", "#62e7ea"), ("#046385", "#48d3da")

    # Back-face culling keeps the far side of the notch out of view.
    for i in range(4):
        j = (i + 1) % 4
        face([lip[i], keel[i], keel[j], lip[j]], *wall)

    bevel = rim(.92, 1.8)
    for i in range(4):
        j = (i + 1) % 4
        face([bevel[i], lip[i], lip[j], bevel[j]], *rim_light)
    nose, left, notch, right = bevel
    crest = vertex(0, -10, 14)
    face([nose, left, crest], *port)
    face([nose, crest, right], *starboard)
    face([left, notch, crest], *aft_port)
    face([right, crest, notch], *aft_starboard)
    painter.setPen(QPen(QColor("#fff9dc" if signal_lost else "#edffff"), 1.7, cap=Qt.PenCapStyle.RoundCap))
    painter.drawLine(project(nose), project(crest))

    # Two short running lights follow the back edge of the solid.
    painter.setPen(QPen(QColor("#ffdf88" if signal_lost else "#acfff1"), 2, cap=Qt.PenCapStyle.RoundCap))
    for side in (-1, 1):
        painter.drawLine(project(vertex(3*side, -29, -7)),
                         project(vertex(17*side, -35, -7)))


def _draw_reticle(painter):
    """Four identical quadrants indicate acquisition without suggesting a turn."""
    painter.save()
    ring = QRectF(-34, -34, 68, 68)
    for _ in range(4):
        painter.setPen(QPen(QColor("#ffaf36"), 3.2, cap=Qt.PenCapStyle.RoundCap))
        painter.drawArc(ring, 14 * 16, 62 * 16)
        painter.setPen(QPen(QColor("#ffe6a4"), 2.8, cap=Qt.PenCapStyle.RoundCap))
        painter.drawLine(0, -44, 0, -24)
        painter.rotate(90)
    painter.setPen(QPen(QColor("#cb8026"), 1.8))
    painter.drawEllipse(QPointF(), 16, 16)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#ffdb84"))
    painter.drawEllipse(QPointF(), 5, 5)
    painter.restore()


def _draw_status_badge(painter, angle):
    """Keep the warning clear of the course dot even for a turn back."""
    painter.save()
    turn_back = angle is not None and abs(math.remainder(angle, 360)) > 135
    painter.translate(0, -66 if turn_back else 66)
    painter.setPen(QPen(QColor("#ffb53b"), 1.6))
    painter.setBrush(QColor("#231407"))
    painter.drawRoundedRect(QRectF(-28, -10.5, 56, 21), 4, 4)

    # Vector lettering keeps WAIT and LOST legible at HUD sizes without a system font.
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QColor("#ffcf66"), 2.4, join=Qt.PenJoinStyle.BevelJoin))
    if angle is None:
        painter.drawPolyline(QPolygonF([QPointF(-22, -5), QPointF(-20, 5), QPointF(-17, -1),
                                       QPointF(-14, 5), QPointF(-12, -5)]))
        painter.drawPolyline(QPolygonF([QPointF(-8, 5), QPointF(-5, -5),
                                       QPointF(-3, -5), QPointF(0, 5)]))
        painter.drawLine(-6, 1, -2, 1)
        painter.drawLine(6, -5, 6, 5)
    else:
        painter.drawPolyline(QPolygonF([QPointF(-20, -5), QPointF(-20, 5), QPointF(-14, 5)]))
        painter.drawRoundedRect(QRectF(-10, -5, 7, 10), 1.5, 1.5)
        painter.drawPolyline(QPolygonF([QPointF(8, -5), QPointF(1, -5), QPointF(1, 0),
                                       QPointF(8, 0), QPointF(8, 5), QPointF(1, 5)]))
    painter.drawLine(12, -5, 20, -5)
    painter.drawLine(16, -5, 16, 5)
    painter.restore()


def paint_guidance_arrow(painter: QPainter, size: int, angle: float | None, *, signal_lost=False) -> None:
    """Draw the turn or, before the first valid angle, a neutral acquisition dial."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.translate(size / 2, size / 2)
    painter.scale(size / 160, size / 160)
    _draw_dial(painter, angle, signal_lost or angle is None)
    if angle is None:
        _draw_reticle(painter)
    else:
        _draw_arrow(painter, angle, signal_lost)
    if signal_lost or angle is None:
        _draw_status_badge(painter, angle)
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
        self._signal_lost = False
        self._waiting = False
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

    def set_waiting(self) -> None:
        """Show the movable dial while waiting for the first valid turn."""
        self._show_dial(None, signal_lost=False)

    def set_guidance(self, angle_deg: float | None, *, signal_lost=False) -> None:
        """Display the supplied correction and its signal state, or hide on None."""
        if angle_deg is None or not math.isfinite(angle_deg):
            self._angle = None
            self._signal_lost = False
            self._waiting = False
            self._finish_drag()
            self.hide()
            return
        self._show_dial(math.remainder(angle_deg, 360), signal_lost=signal_lost)

    def _show_dial(self, angle, *, signal_lost):
        waiting = angle is None
        if angle != self._angle or signal_lost != self._signal_lost or waiting != self._waiting:
            self._angle = angle
            self._signal_lost = signal_lost
            self._waiting = waiting
            self.update()
        if not self.isVisible():
            self._keep_on_screen()
            self.show()

    def paintEvent(self, event):
        if self._waiting or self._angle is not None:
            painter = QPainter(self)
            paint_guidance_arrow(painter, self.width(), self._angle, signal_lost=self._signal_lost)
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
