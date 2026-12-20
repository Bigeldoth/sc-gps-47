import sys
import os
import math
import time
import logging
import configparser
from PyQt6.QtWidgets import (QApplication, QMainWindow, QLabel, QVBoxLayout,
                             QWidget, QFrame, QSystemTrayIcon, QMenu,
                             QDialog, QHBoxLayout, QLineEdit, QPushButton,
                             QButtonGroup, QComboBox, QMessageBox)
from PyQt6.QtCore import Qt, QTimer, QThread, pyqtSignal, pyqtSlot, QObject, QRect
from PyQt6.QtGui import QIcon, QAction, QFontDatabase, QFont
from app_paths import user_data_dir, bundle_dir
from ui.widgets import SignalBarsWidget
from capture import ScreenCapture, CaptureMonitorUnavailable
from pytesseract import TesseractNotFoundError
from ocr import OCRProcessor
from navigation import (
    NavigationEngine,
    format_distance,
    calculate_velocity_bearing,
    calculate_absolute_bearing,
    _normalize_zone,
    _zones_match,
)
from config_manager import ConfigManager, read_tesseract_path
from hotkey_listener import HotkeyListener
from velocity_tracker import VelocityTracker
from flight_credentials import load_passphrase
from flight_navigation import (
    BearingStabilizer, compass_bearing_deg, heading_correction_deg, sample_at_capture, travel_limit_km,
)
from sc_telemetry import TelemetryClient
from telemetry import create_session_recorder
from ui.options import (OptionsWindow, _UpdateCheckThread, _UpdateRecoveryThread, retain_background_task,
                        background_tasks_running, request_background_tasks_stop)
from ui.poi_manager import POIManagerWindow
from ui.capture_overlay import CaptureRegionOverlay
from ui.guidance_arrow import GuidanceArrow
from poi_categories import POI_CATEGORIES

# Read config.ini from the same paths ConfigManager uses so the logging
# setup honors what the user changed in Options. Order matters: bundle is
# read first as fallback defaults, then user_data_dir overrides — that
# matches ConfigManager's source-of-truth precedence. Both paths resolve
# to the repo root in dev mode and to MEIPASS / %LOCALAPPDATA%\SpaceDrive
# in the installed bundle. Reading via a relative path ('config.ini')
# was unreliable because CWD differs between dev runs and the installed
# .exe launched from the start menu — in the installed case it silently
# fell back to defaults, ignoring the user's Options changes.
_bundle_config_path = os.path.join(str(bundle_dir()), 'config.ini')
_user_config_path = os.path.join(str(user_data_dir()), 'config.ini')
config = configparser.ConfigParser()
config.read([_bundle_config_path, _user_config_path], encoding="utf-8-sig")

# Log file path: respect an absolute path explicitly set in config, otherwise
# write into the user data dir (writable from any user, survives reinstall).
# Writing relative to CWD breaks the installed build because CWD = Program
# Files\SpaceDrive\ which is read-only for non-admin processes.
_log_file_setting = config.get('Logging', 'file', fallback='spacedrive.log')
if os.path.isabs(_log_file_setting):
    _log_file_path = _log_file_setting
else:
    # All runtime logs live under user_data_dir()/logs/, alongside the
    # per-session telemetry-*.jsonl traces, for one coherent and readable
    # location (see CLAUDE.md "Logging & debug").
    _logs_dir = user_data_dir() / "logs"
    _logs_dir.mkdir(parents=True, exist_ok=True)
    _log_file_path = str(_logs_dir / _log_file_setting)

logging.basicConfig(
    level=getattr(logging, config.get('Logging', 'level', fallback='INFO')),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    filename=_log_file_path,
    filemode='w',
)
logger = logging.getLogger(__name__)
logger.info("Log file: %s", _log_file_path)


# ── PADEK design system ──────────────────────────────────────────────────────

def _load_padek_fonts():
    """Load Manrope ExtraBold for PADEK titles and labels. Requires QApplication."""
    font_id = QFontDatabase.addApplicationFont(
        str(bundle_dir() / "assets" / "fonts" / "Manrope-ExtraBold.ttf")
    )
    if font_id >= 0:
        return QFontDatabase.applicationFontFamilies(font_id)[0]
    return "Manrope"


# Module-level fallback — overwritten after QApplication is created (see main()).
PADEK_DISPLAY_FONT = "Manrope"

# Freshness stops (age_s) -> PADEK border colors
_PADEK_BORDER_STOPS = [
    (0.0,  "#19C28A"),   # emerald -- LIVE
    (3.0,  "#D9A368"),   # copper  -- AGING
    (7.0,  "#FF7A45"),   # orange  -- STALE
    (12.0, "#E5484D"),   # danger  -- LOST
]
# Freshness stops (age_s) -> coordinate text colors
_PADEK_COORD_STOPS = [
    (0.0,  "#6FE8FF"),   # neon    -- LIVE
    (3.0,  "#D9A368"),   # copper  -- AGING
    (7.0,  "#FF7A45"),   # orange  -- STALE
    (12.0, "#E5484D"),   # danger  -- LOST
]


def _padek_freshness_level(age_s):
    """Return 0=LIVE / 1=AGING / 2=STALE / 3=LOST."""
    if age_s is None:
        return 3
    if age_s < 3.0:
        return 0
    if age_s < 7.0:
        return 1
    if age_s < 12.0:
        return 2
    return 3


def _padek_interp(stops, age_s):
    """Linear RGB interpolation between freshness stops."""
    if age_s is None or age_s >= stops[-1][0]:
        return stops[-1][1]
    if age_s <= stops[0][0]:
        return stops[0][1]
    for i in range(len(stops) - 1):
        t0, c0 = stops[i]
        t1, c1 = stops[i + 1]
        if t0 <= age_s <= t1:
            def _hex(c):
                return [int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)]
            r0, g0, b0 = _hex(c0)
            r1, g1, b1 = _hex(c1)
            t = (age_s - t0) / (t1 - t0)
            r = int(r0 + t * (r1 - r0))
            g = int(g0 + t * (g1 - g0))
            b = int(b0 + t * (b1 - b0))
            return f"#{r:02x}{g:02x}{b:02x}"
    return stops[-1][1]


# ── End PADEK ────────────────────────────────────────────────────────────────


def _build_ocr_processor(cfg):
    """Reads the [OCR] section of `cfg` and returns a fresh OCRProcessor."""
    tesseract_lang = (cfg.get('OCR', 'tesseract_lang', fallback='eng') or 'eng').strip()
    tesseract_tessdata_dir = (cfg.get(
        'OCR', 'tesseract_tessdata_dir', fallback='') or '').strip()
    return OCRProcessor(
        tesseract_path=read_tesseract_path(cfg) or None,
        glyph_engine=cfg.get('OCR', 'glyph_engine', fallback='ncc'),
        onnx_model_path=cfg.get('OCR', 'onnx_model_path',
                                fallback='models/spacedrive_ocr.onnx'),
        onnx_classes_path=cfg.get('OCR', 'onnx_classes_path',
                                  fallback='models/spacedrive_ocr.classes.json'),
        onnx_confidence_threshold=float(cfg.get(
            'OCR', 'onnx_confidence_threshold', fallback='0.85')),
        pipeline_mode=cfg.get('OCR', 'pipeline_mode', fallback='hybrid'),
        tesseract_lang=tesseract_lang,
        tesseract_tessdata_dir=tesseract_tessdata_dir,
    )


class GPSWorker(QObject):
    result_ready = pyqtSignal(dict)
    capture_region_changed = pyqtSignal(object)
    reload_requested = pyqtSignal()
    stopped = pyqtSignal()

    def __init__(self):
        super().__init__()
        # Native capture handles must be created, used and closed on this
        # object's worker thread. Construction happens on the first scan.
        self.capture = None
        self.ocr = None
        self._ocr_config_signature = None
        self._tesseract_missing = False
        self._running = True
        self._capture_epoch = 0
        self._capture_generation = 0
        self._source_state = None
        self._awaiting_region_ack = None
        try:
            self._monitor_id = config.get('Capture', 'monitor_id', fallback='')
        except configparser.InterpolationError:
            self._monitor_id = config.get('Capture', 'monitor_id', fallback='', raw=True)
        # Cross-thread reload: the UI emits reload_requested after the user
        # saves Options; the slot runs inside the worker thread (queued
        # connection) so OCRProcessor (re)init does not block the UI.
        self.reload_requested.connect(self._reload_ocr)

    def _ensure_capture(self):
        if self.capture is None:
            self.capture = ScreenCapture(config)
            self.capture.configure_monitor(self._monitor_id)

    @staticmethod
    def _ocr_settings_signature():
        return tuple(sorted(config.items('OCR', raw=True))) if config.has_section('OCR') else ()

    def _announce_capture_source(self, force=False):
        """Pause before a new ROI until the UI has hidden the old outline."""
        region = self.capture.screen_region
        state = (self.capture.source_identity, region, self.capture.availability_error)
        if not force and state == self._source_state:
            return False
        self._source_state = state
        self._capture_generation += 1
        self._awaiting_region_ack = (self._capture_epoch, self._capture_generation)
        if self.ocr is not None:
            self.ocr.reset_capture_state()
        self.capture_region_changed.emit({
            'epoch': self._capture_epoch,
            'generation': self._capture_generation,
            'region': dict(region) if region is not None else None,
            'error': self.capture.availability_error,
        })
        return True

    def _emit_result(self, data):
        data['capture_epoch'] = self._capture_epoch
        data['capture_generation'] = self._capture_generation
        self.result_ready.emit(data)

    @pyqtSlot()
    def process(self):
        if not self._running:
            return
        if self._awaiting_region_ack is not None:
            return
        try:
            self._ensure_capture()
            self.capture.refresh_region()
            if self._announce_capture_source():
                return
            if self.capture.availability_error:
                raise CaptureMonitorUnavailable(self.capture.availability_error)
            if self._tesseract_missing:
                self._report_missing_tesseract()
                return
            if self.ocr is None:
                self.ocr = _build_ocr_processor(config)
                self._ocr_config_signature = self._ocr_settings_signature()
                # Engine initialization can take seconds. Revalidate topology
                # before the first fresh frame, rather than OCR an old image.
                self.capture.refresh_region()
                if self._announce_capture_source():
                    return
            # The acknowledged ROI cannot be changed implicitly during grab.
            images, glyph_data, t_capture = self.capture.capture(refresh=False)
            data = self.ocr.extract_data(images)
            # Carry the capture instant alongside the OCR result so the UI
            # thread can derive velocity from measurement time, not handling time.
            data["t_capture"] = t_capture
            self._emit_result(data)
        except TesseractNotFoundError:
            logger.error("Tesseract not found. Install Tesseract and save OCR settings to retry.")
            self._tesseract_missing = True
            self._report_missing_tesseract()
        except CaptureMonitorUnavailable as exc:
            if self._announce_capture_source():
                return
            self._emit_result({
                'x': None, 'y': None, 'z': None, 'location': 'Unknown',
                'error': str(exc), 'capture_unavailable': True,
                't_capture': time.monotonic(),
            })
        except Exception as e:
            # 0xC000013A (3221225786 = STATUS_CONTROL_C_EXIT) is the Tesseract
            # subprocess being signal-terminated mid-call. The payload is
            # just Tesseract dumping its ObjectCache leak warnings to stderr
            # — not an OCR failure. Demote to DEBUG to keep the log clean.
            msg = str(e)
            if "3221225786" in msg or "ObjectCache" in msg:
                logger.debug("Tesseract subprocess interrupted (cleanup noise): %s", e)
            else:
                logger.error(f"GPS worker error: {e}")
            self._emit_result({"x": None, "y": None, "z": None, "location": "Unknown", "error": str(e), "t_capture": time.monotonic()})

    def _report_missing_tesseract(self):
        # Keep acknowledging scans so the UI stays responsive until Settings
        # is saved, without starting a failing OCR process every 200 ms.
        self._emit_result({
            'x': None, 'y': None, 'z': None, 'location': 'Unknown',
            'error': 'Tesseract not found', 'tesseract_missing': True,
            't_capture': time.monotonic(),
        })

    @pyqtSlot(int, int)
    def acknowledge_capture_region(self, epoch, generation):
        if not self._running or self._awaiting_region_ack != (epoch, generation):
            return
        self._awaiting_region_ack = None
        self.process()

    @pyqtSlot(str, int)
    def configure_capture(self, monitor_id, epoch):
        """Apply a saved selection after any in-flight OCR call has finished."""
        if not self._running:
            return
        self._capture_epoch = epoch
        self._capture_generation = 0
        self._monitor_id = monitor_id
        self._awaiting_region_ack = None
        try:
            self._ensure_capture()
            self.capture.configure_monitor(monitor_id)
            self._announce_capture_source(force=True)
        except Exception as exc:
            logger.exception("Cannot configure capture monitor")
            self._emit_result({
                'x': None, 'y': None, 'z': None, 'location': 'Unknown',
                'error': str(exc), 'capture_unavailable': True,
                't_capture': time.monotonic(),
            })

    @pyqtSlot()
    def _reload_ocr(self):
        """Rebuilds the OCR processor from the on-disk config.ini.

        Triggered by the `reload_requested` signal so it runs inside the
        worker thread, off the UI thread.
        """
        try:
            if not self._running:
                return
            # Re-read both paths (bundle defaults + user override), same
            # precedence as the initial boot read above.
            config.read([_bundle_config_path, _user_config_path], encoding="utf-8-sig")
            retry = self._tesseract_missing
            self._tesseract_missing = False
            if self.ocr is None:
                return
            signature = self._ocr_settings_signature()
            if not retry and signature == self._ocr_config_signature:
                return
            old = self.ocr
            new_ocr = _build_ocr_processor(config)
            self.ocr = new_ocr
            self._ocr_config_signature = signature
            try:
                old.shutdown()
            except Exception as exc:
                logger.warning("Old OCR shutdown failed: %s", exc)
            logger.info("OCR processor reloaded after Options save")
        except TesseractNotFoundError:
            self._tesseract_missing = True
            logger.error("Tesseract not found after reloading OCR settings")
        except Exception as exc:
            logger.error("OCR reload failed: %s", exc)

    @pyqtSlot()
    def stop(self):
        self._running = False
        self._awaiting_region_ack = None
        try:
            try:
                if self.capture is not None:
                    self.capture.stop()
            finally:
                if self.ocr is not None:
                    self.ocr.shutdown()
        except Exception:
            logger.exception("Worker cleanup failed")
        finally:
            self.stopped.emit()


def _fmt_ooc(ooc):
    """Transforms 'Stanton_1_Hurston' → 'Stanton 1 Hurston' for display."""
    if not ooc:
        return "?"
    return ooc.replace("_", " ").strip()


_ARROWS_8 = ("↑", "↗", "→", "↘", "↓", "↙", "←", "↖")

# A4 graded pitch: below this magnitude the vertical offset is treated as
# aligned and no ▲/▼ indicator is shown. Lower than the old binary 25°
# threshold because the indicator now carries the angle itself.
_PITCH_DEADBAND_DEG = 10.0


def _pitch_indicator(pitch_deg):
    """Graded vertical indicator for the nav arrow (A4).

    ``pitch_deg`` — signed degrees, positive = target/correction is *up*.
    Only meaningful for space POIs; callers pass ``None`` (or a 0 produced by
    ``_effective_dz``) for surface POIs, where altitude is ignored.

    Returns ``""`` within ``_PITCH_DEADBAND_DEG``, else a graded indicator with
    the magnitude rounded to whole degrees: ``▲N°`` (climb) / ``▼N°`` (dive).
    """
    if pitch_deg is None or abs(pitch_deg) < _PITCH_DEADBAND_DEG:
        return ""
    if pitch_deg > 0:
        return f"▲{pitch_deg:.0f}°"
    return f"▼{abs(pitch_deg):.0f}°"


def _world_arrow(abs_bearing):
    """8-direction navigation arrow to target (SC frame corrected).

    SC (OOC) Convention: Y+ = forward (↑), Y- = backward (↓),
    X- = right (→), X+ = left (←). X correction is already
    applied in calculate_absolute_bearing (yaw_deg uses -dx).

    Returns 'horizontal_arrow + graded vertical indicator' (``▲N°`` / ``▼N°``,
    see _pitch_indicator). Surface POIs have pitch 0 (Z ignored) so no vertical
    indicator is appended.

    Shown when the ship is stationary (no velocity vector available).
    """
    if not abs_bearing:
        return ""
    yaw_norm = (abs_bearing["yaw_deg"] + 360.0) % 360.0
    arrow_h = _ARROWS_8[int((yaw_norm + 22.5) / 45) % 8]
    return arrow_h + _pitch_indicator(abs_bearing["pitch_deg"])


_HEADING_FLIP_DEG = 60.0    # tick-to-tick velocity-heading swing above this is
                            # jitter/jockeying, not a smooth turn
_HEADING_RECOVER_S = 1.5    # show the stable world bearing for this long after


def _velocity_arrow(yaw_off, pitch_off=None):
    """Velocity-relative guidance arrow (car-GPS style).

    ``yaw_off``   — signed degrees: positive = target is to the right of the
                    current movement direction; negative = to the left.
    ``pitch_off`` — signed degrees or None; ignored for surface POIs.

    Returns a compact string showing the correction needed:
      - ``"↑"``      already heading toward the target (< 20°)
      - ``"→15°"``   turn right 15°
      - ``"←8°"``    turn left 8°
      - ``"↓"``      target is behind (> 150°) — U-turn needed
    A graded vertical indicator (``▲N°`` / ``▼N°``, see _pitch_indicator) is
    appended for space POIs; surface POIs pass ``pitch_off=None``.
    """
    parts = []
    abs_off = abs(yaw_off)
    if abs_off < 20.0:
        parts.append("↑")
    elif abs_off > 150.0:
        parts.append("↓")
    elif yaw_off > 0:
        parts.append(f"→{yaw_off:.0f}°")
    else:
        parts.append(f"←{abs_off:.0f}°")

    vert = _pitch_indicator(pitch_off)
    if vert:
        parts.append(vert)

    return " ".join(parts)


# Time→color anchors for OCR data aging.
# Linear RGB interpolation between these points (in seconds).
_AGE_STOPS = (
    (0.0,  (0x40, 0xff, 0x40)),   # bright green — fresh data
    (3.0,  (0xff, 0xee, 0x40)),   # yellow (3s)
    (7.0,  (0xff, 0xaa, 0x00)),   # orange (7s)
    (12.0, (0xff, 0x40, 0x40)),   # red — stale data
)

# Beyond this age, quick save via hotkey is rejected.
# Calibrated just before entering red → accepts green+yellow+orange.
_QUICK_SAVE_MAX_AGE_S = 9.0


def _age_to_color(age_s):
    """Linearly interpolates a HEX color from age (s) of last valid OCR.

    Green (0s) → yellow (1.5s) → orange (3s) → red (5s+). Progression
    depends only on elapsed time, not number of scans, to remain
    stable even when OCR frequency varies.
    """
    if age_s is None or age_s <= _AGE_STOPS[0][0]:
        r, g, b = _AGE_STOPS[0][1]
    elif age_s >= _AGE_STOPS[-1][0]:
        r, g, b = _AGE_STOPS[-1][1]
    else:
        for i in range(len(_AGE_STOPS) - 1):
            t0, c0 = _AGE_STOPS[i]
            t1, c1 = _AGE_STOPS[i + 1]
            if t0 <= age_s <= t1:
                t = (age_s - t0) / (t1 - t0)
                r = int(c0[0] + t * (c1[0] - c0[0]))
                g = int(c0[1] + t * (c1[1] - c0[1]))
                b = int(c0[2] + t * (c1[2] - c0[2]))
                break
    return f"#{r:02x}{g:02x}{b:02x}"


class _SavePOIDialog(QDialog):
    """Modal dialog prompting for a POI name, kind, category, and description.

    Surface kind defaults checked: most save-point hotkey presses happen
    while flying around a planet/moon, and surface POIs need horizontal-only
    distance to avoid altitude-inflated readings.
    """

    def __init__(self, freshness_level: int = 0, parent=None):
        super().__init__(parent)
        self._freshness_level = freshness_level
        self.setWindowTitle("Save Position")
        self.setModal(True)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.setMinimumWidth(440)

        border_colors = ["#19C28A", "#D9A368", "#FF7A45", "#E5484D"]
        border = border_colors[min(freshness_level, 3)]
        self.setStyleSheet(f"""
            QDialog {{
                background-color: #161B22;
                border: 1px solid {border};
                border-radius: 16px;
            }}
        """)

        layout = QVBoxLayout()
        layout.setSpacing(10)
        layout.setContentsMargins(20, 20, 20, 20)

        title = QLabel("SAVE POSITION")
        title.setFont(QFont(PADEK_DISPLAY_FONT, 11, QFont.Weight.ExtraBold))
        title.setStyleSheet("color: #EEF3F6; background: transparent;")
        layout.addWidget(title)

        layout.addWidget(QLabel("Point of interest name:"))
        self.name_input = QLineEdit()
        layout.addWidget(self.name_input)

        # Toggle Surface / Space (pill buttons)
        type_widget = QWidget()
        type_layout = QHBoxLayout(type_widget)
        type_layout.setSpacing(8)
        type_layout.setContentsMargins(0, 0, 0, 0)

        self.surface_btn = QPushButton("Surface (planet / moon)")
        self.surface_btn.setCheckable(True)
        self.surface_btn.setChecked(True)
        self.space_btn = QPushButton("Space (3D)")
        self.space_btn.setCheckable(True)

        for btn in (self.surface_btn, self.space_btn):
            btn.setFont(QFont(PADEK_DISPLAY_FONT, 8, QFont.Weight.ExtraBold))
            type_layout.addWidget(btn)

        self._type_group = QButtonGroup(self)
        self._type_group.addButton(self.surface_btn)
        self._type_group.addButton(self.space_btn)
        self._type_group.buttonClicked.connect(self._update_type_styles)
        self._update_type_styles(self.surface_btn)
        layout.addWidget(type_widget)

        layout.addWidget(QLabel("Category:"))
        self.category_combo = QComboBox()
        for slug, label in POI_CATEGORIES:
            self.category_combo.addItem(label, slug)
        layout.addWidget(self.category_combo)

        layout.addWidget(QLabel("Description (optional):"))
        self.desc_input = QLineEdit()
        self.desc_input.setPlaceholderText("Short note…")
        layout.addWidget(self.desc_input)

        button_row = QHBoxLayout()
        button_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        button_row.addWidget(cancel_btn)
        ok_btn = QPushButton("SAVE")
        ok_btn.setObjectName("btn_primary")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self.accept)
        button_row.addWidget(ok_btn)
        layout.addLayout(button_row)

        self.setLayout(layout)
        self.name_input.setFocus()

    def _update_type_styles(self, checked_btn):
        for btn in (self.surface_btn, self.space_btn):
            active = (btn is checked_btn)
            btn.setStyleSheet("""
                QPushButton {
                    background: rgba(25,194,138,0.12); color: #19C28A;
                    border: 1.5px solid rgba(25,194,138,0.5); border-radius: 999px;
                    padding: 8px 10px;
                    font-family: "Manrope"; font-weight: 800; font-size: 9px;
                }
            """ if active else """
                QPushButton {
                    background: transparent; color: #7E8B97;
                    border: 1px solid rgba(238,243,246,0.12); border-radius: 999px;
                    padding: 8px 10px;
                    font-family: "Manrope"; font-weight: 800; font-size: 9px;
                }
                QPushButton:hover { color: #B6C3CE; border-color: rgba(238,243,246,0.2); }
            """)

    # Compatibility: surface_radio/space_radio properties for existing callers
    @property
    def surface_radio(self):
        return self.surface_btn

    @property
    def space_radio(self):
        return self.space_btn

    def get_name(self):
        return self.name_input.text().strip()

    def get_kind(self):
        return "surface" if self.surface_btn.isChecked() else "space"

    def get_category(self):
        return self.category_combo.currentData() or ""

    def get_description(self):
        return self.desc_input.text().strip()


class _UnlockOverlay(QWidget):
    """Semi-transparent drag handle shown over the MFD when unlocked.

    Left-drag moves the parent window; right-click emits lock_requested.
    """

    lock_requested = pyqtSignal()

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("background-color: rgba(30, 30, 30, 190);")
        label = QLabel("UNLOCK - MOVE ME.\nRIGHT CLICK FOR SAVE", self)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setStyleSheet(
            "color: white; font-size: 10pt; font-weight: 800;"
            " background: transparent;"
        )
        lay = QVBoxLayout(self)
        lay.addWidget(label)
        self._drag_offset = None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = (
                event.globalPosition().toPoint()
                - self.parent().frameGeometry().topLeft()
            )
        elif event.button() == Qt.MouseButton.RightButton:
            self.lock_requested.emit()

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton and self._drag_offset:
            self.parent().move(
                event.globalPosition().toPoint() - self._drag_offset
            )

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = None


class GPSOverlay(QMainWindow):
    save_point_signal = pyqtSignal()
    trigger_worker = pyqtSignal()
    capture_selection_requested = pyqtSignal(str, int)
    capture_region_acknowledged = pyqtSignal(int, int)
    stop_worker = pyqtSignal()
    poi_data_updated = pyqtSignal(dict)   # emitted every OCR cycle with current coords

    def __init__(self):
        super().__init__()
        self.config_manager = ConfigManager()
        self.nav = NavigationEngine()
        self.is_visible = True
        self.current_data = {
            "x": None, "y": None, "z": None,
            "ooc": None, "location": "Unknown",
        }
        self._worker_busy = False
        self.options_window = None
        self.poi_manager_window = None
        self._capture_region = None
        self._capture_region_overlay = None
        self._capture_monitor_id = self.config_manager.get_capture_monitor_id()
        self._capture_epoch = 0
        self._capture_generation = 0
        self._capture_outline_ready = False
        self._capture_error = None
        self._quitting = False

        # EMA smoothing + stale OCR detection for target distance
        self._smoothed_distance_km = None
        self._last_raw_distance_km = None
        self._last_coord_ts = None
        self._ema_alpha = 0.4
        self._stale_threshold_s = 2.0

        # Distance below which we consider the target reached: the EMA is
        # bypassed and the raw OCR distance is shown directly. Configurable
        # via Navigation.arrival_radius_m in config.ini.
        self._arrival_radius_m = self.config_manager.get_arrival_radius_m()

        # Directional guidance based on velocity (car GPS style).
        # We sample position and derive movement direction. The Kalman tuning
        # knobs come from config.ini ([Kalman]) so they can be adjusted from the
        # Options dialog without editing source.
        self._velocity_tracker = self._build_velocity_tracker()
        self._last_known_ooc = None  # to detect frame change
        self._smoothed_yaw_off = None
        self._smoothed_pitch_off = None
        self._last_raw_yaw_off = None
        self._last_raw_pitch_off = None
        # Velocity-heading confidence: the last heading and a cooldown timestamp.
        # While the heading is jumpy (jockeying near the target) the overlay
        # shows the stable world bearing instead of a flipping turn arrow.
        self._last_vel_heading = None
        self._heading_unstable_until = 0.0

        # Optional per-tick navigation telemetry (off by default). Records a
        # JSONL trace of positions, dropouts and rejects for offline replay /
        # filter tuning. See src/telemetry.py and [Debug] record_telemetry.
        self._telemetry = create_session_recorder(
            self.config_manager.get_record_telemetry(),
            user_data_dir() / "logs",
        )

        # Snapshot of coordinates frozen at hotkey save press moment.
        # Preserves value even if OCR fails between press and dialog confirmation.
        # None = no save in progress via hotkey.
        self._save_snapshot = None

        # Rolling buffer of the last accepted positions (after velocity check).
        # The smoothed position used for distance/bearing is the per-axis
        # MEDIAN over this buffer — kills isolated 8↔6 or 0↔6 misreads on a
        # single decimal without affecting legitimate motion (median tracks
        # the cluster, ignores 1-2 outliers). 7 samples ≈ 1.4 s at 200 ms.
        self._pos_buffer = []  # list[tuple[x, y, z]]
        self._POS_BUFFER_SIZE = 7
        self._flight = TelemetryClient()
        self._credential_state = "unknown"
        self._flight_epoch = None
        self._last_flight_status = None
        self._last_raw_fix = None
        self._pending_zone = None
        self._bearing = BearingStabilizer()
        self._guidance_arrow = None
        self._last_arrow_turn = None
        self._arrow_status = None
        self._has_compass_correction = False
        self._beta = self.config_manager.use_game_telemetry()

        # Temporary message displayed in nav_label: (text, expire_monotonic_ts).
        self._overlay_message = None


        # UI — PADEK MFD frame
        self.central_widget = QWidget()
        self.central_widget.setStyleSheet("background-color: transparent;")

        outer = QVBoxLayout(self.central_widget)
        outer.setContentsMargins(0, 0, 0, 0)

        self._mfd = QFrame()
        self._mfd.setObjectName("mfd_frame")

        inner = QVBoxLayout(self._mfd)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(0)

        # Header
        header = QWidget()
        header.setFixedHeight(26)
        header.setStyleSheet("background: transparent;")
        h_layout = QHBoxLayout(header)
        h_layout.setContentsMargins(10, 5, 10, 5)
        h_layout.setSpacing(6)

        self._title_label = QLabel("SPACEDRIVE GPS")
        self._title_label.setFont(QFont(PADEK_DISPLAY_FONT, 7, QFont.Weight.ExtraBold))
        self._title_label.setStyleSheet("color: #7E8B97; background: transparent;")

        self._signal_bars = SignalBarsWidget()

        self._live_dot = QLabel("●")
        self._live_dot.setFont(QFont("Roboto", 7))
        self._live_dot.setFixedWidth(10)

        self._live_label = QLabel("LIVE")
        self._live_label.setFont(QFont(PADEK_DISPLAY_FONT, 7, QFont.Weight.ExtraBold))

        h_layout.addWidget(self._title_label)
        h_layout.addStretch()
        h_layout.addWidget(self._signal_bars)
        h_layout.addWidget(self._live_dot)
        h_layout.addWidget(self._live_label)

        inner.addWidget(header)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("background: rgba(238,243,246,18); border: none; max-height: 1px;")
        inner.addWidget(sep)

        # Coordinates
        self.pos_label = QLabel("Scanning…")
        self.pos_label.setFont(QFont("Consolas", 10))
        self.pos_label.setContentsMargins(10, 7, 10, 5)
        self.pos_label.setStyleSheet("color: #6FE8FF; background: transparent;")
        inner.addWidget(self.pos_label)

        self.flight_label = QLabel()
        self.flight_label.setFont(QFont("Consolas", 10, QFont.Weight.Bold))
        self.flight_label.setContentsMargins(10, 2, 10, 3)
        self.flight_label.setStyleSheet("color: #D9A368; background: transparent;")
        inner.addWidget(self.flight_label)

        self.sep2 = QFrame()
        self.sep2.setFrameShape(QFrame.Shape.HLine)
        self.sep2.setStyleSheet("background: rgba(238,243,246,12); border: none; max-height: 1px;")
        inner.addWidget(self.sep2)

        # Navigation
        self.nav_label = QLabel("NO TARGET")
        self.nav_label.setFont(QFont(PADEK_DISPLAY_FONT, 9, QFont.Weight.Bold))
        self.nav_label.setContentsMargins(10, 6, 10, 9)
        self.nav_label.setStyleSheet("color: #4F5965; background: transparent;")
        inner.addWidget(self.nav_label)

        outer.addWidget(self._mfd)
        self.setCentralWidget(self.central_widget)

        # Dot pulse timer
        self._dot_timer = QTimer()
        self._dot_timer.timeout.connect(self._tick_dot)
        self._dot_timer.start(600)
        self._dot_opacity = True

        self.init_window_properties()
        self._flight_timer = QTimer(self)
        self._flight_timer.timeout.connect(self._refresh_flight)
        self._apply_flight_mode()
        self.setup_tray_icon()
        self._setup_worker_thread()

        scan_interval = self.config_manager.get_scan_interval()
        self.timer = QTimer()
        self.timer.timeout.connect(self._request_update)
        self.timer.start(scan_interval)

        # Dedicated timer for visual color aging: independent of OCR rhythm,
        # guarantees smooth transition (green→orange→red) even if worker slows
        # or misses several scans in a row.
        self._color_refresh_timer = QTimer()
        self._color_refresh_timer.timeout.connect(self._tick_visual_refresh)
        self._color_refresh_timer.start(150)

        # Always-on-top safety net: SC borderless fullscreen and some games
        # steal Z-order despite WindowStaysOnTopHint. Re-raise periodically so
        # the overlay reappears within at most ~1 second of being hidden.
        self._stay_on_top_timer = QTimer()
        self._stay_on_top_timer.timeout.connect(self._reassert_on_top)
        self._stay_on_top_timer.start(1000)

        self.save_point_signal.connect(self.prompt_save_point)

        self.hotkey_listener = HotkeyListener(self.config_manager)
        # Hotkeys emitted from pynput thread → QueuedConnection to process on Qt thread
        self.hotkey_listener.toggle_overlay_triggered.connect(
            self.toggle_overlay, Qt.ConnectionType.QueuedConnection
        )
        self.hotkey_listener.open_options_triggered.connect(
            self.show_options_window, Qt.ConnectionType.QueuedConnection
        )
        self.hotkey_listener.save_position_triggered.connect(
            self._on_hotkey_save_position, Qt.ConnectionType.QueuedConnection
        )
        self.hotkey_listener.open_poi_manager_triggered.connect(
            self.show_poi_manager_window, Qt.ConnectionType.QueuedConnection
        )
        self.hotkey_listener.reset_gps_nav_triggered.connect(
            self.reset_velocity_tracker, Qt.ConnectionType.QueuedConnection
        )

        # Check for incomplete updates from a previous app crash/failure
        QTimer.singleShot(0, self._check_incomplete_update)

    def _check_incomplete_update(self):
        """Report actual helper outcomes and offer actionable crash recovery."""
        try:
            from update_manager import UpdateManager
            manager = UpdateManager(self.config_manager, self._get_current_app_version())
            metadata = manager.detect_incomplete_update()
            if manager.is_update_running(metadata):
                self.tray_icon.showMessage(
                    "Update Still Running",
                    "Wait for the update confirmation before reopening SpaceDrive GPS.",
                    QSystemTrayIcon.MessageIcon.Information, 6000,
                )
                self.quit_application()
                return
            result = manager.get_last_update_result()
            if result is not None and result.state in ("completed", "rolled_back"):
                text = (f"Update to {result.target_version} completed."
                        if result.state == "completed" else "The previous update was rolled back.")
                self.tray_icon.showMessage("SpaceDrive GPS Update", text,
                                          QSystemTrayIcon.MessageIcon.Information, 6000)
                manager.acknowledge_update_result()
            if metadata is not None:
                self._show_incomplete_update_dialog(manager, metadata)
                return
            self._check_startup_update(manager)
        except Exception:
            logger.exception("Could not check update recovery state")

    def _check_startup_update(self, manager=None):
        """Check once after startup only when explicitly enabled and no recovery is pending."""
        if (self._quitting or getattr(self, "_recovery_busy", False)
                or getattr(self, "_startup_update_checked", False)
                or not self.config_manager.get_check_on_startup()):
            return
        try:
            if manager is None:
                from update_manager import UpdateManager
                manager = UpdateManager(None, self._get_current_app_version())
            if manager.detect_incomplete_update() is not None or manager.is_update_running():
                return
            self._startup_update_checked = True
            self._startup_update_thread = retain_background_task(
                _UpdateCheckThread(self._get_current_app_version())
            )
            self._startup_update_thread.check_complete.connect(self._on_startup_update_available)
            self._startup_update_thread.check_failed.connect(self._on_startup_update_failed)
            self._startup_update_thread.finished.connect(self._on_startup_update_finished)
            self._startup_update_thread.start()
        except Exception:
            logger.exception("Could not start the automatic update check")

    def _on_startup_update_available(self, version, manifest):
        if (not version or self._quitting or getattr(self, "_recovery_busy", False)
                or not self.config_manager.get_check_on_startup()):
            return
        try:
            from update_transaction import normalize_version
            skipped = normalize_version(self.config_manager.get_last_skipped_version())
        except Exception:
            skipped = ""
        if version == skipped:
            return
        self.tray_icon.showMessage(
            "SpaceDrive GPS Update",
            f"Version {version} is available. Open Options > Updates to review it.",
            QSystemTrayIcon.MessageIcon.Information, 8000,
        )

    def _on_startup_update_failed(self, message):
        logger.warning("Automatic update check failed: %s", message)

    def _on_startup_update_finished(self):
        self._startup_update_thread = None

    def _get_current_app_version(self) -> str:
        """Read the version shipped with the running application."""
        from app_version import get_app_version
        return get_app_version()

    def _show_incomplete_update_dialog(self, manager, metadata):
        """Offer only recovery actions backed by a valid staged transaction."""
        msg = QMessageBox(self)
        msg.setWindowTitle("Update Recovery")
        msg.setIcon(QMessageBox.Icon.Warning)
        msg.setTextFormat(Qt.TextFormat.PlainText)
        msg.setText(
            f"The update from {metadata.current_version} to {metadata.target_version} "
            "did not finish. Resume the prepared update, restore the previous files, "
            "or download the full installer."
        )
        if metadata.errors:
            msg.setDetailedText("Errors:\n" + "\n".join(str(error) for error in metadata.errors))
        packaged = bool(getattr(sys, "frozen", False))
        resume_btn = msg.addButton("Resume Update", QMessageBox.ButtonRole.AcceptRole)
        resume_btn.setEnabled(packaged and manager.can_resume_interrupted_update(metadata))
        rollback_btn = msg.addButton("Roll Back", QMessageBox.ButtonRole.ActionRole)
        rollback_btn.setEnabled(packaged and manager.can_rollback_interrupted_update(metadata))
        installer_btn = msg.addButton("Download Installer", QMessageBox.ButtonRole.ActionRole)
        msg.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        self._bring_dialog_to_front(msg)
        msg.exec()
        selected = msg.clickedButton()
        if selected is resume_btn or selected is rollback_btn:
            self._start_update_recovery(manager, "resume" if selected is resume_btn else "rollback", metadata)
        elif selected is installer_btn:
            self._start_update_recovery(manager, "installer", metadata)

    def _start_update_recovery(self, manager, action, metadata=None):
        if getattr(self, "_recovery_busy", False) or self._quitting:
            return
        if not getattr(sys, "frozen", False):
            action = "installer"
        self._recovery_busy = True
        self._recovery_result = None
        self._recovery_action = action
        self._recovery_thread = retain_background_task(_UpdateRecoveryThread(manager, action, metadata))
        self._recovery_thread.complete.connect(self._on_update_recovery_result)
        self._recovery_thread.finished.connect(self._on_update_recovery_finished)
        self._recovery_thread.start()
        self.tray_icon.showMessage("Update Recovery", "Preparing the selected recovery action...",
                                  QSystemTrayIcon.MessageIcon.Information, 3000)

    def _on_update_recovery_result(self, success, message):
        self._recovery_result = (success, message)

    def _on_update_recovery_finished(self):
        from update_manager import UPDATE_PENDING
        self._recovery_thread = None
        self._recovery_busy = False
        success, message = self._recovery_result or (False, "Recovery preparation did not finish.")
        if self._quitting:
            return
        if success and message == UPDATE_PENDING:
            self.quit_application()
            return
        if success and self._recovery_action == "installer":
            from PyQt6.QtCore import QUrl
            from PyQt6.QtGui import QDesktopServices
            if not QDesktopServices.openUrl(QUrl(message)):
                self.tray_icon.showMessage("Update Recovery", "Could not open the installer download.",
                                          QSystemTrayIcon.MessageIcon.Warning, 6000)
            return
        msg = QMessageBox(self)
        msg.setWindowTitle("Update Recovery")
        msg.setIcon(QMessageBox.Icon.Information if success else QMessageBox.Icon.Warning)
        msg.setTextFormat(Qt.TextFormat.PlainText)
        msg.setText(message if not success else "Recovery finished. Restart SpaceDrive GPS to load the restored files.")
        self._bring_dialog_to_front(msg)
        msg.exec()

    def _on_hotkey_save_position(self):
        """Captures current coordinates at exact press moment.

        If OCR reading is too old (red), rejects save and displays
        message in overlay. Otherwise, freezes snapshot so value doesn't
        change while dialog remains open.
        """
        logger.debug("Hotkey 'save_position' detected")
        age = self._coord_age_s()
        if self.current_data.get("x") is None or age is None:
            self._show_overlay_message("No OCR position")
            return
        if age > _QUICK_SAVE_MAX_AGE_S:
            self._show_overlay_message("Quick save not possible")
            return
        self._save_snapshot = dict(self.current_data)
        self.save_point_signal.emit()

    def _show_overlay_message(self, text, duration_s=3.0):
        """Displays ephemeral message in nav_label in red."""
        self._overlay_message = (text, time.monotonic() + duration_s)
        self._refresh_nav_label()

    def _setup_worker_thread(self):
        self._worker_thread = QThread()
        self._worker = GPSWorker()
        self._worker.moveToThread(self._worker_thread)
        self.trigger_worker.connect(self._worker.process)
        self._worker.result_ready.connect(self._on_worker_result)
        self._worker.capture_region_changed.connect(
            self._on_capture_region_changed, Qt.ConnectionType.QueuedConnection
        )
        self.capture_selection_requested.connect(
            self._worker.configure_capture, Qt.ConnectionType.QueuedConnection
        )
        self.capture_region_acknowledged.connect(
            self._worker.acknowledge_capture_region, Qt.ConnectionType.QueuedConnection
        )
        self.stop_worker.connect(self._worker.stop, Qt.ConnectionType.QueuedConnection)
        self._worker.stopped.connect(
            self._worker_thread.quit, Qt.ConnectionType.DirectConnection
        )
        self._worker_thread.finished.connect(self._worker.deleteLater)
        self._worker_thread.finished.connect(self._finish_quit)
        self._worker_thread.start()

    def _on_capture_region_changed(self, change):
        """Hide the previous outline and acknowledge a new physical capture ROI."""
        if self._quitting or change['epoch'] != self._capture_epoch:
            return
        self._capture_generation = change['generation']
        self._capture_outline_ready = False
        if self._capture_region_overlay is not None:
            self._capture_region_overlay.hide()
        region = change['region']
        self._capture_region = dict(region) if region is not None else None
        self._capture_error = change['error']
        self._reset_capture_navigation()
        self._apply_capture_region_setting()
        # Return to the UI event loop before allowing a grab. The new outline
        # remains hidden until that first frame finishes, even when OCR fails.
        epoch, generation = change['epoch'], change['generation']
        QTimer.singleShot(0, lambda: self.capture_region_acknowledged.emit(epoch, generation))

    def _reset_capture_navigation(self):
        """Forget measurements from the previous display, retaining the target."""
        self.current_data = {
            'x': None, 'y': None, 'z': None, 'ooc': None, 'location': 'Unknown',
        }
        self._pos_buffer.clear()
        self._last_raw_fix = None
        self._pending_zone = None
        self._reset_bearing()
        self._velocity_tracker.reset()
        self._last_coord_ts = None
        self._last_known_ooc = None
        self._smoothed_distance_km = None
        self._last_raw_distance_km = None
        self._smoothed_yaw_off = None
        self._smoothed_pitch_off = None
        self._last_raw_yaw_off = None
        self._last_raw_pitch_off = None
        self._last_vel_heading = None
        self._heading_unstable_until = 0.0
        self._save_snapshot = None
        self._overlay_message = None
        self.nav.reset_zone_tracking()
        self.pos_label.setText('Capture monitor unavailable' if self._capture_error else 'Scanning…')
        self.poi_data_updated.emit(dict(self.current_data))
        self._refresh_pos_color()
        self._refresh_nav_label()

    def _apply_capture_monitor_setting(self):
        monitor_id = self.config_manager.get_capture_monitor_id()
        if monitor_id == self._capture_monitor_id:
            return
        self._capture_monitor_id = monitor_id
        self._capture_epoch += 1
        self._capture_generation = 0
        self._capture_outline_ready = False
        self._capture_region = None
        self._capture_error = None
        # The new request owns the busy flag. Results from the previous epoch
        # cannot clear it or seed navigation while the queued switch is pending.
        self._worker_busy = True
        self._apply_capture_region_setting()
        self._reset_capture_navigation()
        self.capture_selection_requested.emit(monitor_id, self._capture_epoch)

    def _apply_capture_region_setting(self):
        """Show the optional capture outline without taking focus from the game."""
        enabled = self.config_manager.get_show_capture_region()
        if (not enabled or not self.is_visible or self._capture_region is None
                or not self._capture_outline_ready):
            if self._capture_region_overlay is not None:
                self._capture_region_overlay.hide()
            return
        if self._capture_region_overlay is None:
            self._capture_region_overlay = CaptureRegionOverlay(self)
        self._capture_region_overlay.set_capture_region(self._capture_region)
        self._capture_region_overlay.show()

    def _request_update(self):
        if self._worker_busy or self._quitting:
            return
        self._worker_busy = True
        self.trigger_worker.emit()

    def _on_worker_result(self, data):
        if self._quitting or data.get('capture_epoch', 0) != self._capture_epoch:
            return
        if data.get('capture_generation', 0) != self._capture_generation:
            return
        self._worker_busy = False
        self._capture_outline_ready = True
        self._apply_capture_region_setting()
        # Use the same stream epoch for the speed gate and its diagnostic record.
        flight = self._flight.snapshot()
        if data.get("x") is None or data.get("error") or data.get("capture_unavailable"):
            self._pending_zone = None
        if data.get('capture_unavailable'):
            self._capture_error = data['error']
            self.pos_label.setText('Capture monitor unavailable')
            self._record_telemetry(data, "no_read", flight, reason="capture_unavailable")
            self._refresh_pos_color()
            self._refresh_nav_label()
            return
        self._capture_error = None

        # Measurement time stamped at capture (see ScreenCapture.capture).
        # Fed to the velocity tracker so dt reflects the frame interval, not the
        # variable OCR-handling latency on this thread.
        t_capture = data.get("t_capture")
        if t_capture is None:
            t_capture = time.monotonic()

        if data.get("tesseract_missing"):
            self.pos_label.setText("Tesseract not found\nCheck Settings > OCR")
        if "error" in data:
            # Keep the last reading on transient capture or recognition failures.
            self._coast_guidance(t_capture)
            self._record_telemetry(data, "no_read", flight, reason="ocr_error")
            self._refresh_pos_color()
            self._refresh_nav_label()
            return

        # A scan returning None must NOT erase last known value.
        # We only update current_data + text if OCR actually read a position.
        if data["x"] is not None:
            raw_pos = (data["x"], data["y"], data["z"])
            gate = {}
            accepted, reason = self._filter_position(data, raw_pos, t_capture, flight, gate)
            if accepted is None:
                self._coast_guidance(t_capture)
                self._record_telemetry(data, "rejected", flight, reason=reason, gate=gate)
                self._refresh_pos_color()
                self._refresh_nav_label()
                return

            data = accepted
            self.current_data = data
            self.pos_label.setText(
                f"X: {data['x']:>10.2f}   Y: {data['y']:>10.2f}\n"
                f"Z: {data['z']:>10.2f}"
            )
            self._last_coord_ts = t_capture
            self.poi_data_updated.emit(data)

            # Updates target zone tracking (lock after 1st match,
            # grace period 3 min otherwise — see NavigationEngine).
            self.nav.update_zone_tracking(data)

            self._update_bearing_state(data)

            dist_km = self.nav.calculate_distance(data)
            if dist_km is None:
                # Distance temporarily unavailable (e.g., OOC misread this tick)
                # — keep last known value rather than clearing display.
                # Temporal coloring already signals data freshness.
                pass
            elif (
                not self._velocity_tracker.is_moving
                or self._smoothed_distance_km is None
            ):
                self._smoothed_distance_km = dist_km
            elif dist_km * 1000.0 < self._arrival_radius_m:
                # Within arrival radius: bypass EMA so the readout matches the
                # raw OCR distance exactly. Configurable via Navigation.arrival_radius_m.
                self._smoothed_distance_km = dist_km
            else:
                # Snap-on-large-jump: when arriving at target, tracker takes
                # 1-2s to set is_moving=False, and EMA lags (e.g., target
                # shows 4.68km when at 18m). If relative gap is large, bypass EMA.
                prev = self._smoothed_distance_km
                relative_jump = abs(dist_km - prev) / max(prev, 0.001)
                if relative_jump > 0.3:
                    self._smoothed_distance_km = dist_km
                else:
                    a = self._ema_alpha
                    self._smoothed_distance_km = a * dist_km + (1 - a) * prev
            self._last_raw_distance_km = dist_km
            self._update_surface_bearing(flight, t_capture)
            # A brief fix can disappear before the next 50 ms instrument tick.
            if self._guidance_arrow is not None and not self._has_compass_correction:
                self._refresh_flight(flight)

            self._record_telemetry(data, "ok", flight, raw_pos=raw_pos, gate=gate)
        else:
            # OCR ran but parsed no coordinates (flare / scenery occlusion /
            # partial HUD): a genuine dropout — dead-reckon, then record it.
            self._coast_guidance(t_capture)
            self._record_telemetry(data, "no_read", flight, reason="no_coords")

        # Always refresh color (aging), even without new data.
        self._refresh_pos_color()
        self._refresh_nav_label()

    def _record_telemetry(self, data, status, flight, reason=None, raw_pos=None, gate=None):
        """Append one navigation telemetry record (no-op when disabled).

        ``status`` is one of ``"ok"`` (accepted read), ``"rejected"`` (misread
        caught by the plausibility gate) or ``"no_read"`` (OCR dropout — flare
        / occlusion / error). ``raw_pos`` is the OCR ``(x, y, z)`` *before*
        median smoothing — the raw input an offline filter must replay.
        """
        rec = self._telemetry
        if rec is None:
            return
        tgt = self.nav.target
        t_capture = data.get("t_capture")
        sample = sample_at_capture(flight, t_capture) if self._beta else None
        heading = sample.heading_deg if sample else None
        bearing = self._surface_bearing(flight, sample) if sample and status == "ok" else None
        gate = gate or {}
        filtered = self.current_data if status == "ok" else {}
        if raw_pos is not None:
            rx, ry, rz = raw_pos
        else:
            rx, ry, rz = data.get("x"), data.get("y"), data.get("z")
        rec.record(
            t_capture=t_capture,
            status=status,
            reason=reason,
            x=rx, y=ry, z=rz,
            filtered_x=filtered.get("x"), filtered_y=filtered.get("y"), filtered_z=filtered.get("z"),
            ooc=data.get("ooc"),
            location=data.get("location"),
            target=(tgt.get("name") if tgt else None),
            # Guidance fields are only meaningful with an active target — log
            # null otherwise so a stale smoothed value never pollutes the trace.
            yaw_off=(self._smoothed_yaw_off if tgt else None),
            pitch_off=(self._smoothed_pitch_off if tgt else None),
            dist_km=(self._smoothed_distance_km if tgt else None),
            speed_km_s=round(self._velocity_tracker.speed_km_s, 6),
            mode="beta" if self._beta else "live",
            arrival_radius_m=self._arrival_radius_m,
            planetary=sample.planetary if sample else None,
            telemetry_status=flight.status,
            telemetry_epoch=flight.epoch,
            t_telemetry=sample.t if sample else None,
            telemetry_offset_ms=round((sample.t - t_capture) * 1000, 3) if sample else None,
            hdg_deg=heading,
            raw_brg_deg=self._bearing.raw if bearing is not None else None,
            brg_deg=bearing,
            zone_pending=bool(gate.get("zone_pending")),
            heading_correction_deg=heading_correction_deg(bearing, heading),
            ship_speed_m_s=sample.speed_m_s if sample else None,
            ocr_displacement_m=gate.get("ocr_displacement_m"),
            travel_limit_m=gate.get("travel_limit_m"),
            fix_interval_s=gate.get("fix_interval_s"),
            integrity=self._velocity_tracker.integrity,
            coord_age_s=self._coord_age_s(),
        )

    def _apply_telemetry_setting(self):
        """Enable/disable the telemetry recorder to match config, live.

        Lets the Options → Debug toggle take effect without an app restart:
        opens a fresh session file when turned on, closes it when turned off.
        """
        want = self.config_manager.get_record_telemetry()
        have = self._telemetry is not None
        if want and not have:
            self._telemetry = create_session_recorder(True, user_data_dir() / "logs")
        elif not want and have:
            self._telemetry.close()
            self._telemetry = None

    def _coord_age_s(self):
        """Age (s) of last valid OCR, or None if none yet."""
        if self._last_coord_ts is None:
            return None
        return time.monotonic() - self._last_coord_ts

    # Speed caps between two scans (km/s). SC outside-atmosphere top speed
    # is **1.4 km/s per axis**. The cap is intentionally loose (7× the
    # physical max) so we let through the common 8↔6 unit-digit OCR
    # confusion (≈2 km swing → 10 km/s at 200 ms scan) — the rolling-median
    # buffer (F4, last 7 samples) absorbs those isolated outliers without
    # us having to reject the frame. The cap still catches:
    #   • 0↔6 hundreds digit (60 km swing → 300 km/s)
    #   • Catastrophic digit drops / extra digits (≥ 100 km)
    #   • Sign drops not already caught by the sign-flip mirror gate
    # 3D-norm cap stays ~1.5× the per-axis cap for diagonal headroom.
    # Quantum jumps trigger an OOC change which bypasses these gates.
    _MAX_PLAUSIBLE_SPEED_KM_S = 10.0
    _MAX_PLAUSIBLE_3D_SPEED_KM_S = 15.0
    # Absolute per-axis delta cap regardless of scan interval. A jump of
    # ≥ 4 km on a single axis without an OOC change is always an OCR error
    # (e.g. '6'↔'0' confusion in the tens digit: 16.xx → 10.xx = 6 km).
    # Legitimate max-speed flight at 1.4 km/s for 3 s = 4.2 km, so the cap
    # is set at 4 km — just below that and well above the 2 km 8↔6 artifact.
    _MAX_PLAUSIBLE_AXIS_DELTA_KM = 4.0
    # Tightest gap allowed when a sign flips on one axis. A '-748.27' read
    # as '748.27' produces |new + cur| = 0; we treat anything ≤ 5 km of
    # mirror-equality as a near-certain digit-1 sign drop and reject without
    # even needing the velocity gate.
    _SIGN_FLIP_MIRROR_TOL_KM = 5.0

    def _confirm_zone(self, key, raw_pos, t_capture, flight):
        """Only change coordinate frames after two consistent Beta readings."""
        pending = self._pending_zone
        self._pending_zone = None
        if not key or key == "unknown":
            return False
        if pending:
            candidate, epoch, when, point = pending
            if candidate == key and epoch == flight.epoch and 0 < t_capture - when <= 2.0:
                bound = travel_limit_km(flight.samples, when, t_capture)
                if bound is None:
                    bound = self._MAX_PLAUSIBLE_3D_SPEED_KM_S * (t_capture - when)
                if math.dist(point, raw_pos) <= bound:
                    return True
        self._pending_zone = (key, flight.epoch, t_capture, raw_pos)
        return False

    def _filter_position(self, data, raw_pos, t_capture, flight, gate):
        """Validate a fix before it reaches the median, POI manager or guidance."""
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in raw_pos):
            self._pending_zone = None
            return None, "invalid_coordinates"
        zone = data.get("ooc")
        changed_zone = zone and self._last_known_ooc and not _zones_match(zone, self._last_known_ooc)
        previous = self._last_raw_fix
        if previous and t_capture <= previous[0]:
            return None, "out_of_order"
        new_epoch = self._flight_epoch != flight.epoch
        # A misread zone must not clear the last fix before the speed check.
        if self._beta and previous and self._last_known_ooc:
            key = _normalize_zone(zone)
            changed_zone = key != _normalize_zone(self._last_known_ooc)
            if not changed_zone:
                self._pending_zone = None
            elif self._confirm_zone(key, raw_pos, t_capture, flight):
                self.nav.reset_zone_tracking()
            else:
                gate["zone_pending"] = True
        limit = None
        if self._beta and previous and not new_epoch and (not changed_zone or gate.get("zone_pending")):
            limit = travel_limit_km(flight.samples, previous[0], t_capture)
            if limit is not None:
                displacement = math.dist(previous[1], raw_pos)
                gate.update(ocr_displacement_m=displacement * 1000, travel_limit_m=limit * 1000,
                            fix_interval_s=t_capture - previous[0])
                if displacement > limit:
                    return None, "telemetry_speed"
        if gate.get("zone_pending"):
            return None, "zone_pending"
        if changed_zone or new_epoch or (previous and t_capture - previous[0] > 5.0):
            self._reset_bearing(clear_arrow=bool(changed_zone))
            self._pending_zone = None
            self._velocity_tracker.reset()
            self._pos_buffer.clear()
            self._last_raw_fix = previous = None
            self._last_vel_heading = None
            self._heading_unstable_until = 0.0
            self._smoothed_distance_km = None
        self._flight_epoch = flight.epoch
        if limit is None and previous and self._is_velocity_implausible(data, t_capture):
            return None, "implausible_velocity"

        # A speed-checked moving fix should not lag behind a seven-scan median.
        # At rest a short median still suppresses position jitter.
        window = self._POS_BUFFER_SIZE
        if limit is not None:
            at_capture = sample_at_capture(flight, t_capture)
            window = 3 if at_capture and at_capture.speed_m_s < 1.0 else 1
        candidate = (self._pos_buffer + [raw_pos])[-window:]
        mid = len(candidate) // 2
        x, y, z = (sorted(axis)[mid] for axis in zip(*candidate))
        if not self._velocity_tracker.add_sample(x, y, z, t_capture):
            return None, "kalman"
        self._pos_buffer = candidate
        self._last_raw_fix = (t_capture, raw_pos)
        if zone:
            self._last_known_ooc = zone
        return dict(data, x=x, y=y, z=z), None

    def _is_velocity_implausible(self, new_data, t_capture):
        """True if new position implies a physically impossible jump.

        Three independent gates (any one of which triggers rejection):
          1. **Sign-flip mirror** — a single axis crosses zero while the
             reflected magnitude matches the previous reading to within
             ``_SIGN_FLIP_MIRROR_TOL_KM``. This catches the typical
             ``-748.27 → 748.27`` sign-drop without needing dt.
          2. **Per-axis speed cap** — each of dx/dy/dz divided by dt must
             stay under ``_MAX_PLAUSIBLE_SPEED_KM_S``. Rejecting per-axis
             prevents a 60 km jump on Y (the classic ``-103 → -163`` 0↔6
             confusion in the hundreds digit) from being averaged out by
             two quiet axes the way the 3D norm would.
          3. **3D-norm speed cap** — kept as a backstop for legitimate
             diagonal moves that pass per-axis but accumulate fast.

        Tolerates:
          - first scan (no reference) → False;
          - OOC change (legitimate teleport via QT) → False;
          - long time gap (> 5 s, we may have missed a jump) → False.
        """
        if self.current_data.get("x") is None or self._last_coord_ts is None:
            return False
        # OOC change: don't compare, frame changed.
        new_ooc = new_data.get("ooc")
        cur_ooc = self.current_data.get("ooc")
        if new_ooc and cur_ooc and not _zones_match(new_ooc, cur_ooc):
            return False
        dt = t_capture - self._last_coord_ts
        if dt <= 0 or dt > 5.0:
            return False

        cur_x, cur_y, cur_z = (
            self.current_data["x"], self.current_data["y"], self.current_data["z"],
        )
        new_x, new_y, new_z = new_data["x"], new_data["y"], new_data["z"]

        # Gate 1 — sign-flip mirror on a single axis.
        flip_tol = self._SIGN_FLIP_MIRROR_TOL_KM
        for axis, cur, new in (("X", cur_x, new_x), ("Y", cur_y, new_y), ("Z", cur_z, new_z)):
            if (cur * new) < 0 and abs(abs(cur) - abs(new)) < flip_tol:
                logger.warning(
                    f"OCR rejection: sign-flip on {axis} "
                    f"({cur:.4f} → {new:.4f}), mirror gap {abs(abs(cur)-abs(new)):.4f} km"
                )
                return True

        # Gate 2a — absolute per-axis delta cap (dt-independent).
        # Catches the '6'↔'0' tens-digit confusion (16.xx → 10.xx = 6 km)
        # when the scan gap is long enough that the speed gate alone misses it.
        abs_delta_cap = self._MAX_PLAUSIBLE_AXIS_DELTA_KM
        for axis, cur, new in (("X", cur_x, new_x), ("Y", cur_y, new_y), ("Z", cur_z, new_z)):
            delta = abs(new - cur)
            if delta > abs_delta_cap:
                logger.warning(
                    f"OCR rejection: absolute {axis}-axis jump {delta:.2f} km "
                    f"({cur:.4f} → {new:.4f}) exceeds {abs_delta_cap} km cap"
                )
                return True

        # Gate 2b — per-axis speed cap.
        per_axis_cap = self._MAX_PLAUSIBLE_SPEED_KM_S
        for axis, cur, new in (("X", cur_x, new_x), ("Y", cur_y, new_y), ("Z", cur_z, new_z)):
            axis_speed = abs(new - cur) / dt
            if axis_speed > per_axis_cap:
                logger.warning(
                    f"OCR rejection: implausible {axis}-axis speed {axis_speed:.1f} km/s "
                    f"(Δ{axis}={new - cur:+.2f} km in {dt:.2f} s)"
                )
                return True

        # Gate 3 — 3D-norm speed cap (slightly higher than per-axis to
        # accommodate sqrt(3)× the per-axis maximum on diagonal travel).
        dx, dy, dz = new_x - cur_x, new_y - cur_y, new_z - cur_z
        dist_km = (dx * dx + dy * dy + dz * dz) ** 0.5
        speed = dist_km / dt
        if speed > self._MAX_PLAUSIBLE_3D_SPEED_KM_S:
            logger.warning(
                f"OCR rejection: implausible 3D speed {speed:.1f} km/s "
                f"(Δ={dist_km:.2f} km in {dt:.2f} s)"
            )
            return True
        return False

    # Max age (s) of the last real OCR read for which we still extrapolate
    # the displayed position from the smoothed velocity vector. Past this,
    # the velocity estimate becomes stale (turns, decelerations) so we
    # freeze the label and let it age into red.
    _EXTRAPOLATION_MAX_AGE_S = 3.0

    def _tick_visual_refresh(self):
        """Recolors pos_label and nav_label without triggering OCR.

        Decoupled from worker so green→orange→red transition remains
        smooth independent of cadence or OCR failures.

        While OCR is between successful reads (age 0.3-3 s), we
        extrapolate the displayed position from the last known coords +
        the smoothed velocity vector. The user sees a smoothly ticking
        readout even when OCR drops a frame, and the colour still ages
        toward red so the data freshness signal isn't lost.
        ``current_data`` is intentionally NOT updated — only the visible
        label — so the next real read's velocity calculation remains
        anchored to the last true position.
        """
        self._refresh_pos_color()
        self._refresh_nav_label()
        self._extrapolate_position_label()

    def _extrapolate_position_label(self):
        """Fill the gap between successful OCR reads with velocity-based
        extrapolation. See ``_tick_visual_refresh``."""
        if self.current_data.get("x") is None or self._last_coord_ts is None:
            return
        age = time.monotonic() - self._last_coord_ts
        if age < 0.3 or age > self._EXTRAPOLATION_MAX_AGE_S:
            return
        if not self._velocity_tracker.is_moving:
            return
        v = self._velocity_tracker.velocity
        if v is None:
            return
        vx, vy, vz = v
        ext_x = self.current_data["x"] + vx * age
        ext_y = self.current_data["y"] + vy * age
        ext_z = self.current_data["z"] + vz * age
        self.pos_label.setText(
            f"X: {ext_x:>10.2f}   Y: {ext_y:>10.2f}\n"
            f"Z: {ext_z:>10.2f}"
        )

    def _refresh_pos_color(self):
        """Updates MFD border, signal bars, dot, and coordinate color based on OCR age."""
        age = self._coord_age_s()
        level = _padek_freshness_level(age)

        age_val = age if age is not None else 999
        border_color = _padek_interp(_PADEK_BORDER_STOPS, age_val)
        coord_color  = _padek_interp(_PADEK_COORD_STOPS,  age_val)
        label_texts  = ["FRESH" if self._beta else "LIVE", "AGING", "STALE", "LOST"]
        label_text   = label_texts[level]

        if age is None:
            text = self.pos_label.text()
            if not text or text in ("Scanning...", "Scanning…"):
                self.pos_label.setText("Scanning…")

        # Keep the panel opaque; setWindowOpacity controls overall transparency.
        self._mfd.setStyleSheet(f"""
            QFrame#mfd_frame {{
                background-color: #0E1216;
                border: 1px solid {border_color};
                border-radius: 6px;
            }}
        """)

        # Signal bars
        self._signal_bars.set_level(level)

        # LIVE/AGING/STALE/LOST label
        self._live_dot.setStyleSheet(f"color: {border_color}; background: transparent;")
        self._live_label.setStyleSheet(
            f"color: {border_color}; background: transparent; "
            f"font-family: '{PADEK_DISPLAY_FONT}'; font-weight: 800; font-size: 7pt;"
        )
        self._live_label.setText(label_text)

        # Coordinate text color
        self.pos_label.setStyleSheet(
            f"color: {coord_color}; background: transparent; "
            "font-family: 'Consolas'; font-size: 10pt;"
        )

    def _tick_dot(self):
        """Pulses the live dot opacity when signal is LIVE."""
        age = self._coord_age_s()
        if age is not None and age < 3.0:
            col = "#19C28A"
            opacity = "1.0" if self._dot_opacity else "0.4"
            self._live_dot.setStyleSheet(
                f"color: {col}; background: transparent; opacity: {opacity};"
            )
            self._dot_opacity = not self._dot_opacity

    def _update_bearing_state(self, data):
        """Compute track guidance only after the tracker accepted the fix."""
        velocity = self._velocity_tracker.velocity if self._velocity_tracker.is_moving else None

        if velocity is None or self.nav.target is None:
            self._smoothed_yaw_off = None
            self._smoothed_pitch_off = None
            self._last_raw_yaw_off = None
            self._last_raw_pitch_off = None
            return

        # Require meaningful horizontal speed before trusting yaw direction.
        # Total 3D speed can exceed is_moving threshold while flying nearly
        # vertically — horizontal components are then OCR jitter, not heading.
        vx, vy, _ = velocity
        vel_horiz = math.hypot(vx, vy)
        if vel_horiz < self._velocity_tracker.MIN_SPEED_KM_S:
            self._smoothed_yaw_off = None
            self._smoothed_pitch_off = None
            self._last_raw_yaw_off = None
            self._last_raw_pitch_off = None
            return

        bearing = calculate_velocity_bearing(velocity, data, self.nav.target)
        if bearing is None:
            return
        yaw_off, pitch_off = bearing

        # Track velocity-heading stability: a large tick-to-tick swing means the
        # player is jockeying / the heading is jittery, so flag a cooldown during
        # which _refresh_nav_label shows the stable world bearing instead.
        vel_heading = math.degrees(math.atan2(-vx, vy))
        if self._last_vel_heading is not None:
            dh = abs(((vel_heading - self._last_vel_heading + 180.0) % 360.0) - 180.0)
            if dh > _HEADING_FLIP_DEG:
                self._heading_unstable_until = time.monotonic() + _HEADING_RECOVER_S
        self._last_vel_heading = vel_heading

        # VelocityTracker already applies EMA to the velocity vector itself,
        # so yaw_off is already smoothed. A second EMA here adds 1-2 s of lag
        # when changing direction and was causing stale arrows (e.g. ←112° when
        # already flying straight). Assign directly.
        self._smoothed_yaw_off = yaw_off
        self._smoothed_pitch_off = pitch_off
        self._last_raw_yaw_off = yaw_off
        self._last_raw_pitch_off = pitch_off

    def _velocity_heading_confident(self):
        """True when the velocity heading is steady enough to drive the turn
        arrow. After a large heading swing (jockeying / jitter) we stay
        un-confident for HEADING_RECOVER_S and show the stable world bearing."""
        return time.monotonic() >= self._heading_unstable_until

    def _coast_guidance(self, t_capture):
        """Dead-reckon guidance for a tick with no accepted OCR fix.

        Advances the Kalman filter with no measurement (predict-only) and, while
        still within the coast window, refreshes distance + the velocity arrow
        from the predicted position so guidance survives a brief OCR dropout
        (flare / scenery occlusion). Beyond the coast window the arrow is dropped.
        """
        vt = self._velocity_tracker
        if t_capture is not None:
            vt.predict_only(t_capture)
        if not self.nav.target:
            return
        if vt.integrity == "LOST":
            # Stop predicting the velocity-based guidance. The optional
            # ship dial retains its own display-only last known direction.
            self._smoothed_yaw_off = None
            self._smoothed_pitch_off = None
            return
        pos = vt.position
        if pos is None:
            return
        pos_dict = {
            "x": pos[0], "y": pos[1], "z": pos[2],
            "ooc": self.current_data.get("ooc"),
        }
        dist = self.nav.calculate_distance(pos_dict)
        if dist is not None:
            self._smoothed_distance_km = dist
        vel = vt.velocity if vt.is_moving else None
        if vel is not None:
            bearing = calculate_velocity_bearing(vel, pos_dict, self.nav.target)
            if bearing is not None:
                self._smoothed_yaw_off, self._smoothed_pitch_off = bearing

    def _apply_flight_mode(self):
        self._beta = self.config_manager.use_game_telemetry()
        self._reset_bearing()
        self._configure_guidance_arrow()
        self._title_label.setText("SPACEDRIVE GPS   BETA" if self._beta else "SPACEDRIVE GPS")
        self.flight_label.setVisible(self._beta)
        self._apply_compact_mode(self._compact_mode)
        if self._beta:
            self._credential_state = "unavailable"
            try:
                passphrase = load_passphrase()
                if passphrase:
                    self._credential_state = "saved"
                    self._flight.start(passphrase)
                else:
                    if passphrase is not None:
                        self._credential_state = "missing"
                    self._flight.stop()
            except Exception as exc:
                # Exceptions escaping a Qt slot terminate the Windows GUI.
                # Keep OCR usable even when the optional transport fails.
                logger.error("Telemetry startup failed (%s), using OCR", type(exc).__name__)
                self._flight.stop()
            self._flight_timer.start(50)
        else:
            self._flight_timer.stop()
            self._flight.stop()
        self._refresh_pos_color()
        self._refresh_flight()

    def _configure_guidance_arrow(self):
        cfg = self.config_manager
        if not self._beta or not cfg.get_arrow_enabled():
            self._last_arrow_turn = None
            self._arrow_status = None
            if self._guidance_arrow is not None:
                self._guidance_arrow.close()
                self._guidance_arrow.deleteLater()
                self._guidance_arrow = None
            return
        if self._guidance_arrow is None:
            self._guidance_arrow = GuidanceArrow(self)
            self._guidance_arrow.position_changed.connect(cfg.set_arrow_position)
        self._guidance_arrow.set_scale(cfg.get_arrow_scale())
        self._guidance_arrow.set_locked(cfg.get_arrow_locked())
        self._guidance_arrow.set_position(*cfg.get_arrow_position())

    def _reset_bearing(self, *, clear_arrow=False):
        self._bearing.reset()
        self._has_compass_correction = False
        if clear_arrow:
            self._last_arrow_turn = None
            if self._guidance_arrow is not None:
                self._guidance_arrow.set_guidance(None)

    def _update_surface_bearing(self, flight, t_capture):
        """One BRG update per accepted OCR frame, independent of the HDG timer."""
        sample = sample_at_capture(flight, t_capture) if self._beta else None
        arrived = (self._smoothed_distance_km is not None
                   and self._smoothed_distance_km * 1000 < self._arrival_radius_m)
        if not sample or not sample.planetary or self._smoothed_distance_km is None or arrived:
            self._reset_bearing(clear_arrow=arrived)
            return
        raw = compass_bearing_deg(self.current_data, self.nav.target)
        self._bearing.update(raw, t_capture, sample.speed_m_s, self.nav.target)

    def _surface_bearing(self, snapshot, sample):
        """Only bridge a short OCR dropout at rest, never a lost game stream."""
        age = self._coord_age_s()
        if (not sample.planetary or snapshot.epoch != self._flight_epoch
                or self._bearing.target is not self.nav.target
                or self._capture_error or age is None or age >= self._stale_threshold_s
                or self._smoothed_distance_km is None
                or self._smoothed_distance_km * 1000 < self._arrival_radius_m):
            return None
        integrity = self._velocity_tracker.integrity
        if integrity == "FRESH" or (
                integrity == "COASTING" and self._bearing.at_rest and sample.speed_m_s < 1
                and age < 1.25 and self._pending_zone is None):
            return self._bearing.value
        return None

    def _missing_guidance_input(self, snapshot, sample):
        """Explain an unavailable turn without relaxing the navigation filters."""
        age = self._coord_age_s()
        if self._capture_error or age is None or age >= self._stale_threshold_s:
            return "GPS"
        if sample is None or sample.heading_deg is None:
            return "HDG"
        if not sample.planetary:
            return "ALT"
        if _normalize_zone(self.current_data.get("ooc")) != _normalize_zone(self.nav.target.get("ooc")):
            return "ZONE"
        if self._velocity_tracker.integrity != "FRESH":
            return "GPS"
        if snapshot.epoch != self._flight_epoch or not sample_at_capture(snapshot, self._last_coord_ts):
            return "SYNC"
        return "BRG"

    def _refresh_guidance_arrow(self, correction, snapshot, sample):
        """Only the dial can hold a previous turn. Never feed it into BRG or the log."""
        arrow = self._guidance_arrow
        if arrow is None:
            return
        target = self.nav.target
        if self._last_arrow_turn is not None and self._last_arrow_turn[0] is not target:
            self._last_arrow_turn = None
        # A predicted distance during an outage cannot establish arrival.
        arrived = (self._last_raw_distance_km is not None
                   and self._last_raw_distance_km * 1000 < self._arrival_radius_m)
        reason = None
        if not target or target.get("kind") != "surface" or arrived:
            self._last_arrow_turn = None
            state = "arrived" if arrived else "no surface target"
            arrow.set_guidance(None)
        elif not self.is_visible or self._quitting:
            state = "hidden"
            arrow.set_guidance(None)
        elif correction is not None:
            state = "active"
            self._last_arrow_turn = (target, correction)
            arrow.set_guidance(correction)
        else:
            reason = self._missing_guidance_input(snapshot, sample)
            if self._last_arrow_turn is None:
                state = "WAIT"
                arrow.set_waiting()
            else:
                state = "LOST"
                arrow.set_guidance(self._last_arrow_turn[1], signal_lost=True)
        if self._arrow_status != (state, reason):
            self._arrow_status = (state, reason)
            logger.info("Guidance dial: %s, missing=%s, visible=%s, position=(%d, %d)",
                        state, reason or "-", arrow.isVisible(), arrow.x(), arrow.y())
        if reason:
            return f"{state} {reason}"

    def _refresh_flight(self, snapshot=None):
        """Refresh heading independently of OCR, including rotations in place."""
        if snapshot is None:
            snapshot = self._flight.snapshot()
        sample = snapshot.samples[-1] if snapshot.samples else None
        status = (snapshot.status, sample is not None)
        if status != self._last_flight_status:
            logger.info("Game telemetry: %s, flight instruments: %s", *status)
            self._last_flight_status = status
            if self.options_window is not None and self.options_window.isVisible():
                self.options_window.set_game_status(self._credential_state, snapshot.status)
        correction = None
        if sample is None:
            statuses = {
                "off": "Telemetry unavailable" if self._beta else "Live",
                "unauthenticated": "Passphrase rejected by game",
                "connecting": "Connecting to game",
                "connected": "Waiting for flight instruments",
                "stale": "Telemetry paused",
                "unavailable": "Waiting for game telemetry",
                "error": "Telemetry unavailable",
            }
            if self._beta and self._credential_state == "missing":
                statuses["off"] = "Enter passphrase in Navigation"
            elif self._beta and self._credential_state == "unavailable":
                statuses["off"] = "Windows credential unavailable"
            text = "OCR  ·  " + statuses.get(snapshot.status, "Live")
        else:
            heading = sample.heading_deg
            hdg = "—" if heading is None else f"{round(heading) % 360:03d}°"
            text = f"HDG {hdg}   {sample.speed_m_s:.0f} m/s"
            bearing = self._surface_bearing(snapshot, sample)
            correction = heading_correction_deg(bearing, heading)
            if correction is not None:
                turn = round(correction)
                direction = "↑"
                if turn:
                    direction = "→" if turn > 0 else "←"
                text += f"   BRG {round(bearing) % 360:03d}° {direction}{abs(turn)}°"
        hint = self._refresh_guidance_arrow(correction, snapshot, sample)
        if hint and sample is not None:
            text += f"   {hint}"
        self.flight_label.setText(text)
        if self._has_compass_correction != (correction is not None):
            self._has_compass_correction = correction is not None
            self._refresh_nav_label()

    def _refresh_nav_label(self):
        """Updates nav_label: target, distance and heading merged."""
        _font_css = (
            f"font-family: '{PADEK_DISPLAY_FONT}'; font-weight: 800; "
            "background: transparent;"
        )

        if self._capture_error:
            self.nav_label.setText('CAPTURE UNAVAILABLE\nSelect a connected monitor in Options.')
            self.nav_label.setStyleSheet(f"color: #E5484D; font-size: 9pt; {_font_css}")
            return

        # Ephemeral message takes priority (e.g., "Quick save not possible").
        if self._overlay_message is not None:
            text, expire_ts = self._overlay_message
            if time.monotonic() < expire_ts:
                self.nav_label.setText(text)
                self.nav_label.setStyleSheet(
                    f"color: #E5484D; font-size: 9pt; {_font_css}"
                )
                return
            self._overlay_message = None

        if not self.nav.target:
            prompt = "NO TARGET"
            if self._guidance_arrow is not None:
                shortcut = self.config_manager.get_hotkey("open_poi_manager")
                if shortcut:
                    prompt += f"\n{shortcut.upper()}  ·  Select surface POI > GO"
            self.nav_label.setText(prompt)
            self.nav_label.setStyleSheet(f"color: #4F5965; font-size: 9pt; {_font_css}")
            return

        target_ooc = self.nav.target.get("ooc")
        current_ooc = self.current_data.get("ooc")

        if not self.nav.is_target_in_same_ooc(self.current_data):
            self.nav_label.setText(
                f"▶ {self.nav.target['name']}\n"
                f"  zone: {_fmt_ooc(target_ooc)}\n"
                f"  current: {_fmt_ooc(current_ooc) if current_ooc else '?'}"
            )
            self.nav_label.setStyleSheet(f"color: #D9A368; font-size: 9pt; {_font_css}")
            return

        name = self.nav.target['name']

        if self._smoothed_distance_km is None:
            hint = "Waiting for HUD coordinates" if self._guidance_arrow is not None else "---"
            self.nav_label.setText(f"▶ {name}\n  {hint}")
            self.nav_label.setStyleSheet(f"color: #4F5965; font-size: 9pt; {_font_css}")
            return

        age = self._coord_age_s()
        age_val = age if age is not None else 999
        nav_color = _padek_interp(_PADEK_BORDER_STOPS, age_val)

        dist_str = format_distance(self._smoothed_distance_km)

        # Terminal logic (A5): within the arrival radius the line-of-sight angle
        # becomes unstable (it swings wildly as range -> 0), so suppress the
        # directional arrow and show a terminal marker. Distance and freshness
        # colour still update; the DR/LOST tag below is kept.
        within_arrival = (self._smoothed_distance_km * 1000.0) < self._arrival_radius_m

        arrow_str = ""
        if within_arrival:
            arrow_str = "  ●"
        elif self._smoothed_yaw_off is not None and self._velocity_heading_confident():
            is_surface = self.nav.target.get("kind") == "surface"
            pitch_arg = None if is_surface else self._smoothed_pitch_off
            arrow = _velocity_arrow(self._smoothed_yaw_off, pitch_arg)
            prefix = "TRK " if self._beta else ""
            arrow_str = f"  {prefix}{arrow}"
            logger.debug(
                "Velocity arrow: yaw_off=%.1f° pitch_off=%s → '%s'",
                self._smoothed_yaw_off,
                f"{self._smoothed_pitch_off:.1f}°" if self._smoothed_pitch_off is not None else "N/A",
                arrow,
            )
        elif not self._has_compass_correction:
            abs_bearing = calculate_absolute_bearing(self.current_data, self.nav.target)
            if abs_bearing:
                arrow = _world_arrow(abs_bearing)
                if arrow:
                    arrow_str = f"  {arrow}"

        # Dead-reckoning annunciation: tag the readout while coasting through an
        # OCR dropout (FRESH shows nothing; LOST once the coast window expired).
        coast_age = self._velocity_tracker.coast_age_s
        if coast_age is not None and coast_age > 0.05:
            arrow_str += "  DR" if self._velocity_tracker.integrity == "COASTING" else "  LOST"

        self.nav_label.setText(f"▶ {name}\n  {dist_str}{arrow_str}")
        self.nav_label.setStyleSheet(f"color: {nav_color}; font-size: 9pt; {_font_css}")

    def _apply_compact_mode(self, enabled: bool):
        """Apply or remove compact mode: hide coordinates and shrink window."""
        self._compact_mode = enabled
        # In compact mode: hide coordinates and separator, reduce window height from 155 to 95
        self.pos_label.setVisible(not enabled)
        self.sep2.setVisible(not enabled)
        height = (95 if enabled else 155) + (26 if self._beta else 0)
        # Get current geometry and update height only
        geo = self.geometry()
        self.setGeometry(geo.x(), geo.y(), geo.width(), height)

    def init_window_properties(self):
        flags = Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowTransparentForInput
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        # Load saved position; reset to factory (50, 50) if out of screen bounds.
        try:
            px = int(self.config_manager.get('Overlay', 'default_position_x', fallback='50'))
            py = int(self.config_manager.get('Overlay', 'default_position_y', fallback='50'))
        except (ValueError, TypeError):
            px, py = 50, 50
        screen = QApplication.primaryScreen()
        if screen and not screen.availableGeometry().contains(QRect(px, py, 340, 155)):
            px, py = 50, 50
        self.setGeometry(px, py, 340, 155)

        self.central_widget.setStyleSheet("background-color: transparent; border: none;")

        # Drag-to-reposition overlay (hidden until _unlock_mfd() is called).
        if not hasattr(self, '_unlock_overlay'):
            self._unlock_overlay = _UnlockOverlay(self)
            self._unlock_overlay.lock_requested.connect(self._lock_mfd)
        self._unlock_overlay.setGeometry(0, 0, self.width(), self.height())
        self._unlock_overlay.hide()

        # Apply overlay opacity from config
        try:
            opacity = float(self.config_manager.get('Overlay', 'default_opacity', fallback='1.0'))
            opacity = max(0.1, min(1.0, opacity))  # Clamp to valid range
            self.setWindowOpacity(opacity)
        except (ValueError, TypeError):
            self.setWindowOpacity(1.0)  # Fallback to default

        # Apply compact mode from config
        compact_mode = str(self.config_manager.get('Overlay', 'compact_mode', fallback='False')).lower() in ('true', '1', 'yes')
        self._apply_compact_mode(compact_mode)

        if self.isVisible():
            self.show()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, '_unlock_overlay'):
            self._unlock_overlay.setGeometry(0, 0, self.width(), self.height())

    def _unlock_mfd(self):
        """Remove click-through flag and show the drag overlay."""
        self._stay_on_top_timer.stop()
        flags = (
            Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.FramelessWindowHint
        )
        self.setWindowFlags(flags)
        self.show()
        self._unlock_overlay.setGeometry(0, 0, self.width(), self.height())
        self._unlock_overlay.show()
        self._unlock_overlay.raise_()

    def _lock_mfd(self):
        """Save position, hide drag overlay, restore click-through flag."""
        self._unlock_overlay.hide()
        pos = self.frameGeometry().topLeft()
        self.config_manager.config['Overlay']['default_position_x'] = str(pos.x())
        self.config_manager.config['Overlay']['default_position_y'] = str(pos.y())
        self.config_manager.save()
        flags = (
            Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setWindowFlags(flags)
        self.show()
        self._stay_on_top_timer.start(1000)

    def _reset_mfd_position(self):
        """Reset MFD position to factory default (50, 50)."""
        self.config_manager.config['Overlay']['default_position_x'] = '50'
        self.config_manager.config['Overlay']['default_position_y'] = '50'
        self.config_manager.save()
        self.move(50, 50)

    def _reassert_on_top(self):
        """Re-raise the overlay so it stays above SC's borderless window.

        WindowStaysOnTopHint is honoured by Qt but Star Citizen's borderless
        fullscreen window keeps pushing other top-level widgets behind itself
        on focus. Qt's ``raise_()`` alone does not survive — on Windows we
        must call ``SetWindowPos(HWND_TOPMOST, SWP_NOACTIVATE)`` directly
        through Win32 to reassert true "always on top" status without
        stealing input focus (the overlay is WindowTransparentForInput).

        Skip while any of our own modal/dialog windows is active: raising the
        overlay would defocus combobox popups and similar transient widgets,
        causing them to close before the user can click.
        """
        if not self.is_visible:
            return
        from PyQt6.QtWidgets import QApplication
        active = QApplication.activeWindow()
        if active is not None and active is not self:
            return
        self.raise_()
        if self._capture_region_overlay is not None and self._capture_region_overlay.isVisible():
            self._capture_region_overlay.raise_()
        if self._guidance_arrow is not None and self._guidance_arrow.isVisible():
            self._guidance_arrow.raise_()
        if sys.platform == "win32":
            try:
                import ctypes
                # HWND_TOPMOST = -1
                # flags = SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE
                for window in (self, self._guidance_arrow):
                    if window is not None and window.isVisible():
                        ctypes.windll.user32.SetWindowPos(
                            int(window.winId()), -1, 0, 0, 0, 0,
                            0x0001 | 0x0002 | 0x0010,
                        )
            except Exception:
                pass  # best-effort; Qt raise_() above already ran

    def _load_app_icon(self):
        """Loads SpaceDrive icon from assets/, or system fallback.

        Looks in order:
          1. assets/spacedrive.ico  (Windows, native multi-size)
          2. assets/icon.png        (cross-platform high resolution fallback)
          3. standard SP_ComputerIcon (ultimate fallback)
        """
        # `bundle_dir()` resolves to sys._MEIPASS in a PyInstaller bundle
        # (where assets/ actually lives — under _internal/ in PyInstaller 6+).
        # Using dirname(sys.executable) instead misses the icon because data
        # files are NOT alongside the exe in modern PyInstaller layouts.
        base_dir = str(bundle_dir())

        for filename in ('spacedrive.ico', 'icon.png'):
            path = os.path.join(base_dir, 'assets', filename)
            if os.path.exists(path):
                icon = QIcon(path)
                if not icon.isNull():
                    logger.debug(f"Icône application : {path}")
                    return icon

        logger.warning("No icon found in assets/, fallback SP_ComputerIcon")
        return self.style().standardIcon(self.style().StandardPixmap.SP_ComputerIcon)

    def setup_tray_icon(self):
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        self.tray_icon = QSystemTrayIcon(self)
        self.tray_icon.setIcon(self._load_app_icon())
        # Also set as window icon (taskbar, alt-tab, etc.)
        self.setWindowIcon(self.tray_icon.icon())

        tray_menu = QMenu()

        self.toggle_action = QAction("Hide overlay", self)
        self.toggle_action.triggered.connect(self.toggle_overlay)
        tray_menu.addAction(self.toggle_action)

        options_action = QAction("Options...", self)
        options_action.triggered.connect(self.show_options_window)
        tray_menu.addAction(options_action)

        poi_action = QAction("POI Manager...", self)
        poi_action.triggered.connect(self.show_poi_manager_window)
        tray_menu.addAction(poi_action)

        reset_gps_action = QAction("Stop navigation", self)
        reset_gps_action.setShortcut("Shift+F5")  # cosmetic — the global
        # hotkey is wired separately via HotkeyListener so it fires even
        # when SpaceDrive is not the focused window.
        reset_gps_action.triggered.connect(self.reset_velocity_tracker)
        tray_menu.addAction(reset_gps_action)

        tray_menu.addSeparator()

        support_action = QAction("Support on Tipeee", self)
        support_action.triggered.connect(
            lambda _checked=False: QDesktopServices.openUrl(
                QUrl("https://fr.tipeee.com/bigeldoth/")
            )
        )

        tray_menu.addAction(support_action)
        tray_menu.addSeparator()

        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self.quit_application)
        tray_menu.addAction(quit_action)

        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.show()

        self.tray_icon.showMessage(
            "SpaceDrive GPS",
            "GPS overlay active!",
            QSystemTrayIcon.MessageIcon.Information,
            2000
        )

    def toggle_overlay(self):
        if self.is_visible:
            self.hide()
            self.is_visible = False
            self.toggle_action.setText("Show overlay")
        else:
            self.show()
            self.is_visible = True
            self.toggle_action.setText("Hide overlay")
        self._apply_capture_region_setting()
        if self._beta:
            self._refresh_flight()

    @staticmethod
    def _center_on_screen(widget):
        """Center a top-level widget on the primary screen.

        Called before show() so the geometry is applied before the window
        becomes visible. Centering is critical for Star Citizen: mouse
        movement on an off-center dialog causes ship input while hovering
        on the dialog, risking an unintentional maneuver.
        """
        from PyQt6.QtWidgets import QApplication
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        rect = screen.availableGeometry()
        x = rect.x() + (rect.width()  - widget.width())  // 2
        y = rect.y() + (rect.height() - widget.height()) // 2
        widget.move(x, y)

    def _bring_dialog_to_front(self, dialog):
        """Center, show, and focus a dialog above the overlay."""
        dialog.adjustSize()
        self._center_on_screen(dialog)
        dialog.show()
        # Deferred raise+activate so Qt processes the show() event first.
        QTimer.singleShot(0, dialog.raise_)
        QTimer.singleShot(0, dialog.activateWindow)

    def show_options_window(self):
        try:
            if self.options_window is None or not self.options_window.isVisible():
                self.options_window = OptionsWindow(self.config_manager, self.hotkey_listener, self)
                self.options_window.options_saved.connect(self._on_options_saved)
                self.options_window.shutdown_for_update_requested.connect(self.quit_application)
                self.options_window.unlock_mfd_requested.connect(self._unlock_mfd)
                self.options_window.reset_position_requested.connect(self._reset_mfd_position)
            self.options_window.set_game_status(self._credential_state, self._flight.snapshot().status)
            self._bring_dialog_to_front(self.options_window)
        except Exception:
            logger.exception("Error opening options")
            self.tray_icon.showMessage(
                "Error",
                "Could not open options window. See logs/spacedrive.log.",
                QSystemTrayIcon.MessageIcon.Critical,
                3000,
            )

    def show_poi_manager_window(self):
        logger.debug("POI manager window opening requested")
        try:
            if self.poi_manager_window is None or not self.poi_manager_window.isVisible():
                self.poi_manager_window = POIManagerWindow(self.nav, self)
                # GO emits both signals. Start navigation once, on the explicit request.
                self.poi_manager_window.goto_requested.connect(self._on_goto_requested)
            self._bring_dialog_to_front(self.poi_manager_window)
        except Exception:
            logger.exception("Error opening POI manager")
            self.tray_icon.showMessage(
                "Error",
                "Could not open POI manager. See logs/spacedrive.log.",
                QSystemTrayIcon.MessageIcon.Critical,
                3000,
            )

    def _on_options_saved(self, passphrase_changed=False):
        self._apply_capture_monitor_setting()
        scan_interval = self.config_manager.get_scan_interval()
        self.timer.setInterval(scan_interval)
        logger.info(f"Scan interval updated: {scan_interval} ms")

        # Pick up the new arrival radius for the next OCR tick.
        self._arrival_radius_m = self.config_manager.get_arrival_radius_m()
        logger.info(f"Arrival radius updated: {self._arrival_radius_m:.0f} m")

        # Rebuild the velocity tracker so any [Kalman] tuning change takes
        # effect immediately. Rebuilding (rather than mutating in place) starts
        # from a clean state with the new noise std, which is the safe path —
        # the tracker re-seeds on the next OCR sample anyway.
        self._velocity_tracker = self._build_velocity_tracker()
        beta = self.config_manager.use_game_telemetry()
        if self._beta or beta:
            # A normal settings save must not tear down the game's live stream.
            # Stale and unavailable streams already retry in the worker.
            if (self._beta != beta or passphrase_changed
                    or self._flight.snapshot().status in ("off", "error", "unauthenticated")):
                self._apply_flight_mode()
            else:
                self._configure_guidance_arrow()
            self._reset_capture_navigation()
        logger.info("Velocity tracker rebuilt with updated Kalman settings")

        # Apply the telemetry toggle live (enable/disable without a restart).
        self._apply_telemetry_setting()
        self._apply_capture_region_setting()

        # Refresh hotkeys in case they were modified
        self.hotkey_listener.reload_hotkeys()

        # Apply overlay opacity change live
        try:
            opacity = float(self.config_manager.get('Overlay', 'default_opacity', fallback='1.0'))
            opacity = max(0.1, min(1.0, opacity))  # Clamp to valid range
            self.setWindowOpacity(opacity)
            logger.info(f"Overlay opacity updated: {opacity:.2f}")
        except (ValueError, TypeError):
            logger.warning("Invalid opacity value in config, keeping current value")

        # Apply compact mode change live
        compact_mode = str(self.config_manager.get('Overlay', 'compact_mode', fallback='False')).lower() in ('true', '1', 'yes')
        if compact_mode != getattr(self, '_compact_mode', False):
            self._apply_compact_mode(compact_mode)
            logger.info(f"Compact mode {'enabled' if compact_mode else 'disabled'}")

        # Hot-reload the OCR processor so a Tesseract or glyph setting change in
        # Options takes effect on the next tick — no app restart needed.
        try:
            self._worker.reload_requested.emit()
        except Exception as exc:
            logger.error("Could not request OCR reload: %s", exc)

    def _on_destination_changed(self, poi):
        self._reset_bearing(clear_arrow=True)
        self.nav.set_target(
            poi["x"], poi["y"], poi["z"], poi["name"],
            ooc=poi.get("ooc"), kind=poi.get("kind", "space"),
        )
        self._smoothed_distance_km = None
        self._last_raw_distance_km = None
        self._smoothed_yaw_off = None
        self._smoothed_pitch_off = None
        self._last_raw_yaw_off = None
        self._last_raw_pitch_off = None
        self._refresh_nav_label()
        logger.info(f"Destination set: {poi['name']}")

    def _on_goto_requested(self, poi):
        self._on_destination_changed(poi)
        if not self.is_visible:
            self.toggle_overlay()
        if self._guidance_arrow is not None and self.nav.target.get("kind") == "surface":
            # GO may arrive just after the only good fix. Use it immediately
            # only if it is still fresh and belongs to the same instrument stream.
            flight = self._flight.snapshot()
            age = self._coord_age_s()
            if (age is not None and age < self._stale_threshold_s and not self._capture_error
                    and self._velocity_tracker.integrity == "FRESH"
                    and self._flight_epoch == flight.epoch
                    and _normalize_zone(self.current_data.get("ooc")) == _normalize_zone(poi.get("ooc"))):
                distance = self.nav.calculate_distance(self.current_data)
                self._smoothed_distance_km = self._last_raw_distance_km = distance
                self._update_surface_bearing(flight, self._last_coord_ts)
            self._refresh_flight(flight)
            self._refresh_nav_label()

    def _build_velocity_tracker(self):
        """Construct a VelocityTracker with the Kalman tuning knobs from config.

        Centralised so both initial construction and a live rebuild (after the
        Options dialog is saved) read the same [Kalman] settings.
        """
        cfg = self.config_manager
        return VelocityTracker(
            sigma_a=cfg.get_kalman_sigma_a(),
            sigma_z=cfg.get_kalman_sigma_z(),
            gate_nis=cfg.get_kalman_gate_nis(),
            coast_s=cfg.get_kalman_coast_s(),
            max_speed_km_s=cfg.get_kalman_max_speed_km_s(),
        )

    def reset_velocity_tracker(self):
        """Resets GPS state AND cancels any active navigation toward a POI.

        Triggered by the tray action and by the `reset_gps_nav` hotkey
        (default Shift+F5). Both reset the velocity tracker (useful after a
        quantum jump that breaks the EMA) and clear the current destination
        so the overlay stops painting bearing/distance toward a stale POI.
        """
        self._velocity_tracker.reset()
        self._pos_buffer.clear()
        self._last_raw_fix = None
        self._pending_zone = None
        self._reset_bearing(clear_arrow=True)
        self._smoothed_yaw_off = None
        self._smoothed_pitch_off = None
        self._last_raw_yaw_off = None
        self._last_raw_pitch_off = None
        # Clear the smoothed distance too, else it lingers as a stale readout
        # (and a phantom value in telemetry) after navigation is stopped.
        self._smoothed_distance_km = None
        self._last_raw_distance_km = None
        self._last_vel_heading = None
        self._heading_unstable_until = 0.0
        had_target = self.nav.target is not None
        self.nav.clear_target()
        self._refresh_nav_label()
        self.tray_icon.showMessage(
            "GPS reset",
            ("Movement history cleared and navigation stopped."
             if had_target
             else "Movement history cleared. Move to recalculate direction."),
            QSystemTrayIcon.MessageIcon.Information,
            2500,
        )
        logger.info(
            "GPS reset (velocity tracker cleared, target cleared=%s)", had_target,
        )

    def prompt_save_point(self):
        logger.debug("prompt_save_point triggered")
        # If called via hotkey, snapshot frozen at press moment.
        # If called via tray menu, take current state.
        snap = self._save_snapshot if self._save_snapshot is not None else self.current_data
        self._save_snapshot = None  # consumed

        if snap.get("x") is None:
            self.tray_icon.showMessage(
                "No position",
                "Coordinates not yet detected by OCR.",
                QSystemTrayIcon.MessageIcon.Warning,
                3000,
            )
            return

        try:
            # Custom QDialog to force always-on-top
            # (overlay parent has WindowTransparentForInput, default dialog
            # may appear unfocused behind overlay) and prompt for POI kind.
            age = self._coord_age_s()
            fl = _padek_freshness_level(age)
            dialog = _SavePOIDialog(freshness_level=fl, parent=self)
            dialog.adjustSize()
            self._center_on_screen(dialog)
            QTimer.singleShot(0, dialog.raise_)
            QTimer.singleShot(0, dialog.activateWindow)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            name = dialog.get_name()
            if not name:
                return
            kind = dialog.get_kind()
            category = dialog.get_category()
            description = dialog.get_description()

            ooc = snap.get("ooc")
            self.nav.add_user_point(
                name,
                snap["x"],
                snap["y"],
                snap["z"],
                snap.get("location", "Unknown"),
                ooc=ooc,
                kind=kind,
                category=category,
            )
            # Store description in the last appended entry (add_user_point
            # does not expose this field to keep its signature minimal).
            if description:
                self.nav.user_poi[-1]["description"] = description
                self.nav.save_user_poi()
            ooc_str = f" ({ooc})" if ooc else " (unknown zone)"
            self.tray_icon.showMessage(
                "Success",
                f"Point '{name}' [{kind}] saved{ooc_str}.",
                QSystemTrayIcon.MessageIcon.Information,
                2500,
            )
        except Exception:
            logger.exception("Error saving position")
            self.tray_icon.showMessage(
                "Error",
                "Could not save position. See logs/spacedrive.log.",
                QSystemTrayIcon.MessageIcon.Critical,
                3000,
            )

    def _next_free_poi_name(self, base_name: str) -> str:
        """Return a non-colliding name by appending ' (2)', ' (3)', ..."""
        existing = {str(p.get("name", "")).lower() for p in self.nav.user_poi}
        i = 2
        while f"{base_name} ({i})".lower() in existing:
            i += 1
        return f"{base_name} ({i})"

    def quit_application(self):
        if self._quitting:
            return
        self._quitting = True
        self._reset_bearing(clear_arrow=True)
        self._flight_timer.stop()
        self._flight.stop()
        request_background_tasks_stop()
        self.timer.stop()
        self._color_refresh_timer.stop()
        self._dot_timer.stop()
        self._stay_on_top_timer.stop()
        if self._capture_region_overlay is not None:
            self._capture_region_overlay.close()
        self.hotkey_listener.cleanup()
        # Stop is queued behind any running scan so MSS is closed on its owner
        # thread. Keep the event loop alive until cleanup has completed.
        self.stop_worker.emit()

    def _finish_quit(self):
        if not self._quitting:
            return
        if background_tasks_running():
            QTimer.singleShot(100, self._finish_quit)
            return
        if self._telemetry is not None:
            self._telemetry.close()
        self.tray_icon.hide()
        QApplication.quit()

    def closeEvent(self, event):
        event.ignore()
        self.toggle_overlay()


if __name__ == "__main__":
    app = QApplication(sys.argv)

    # Load PADEK font now that QApplication exists, then update the module global.
    PADEK_DISPLAY_FONT = _load_padek_fonts()  # noqa: F841 (read by sub-modules)
    logger.info("PADEK display font: %s", PADEK_DISPLAY_FONT)

    qss_path = bundle_dir() / "assets" / "padek-theme.qss"
    if qss_path.exists():
        with open(qss_path, "r", encoding="utf-8") as f:
            app.setStyleSheet(f.read())

    overlay = GPSOverlay()
    overlay.show()

    sys.exit(app.exec())
