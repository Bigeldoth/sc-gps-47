"""Options window for SpaceDrive GPS.

Tabbed dialog that surfaces the contents of config.ini:
  - General: capture display, scan interval, overlay opacity, status bar
  - Navigation: guidance mode, optional 3D arrow, arrival radius and filters
  - OCR: text engine, glyph engine, ONNX confidence threshold
  - Debug: capture-area outline, image dumps, verbose logging, log level
  - Hotkeys: 4 global shortcuts
"""
import logging
import sys
from pathlib import Path

from PyQt6.QtWidgets import (QApplication, QDialog, QVBoxLayout, QHBoxLayout, QLabel,
                             QSlider, QPushButton, QTableWidget, QTableWidgetItem,
                             QHeaderView, QMessageBox, QKeySequenceEdit, QWidget,
                             QTabWidget, QCheckBox, QComboBox, QSpinBox, QDoubleSpinBox,
                             QFormLayout, QLineEdit, QScrollArea, QToolButton)
from PyQt6.QtCore import Qt, QThread, pyqtSignal, QTimer, QSize, QUrl, QEvent
from PyQt6.QtGui import QDesktopServices, QFont, QIcon

from app_paths import bundle_dir
from capture_monitors import list_capture_monitors
import flight_credentials

logger = logging.getLogger(__name__)

# Keep running workers alive independently of a dialog being closed or replaced.
_BACKGROUND_TASKS = set()


class PassphraseEdit(QLineEdit):
    """Reveal only the text entered in this dialog, never the saved credential."""

    def __init__(self):
        super().__init__()
        # Keep one extra character so an oversized paste fails validation
        # instead of silently replacing a working credential with a prefix.
        self.setMaxLength(129)
        self.setAccessibleName("Game Telemetry Passphrase")
        self.setPlaceholderText("Game Telemetry Passphrase")
        self.setTextMargins(0, 0, 32, 0)
        self.toggle = QToolButton(self)
        self.toggle.setCheckable(True)
        self.toggle.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle.setIconSize(QSize(20, 20))
        self.toggle.setFixedSize(30, 30)
        self.toggle.setStyleSheet("""
            QToolButton { background: transparent; border: none; border-radius: 6px; padding: 0; }
            QToolButton:hover, QToolButton:focus { background: rgba(111,232,255,36); }
        """)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 4, 0)
        layout.addWidget(self.toggle, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.toggle.toggled.connect(self._set_revealed)
        self.toggle.setEnabled(False)
        self.textChanged.connect(self._on_text_changed)
        self._set_revealed(False)

    def _on_text_changed(self, text):
        self.toggle.setEnabled(bool(text))
        if not text:
            self.mask()

    def _set_revealed(self, visible):
        self.setEchoMode(self.EchoMode.Normal if visible else self.EchoMode.Password)
        label = "Hide passphrase" if visible else "Show passphrase"
        self.toggle.setAccessibleName(label)
        self.toggle.setToolTip(label)
        icon = "eye-off.svg" if visible else "eye.svg"
        self.toggle.setIcon(QIcon(str(bundle_dir() / "assets" / icon)))

    def mask(self):
        self.toggle.setChecked(False)

    def hideEvent(self, event):
        self.mask()
        super().hideEvent(event)


def retain_background_task(thread):
    """Own a worker until it finishes, even when its original dialog closes."""
    thread.setParent(QApplication.instance())
    _BACKGROUND_TASKS.add(thread)

    def release():
        _BACKGROUND_TASKS.discard(thread)
        thread.deleteLater()

    thread.finished.connect(release)
    return thread


def background_tasks_running():
    """Tell application shutdown whether an Options worker still needs time."""
    return any(thread.isRunning() for thread in tuple(_BACKGROUND_TASKS))


def request_background_tasks_stop():
    """Request cancellation at the next safe worker boundary."""
    for thread in tuple(_BACKGROUND_TASKS):
        thread.requestInterruption()
        cancel = getattr(thread, "cancel", None)
        if callable(cancel):
            cancel()


class _GpuProbeThread(QThread):
    """Probes CUDA / paddle-GPU status off the UI thread.

    The probe can spawn nvidia-smi and a sidecar-venv paddle import (~2.7 s
    cold), so it must never run on the UI thread — otherwise the Options dialog
    freezes for seconds on open. Results are memoised in engine_installer, so a
    warm probe returns in ~5 ms.
    """

    done = pyqtSignal(bool, str, str)  # cuda_available, gpu_status, gpu_msg

    def run(self):
        cuda_available, gpu_status, gpu_msg = False, "no_gpu", ""
        try:
            from engine_installer import detect_cuda, detect_gpu_paddle_status
            cuda_available = detect_cuda()
            gpu_status, gpu_msg = detect_gpu_paddle_status()
        except Exception:
            logger.debug("GPU availability probe failed", exc_info=True)
        self.done.emit(cuda_available, gpu_status, gpu_msg)


class _UpdateCheckThread(QThread):
    """Checks for available updates off the UI thread."""

    check_complete = pyqtSignal(str, dict)
    check_failed = pyqtSignal(str)

    def __init__(self, current_version: str):
        super().__init__()
        self.current_version = current_version

    def run(self):
        try:
            from update_manager import UpdateManager
            um = UpdateManager(None, self.current_version)
            new_version, latest_json = um.check_for_update()
            if not self.isInterruptionRequested():
                self.check_complete.emit(new_version or "", latest_json or {})
        except Exception as exc:
            logger.warning(f"Update check failed: {exc}")
            if not self.isInterruptionRequested():
                self.check_failed.emit(str(exc))


class _UpdateApplyThread(QThread):
    """Download, verify and prepare an update without replacing live files."""

    progress = pyqtSignal(int, str)  # percentage, message
    complete = pyqtSignal(bool, str)  # prepared, message (pending_exit on success)

    def __init__(self, config_manager, current_version: str, target_version: str, delta_url: str,
                 delta_checksum: str, manifest=None):
        super().__init__()
        self.config_manager = config_manager
        self.current_version = current_version
        self.target_version = target_version
        self.delta_url = delta_url
        self.delta_checksum = delta_checksum
        self.manifest = manifest

    def run(self):
        try:
            from update_manager import UpdateManager
            um = UpdateManager(None, self.current_version)
            if self.manifest is not None:
                um.set_update_manifest(self.manifest)

            # Download
            self.progress.emit(10, "Downloading update...")
            def on_progress(pct, written, total):
                if self.isInterruptionRequested():
                    raise InterruptedError("Update preparation cancelled")
                self.progress.emit(10 + int(pct * 0.8), f"Downloading... {pct}%")

            delta_zip = um.download_delta(self.delta_url, self.target_version, on_progress)
            if not delta_zip:
                self.complete.emit(False, "Download failed")
                return

            if self.isInterruptionRequested():
                self.complete.emit(False, "Update preparation cancelled")
                return

            # Verify
            self.progress.emit(95, "Verifying integrity...")
            if not um.verify_delta(delta_zip, self.delta_checksum):
                self.complete.emit(False, "Checksum verification failed")
                return

            # The helper waits for a clean application exit before replacement.
            self.progress.emit(96, "Preparing installation after SpaceDrive GPS closes...")
            if self.isInterruptionRequested():
                self.complete.emit(False, "Update preparation cancelled")
                return
            success, msg = um.apply_delta(self.target_version, delta_zip)
            self.complete.emit(success, msg)

        except Exception as exc:
            logger.error(f"Update apply thread failed: {exc}", exc_info=True)
            self.complete.emit(False, f"Error: {exc}")


class _UpdateRecoveryThread(QThread):
    """Prepare the selected recovery operation away from the Qt UI thread."""

    complete = pyqtSignal(bool, str)

    def __init__(self, manager, action, metadata=None):
        super().__init__()
        self.manager = manager
        self.action = action
        self.metadata = metadata

    def run(self):
        try:
            if self.action == "installer":
                url = self.manager.get_recovery_installer_url(self.metadata)
                self.complete.emit(bool(url), url or "No valid installer download is available.")
                return
            operations = {
                "resume": self.manager.resume_interrupted_update,
                "rollback": self.manager.rollback_interrupted_update,
            }
            if self.action not in operations:
                raise ValueError("Unknown update recovery action")
            operation = operations[self.action]
            self.complete.emit(*operation())
        except Exception as exc:
            logger.exception("Update recovery preparation failed")
            self.complete.emit(False, str(exc))


class OptionsWindow(QDialog):
    """Tabbed options dialog (dark MFD-style theme)."""

    options_saved = pyqtSignal(bool)  # whether the stored game credential changed
    unlock_mfd_requested = pyqtSignal()
    reset_position_requested = pyqtSignal()
    shutdown_for_update_requested = pyqtSignal()

    def __init__(self, config_manager, hotkey_listener, parent=None):
        super().__init__(parent)
        self.config_manager = config_manager
        self.hotkey_listener = hotkey_listener
        self._credential_state = "unknown"
        self._passphrase_changed = False
        self._update_busy = False
        self._update_check_busy = False
        self._update_prepared = False
        self._available_update_version = ""
        self._latest_manifest = {}
        self._latest_delta_url = ""
        self._latest_delta_checksum = ""
        self._latest_full_url = ""

        self.setWindowTitle("SpaceDrive GPS — Settings")
        self.setMinimumWidth(680)
        self.setMinimumHeight(530)
        self.resize(680, self._fit_height(750))

        self._apply_dark_theme()
        self._create_ui()
        self._load_current_values()

    def _apply_dark_theme(self):
        self.setFont(QFont("Roboto", 11))
        # The global QSS (padek-theme.qss) handles all widget styling.
        self.setStyleSheet("""
            OptionsWindow, QDialog {
                background-color: #0E1216;
            }
        """)

    def _create_ui(self):
        layout = QVBoxLayout()

        self.tabs = QTabWidget()
        self.tabs.addTab(self._create_general_tab(), "General")
        self.tabs.addTab(self._create_navigation_tab(), "Navigation")
        self.tabs.addTab(self._create_ocr_tab(), "OCR")
        self.tabs.addTab(self._create_debug_tab(), "Debug")
        self.tabs.addTab(self._create_hotkey_tab(), "Hotkeys")
        self.tabs.addTab(self._create_updates_tab(), "Updates")
        layout.addWidget(self.tabs)

        button_layout = QHBoxLayout()
        button_layout.addStretch()
        self.save_button = QPushButton("SAVE")
        self.save_button.setObjectName("btn_primary")
        self.save_button.clicked.connect(self._save_and_close)
        button_layout.addWidget(self.save_button)
        layout.addLayout(button_layout)

        self.setLayout(layout)

    def _section_title(self, text):
        label = QLabel(text.upper())
        label.setFont(QFont("Roboto", 9, QFont.Weight.Bold))
        label.setStyleSheet("color: #19C28A; background: transparent; padding-top: 4px;")
        return label

    # ----- General tab -----
    def _create_general_tab(self):
        widget = QWidget()
        layout = QVBoxLayout()
        layout.addWidget(self._section_title("Star Citizen display"))
        display_row = QHBoxLayout()
        self.capture_monitor_combo = QComboBox()
        self.capture_monitor_combo.setMinimumContentsLength(24)
        self.capture_monitor_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.capture_monitor_combo.setAccessibleName("Star Citizen display")
        display_row.addWidget(self.capture_monitor_combo, 1)
        self.refresh_displays_button = QPushButton("Refresh displays")
        self.refresh_displays_button.clicked.connect(
            lambda _checked: self._refresh_capture_monitors()
        )
        display_row.addWidget(self.refresh_displays_button)
        layout.addLayout(display_row)
        layout.addWidget(self._hint(
            "Choose the screen where Star Citizen is displayed in fullscreen or "
            "borderless mode. To check the capture area, enable Debug > Show capture region."
        ))
        self.capture_monitor_status = self._hint("")
        self.capture_monitor_status.hide()
        layout.addWidget(self.capture_monitor_status)
        self._capture_monitor_ids = set()
        self._capture_monitor_error = ""
        self.capture_monitor_combo.currentIndexChanged.connect(
            self._update_capture_monitor_status
        )

        layout.addSpacing(10)
        layout.addWidget(self._section_title("OCR Scan Frequency"))

        slider_row = QHBoxLayout()
        self.ocr_slider = QSlider(Qt.Orientation.Horizontal)
        self.ocr_slider.setMinimum(50)
        self.ocr_slider.setMaximum(2000)
        self.ocr_slider.setSingleStep(10)
        self.ocr_slider.setPageStep(100)
        self.ocr_slider.valueChanged.connect(self._update_ocr_label)
        self.ocr_value_label = QLabel("200 ms")
        self.ocr_value_label.setMinimumWidth(80)
        self.ocr_value_label.setStyleSheet("font-size: 11pt; color: #4682b4;")
        slider_row.addWidget(self.ocr_slider)
        slider_row.addWidget(self.ocr_value_label)
        layout.addLayout(slider_row)
        layout.addWidget(self._hint("Interval between each OCR scan (50–2000 ms)"))

        layout.addSpacing(10)
        layout.addWidget(self._section_title("Overlay"))
        form = QFormLayout()

        self.opacity_spin = QDoubleSpinBox()
        self.opacity_spin.setRange(0.1, 1.0)
        self.opacity_spin.setSingleStep(0.05)
        self.opacity_spin.setDecimals(2)
        form.addRow("Default opacity:", self.opacity_spin)

        self.refresh_spin = QSpinBox()
        self.refresh_spin.setRange(50, 1000)
        self.refresh_spin.setSuffix(" ms")
        form.addRow("Display refresh interval:", self.refresh_spin)

        self.compact_mode_check = QCheckBox("Compact mode (hide coordinates, smaller window)")
        form.addRow("", self.compact_mode_check)

        layout.addLayout(form)

        layout.addSpacing(10)
        layout.addWidget(self._section_title("MFD Position"))
        pos_row = QHBoxLayout()

        self.unlock_mfd_btn = QPushButton("Unlock MFD")
        self.unlock_mfd_btn.setObjectName("btn_primary")
        self.unlock_mfd_btn.clicked.connect(self._on_unlock_mfd)
        pos_row.addWidget(self.unlock_mfd_btn)

        self.reset_pos_btn = QPushButton("Reset Position")
        self.reset_pos_btn.clicked.connect(self._on_reset_position)
        pos_row.addWidget(self.reset_pos_btn)

        layout.addLayout(pos_row)
        layout.addWidget(self._hint(
            "Unlock: close this dialog then drag the overlay. Right-click to lock and save."
        ))

        layout.addStretch()
        support_row = QHBoxLayout()
        support_row.addStretch()
        self.tipeee_button = QPushButton("Support on Tipeee")
        self.tipeee_button.setIcon(QIcon(str(bundle_dir() / "assets" / "tipeee.svg")))
        self.tipeee_button.setIconSize(QSize(24, 24))
        self.tipeee_button.setAutoDefault(False)
        self.tipeee_button.setDefault(False)
        self.tipeee_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.tipeee_button.setAccessibleName("Support on Tipeee")
        self.tipeee_button.setToolTip("Open Bigeldoth's Tipeee page in your browser")
        self.tipeee_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tipeee_button.setStyleSheet("""
            QPushButton {
                color: #FFFFFF;
                background: #D84556;
                border: 1px solid #D84556;
                border-radius: 6px;
                padding: 4px 12px;
                min-height: 26px;
            }
            QPushButton:hover {
                background: #E25364;
                border-color: #E25364;
            }
            QPushButton:focus {
                border-color: #FFFFFF;
            }
            QPushButton:pressed {
                background: #BB3445;
                border-color: #BB3445;
            }
        """)
        self.tipeee_button.clicked.connect(self._open_tipeee)
        support_row.addWidget(self.tipeee_button)
        layout.addLayout(support_row)
        widget.setLayout(layout)
        return widget

    def _open_tipeee(self):
        """Open the project's support page in the user's default browser."""
        if not QDesktopServices.openUrl(QUrl("https://fr.tipeee.com/bigeldoth/")):
            logger.warning("Could not open the Tipeee support page")

    def _refresh_capture_monitors(self, selected_id=None):
        """Refresh available displays while preserving saved or pending choices."""
        combo = self.capture_monitor_combo
        if selected_id is None:
            selected_id = combo.currentData() or ""

        try:
            monitors = list_capture_monitors()
        except Exception:
            logger.warning("Could not enumerate capture displays", exc_info=True)
            # A failed refresh must not erase the selection or the previous list.
            if combo.count() == 0:
                combo.addItem("Primary display (default)", "")
            self._capture_monitor_error = (
                "Could not refresh displays. Your selection is kept; try Refresh displays."
            )
        else:
            self._capture_monitor_error = ""
            self._capture_monitor_ids = {monitor["id"] for monitor in monitors}
            combo.clear()
            combo.addItem("Primary display (default)", "")
            for monitor in monitors:
                combo.addItem(monitor["label"], monitor["id"])
                combo.setItemData(
                    combo.count() - 1, monitor["label"], Qt.ItemDataRole.ToolTipRole
                )

        index = combo.findData(selected_id)
        if index < 0:
            combo.addItem("Unavailable display (saved selection)", selected_id)
            index = combo.count() - 1
            combo.setItemData(index, selected_id, Qt.ItemDataRole.ToolTipRole)
        combo.setCurrentIndex(index)
        self._update_capture_monitor_status()

    def _update_capture_monitor_status(self):
        """Keep availability feedback consistent with the current pending choice."""
        selected_id = self.capture_monitor_combo.currentData() or ""
        if self._capture_monitor_error:
            status = self._capture_monitor_error
        elif selected_id and selected_id not in self._capture_monitor_ids:
            status = "The selected display is unavailable. Reconnect it or select another display."
        elif not self._capture_monitor_ids:
            status = "No displays available. Try Refresh displays after reconnecting."
        else:
            status = ""
        self.capture_monitor_status.setText(status)
        self.capture_monitor_status.setVisible(bool(self.capture_monitor_status.text()))

    def _on_unlock_mfd(self):
        self.unlock_mfd_requested.emit()
        self.close()

    def _on_reset_position(self):
        self.reset_position_requested.emit()

    # ----- Navigation tab -----
    def _create_navigation_tab(self):
        widget = QWidget()
        layout = QVBoxLayout()
        layout.addWidget(self._section_title("Guidance mode"))
        self.navigation_mode = QComboBox()
        self.navigation_mode.addItem("Live — Classic OCR", "live")
        self.navigation_mode.addItem("Beta — OCR + Star Citizen telemetry", "beta")
        layout.addWidget(self.navigation_mode)
        self.game_settings = QWidget()
        beta = QVBoxLayout(self.game_settings)
        beta.setContentsMargins(0, 0, 0, 0)
        beta.addWidget(self._hint(
            "In Star Citizen, enable Game Telemetry under Options → Comms, FOIP, VR "
            "& Head Tracking. Choose Local Only and keep the debug HUD on for coordinates. "
            "SpaceDrive reads flight instruments locally and falls back to OCR."
        ))
        self.game_passphrase = PassphraseEdit()
        beta.addWidget(self.game_passphrase)
        self.game_status = self._hint("")
        beta.addWidget(self.game_status)
        self.set_game_status("unknown", "off")
        beta.addWidget(self._section_title("3D guidance arrow"))
        arrow_row = QHBoxLayout()
        self.arrow_enabled_check = QCheckBox("Show arrow")
        self.arrow_enabled_check.setAccessibleName("Show 3D guidance arrow")
        arrow_row.addWidget(self.arrow_enabled_check)
        arrow_row.addStretch()
        self.arrow_locked_check = QCheckBox("Lock position")
        arrow_row.addWidget(self.arrow_locked_check)
        arrow_row.addStretch()
        size_label = QLabel("Size")
        self.arrow_scale_spin = QSpinBox()
        self.arrow_scale_spin.setRange(50, 200)
        self.arrow_scale_spin.setSingleStep(5)
        self.arrow_scale_spin.setSuffix(" %")
        self.arrow_scale_spin.setAccessibleName("Arrow size")
        size_label.setBuddy(self.arrow_scale_spin)
        arrow_row.addWidget(size_label)
        arrow_row.addWidget(self.arrow_scale_spin)
        arrow_row.addStretch()
        self.arrow_recenter_button = QPushButton("Recenter")
        self.arrow_recenter_button.setAutoDefault(False)
        self.arrow_recenter_button.setCheckable(True)
        self.arrow_recenter_button.setToolTip("Return to the bottom centre of the screen on save.")
        self.arrow_recenter_button.toggled.connect(
            lambda checked: self.arrow_recenter_button.setText("Recenter on save" if checked else "Recenter")
        )
        arrow_row.addWidget(self.arrow_recenter_button)
        for control in (self.arrow_locked_check, size_label, self.arrow_scale_spin, self.arrow_recenter_button):
            control.setEnabled(False)
            self.arrow_enabled_check.toggled.connect(control.setEnabled)
        beta.addLayout(arrow_row)
        beta.addWidget(self._hint(
            "The arrow appears when a surface bearing is available. Drag it to move it. "
            "Lock the position to let clicks pass through to the game."
        ))
        layout.addWidget(self.game_settings)
        self.game_settings.hide()
        self.navigation_mode.currentIndexChanged.connect(
            lambda: self.game_settings.setVisible(self.navigation_mode.currentData() == "beta")
        )
        layout.addWidget(self._section_title("Arrival Precision"))

        form = QFormLayout()
        self.arrival_radius_spin = QSpinBox()
        self.arrival_radius_spin.setRange(1, 10000)
        self.arrival_radius_spin.setSingleStep(10)
        self.arrival_radius_spin.setSuffix(" m")
        form.addRow("Arrival radius:", self.arrival_radius_spin)
        layout.addLayout(form)

        layout.addWidget(self._hint(
            "Below this distance to the target, the EMA smoothing is bypassed "
            "and the raw OCR distance is shown directly. Lower values give a "
            "more reactive readout near the destination."
        ))

        # ── Advanced Mode Button ─────────────────────────────────────────
        layout.addSpacing(12)
        self.advanced_mode_button = QPushButton("▶ Advanced Mode")
        self.advanced_mode_button.setCheckable(True)
        self.advanced_mode_button.setChecked(False)
        self.advanced_mode_button.setStyleSheet("""
            QPushButton {
                background: rgba(111,232,255,0.10);
                color: #6FE8FF;
                border: 1px solid rgba(111,232,255,0.45);
                border-radius: 6px;
                padding: 6px 12px;
                text-align: left;
            }
            QPushButton:hover {
                background: rgba(111,232,255,0.22);
                border-color: rgba(111,232,255,0.8);
            }
            QPushButton:checked {
                background: rgba(111,232,255,0.25);
            }
        """)
        layout.addWidget(self.advanced_mode_button)

        # ── Kalman filter tuning (advanced, initially hidden) ──────────────
        self.kalman_widget = QWidget()
        self.kalman_widget.setVisible(False)
        kalman_layout = QVBoxLayout(self.kalman_widget)
        kalman_layout.setContentsMargins(0, 0, 0, 0)

        kalman_layout.addWidget(self._section_title("Filter Tuning (Advanced)"))

        kalman_form = QFormLayout()

        self.kalman_max_speed_spin = QDoubleSpinBox()
        self.kalman_max_speed_spin.setRange(0.1, 50.0)
        self.kalman_max_speed_spin.setSingleStep(0.1)
        self.kalman_max_speed_spin.setDecimals(2)
        self.kalman_max_speed_spin.setSuffix(" km/s")
        kalman_form.addRow("Max speed:", self.kalman_max_speed_spin)

        self.kalman_sigma_a_spin = QDoubleSpinBox()
        self.kalman_sigma_a_spin.setRange(0.001, 100.0)
        self.kalman_sigma_a_spin.setSingleStep(0.1)
        self.kalman_sigma_a_spin.setDecimals(3)
        self.kalman_sigma_a_spin.setSuffix(" km/s²")
        kalman_form.addRow("Process noise (sigma_a):", self.kalman_sigma_a_spin)

        self.kalman_sigma_z_spin = QDoubleSpinBox()
        self.kalman_sigma_z_spin.setRange(0.0001, 10.0)
        self.kalman_sigma_z_spin.setSingleStep(0.01)
        self.kalman_sigma_z_spin.setDecimals(4)
        self.kalman_sigma_z_spin.setSuffix(" km")
        kalman_form.addRow("Measurement noise (sigma_z):", self.kalman_sigma_z_spin)

        self.kalman_gate_nis_spin = QDoubleSpinBox()
        self.kalman_gate_nis_spin.setRange(0.1, 100000.0)
        self.kalman_gate_nis_spin.setSingleStep(1.0)
        self.kalman_gate_nis_spin.setDecimals(1)
        kalman_form.addRow("Reject gate (NIS):", self.kalman_gate_nis_spin)

        self.kalman_coast_s_spin = QDoubleSpinBox()
        self.kalman_coast_s_spin.setRange(0.0, 30.0)
        self.kalman_coast_s_spin.setSingleStep(0.5)
        self.kalman_coast_s_spin.setDecimals(1)
        self.kalman_coast_s_spin.setSuffix(" s")
        kalman_form.addRow("Coast window:", self.kalman_coast_s_spin)

        kalman_layout.addLayout(kalman_form)
        kalman_layout.addWidget(self._hint(
            "Advanced Kalman tuning knobs for the velocity/heading filter. "
            "Defaults are seeded from live telemetry — only change these if you "
            "know what you are doing.\n"
            "Max speed = physical velocity clamp.\n"
            "sigma_a = how fast the filter follows turns (higher = snappier, noisier).\n"
            "sigma_z = how much OCR position noise to assume (higher = smoother).\n"
            "Reject gate = innovation threshold above which a read is dropped as a misread.\n"
            "Coast window = how long dead-reckoning lasts through an OCR dropout "
            "before the filter re-seeds."
        ))
        kalman_layout.addStretch()

        layout.addWidget(self.kalman_widget)

        # Connect button to toggle visibility
        self.advanced_mode_button.toggled.connect(self._on_advanced_mode_toggled)

        layout.addStretch()
        widget.setLayout(layout)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(widget)
        return scroll

    # ----- OCR tab -----
    def _create_ocr_tab(self):
        widget = QWidget()
        layout = QVBoxLayout()
        layout.addWidget(self._section_title("OCR Engines"))

        self._ocr_form = QFormLayout()

        self.text_engine_combo = QComboBox()
        self.text_engine_combo.addItems(["tesseract", "paddle"])
        self._ocr_form.addRow("Text engine:", self.text_engine_combo)

        self.pipeline_mode_combo = QComboBox()
        self.pipeline_mode_combo.addItems(["hybrid", "full_text"])
        self._ocr_form.addRow("Pipeline mode:", self.pipeline_mode_combo)

        self.paddle_device_combo = QComboBox()
        self.paddle_device_combo.addItems(["cpu", "gpu"])
        self._ocr_form.addRow("Paddle device:", self.paddle_device_combo)

        self.glyph_engine_combo = QComboBox()
        self.glyph_engine_combo.addItems(["ncc", "onnx"])
        self._ocr_form.addRow("Glyph engine:", self.glyph_engine_combo)

        self.onnx_threshold_spin = QDoubleSpinBox()
        self.onnx_threshold_spin.setRange(0.0, 1.0)
        self.onnx_threshold_spin.setSingleStep(0.05)
        self.onnx_threshold_spin.setDecimals(2)
        self._ocr_form.addRow("ONNX confidence threshold:", self.onnx_threshold_spin)

        layout.addLayout(self._ocr_form)

        self.text_engine_combo.currentIndexChanged.connect(self._update_engine_visibility)
        self.glyph_engine_combo.currentIndexChanged.connect(self._update_engine_visibility)

        # Engine management (install / detect Tesseract & Paddle).
        button_row = QHBoxLayout()
        self.manage_engines_button = QPushButton("Manage engines…")
        self.manage_engines_button.clicked.connect(self._open_engine_manager)
        button_row.addWidget(self.manage_engines_button)
        button_row.addStretch()
        layout.addLayout(button_row)

        # Disable the GPU option if CUDA cannot be detected on this machine.
        # Probed asynchronously so the dialog opens instantly (see
        # _start_gpu_availability_probe); the GPU entry is greyed when it returns.
        self._start_gpu_availability_probe()

        layout.addWidget(self._hint(
            "Text engine = tesseract → fast, requires Tesseract-OCR installed.\n"
            "Text engine = paddle → PaddleOCR (PP-OCRv4), pip-installable.\n"
            "Pipeline mode = hybrid → NCC/ONNX glyphs first, text engine as "
            "fallback for zone lines.\n"
            "Pipeline mode = full_text → skip glyph stage, run the text engine "
            "alone on the full HUD crop."
        ))
        layout.addStretch()
        widget.setLayout(layout)
        return widget

    def _start_gpu_availability_probe(self):
        """Kicks off the background CUDA/paddle-GPU probe.

        Non-blocking: the GPU combo entry starts enabled (optimistic) and is
        greyed by `_apply_gpu_status` once the probe finishes. Keeps a reference
        to the thread so it isn't garbage-collected mid-run.
        """
        self._gpu_probe = retain_background_task(_GpuProbeThread())
        self._gpu_probe.done.connect(self._apply_gpu_status)
        self._gpu_probe.start()

    def _apply_gpu_status(self, cuda_available, gpu_status, gpu_msg):
        """Greys out the GPU choice when CUDA is missing or the local GPU is
        too new for the current paddlepaddle build. Tristate-aware:
          - 'ok'                     → GPU enabled
          - 'needs_blackwell_wheel'  → GPU disabled, tooltip points at
                                       Manage engines… → Migrate
          - 'too_new' / 'no_gpu'     → GPU disabled, generic tooltip
        """
        gpu_index = self.paddle_device_combo.findText("gpu")
        if gpu_index < 0:
            return
        model = self.paddle_device_combo.model()
        item = model.item(gpu_index)

        enable = cuda_available and gpu_status == "ok"
        if item is not None:
            item.setEnabled(enable)

        if enable:
            self.paddle_device_combo.setItemData(
                gpu_index, "", Qt.ItemDataRole.ToolTipRole,
            )
            return

        # GPU turned out unavailable — if it is the current selection, fall
        # back to CPU (mirrors the saved-device handling in _load_current_values).
        if self.paddle_device_combo.currentText() == "gpu":
            cpu_idx = self.paddle_device_combo.findText("cpu")
            if cpu_idx >= 0:
                self.paddle_device_combo.setCurrentIndex(cpu_idx)

        if gpu_status == "needs_blackwell_wheel":
            tooltip = (
                gpu_msg + "\n\nClick 'Manage engines…' → 'Migrate to Blackwell "
                "wheel (cu129)' to enable GPU."
            )
        elif gpu_status == "too_new":
            tooltip = gpu_msg
        else:
            tooltip = "CUDA runtime not detected on this machine"
        self.paddle_device_combo.setItemData(
            gpu_index, tooltip, Qt.ItemDataRole.ToolTipRole,
        )

    def _update_engine_visibility(self):
        """Show/hide OCR form rows and debug sections based on selected engines."""
        is_paddle = self.text_engine_combo.currentText() == "paddle"
        is_onnx = self.glyph_engine_combo.currentText() == "onnx"

        # Paddle device row (OCR form)
        lbl = self._ocr_form.labelForField(self.paddle_device_combo)
        if lbl:
            lbl.setVisible(is_paddle)
        self.paddle_device_combo.setVisible(is_paddle)

        # ONNX confidence threshold row (OCR form)
        lbl = self._ocr_form.labelForField(self.onnx_threshold_spin)
        if lbl:
            lbl.setVisible(is_onnx)
        self.onnx_threshold_spin.setVisible(is_onnx)

        # PaddleOCR diagnostic section (Debug tab)
        if hasattr(self, "_paddle_diag_widget"):
            self._paddle_diag_widget.setVisible(is_paddle)

    def _open_engine_manager(self):
        try:
            from ui.engine_manager import EngineManagerDialog
        except ImportError as exc:
            QMessageBox.warning(
                self, "Engine manager",
                f"Engine manager unavailable: {exc}",
            )
            return
        dlg = EngineManagerDialog(self, config_manager=self.config_manager)
        dlg.exec()
        # Re-evaluate availability after the user may have installed/migrated
        # (the manager cleared the detection cache, so this re-probes).
        self._start_gpu_availability_probe()

    # ----- Debug tab -----
    def _create_debug_tab(self):
        widget = QWidget()
        layout = QVBoxLayout()
        layout.addWidget(self._section_title("Debug & Logging"))

        self.show_capture_region_check = QCheckBox("Show capture region")
        self.show_capture_region_check.setToolTip(
            "Draw a noninteractive outline around the live OCR capture area. "
            "Screenshot test mode has no on-screen capture region."
        )
        layout.addWidget(self.show_capture_region_check)

        self.save_ocr_check = QCheckBox("Save OCR debug images (debug_capture_*.png)")
        self.save_glyph_check = QCheckBox("Save segmented glyph crops (data/glyphs/)")
        self.verbose_check = QCheckBox("Verbose OCR logging")
        self.record_telemetry_check = QCheckBox(
            "Record navigation telemetry (logs/telemetry-*.jsonl)"
        )
        layout.addWidget(self.save_ocr_check)
        layout.addWidget(self.save_glyph_check)
        layout.addWidget(self.verbose_check)
        layout.addWidget(self.record_telemetry_check)

        form = QFormLayout()
        self.log_level_combo = QComboBox()
        self.log_level_combo.addItems(["DEBUG", "INFO", "WARNING", "ERROR"])
        form.addRow("Log level:", self.log_level_combo)
        layout.addLayout(form)

        layout.addWidget(self._hint(
            "These options are useful when reporting an OCR issue or building "
            "a new template set. Saving images or telemetry and verbose logging "
            "have an I/O cost — leave them off during normal play."
        ))

        # ── PaddleOCR diagnostic (only shown when text_engine = paddle) ─
        self._paddle_diag_widget = QWidget()
        paddle_diag_layout = QVBoxLayout(self._paddle_diag_widget)
        paddle_diag_layout.setContentsMargins(0, 12, 0, 0)
        paddle_diag_layout.addWidget(self._section_title("PaddleOCR diagnostic"))
        paddle_diag_layout.addWidget(self._hint(
            "Captures N live HUD strips, runs paddle on each, and saves the "
            "raw image + an annotated visualisation + a JSON / Markdown "
            "summary under diagnostics/paddle/<timestamp>/. The summary is "
            "designed to be shared back to Claude for targeted improvement."
        ))
        diag_row = QHBoxLayout()
        diag_row.addWidget(QLabel("Max samples:"))
        self.paddle_diag_samples_spin = QSpinBox()
        self.paddle_diag_samples_spin.setRange(1, 500)
        self.paddle_diag_samples_spin.setValue(20)
        diag_row.addWidget(self.paddle_diag_samples_spin)
        diag_row.addWidget(QLabel("Interval (ms):"))
        self.paddle_diag_interval_spin = QSpinBox()
        self.paddle_diag_interval_spin.setRange(0, 5000)
        self.paddle_diag_interval_spin.setSingleStep(50)
        self.paddle_diag_interval_spin.setValue(200)
        diag_row.addWidget(self.paddle_diag_interval_spin)
        self.run_paddle_diag_button = QPushButton("Run PaddleOCR diagnostic")
        self.run_paddle_diag_button.clicked.connect(self._on_run_paddle_diagnostic)
        diag_row.addWidget(self.run_paddle_diag_button)
        diag_row.addStretch()
        paddle_diag_layout.addLayout(diag_row)
        layout.addWidget(self._paddle_diag_widget)

        layout.addStretch()
        widget.setLayout(layout)
        return widget

    def _on_run_paddle_diagnostic(self):
        """Spawns the diagnostic in a QThread with a progress dialog.

        Output paths are predictable (diagnostics/paddle/<timestamp>/) so the
        user can share them back; the result message offers to open the
        folder directly.
        """
        try:
            from paddle_diagnose import run_diagnostic
            from engine_installer import detect_paddleocr
        except Exception as exc:
            QMessageBox.critical(
                self, "Diagnostic", f"Could not import diagnostic: {exc}",
            )
            return

        if not detect_paddleocr().installed:
            QMessageBox.warning(
                self, "Diagnostic",
                "PaddleOCR is not installed in this Python environment.\n"
                "Use Options → OCR → Manage engines… first.",
            )
            return

        max_samples = self.paddle_diag_samples_spin.value()
        interval_ms = self.paddle_diag_interval_spin.value()
        device = self.config_manager.get_paddle_device()

        from PyQt6.QtCore import QThread, pyqtSignal
        from PyQt6.QtWidgets import QProgressDialog

        progress = QProgressDialog(
            "Initialising PaddleOCR…", "Cancel", 0, max_samples, self,
        )
        progress.setWindowTitle("PaddleOCR diagnostic")
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.show()

        class _DiagWorker(QThread):
            tick = pyqtSignal(int, int, str)
            done = pyqtSignal(str, str)  # (out_dir, error)

            def __init__(self, max_samples, interval_ms, device):
                super().__init__()
                self._max = max_samples
                self._int = interval_ms
                self._device = device
                self._cancelled = False

            def cancel(self):
                self._cancelled = True

            def _on_progress(self, i, n, msg):
                self.tick.emit(i, n, msg)
                # Return False to stop the loop when the user clicks Cancel.
                return not self._cancelled

            def run(self):
                try:
                    out_dir = run_diagnostic(
                        max_samples=self._max,
                        interval_ms=self._int,
                        device=self._device,
                        progress=self._on_progress,
                    )
                    self.done.emit(str(out_dir), "")
                except Exception as exc:
                    self.done.emit("", str(exc))

        worker = _DiagWorker(max_samples, interval_ms, device)

        def _on_tick(i, n, msg):
            progress.setValue(i)
            progress.setLabelText(msg)

        def _on_done(out_dir, error):
            progress.close()
            self.run_paddle_diag_button.setEnabled(True)
            if error:
                QMessageBox.critical(
                    self, "Diagnostic failed", error,
                )
                return
            summary_path = Path(out_dir) / "summary.md"
            text = (
                f"Diagnostic complete.\n\nOutput:\n{out_dir}\n\n"
                f"Share `summary.md` + the annotated PNGs with Claude to iterate."
            )
            msg = QMessageBox(self)
            msg.setIcon(QMessageBox.Icon.Information)
            msg.setWindowTitle("Diagnostic complete")
            msg.setText(text)
            open_btn = msg.addButton("Open folder", QMessageBox.ButtonRole.AcceptRole)
            msg.addButton(QMessageBox.StandardButton.Close)
            msg.exec()
            if msg.clickedButton() is open_btn:
                import os, subprocess, sys as _sys
                if _sys.platform == "win32":
                    os.startfile(out_dir)
                else:
                    subprocess.Popen(["xdg-open", out_dir])

        progress.canceled.connect(worker.cancel)
        worker.tick.connect(_on_tick)
        worker.done.connect(_on_done)
        # Keep a reference so the QThread isn't GC'd mid-run.
        self._diag_worker = retain_background_task(worker)
        self.run_paddle_diag_button.setEnabled(False)
        worker.start()

    # ----- Hotkeys tab -----
    def _create_hotkey_tab(self):
        widget = QWidget()
        layout = QVBoxLayout()
        layout.addWidget(self._section_title("Keyboard Shortcuts"))

        self.hotkey_table = QTableWidget()
        self.hotkey_table.setColumnCount(3)
        self.hotkey_table.setHorizontalHeaderLabels(["Action", "Shortcut", "Modify"])
        header = self.hotkey_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.hotkey_table.verticalHeader().setVisible(False)
        self.hotkey_table.verticalHeader().setDefaultSectionSize(34)
        layout.addWidget(self.hotkey_table)
        layout.addWidget(self._hint("Click 'Modify' to change a shortcut."))

        widget.setLayout(layout)
        return widget

    # ----- Updates tab -----
    def _create_updates_tab(self):
        widget = QWidget()
        layout = QVBoxLayout()
        layout.addWidget(self._section_title("Application Updates"))

        self.check_updates_on_startup = QCheckBox("Check for updates on startup")
        layout.addWidget(self.check_updates_on_startup)

        # Current version display
        form = QFormLayout()
        self.current_version_label = QLabel("Loading...")
        self.current_version_label.setStyleSheet("color: #6FE8FF;")
        form.addRow("Current version:", self.current_version_label)

        self.latest_version_label = QLabel("—")
        self.latest_version_label.setStyleSheet("color: #6FE8FF;")
        form.addRow("Latest version:", self.latest_version_label)

        self.update_size_label = QLabel("—")
        form.addRow("Update size:", self.update_size_label)

        layout.addLayout(form)

        # Changelog
        layout.addWidget(self._section_title("Release Notes"))
        self.changelog_text = QLabel("")
        self.changelog_text.setTextFormat(Qt.TextFormat.PlainText)
        self.changelog_text.setStyleSheet("color: #A8B5C1; font-size: 10px; background: transparent;")
        self.changelog_text.setWordWrap(True)
        layout.addWidget(self.changelog_text)

        # Buttons
        button_row = QHBoxLayout()
        self.check_update_button = QPushButton("Check for Updates")
        self.check_update_button.clicked.connect(self._on_check_updates)
        button_row.addWidget(self.check_update_button)

        self.update_now_button = QPushButton("Update Now")
        self.update_now_button.clicked.connect(self._on_update_now)
        self.update_now_button.setEnabled(False)
        button_row.addWidget(self.update_now_button)

        self.skip_button = QPushButton("Skip")
        self.skip_button.clicked.connect(self._on_skip_update)
        self.skip_button.setEnabled(False)
        button_row.addWidget(self.skip_button)

        button_row.addStretch()
        layout.addLayout(button_row)

        # Progress bar (initially hidden)
        from PyQt6.QtWidgets import QProgressBar
        self.update_progress_bar = QProgressBar()
        self.update_progress_bar.setVisible(False)
        layout.addWidget(self.update_progress_bar)

        self.update_status_label = self._hint("")
        self.update_status_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.update_status_label)

        layout.addWidget(self._hint(
            "Compatible delta updates download only changed files and install after "
            "SpaceDrive GPS closes. Other versions use the full installer."
        ))

        layout.addStretch()
        widget.setLayout(layout)
        return widget

    def _hint(self, text):
        label = QLabel(text)
        label.setStyleSheet("color: #7E8B97; font-size: 11px; background: transparent;")
        label.setWordWrap(True)
        return label

    def _get_current_app_version(self) -> str:
        """Read the release version shipped with the running application."""
        from app_version import get_app_version
        return get_app_version()

    def _clear_update_offer(self):
        """Drop every URL and target from the previous check before a new one."""
        self._available_update_version = ""
        self._latest_manifest = {}
        self._latest_delta_url = ""
        self._latest_delta_checksum = ""
        self._latest_full_url = ""
        self.update_now_button.setEnabled(False)
        self.update_now_button.setText("Update Now")
        self.skip_button.setEnabled(False)
        self.update_size_label.setText("—")
        self.changelog_text.clear()
        self.update_status_label.clear()
        self.update_progress_bar.hide()

    def _on_check_updates(self):
        """Check in a background worker with a distinct failure signal."""
        if self._update_busy or self._update_check_busy or self._update_prepared:
            return
        self._clear_update_offer()
        self.latest_version_label.setText("Checking...")
        self._update_check_busy = True
        self.check_update_button.setEnabled(False)
        self.check_update_button.setText("Checking...")
        self._update_check_thread = retain_background_task(
            _UpdateCheckThread(self._get_current_app_version())
        )
        self._update_check_thread.check_complete.connect(self._on_update_check_complete)
        self._update_check_thread.check_failed.connect(self._on_update_check_failed)
        self._update_check_thread.finished.connect(self._on_update_check_finished)
        self._update_check_thread.start()

    def _on_update_check_finished(self):
        self._update_check_busy = False
        self._update_check_thread = None
        self.check_update_button.setEnabled(not self._update_busy and not self._update_prepared)
        self.check_update_button.setText("Check for Updates")

    def _on_update_check_failed(self, message):
        self._clear_update_offer()
        self.latest_version_label.setText("Check failed")
        self.update_status_label.setText(str(message))

    def _on_update_check_complete(self, new_version: str, latest_json: dict):
        """Offer only a compatible verified delta or a validated installer URL."""
        from update_manager import UpdateManager
        self._clear_update_offer()
        if not new_version:
            self.latest_version_label.setText("Up to date")
            self.changelog_text.setText("You are using the latest version.")
            return

        try:
            manager = UpdateManager(None, self._get_current_app_version())
            full_url = manager.get_full_installer_url(latest_json)
            frozen = bool(getattr(sys, "frozen", False))
            delta_info = manager.get_delta_info(latest_json) if frozen else {}
        except Exception as exc:
            self._on_update_check_failed(str(exc))
            return
        self._available_update_version = new_version
        self._latest_manifest = latest_json
        self.latest_version_label.setText(new_version)
        self._latest_full_url = full_url
        if delta_info:
            self._latest_delta_url = delta_info["url"]
            self._latest_delta_checksum = delta_info["checksum"]
            size = delta_info.get("size_bytes", 0)
            self.update_size_label.setText(
                f"{size / (1024 * 1024):.1f} MB (delta)"
                if type(size) is int and size > 0 else "Delta update"
            )
        elif self._latest_full_url:
            self.update_now_button.setText("Download Installer")
            self.update_size_label.setText("Full installer (opens your browser)")
            self.update_status_label.setText(
                "Download the installer to update from this version."
                if frozen else "This source checkout is not updated in place. Download the packaged application."
            )
        else:
            self.update_size_label.setText("No compatible download available")
            self.update_status_label.setText("No supported update is available for this installation.")

        self.update_now_button.setEnabled(bool(self._latest_delta_url or self._latest_full_url))
        self.skip_button.setEnabled(True)
        changelog = latest_json.get("changelog", {})
        if isinstance(changelog, dict):
            summary = str(changelog.get("summary", f"Version {new_version} is available."))
            highlights = changelog.get("highlights", [])
            if not isinstance(highlights, list):
                highlights = []
            self.changelog_text.setText("\n".join([summary] + [f"• {item}" for item in highlights]))
        else:
            self.changelog_text.setText(f"Version {new_version} is available.")

    def _open_full_installer(self):
        """Revalidate the fallback before opening it in the default browser."""
        from update_manager import UpdateManager
        try:
            manager = UpdateManager(None, self._get_current_app_version())
            url = manager.get_full_installer_url(self._latest_manifest)
        except Exception as exc:
            self.update_status_label.setText(f"Installer download unavailable: {exc}")
            return
        if not url:
            self.update_status_label.setText("No valid installer download is available. Check for updates again.")
            return
        if not QDesktopServices.openUrl(QUrl(url)):
            self.update_status_label.setText("Could not open your browser. Try again.")

    def _on_update_now(self):
        """Prepare an update while keeping application files untouched until exit."""
        if self._update_busy or self._update_check_busy or self._update_prepared:
            return
        if not self._available_update_version:
            return
        if not self._latest_delta_url:
            self._open_full_installer()
            return
        from update_manager import UpdateManager
        current_version = self._get_current_app_version()
        manager = UpdateManager(None, current_version)
        if not getattr(sys, "frozen", False) or not manager.can_apply_delta(self._latest_manifest):
            self._latest_delta_url = ""
            self._open_full_installer()
            return
        self._update_busy = True
        self._apply_result = None
        self.check_update_button.setEnabled(False)
        self.update_now_button.setEnabled(False)
        self.skip_button.setEnabled(False)
        self.save_button.setEnabled(False)
        self.update_progress_bar.setRange(0, 100)
        self.update_progress_bar.setValue(0)
        self.update_progress_bar.show()
        self.update_status_label.setText("Preparing update. Keep SpaceDrive GPS open until preparation finishes.")
        self._update_thread = retain_background_task(_UpdateApplyThread(
            None, current_version, self._available_update_version,
            self._latest_delta_url, self._latest_delta_checksum, self._latest_manifest,
        ))
        self._update_thread.progress.connect(self._on_update_progress)
        self._update_thread.complete.connect(self._on_update_complete)
        self._update_thread.finished.connect(self._on_update_thread_finished)
        self._update_thread.start()

    def _on_update_progress(self, percent: int, message: str):
        self.update_progress_bar.setValue(percent)
        self.update_status_label.setText(message)

    def _on_update_complete(self, success: bool, message: str):
        # QThread.complete is emitted just before run returns. Wait for finished
        # before initiating shutdown or releasing this dialog's busy state.
        self._apply_result = (success, message)

    def _on_update_thread_finished(self):
        from update_manager import UPDATE_PENDING
        self._update_thread = None
        self._update_busy = False
        success, message = self._apply_result or (False, "Update preparation did not finish.")
        if success and message == UPDATE_PENDING:
            self._update_prepared = True
            self.update_progress_bar.setValue(100)
            self.update_status_label.setText(
                "Update prepared. SpaceDrive GPS is closing safely. Wait for the update "
                "confirmation before reopening it."
            )
            self.shutdown_for_update_requested.emit()
            return
        self.save_button.setEnabled(True)
        self.check_update_button.setEnabled(True)
        self.update_progress_bar.hide()
        self.update_status_label.setText(f"Update preparation failed: {message}")
        self._latest_delta_url = ""
        self._latest_delta_checksum = ""
        self.update_now_button.setText("Download Installer")
        self.update_now_button.setEnabled(bool(self._latest_full_url))

    def _on_skip_update(self):
        if not self._available_update_version or self._update_busy:
            return
        self.config_manager.set_last_skipped_version(self._available_update_version)
        if not self.config_manager.save():
            self.update_status_label.setText("Could not save the skipped version.")
            return
        self.update_now_button.setEnabled(False)
        self.skip_button.setEnabled(False)
        self.update_status_label.setText(f"Version {self._available_update_version} will be skipped.")

    def reject(self):
        if self._update_busy or self._update_prepared:
            return
        super().reject()

    def changeEvent(self, event):
        if (event.type() == QEvent.Type.ActivationChange and not self.isActiveWindow()
                and hasattr(self, "game_passphrase")):
            self.game_passphrase.mask()
        super().changeEvent(event)

    def closeEvent(self, event):
        if self._update_busy or self._update_prepared:
            event.ignore()
            return
        super().closeEvent(event)

    def _update_ocr_label(self, value):
        self.ocr_value_label.setText(f"{value} ms")

    def _load_current_values(self):
        cfg = self.config_manager

        # Updates
        current_version = self._get_current_app_version()
        self.current_version_label.setText(current_version)
        self.check_updates_on_startup.setChecked(cfg.get_check_on_startup())

        # General
        self._refresh_capture_monitors(cfg.get_capture_monitor_id())
        self.ocr_slider.setValue(cfg.get_scan_interval())
        self.opacity_spin.setValue(float(cfg.get('Overlay', 'default_opacity', fallback='1.0')))
        self.refresh_spin.setValue(int(cfg.get('Settings', 'refresh_interval_ms', fallback='200')))
        self.compact_mode_check.setChecked(self._cfg_bool('Overlay', 'compact_mode', False))

        # Navigation
        self.navigation_mode.setCurrentIndex(1 if cfg.use_game_telemetry() else 0)
        self.arrow_enabled_check.setChecked(cfg.get_arrow_enabled())
        self.arrow_locked_check.setChecked(cfg.get_arrow_locked())
        self.arrow_scale_spin.setValue(cfg.get_arrow_scale())
        self.arrow_recenter_button.setChecked(False)
        self.arrival_radius_spin.setValue(int(round(cfg.get_arrival_radius_m())))
        self.kalman_max_speed_spin.setValue(cfg.get_kalman_max_speed_km_s())
        self.kalman_sigma_a_spin.setValue(cfg.get_kalman_sigma_a())
        self.kalman_sigma_z_spin.setValue(cfg.get_kalman_sigma_z())
        self.kalman_gate_nis_spin.setValue(cfg.get_kalman_gate_nis())
        self.kalman_coast_s_spin.setValue(cfg.get_kalman_coast_s())

        # OCR
        engine = cfg.get_ocr_engine()
        idx = self.text_engine_combo.findText(engine)
        if idx >= 0:
            self.text_engine_combo.setCurrentIndex(idx)
        mode = cfg.get_pipeline_mode()
        idx = self.pipeline_mode_combo.findText(mode)
        if idx >= 0:
            self.pipeline_mode_combo.setCurrentIndex(idx)
        device = cfg.get_paddle_device()
        idx = self.paddle_device_combo.findText(device)
        if idx >= 0:
            # If the saved device is GPU but it has been disabled, fall back to CPU.
            model = self.paddle_device_combo.model()
            item = model.item(idx)
            if item is not None and not item.isEnabled():
                cpu_idx = self.paddle_device_combo.findText("cpu")
                self.paddle_device_combo.setCurrentIndex(cpu_idx if cpu_idx >= 0 else 0)
            else:
                self.paddle_device_combo.setCurrentIndex(idx)
        glyph = cfg.get_glyph_engine()
        idx = self.glyph_engine_combo.findText(glyph)
        if idx >= 0:
            self.glyph_engine_combo.setCurrentIndex(idx)
        self.onnx_threshold_spin.setValue(cfg.get_onnx_confidence_threshold())

        # Apply initial engine visibility now that all combos are loaded
        self._update_engine_visibility()

        # Debug
        self.show_capture_region_check.setChecked(cfg.get_show_capture_region())
        self.save_ocr_check.setChecked(self._cfg_bool('Debug', 'save_ocr_images', False))
        self.save_glyph_check.setChecked(self._cfg_bool('Debug', 'save_glyph_crops', False))
        self.verbose_check.setChecked(self._cfg_bool('Debug', 'verbose_mode', False))
        self.record_telemetry_check.setChecked(self._cfg_bool('Debug', 'record_telemetry', False))
        level = cfg.get('Logging', 'level', fallback='INFO').upper()
        idx = self.log_level_combo.findText(level)
        if idx >= 0:
            self.log_level_combo.setCurrentIndex(idx)

        # Hotkeys
        hotkeys = cfg.get_all_hotkeys()
        action_names = {
            'toggle_overlay': 'Show/Hide overlay',
            'open_options': 'Open options',
            'save_position': 'Save position',
            'open_poi_manager': 'Open POI manager',
            'reset_gps_nav': 'Stop navigation',
        }
        self.hotkey_table.setRowCount(len(hotkeys))
        for row, (action, hotkey) in enumerate(hotkeys.items()):
            action_item = QTableWidgetItem(action_names.get(action, action))
            action_item.setFlags(action_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.hotkey_table.setItem(row, 0, action_item)

            hotkey_item = QTableWidgetItem(hotkey)
            hotkey_item.setFlags(hotkey_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            hotkey_item.setData(Qt.ItemDataRole.UserRole, action)
            self.hotkey_table.setItem(row, 1, hotkey_item)

            modify_button = QPushButton("✎")
            modify_button.setFixedSize(28, 28)
            modify_button.setFont(QFont("Segoe UI Symbol", 11))
            modify_button.setToolTip("Modifier ce raccourci")
            modify_button.setStyleSheet("""
                QPushButton {
                    background: rgba(111,232,255,0.10);
                    color: #6FE8FF;
                    border: 1px solid rgba(111,232,255,0.45);
                    border-radius: 6px;
                    padding: 0px;
                    min-height: 0px;
                }
                QPushButton:hover {
                    background: rgba(111,232,255,0.22);
                    border-color: rgba(111,232,255,0.8);
                }
            """)
            modify_button.clicked.connect(lambda _checked, r=row: self._modify_hotkey(r))
            self.hotkey_table.setCellWidget(row, 2, modify_button)

    def _on_advanced_mode_toggled(self, checked):
        """Toggle visibility of advanced Kalman tuning options."""
        self.kalman_widget.setVisible(checked)
        # Update button text with arrow
        arrow = "▼" if checked else "▶"
        self.advanced_mode_button.setText(f"{arrow} Advanced Mode")
        # Schedule window resize after layout update
        QTimer.singleShot(100, self._resize_window)

    def _fit_height(self, preferred):
        # Leave room for the native title bar on scaled displays. The
        # Navigation tab scrolls independently so Save stays in reach.
        return min(preferred, self.screen().availableGeometry().height() - 48)

    def _resize_window(self):
        """Resize window to fit content after Advanced Mode toggle."""
        # Get the tabs widget's size hint
        self.tabs.adjustSize()
        # Resize the dialog with some padding
        self.resize(self.width(), self._fit_height(self.tabs.sizeHint().height() + 120))

    def _cfg_bool(self, section, option, default):
        raw = self.config_manager.get(section, option, fallback=str(default))
        return str(raw).strip().lower() in ('1', 'true', 'yes', 'on')

    def _set_cfg(self, section, option, value):
        if not self.config_manager.config.has_section(section):
            self.config_manager.config.add_section(section)
        self.config_manager.config.set(section, option, str(value))

    def _modify_hotkey(self, row):
        action_item = self.hotkey_table.item(row, 1)
        action = action_item.data(Qt.ItemDataRole.UserRole)
        current_hotkey = action_item.text()
        dialog = HotkeyEditDialog(current_hotkey, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            new_hotkey = dialog.get_hotkey()
            if new_hotkey and new_hotkey != current_hotkey:
                action_item.setText(new_hotkey)
                logger.info(f"Hotkey modified: {action} -> {new_hotkey}")

    def set_game_status(self, credential_state, status):
        """Only non-sensitive state crosses from the overlay into Settings."""
        self._credential_state = credential_state
        placeholder = "Game Telemetry Passphrase"
        if credential_state == "saved":
            placeholder = "Saved in Windows — leave blank to keep"
            message = {
                "connected": "Telemetry connected. Enter a new passphrase only to replace the saved one.",
                "connecting": "Connecting to Star Citizen with your saved passphrase…",
                "unavailable": "Waiting for Star Citizen. SpaceDrive will reconnect automatically.",
                "stale": "Telemetry paused. SpaceDrive will reconnect automatically.",
                "unauthenticated": "Star Citizen rejected the saved passphrase. Check the value in the game.",
                "error": "Telemetry stopped. Save to retry with the saved passphrase.",
            }.get(status, "SpaceDrive will use your saved passphrase when you save.")
        elif credential_state == "missing":
            message = "No passphrase saved. Enter it once to save it in Windows Credential Manager."
        elif credential_state == "unavailable":
            message = "Could not read Windows Credential Manager. Save to retry."
        else:
            message = "Enter your passphrase or leave blank to reuse one saved in Windows Credential Manager."
        self.game_passphrase.setPlaceholderText(placeholder)
        self.game_status.setText(message)

    def _save_game_passphrase(self):
        secret = self.game_passphrase.text()
        if secret:
            if len(secret) > 128 or not secret.strip() or not secret.isascii() or not secret.isprintable():
                QMessageBox.warning(self, "Game telemetry",
                                    "Use the game's printable ASCII passphrase (1–128 characters).")
                return False
            if self._credential_state == "saved" and secret == flight_credentials.load_passphrase():
                return True
            if not flight_credentials.save_passphrase(secret):
                QMessageBox.warning(self, "Game telemetry",
                                    "Could not save and verify the passphrase in Windows Credential Manager.")
                return False
            self._passphrase_changed = True
            return True
        if self._credential_state == "saved":
            return True
        saved = flight_credentials.load_passphrase()
        if saved:
            return True
        if saved is None:
            QMessageBox.warning(self, "Game telemetry", "Could not read Windows Credential Manager. Try again.")
        else:
            QMessageBox.warning(self, "Game telemetry", "Enter your Game Telemetry Passphrase.")
        return False

    def _save_and_close(self):
        try:
            self.game_passphrase.mask()
            cfg = self.config_manager
            mode = self.navigation_mode.currentData()
            if mode == "beta" and not self._save_game_passphrase():
                self.tabs.setCurrentIndex(1)
                self.game_passphrase.setFocus()
                return
            self.game_passphrase.clear()
            self._set_cfg('Navigation', 'mode', mode)

            cfg.set_check_on_startup(self.check_updates_on_startup.isChecked())

            # General
            cfg.set_capture_monitor_id(self.capture_monitor_combo.currentData() or "")
            cfg.set_scan_interval(self.ocr_slider.value())
            self._set_cfg('Overlay', 'default_opacity', f"{self.opacity_spin.value():.2f}")
            self._set_cfg('Settings', 'refresh_interval_ms', self.refresh_spin.value())
            self._set_cfg('Overlay', 'compact_mode', self.compact_mode_check.isChecked())

            # Navigation
            if mode == "beta":
                self._set_cfg('Navigation', 'arrow_enabled', self.arrow_enabled_check.isChecked())
                self._set_cfg('Navigation', 'arrow_locked', self.arrow_locked_check.isChecked())
                self._set_cfg('Navigation', 'arrow_scale', self.arrow_scale_spin.value())
                if self.arrow_recenter_button.isChecked():
                    cfg.set_arrow_position(None, None, save=False)
            cfg.set_arrival_radius_m(self.arrival_radius_spin.value())
            cfg.set_kalman_max_speed_km_s(self.kalman_max_speed_spin.value())
            cfg.set_kalman_sigma_a(self.kalman_sigma_a_spin.value())
            cfg.set_kalman_sigma_z(self.kalman_sigma_z_spin.value())
            cfg.set_kalman_gate_nis(self.kalman_gate_nis_spin.value())
            cfg.set_kalman_coast_s(self.kalman_coast_s_spin.value())

            # OCR
            cfg.set_ocr_engine(self.text_engine_combo.currentText())
            cfg.set_pipeline_mode(self.pipeline_mode_combo.currentText())
            cfg.set_paddle_device(self.paddle_device_combo.currentText())
            cfg.set_glyph_engine(self.glyph_engine_combo.currentText())
            self._set_cfg('OCR', 'onnx_confidence_threshold', f"{self.onnx_threshold_spin.value():.2f}")

            # Debug
            cfg.set_show_capture_region(self.show_capture_region_check.isChecked())
            self._set_cfg('Debug', 'save_ocr_images', self.save_ocr_check.isChecked())
            self._set_cfg('Debug', 'save_glyph_crops', self.save_glyph_check.isChecked())
            self._set_cfg('Debug', 'verbose_mode', self.verbose_check.isChecked())
            self._set_cfg('Debug', 'record_telemetry', self.record_telemetry_check.isChecked())
            self._set_cfg('Logging', 'level', self.log_level_combo.currentText())

            # Hotkeys
            for row in range(self.hotkey_table.rowCount()):
                action_item = self.hotkey_table.item(row, 1)
                action = action_item.data(Qt.ItemDataRole.UserRole)
                new_hotkey = action_item.text()
                self.hotkey_listener.update_hotkey(action, new_hotkey)

            if cfg.save():
                logger.info("Configuration saved successfully")
                self.options_saved.emit(self._passphrase_changed)
                QMessageBox.information(self, "Success",
                                        "Settings have been saved successfully.")
                self.accept()
            else:
                QMessageBox.warning(self, "Error", "Failed to save configuration.")
        except Exception as exc:
            # A credential provider may include input data in its error text.
            logger.error("Error saving options (%s)", type(exc).__name__)
            QMessageBox.critical(self, "Error", "Could not save settings. Check the log and try again.")


class HotkeyEditDialog(QDialog):
    """Simple dialog for editing a hotkey."""

    def __init__(self, current_hotkey, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Modify Shortcut")
        self.setModal(True)

        layout = QVBoxLayout()
        layout.addWidget(QLabel("Press the new key combination:"))

        self.key_edit = QKeySequenceEdit(current_hotkey)
        layout.addWidget(self.key_edit)

        button_layout = QHBoxLayout()
        ok_button = QPushButton("OK")
        ok_button.clicked.connect(self.accept)
        button_layout.addWidget(ok_button)
        cancel_button = QPushButton("Cancel")
        cancel_button.clicked.connect(self.reject)
        button_layout.addWidget(cancel_button)
        layout.addLayout(button_layout)
        self.setLayout(layout)

        if parent is not None:
            self.setPalette(parent.palette())
            self.setStyleSheet(parent.styleSheet())

    def get_hotkey(self):
        """Returns the entered hotkey in pynput format (e.g., 'cmd+shift+p')."""
        sequence = self.key_edit.keySequence()
        if sequence.isEmpty():
            return ""

        key_string = sequence.toString().lower()
        parts = [p.strip() for p in key_string.split('+') if p.strip()]

        converted = []
        for p in parts:
            if sys.platform == 'darwin':
                if p == 'ctrl':
                    converted.append('cmd')
                elif p == 'meta':
                    converted.append('ctrl')
                else:
                    converted.append(p)
            else:
                if p == 'meta':
                    converted.append('cmd')
                else:
                    converted.append(p)
        return '+'.join(converted)
