from app.ui.styles import apply_style
import logging
import os
import sys
import time
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

from PySide6.QtCore import Qt, QSize, QTimer, QUrl, Signal
from PySide6.QtGui import QPixmap, QImage, QKeyEvent, QPainter
from PySide6.QtWidgets import QApplication
from PySide6.QtMultimedia import (
    QMediaDevices,
    QAudioInput,
    QAudioOutput,
    QMediaCaptureSession,
    QMediaRecorder,
    QCamera,
    QMediaPlayer,
    QMediaFormat,
)
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QLineEdit,
    QTextEdit,
    QComboBox,
    QCheckBox,
    QFrame,
    QFileDialog,
    QInputDialog,
    QMessageBox,
    QStackedWidget,
    QScrollArea,
    QProgressBar,
    QSizePolicy,
    QButtonGroup,
    QRadioButton,
)

import pymupdf

from app.core.camera_capture import (
    CAMERA_STATE_LABELS,
    CameraCaptureController,
    CameraState,
)
from app.core.ffmpeg_utils import format_duration, get_video_duration
from app.core.config_manager import get_gemini_api_key
from app.core.pdf_processor import inspect_pdf, render_thumbnail, PresentationInfo
from app.core.subtitles_generator import SUPPORTED_LANGUAGES
from app.core.meeting_recorder import ScreenRecordingProcess
from app.core.clone_manager import get_active_clone, list_clones
from app.ui.teleprompter_widget import TeleprompterWidget
from app.core import studio as studio_core
from app.ui.studio_pen import StudioPenOverlay
from app.ui.workers.studio_render_worker import StudioRenderWorker
from app.ui.dialogs.generate_cover_dialog import GenerateCoverDialog
from app.ui.dialogs.avatar_calibration_dialog import AvatarCalibrationDialog
from app.ui.dialogs.clone_engine_selection_dialog import CloneEngineSelectionDialog
from app.ui.voice_prompt_button import VoicePromptButton
from app.ui.views.class_panels import (
    build_result_view,
    build_setup_view,
    build_studio_view,
)
from app.ui.workers.class_render_workers import (
    ClassVideoRenderWorker,
    CloneLessonRenderWorker,
    TutorialPostProcessWorker,
)

logger = logging.getLogger(__name__)


class RecordClassView(QWidget):
    back_to_home = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pdf_info: Optional[PresentationInfo] = None
        self.cover_image_path: Optional[str] = None
        self.custom_bg_path: Optional[str] = None
        self.bgm_path: Optional[str] = None
        self.output_video_path: Optional[str] = None
        self.worker = None

        # Mode: "slides" or "screen" (tutorial de aplicativo)
        self.visual_mode: str = "slides"
        self.presenter_mode: str = "live"  # "live" or "clone"
        self.active_clone_data: Optional[dict] = get_active_clone()
        self.screen_recorder: Optional[ScreenRecordingProcess] = None
        self.screen_tutorial_video_path: Optional[str] = None

        # Publication Format & Vinhetas
        self.video_format: str = "youtube"  # 'youtube' (16:9), 'shorts' (9:16), 'reels' (9:16)
        self.vertical_layout: str = "presenter"  # 'presenter' (foco no apresentador) ou 'split_slides' (com slides)
        self.intro_mode: str = "auto"       # 'auto', 'custom', 'none'
        self.intro_video_path: Optional[str] = None
        self.outro_mode: str = "auto"       # 'auto', 'custom', 'none'
        self.outro_video_path: Optional[str] = None

        # SlideCast Studio state (shared core with web): 3 PDFs, scenes, ink
        self.studio = studio_core.new_studio_state()
        self.pdf_slots: dict = {}
        self.active_pdf_slot = 1
        self.studio_scene = "slide"
        self.segments: list = []
        self.has_scene_segments = False
        self.segment_start = 0.0
        self.segment_dir = None
        self.pen_overlay = None

        # Live Recording State (monotonic active-time tracking for pause/resume sync)
        self.current_slide_idx = 0
        self.is_recording = False
        self._is_paused = False
        self.record_start_time = 0.0
        self.slide_start_time = 0.0
        self._record_mono_start = 0.0
        self._pause_mono_start = 0.0
        self._paused_total_sec = 0.0
        self._slide_active_start = 0.0
        self._segment_active_start = 0.0
        self.recorded_slide_durations: List[float] = []
        self.audio_temp_path: Optional[str] = None
        self.camera_temp_path: Optional[str] = None
        self.recorded_camera_path: Optional[str] = None
        self._camera_recording_active = False
        self._audio_recording_error: Optional[str] = None

        # Camera controller (verified live frames + FFmpeg recording)
        self.camera_controller = CameraCaptureController(self)

        # Recording session & recorder (audio narration)
        self.capture_session = QMediaCaptureSession(self)
        self.audio_input = QAudioInput(self)
        self.capture_session.setAudioInput(self.audio_input)
        self.recorder = QMediaRecorder(self)
        self.recorder.errorOccurred.connect(self._on_audio_recorder_error)
        self.capture_session.setRecorder(self.recorder)

        # Timer for recording duration
        self.record_timer = QTimer(self)
        self.record_timer.setInterval(200)
        self.record_timer.timeout.connect(self._update_record_time_display)

        # Human voice recording/import for Clone Lesson (Step 4)
        self.custom_human_audio_path: Optional[str] = None
        self.is_voice_recording = False
        self.voice_record_start_time = 0.0

        self.voice_capture_session = QMediaCaptureSession(self)
        self.voice_audio_input = QAudioInput(self)
        self.voice_capture_session.setAudioInput(self.voice_audio_input)
        self.voice_recorder = QMediaRecorder(self)
        self.voice_capture_session.setRecorder(self.voice_recorder)

        self.voice_timer = QTimer(self)
        self.voice_timer.setInterval(200)
        self.voice_timer.timeout.connect(self._update_voice_timer_display)

        self.preview_player: Optional[QMediaPlayer] = None
        self.preview_audio_output: Optional[QAudioOutput] = None

        self._build_ui()
        self.pen_overlay = StudioPenOverlay(self.slide_display_frame)
        self.pen_overlay.state = self.studio
        self.pen_overlay.raise_()
        QTimer.singleShot(300, self._sync_pen_geometry)

        # Wire camera controller signals to both setup and studio previews
        self.camera_controller.frame_ready.connect(self._on_camera_frame)
        self.camera_controller.state_changed.connect(self._on_camera_state_changed)
        self.camera_controller.devices_changed.connect(self._on_camera_devices_changed)
        self.camera_controller.recording_error.connect(self._on_camera_recording_error)
        self.camera_controller.metrics_updated.connect(self._on_camera_metrics_updated)

        self._refresh_active_clone_ui()
        self._refresh_audio_and_video_devices()

        # Connect dynamic audio/video hardware change signals on a real instance
        self.media_devices = QMediaDevices(self)
        try:
            self.media_devices.audioInputsChanged.connect(self._refresh_audio_and_video_devices)
        except Exception as exc:
            logger.debug("audioInputsChanged signal unavailable: %s", exc)

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_audio_and_video_devices()
        self._refresh_active_clone_ui()
        if (
            self.presenter_mode == "live"
            and hasattr(self, "chk_enable_camera")
            and self.chk_enable_camera.isChecked()
            and not self.camera_controller.is_active
            and self.camera_controller.state != CameraState.STARTING
        ):
            self.camera_controller.start_camera(self._selected_camera_device())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_pen_geometry()

    def release_camera(self):
        """Release webcam hardware safely when leaving view or closing app."""
        if self.camera_controller.is_recording:
            self.camera_controller.stop_recording(discard=False)
        self.camera_controller.stop_camera()

    def _build_ui(self):
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)

        self.stack = QStackedWidget()
        root_layout.addWidget(self.stack)

        self.setup_view = build_setup_view(self)
        self.studio_view = build_studio_view(self)
        self.result_view = build_result_view(self)

        self.stack.addWidget(self.setup_view)   # Index 0: Configuração
        self.stack.addWidget(self.studio_view)  # Index 1: Estúdio ao Vivo
        self.stack.addWidget(self.result_view)  # Index 2: Vídeo Concluído

        self.stack.setCurrentIndex(0)

    def _update_presenter_cards_style(self):
        if not hasattr(self, "card_pres_live") or not hasattr(self, "card_pres_clone"):
            return
        if self.radio_pres_live.isChecked():
            apply_style(self.card_pres_live, "QFrame#cardPresLive { background-color: @primary_soft@; border: 1px solid @primary@; border-radius: 10px; }")
            apply_style(self.card_pres_clone, "QFrame#cardPresClone { background-color: @surface_alt@; border: 1px solid @border@; border-radius: 10px; }")
        else:
            apply_style(self.card_pres_live, "QFrame#cardPresLive { background-color: @surface_alt@; border: 1px solid @border@; border-radius: 10px; }")
            apply_style(self.card_pres_clone, "QFrame#cardPresClone { background-color: @primary_soft@; border: 1px solid @primary@; border-radius: 10px; }")

    def _update_format_cards_style(self):
        items = [
            (getattr(self, "card_fmt_yt", None), getattr(self, "radio_fmt_yt", None)),
            (getattr(self, "card_fmt_shorts", None), getattr(self, "radio_fmt_shorts", None)),
            (getattr(self, "card_fmt_reels", None), getattr(self, "radio_fmt_reels", None)),
        ]
        for card, radio in items:
            if card and radio:
                if radio.isChecked():
                    apply_style(card, "QFrame { background-color: @primary_soft@; border: 1px solid @primary@; border-radius: 10px; }")
                else:
                    apply_style(card, "QFrame { background-color: @surface_alt@; border: 1px solid @border@; border-radius: 10px; }")

    def _on_video_format_changed(self):
        if self.radio_fmt_yt.isChecked():
            self.video_format = "youtube"
            if hasattr(self, "box_vert_layout"):
                self.box_vert_layout.hide()
        elif self.radio_fmt_shorts.isChecked():
            self.video_format = "shorts"
            if hasattr(self, "box_vert_layout"):
                self.box_vert_layout.show()
        elif self.radio_fmt_reels.isChecked():
            self.video_format = "reels"
            if hasattr(self, "box_vert_layout"):
                self.box_vert_layout.show()
        self._update_format_cards_style()

    def _on_vertical_layout_changed(self):
        if hasattr(self, "radio_vlayout_presenter") and self.radio_vlayout_presenter.isChecked():
            self.vertical_layout = "presenter"
        else:
            self.vertical_layout = "split_slides"

    def _pick_custom_intro(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Selecionar Vinheta de Abertura",
            "",
            "Vídeos (*.mp4 *.mov *.mkv *.webm *.avi)",
        )
        if file_path:
            self.intro_video_path = file_path
            self.lbl_intro_file.setText(f"✓ {Path(file_path).name}")
            apply_style(self.lbl_intro_file, "color: @primary@; font-weight: 600; font-size: 11px;")
            self.radio_intro_custom.setChecked(True)
            self.intro_mode = "custom"
        elif not self.intro_video_path:
            self.radio_intro_auto.setChecked(True)
            self.intro_mode = "auto"

    def _pick_custom_outro(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Selecionar Vinheta de Encerramento",
            "",
            "Vídeos (*.mp4 *.mov *.mkv *.webm *.avi)",
        )
        if file_path:
            self.outro_video_path = file_path
            self.lbl_outro_file.setText(f"✓ {Path(file_path).name}")
            apply_style(self.lbl_outro_file, "color: @track2@; font-weight: 600; font-size: 11px;")
            self.radio_outro_custom.setChecked(True)
            self.outro_mode = "custom"
        elif not self.outro_video_path:
            self.radio_outro_auto.setChecked(True)
            self.outro_mode = "auto"

    def _on_intro_mode_changed(self):
        if self.radio_intro_auto.isChecked():
            self.intro_mode = "auto"
        elif self.radio_intro_custom.isChecked():
            if not self.intro_video_path:
                self._pick_custom_intro()
            else:
                self.intro_mode = "custom"
        else:
            self.intro_mode = "none"

    def _on_outro_mode_changed(self):
        if self.radio_outro_auto.isChecked():
            self.outro_mode = "auto"
        elif self.radio_outro_custom.isChecked():
            if not self.outro_video_path:
                self._pick_custom_outro()
            else:
                self.outro_mode = "custom"
        else:
            self.outro_mode = "none"

    def _switch_step(self, idx: int):
        self.step_stack.setCurrentIndex(idx)
        for i, btn in enumerate(self.step_buttons):
            if i == idx:
                apply_style(btn, "background: @primary@; color: @on_primary@; font-weight: 700; "
                    "border: 1px solid @border@; padding: 8px 12px; border-radius: 8px; font-size: 12px;")
            else:
                apply_style(btn, "background: @surface_alt@; color: @muted@; font-weight: 600; "
                    "border: 1px solid @border_strong@; padding: 8px 12px; border-radius: 8px; font-size: 12px;")

    # ----------------------------------------------------
    # EVENTS & HANDLERS
    # ----------------------------------------------------
    def _on_format_changed(self):
        if self.radio_slides.isChecked():
            self.visual_mode = "slides"
            self.lbl_format_desc.setText(
                "Apresente seus slides em PDF com narração sincronizada."
            )
            self.card_slides.show()
            self.box_screen_res.hide()
            self.box_presenter_mode.show()
            self._on_presenter_mode_changed()
        else:
            self.visual_mode = "screen"
            self.lbl_format_desc.setText(
                "Grave a tela do computador (tutorial de aplicativos, softwares e demonstrações) com microfone e teleprompter."
            )
            self.card_slides.hide()
            self.box_screen_res.show()
            self.box_presenter_mode.hide()
            self.card_clone_status.hide()
            if hasattr(self, "card_clone_dev_hint"):
                self.card_clone_dev_hint.hide()
            self.card_dev.show()
            self.btn_enter_studio.show()
            self.btn_generate_clone_lesson.hide()
            self.ct_title.setText("4. Roteiro da Aula para o Teleprompter (Opcional)")
            self.ct_sub.setText("Cole o roteiro abaixo. Ele rolará no topo da tela durante a gravação para você ler olhando para a câmera:")
        self._update_presenter_cards_style()

    def _on_presenter_mode_changed(self):
        self._update_presenter_cards_style()
        if self.visual_mode != "slides":
            return
        if self.radio_pres_clone.isChecked():
            self.presenter_mode = "clone"
            self.release_camera()
            self.card_clone_status.show()
            self.card_dev.hide()
            if hasattr(self, "card_clone_dev_hint"):
                self.card_clone_dev_hint.show()
            self.btn_enter_studio.hide()
            self.btn_generate_clone_lesson.show()
            self.ct_title.setText("4. Roteiro / Texto Falado pelo Clone IA")
            self.ct_sub.setText("Escreva ou dite abaixo o texto da aula. A IA sintetizará sua voz e animará seu avatar perfeitamente sobre os slides:")
        else:
            self.presenter_mode = "live"
            self.card_clone_status.hide()
            self.card_dev.show()
            if hasattr(self, "card_clone_dev_hint"):
                self.card_clone_dev_hint.hide()
            self.btn_enter_studio.show()
            self.btn_generate_clone_lesson.hide()
            self.ct_title.setText("4. Roteiro da Aula para o Teleprompter (Opcional)")
            self.ct_sub.setText("Cole o roteiro abaixo. Ele rolará no topo da tela durante a gravação para você ler olhando para a câmera:")

    @staticmethod
    def _device_id_bytes(dev) -> Optional[bytes]:
        if dev is None:
            return None
        try:
            return bytes(dev.id())
        except Exception:
            return None

    def _populate_camera_combos(self, video_devs: list) -> None:
        combos = [c for c in (getattr(self, "combo_cams", None), getattr(self, "studio_combo_cams", None)) if c is not None]
        if not combos:
            return

        selected_id = self._device_id_bytes(self.combo_cams.currentData()) if hasattr(self, "combo_cams") else None
        for combo in combos:
            combo.blockSignals(True)
            combo.clear()
            if video_devs:
                matched_idx = 0
                for idx, cam in enumerate(video_devs):
                    combo.addItem(f"📹 {cam.description()}", cam)
                    if selected_id is not None and self._device_id_bytes(cam) == selected_id:
                        matched_idx = idx
                combo.setCurrentIndex(matched_idx)
            else:
                combo.addItem("Nenhuma câmera detectada", None)
            combo.blockSignals(False)

    def _refresh_audio_and_video_devices(self):
        # Refresh Mics
        curr_mic_id = self._device_id_bytes(self.combo_mics.currentData()) if hasattr(self, "combo_mics") else None
        if hasattr(self, "combo_mics"):
            self.combo_mics.blockSignals(True)
            self.combo_mics.clear()
            audio_devs = QMediaDevices.audioInputs()
            if audio_devs:
                matched_idx = 0
                for idx, d in enumerate(audio_devs):
                    self.combo_mics.addItem(f"🎙️ {d.description()}", d)
                    if curr_mic_id is not None and self._device_id_bytes(d) == curr_mic_id:
                        matched_idx = idx
                self.combo_mics.setCurrentIndex(matched_idx)
            else:
                self.combo_mics.addItem("Microfone Padrão do Sistema", None)
            self.combo_mics.blockSignals(False)

        # Refresh Cams from controller (works with real devices and test providers)
        video_devs = self.camera_controller.list_devices()
        self._populate_camera_combos(video_devs)
        if not video_devs and self.chk_enable_camera.isChecked() and not self.camera_controller.is_active:
            self._on_camera_state_changed(
                CameraState.NO_CAMERA,
                "Nenhuma câmera encontrada. Você pode continuar gravando a aula apenas com slides e áudio.",
            )

    def _on_camera_devices_changed(self, video_devs: list):
        self._populate_camera_combos(video_devs)

    def _selected_camera_device(self):
        if hasattr(self, "combo_cams"):
            return self.combo_cams.currentData()
        return None

    def _on_camera_toggle(self, checked: bool):
        if hasattr(self, "combo_cams"):
            self.combo_cams.setEnabled(checked)
        if checked:
            self._refresh_audio_and_video_devices()
            self.camera_controller.start_camera(self._selected_camera_device())
        else:
            self.camera_controller.stop_camera()
            if hasattr(self, "lbl_studio_cam_warning"):
                self.lbl_studio_cam_warning.hide()

    def _on_camera_selection_changed(self, index: int):
        if index < 0:
            return
        if hasattr(self, "studio_combo_cams") and index < self.studio_combo_cams.count():
            self.studio_combo_cams.blockSignals(True)
            self.studio_combo_cams.setCurrentIndex(index)
            self.studio_combo_cams.blockSignals(False)
        if self.chk_enable_camera.isChecked() and not self._is_recording_or_paused():
            self.camera_controller.switch_camera(self._selected_camera_device())

    def _on_studio_camera_selection_changed(self, index: int):
        if index < 0:
            return
        if hasattr(self, "combo_cams") and index < self.combo_cams.count():
            self.combo_cams.blockSignals(True)
            self.combo_cams.setCurrentIndex(index)
            self.combo_cams.blockSignals(False)
        if self.chk_enable_camera.isChecked() and not self._is_recording_or_paused():
            self.camera_controller.switch_camera(self._selected_camera_device())

    def _toggle_camera_from_studio(self):
        if self._is_recording_or_paused():
            QMessageBox.information(
                self,
                "Gravação em andamento",
                "Finalize a gravação antes de ativar ou desativar a câmera.",
            )
            return
        self.chk_enable_camera.setChecked(not self.chk_enable_camera.isChecked())

    def _retry_camera(self):
        self._refresh_audio_and_video_devices()
        if not self.chk_enable_camera.isChecked():
            self.chk_enable_camera.setChecked(True)
            return
        self.camera_controller.start_camera(self._selected_camera_device())

    def _on_mirror_preview_toggled(self, checked: bool):
        if hasattr(self, "setup_cam_preview"):
            self.setup_cam_preview.set_mirror_preview(checked)
        if hasattr(self, "studio_cam_preview"):
            self.studio_cam_preview.set_mirror_preview(checked)

    def _on_camera_frame(self, image: QImage):
        if hasattr(self, "setup_cam_preview"):
            self.setup_cam_preview.set_frame(image)
        if hasattr(self, "studio_cam_preview"):
            self.studio_cam_preview.set_frame(image)

    def _on_camera_metrics_updated(self, metrics: dict):
        w = metrics.get("width", 0)
        h = metrics.get("height", 0)
        fps = metrics.get("fps", 0.0)
        if w > 0 and h > 0:
            state = self.camera_controller.state
            prefix = "Câmera gravando" if state == CameraState.RECORDING else "Câmera ativa"
            detail = f"{prefix} · {w}×{h} · {fps:.0f} fps"
            if hasattr(self, "lbl_cam_status") and state in (CameraState.ACTIVE, CameraState.RECORDING):
                self.lbl_cam_status.setText(detail)
            if hasattr(self, "lbl_studio_cam_detail") and state in (CameraState.ACTIVE, CameraState.RECORDING):
                self.lbl_studio_cam_detail.setText(detail)

    def _on_camera_state_changed(self, state: CameraState, message: str):
        if hasattr(self, "setup_cam_preview"):
            self.setup_cam_preview.set_state(state, message)
        if hasattr(self, "studio_cam_preview"):
            self.studio_cam_preview.set_state(state, message)

        is_error_like = state in (
            CameraState.NO_CAMERA,
            CameraState.PERMISSION_DENIED,
            CameraState.IN_USE,
            CameraState.ERROR,
        )
        if hasattr(self, "btn_retry_camera"):
            self.btn_retry_camera.setVisible(is_error_like)

        color_token = "@muted@"
        studio_badge = "⚪ Câmera desligada"
        if state == CameraState.RECORDING:
            color_token = "@danger@"
            studio_badge = "🔴 Câmera gravando"
        elif state == CameraState.ACTIVE:
            color_token = "@success@"
            studio_badge = "🟢 Câmera ativa"
        elif state == CameraState.PAUSED:
            color_token = "@warning@"
            studio_badge = "⏸ Câmera pausada"
        elif state == CameraState.STARTING:
            color_token = "@primary@"
            studio_badge = "⏳ Iniciando câmera..."
        elif is_error_like:
            color_token = "@danger@"
            studio_badge = f"⚠️ {CAMERA_STATE_LABELS[state]}"

        if hasattr(self, "lbl_cam_status"):
            self.lbl_cam_status.setText(message)
            apply_style(self.lbl_cam_status, f"color: {color_token}; font-size: 11px; font-weight: 600;")

        if hasattr(self, "lbl_studio_cam_status"):
            self.lbl_studio_cam_status.setText(studio_badge)
            apply_style(
                self.lbl_studio_cam_status,
                f"font-size: 12px; font-weight: 700; color: {color_token}; padding: 3px 8px; background: @surface_alt@; border-radius: 6px;",
            )

        if hasattr(self, "lbl_studio_cam_detail"):
            self.lbl_studio_cam_detail.setText(message)

        if hasattr(self, "btn_studio_toggle_camera"):
            cam_on = self.chk_enable_camera.isChecked()
            self.btn_studio_toggle_camera.setText("📷 Desativar câmera" if cam_on else "📷 Ativar câmera")

    def _on_camera_recording_error(self, message: str):
        logger.warning("Studio camera recording error: %s", message)
        if hasattr(self, "lbl_studio_cam_warning"):
            self.lbl_studio_cam_warning.setText(f"⚠️ Câmera interrompida: {message}")
            self.lbl_studio_cam_warning.show()

    def _on_audio_recorder_error(self, error, error_string: str):
        logger.error("Audio recorder error (%s): %s", error, error_string)
        self._audio_recording_error = error_string or str(error)

    def _is_recording_or_paused(self) -> bool:
        return bool(self.is_recording or self._is_paused)

    def _active_recording_elapsed(self) -> float:
        if self._record_mono_start <= 0.0:
            return 0.0
        now = self._pause_mono_start if (self._is_paused and self._pause_mono_start > 0.0) else time.monotonic()
        return max(0.0, (now - self._record_mono_start) - self._paused_total_sec)

    def _wait_audio_recorder_stopped(self, timeout_ms: int = 5000) -> None:
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while self.recorder.recorderState() != QMediaRecorder.RecorderState.StoppedState:
            if time.monotonic() >= deadline:
                logger.warning("Timed out waiting for QMediaRecorder to finalize audio file.")
                break
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()

    def _refresh_active_clone_ui(self):
        clone = get_active_clone()
        if clone:
            self.active_clone_data = clone
            name = clone.get("name", "Meu Clone IA")
            engine = clone.get("engine", "local")
            eng_badge = "🌐 Nuvem (ElevenLabs)" if engine == "cloud" else "💻 Local Gratuito (Neural Edge-TTS)"
            self.lbl_clone_name.setText(name)
            self.lbl_clone_engine.setText(f"Motor: {eng_badge}")

            face_p = clone.get("face_path")
            if face_p and os.path.exists(face_p):
                pix = QPixmap(face_p)
                if not pix.isNull():
                    scaled = pix.scaled(48, 48, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                    self.lbl_clone_face.setPixmap(scaled)
                else:
                    self.lbl_clone_face.setText("🎭")
            else:
                self.lbl_clone_face.setText("🎭")
        else:
            self.active_clone_data = None
            self.lbl_clone_name.setText("Nenhum Clone Calibrado")
            self.lbl_clone_engine.setText("Clique ao lado para calibrar em 15 segundos")
            self.lbl_clone_face.setText("➕")

    def _open_clone_calibration(self):
        dlg = AvatarCalibrationDialog(self)
        dlg.clone_updated.connect(lambda _: self._refresh_active_clone_ui())
        dlg.exec()
        self._refresh_active_clone_ui()

    def _start_clone_generation(self):
        if not self.pdf_info:
            QMessageBox.warning(
                self,
                "PDF Necessário",
                "Por favor, selecione o arquivo PDF dos slides da aula antes de gerar a videoaula com seu clone.",
            )
            return

        clone = get_active_clone()
        if not clone:
            reply = QMessageBox.question(
                self,
                "Calibrar Clone Digital",
                "Você ainda não calibrou o seu Clone Digital.\nDeseja abrir o estúdio de calibração do clone agora?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if reply == QMessageBox.Yes:
                self._open_clone_calibration()
            return

        script = self.edit_script.toPlainText().strip()
        is_tts = self.radio_audio_tts.isChecked() if hasattr(self, "radio_audio_tts") else True
        if is_tts and not script:
            QMessageBox.warning(
                self,
                "Roteiro Necessário",
                "Como você escolheu sintetizar a voz com IA, por favor, digite ou dite o texto do roteiro da aula.",
            )
            return
        elif not is_tts:
            if not self.custom_human_audio_path or not os.path.exists(self.custom_human_audio_path):
                QMessageBox.warning(
                    self,
                    "Áudio de Voz Necessário",
                    "Por favor, grave sua voz pelo microfone ou selecione um arquivo de áudio (MP3/WAV) antes de gerar a videoaula.",
                )
                return

        if not self.bgm_path:
            reply = QMessageBox.question(
                self,
                "Fundo Musical Suave",
                "Deseja adicionar uma música de fundo suave a esta videoaula?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if reply == QMessageBox.Yes:
                file_path, _ = QFileDialog.getOpenFileName(
                    self,
                    "Selecionar Música de Fundo",
                    "",
                    "Áudios (*.mp3 *.wav *.m4a *.aac *.ogg)",
                )
                if file_path:
                    self.bgm_path = file_path

        # Open lip-sync technology selection dialog (Cloud vs Local Neural vs Fast Local)
        dlg = CloneEngineSelectionDialog(self)
        if not dlg.exec():
            return
        chosen_engine = dlg.get_selected_engine()

        pdf_p = Path(self.pdf_info.file_path)
        if self.video_format in ("shorts", "reels"):
            suffix = f"{self.video_format}_{self.vertical_layout}"
        else:
            suffix = f"{self.video_format}"
        out_path = str(pdf_p.parent / f"{pdf_p.stem}_aula_clone_ia_{suffix}.mp4")

        self.stack.setCurrentIndex(2)
        self.lbl_result_icon.setText("⏳")
        self.lbl_result_title.setText("Gerando Videoaula com Meu Clone Digital IA...")
        self.lbl_result_status.setText("Processando fala e animando avatar sincronizado...")
        self.render_progress_bar.setValue(0)
        self.result_btn_container.hide()

        sub_lang = self.combo_sub_lang.currentData() or "pt"
        active_custom_audio = self.custom_human_audio_path if not is_tts else None
        self.worker = CloneLessonRenderWorker(
            pdf_path=self.pdf_info.file_path,
            script_text=script,
            output_path=out_path,
            clone_data=clone,
            class_title=self.edit_title.text().strip(),
            teacher_name=self.edit_teacher.text().strip(),
            cover_image=self.cover_image_path,
            bgm_path=self.bgm_path,
            enable_subtitles=self.chk_subtitles.isChecked(),
            subtitle_lang=sub_lang,
            engine_mode=chosen_engine,
            custom_audio_path=active_custom_audio,
            video_format=self.video_format,
            vertical_layout=self.vertical_layout,
            intro_mode=self.intro_mode,
            intro_video_path=self.intro_video_path,
            outro_mode=self.outro_mode,
            outro_video_path=self.outro_video_path,
            custom_bg_path=self.custom_bg_path,
            parent=self,
        )
        self.worker.progress_changed.connect(self._on_render_progress)
        self.worker.render_finished.connect(self._on_render_finished)
        self.worker.render_error.connect(self._on_render_error)
        self.worker.render_cancelled.connect(self._on_render_cancelled)
        self.btn_cancel_render.show()
        self.worker.start()

    def _on_audio_source_changed(self):
        if self.radio_audio_tts.isChecked():
            self.panel_audio_tts.show()
            self.panel_audio_record.hide()
            self.panel_audio_import.hide()
        elif self.radio_audio_record.isChecked():
            self.panel_audio_tts.hide()
            self.panel_audio_record.show()
            self.panel_audio_import.hide()
        else:
            self.panel_audio_tts.hide()
            self.panel_audio_record.hide()
            self.panel_audio_import.show()

    def _toggle_voice_recording(self):
        if not self.is_voice_recording:
            import tempfile
            temp_audio = str(Path(tempfile.gettempdir()) / f"teacher_voice_{int(time.time())}.m4a")
            self.custom_human_audio_path = temp_audio

            media_format = QMediaFormat()
            media_format.setFileFormat(QMediaFormat.FileFormat.MPEG4)
            media_format.setAudioCodec(QMediaFormat.AudioCodec.AAC)
            self.voice_recorder.setMediaFormat(media_format)
            self.voice_recorder.setOutputLocation(QUrl.fromLocalFile(temp_audio))
            self.voice_recorder.record()

            self.is_voice_recording = True
            self.voice_record_start_time = time.time()
            self.voice_timer.start()

            self.btn_record_voice.setText("⏹ Concluir Gravação")
            apply_style(self.btn_record_voice, "background: @danger@; color: @on_primary@; font-weight: 700; font-size: 12px; padding: 7px 16px; border-radius: 6px;")
            self.lbl_voice_status.setText("🔴 Gravando sua voz... Leia o roteiro com calma no seu ritmo.")
            apply_style(self.lbl_voice_status, "color: @danger@; font-weight: 700; font-size: 11px;")
            self.btn_play_voice.setEnabled(False)
        else:
            self.voice_timer.stop()
            self.voice_recorder.stop()
            self.is_voice_recording = False

            self.btn_record_voice.setText("🔄 Gravar Novamente")
            apply_style(self.btn_record_voice, "background: @surface_alt@; color: @primary@; font-weight: 600; font-size: 12px; padding: 7px 16px; border-radius: 6px;")
            QTimer.singleShot(300, self._on_voice_recording_finished)

    def _on_voice_recording_finished(self):
        if self.custom_human_audio_path and os.path.exists(self.custom_human_audio_path):
            dur = get_video_duration(self.custom_human_audio_path)
            self.lbl_voice_status.setText(f"✓ Voz humana gravada: {format_duration(dur)} - Pronta para a aula!")
            apply_style(self.lbl_voice_status, "color: @success@; font-weight: 700; font-size: 11px;")
            self.btn_play_voice.setEnabled(True)
            self.btn_play_voice.setText("▶ Ouvir Gravação")

    def _update_voice_timer_display(self):
        if self.is_voice_recording:
            elapsed = time.time() - self.voice_record_start_time
            self.lbl_voice_timer.setText(format_duration(elapsed))

    def _pick_human_audio_file(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Selecionar Gravação de Voz da Aula",
            "",
            "Áudios (*.mp3 *.wav *.m4a *.aac *.ogg *.flac)",
        )
        if file_path:
            self.custom_human_audio_path = file_path
            dur = get_video_duration(file_path)
            self.lbl_import_audio_status.setText(f"✓ {Path(file_path).name} ({format_duration(dur)})")
            apply_style(self.lbl_import_audio_status, "color: @success@; font-weight: 700; font-size: 11px;")
            self.btn_play_imported.setEnabled(True)
            self.btn_play_imported.setText("▶ Ouvir Áudio")

    def _play_preview_audio(self):
        if not self.custom_human_audio_path or not os.path.exists(self.custom_human_audio_path):
            return
        if not hasattr(self, "preview_player") or self.preview_player is None:
            self.preview_player = QMediaPlayer(self)
            self.preview_audio_output = QAudioOutput(self)
            self.preview_player.setAudioOutput(self.preview_audio_output)
            self.preview_audio_output.setVolume(1.0)
            self.preview_player.playbackStateChanged.connect(self._on_preview_playback_state_changed)

        if self.preview_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.preview_player.pause()
            self.btn_play_voice.setText("▶ Ouvir Gravação")
            self.btn_play_imported.setText("▶ Ouvir Áudio")
        else:
            self.preview_player.setSource(QUrl.fromLocalFile(self.custom_human_audio_path))
            self.preview_player.play()
            self.btn_play_voice.setText("⏸ Pausar")
            self.btn_play_imported.setText("⏸ Pausar")

    def _on_preview_playback_state_changed(self, state):
        if state != QMediaPlayer.PlaybackState.PlayingState:
            self.btn_play_voice.setText("▶ Ouvir Gravação")
            self.btn_play_imported.setText("▶ Ouvir Áudio")

    def _generate_cover_ai(self):
        topic = self.edit_title.text().strip() or "Capa para Aula Online"
        dlg = GenerateCoverDialog(self, default_topic=topic, default_aspect="16:9")
        if dlg.exec():
            generated = dlg.get_generated_image_path()
            if generated:
                self.cover_image_path = generated
                self.lbl_cover_status.setText(f"✓ Capa IA: {Path(generated).name}")
                apply_style(self.lbl_cover_status, "color: @success@; font-weight: 600;")

    def _pick_cover_image(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Selecionar Imagem de Capa (16:9 / 1280x720 recomendado)",
            "",
            "Imagens (*.png *.jpg *.jpeg *.webp)",
        )
        if file_path:
            self.cover_image_path = file_path
            self.lbl_cover_status.setText(f"✓ {Path(file_path).name}")
            apply_style(self.lbl_cover_status, "color: @success@; font-weight: 600;")

    def _pick_pdf(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Selecionar Apresentação de Slides (PDF)",
            "",
            "Arquivos PDF (*.pdf)",
        )
        if file_path:
            try:
                self.pdf_info = inspect_pdf(file_path)
                self.lbl_pdf_status.setText(f"✓ {self.pdf_info.file_name} ({self.pdf_info.page_count} slides)")
                apply_style(self.lbl_pdf_status, "color: @success@; font-weight: 600;")
            except Exception as e:
                QMessageBox.critical(self, "Erro no PDF", f"Falha ao abrir PDF:\n{e}")

    def _pick_txt_script(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Selecionar Roteiro da Aula",
            "",
            "Arquivos de Texto (*.txt *.md)",
        )
        if file_path:
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    text = f.read()
                self.edit_script.setPlainText(text)
            except Exception as e:
                QMessageBox.warning(self, "Aviso", f"Não foi possível ler o arquivo:\n{e}")

    def _pick_bgm(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Selecionar Música de Fundo",
            "",
            "Arquivos de Áudio (*.mp3 *.wav *.m4a *.aac *.ogg)",
        )
        if file_path:
            self.bgm_path = file_path
            self.lbl_bgm_status.setText(f"✓ {Path(file_path).name}")
            apply_style(self.lbl_bgm_status, "color: @success@; font-weight: 600;")

    def _enter_live_studio(self):
        if self.visual_mode == "slides":
            if not self.pdf_info:
                QMessageBox.warning(
                    self,
                    "PDF Necessário",
                    "Por favor, selecione o arquivo PDF dos slides da aula antes de entrar no estúdio.",
                )
                return
            self.nav_slide_bar_widget.show()
            apply_style(self.lbl_live_slide, "")
            self.current_slide_idx = 0
            self._update_slide_display()
        else:
            # Screen Tutorial Mode
            self.nav_slide_bar_widget.hide()
            self.lbl_live_slide.setPixmap(QPixmap())
            self.lbl_live_slide.setText(
                "🖥️ MODO TUTORIAL DE APLICATIVO ATIVO\n\n"
                "1. Ao clicar em '🔴 Iniciar Gravação', haverá uma contagem de 3 segundos.\n"
                "2. Alterne para a janela do aplicativo ou programa que deseja demonstrar.\n"
                "3. O microfone e o Teleprompter (se preenchido) estarão disponíveis.\n"
                "4. Ao terminar, clique em '⏹ Finalizar Aula & Gerar Vídeo'."
            )
            apply_style(self.lbl_live_slide, "color: @track2@; font-size: 15px; font-weight: 600; line-height: 1.6; padding: 24px;")

        # Prepare teleprompter text
        script = self.edit_script.toPlainText().strip()
        if script:
            self.prompter.set_script_text(script)
            self.prompter.show()
        else:
            self.prompter.hide()

        # Set selected audio device
        selected_audio_dev = self.combo_mics.currentData()
        if selected_audio_dev:
            self.audio_input.setDevice(selected_audio_dev)

        # Ensure live camera preview matches user selection
        self._refresh_audio_and_video_devices()
        if hasattr(self, "lbl_studio_cam_warning"):
            self.lbl_studio_cam_warning.hide()
        if self.chk_enable_camera.isChecked():
            if not self.camera_controller.is_active and self.camera_controller.state != CameraState.STARTING:
                self.camera_controller.start_camera(self._selected_camera_device())
        else:
            self.camera_controller.stop_camera()
        self._on_camera_state_changed(self.camera_controller.state, self.camera_controller.status_message)

        # Reset indicators
        self._is_paused = False
        self.lbl_rec_indicator.setText("⚪ Não Gravando")
        apply_style(self.lbl_rec_indicator, "font-weight: 700; color: @muted@; font-size: 13px;")
        self.lbl_rec_timer.setText("00:00:00")
        self.btn_rec_start.setEnabled(True)
        self.btn_rec_pause.setEnabled(False)
        self.btn_rec_pause.setText("⏸ Pausar")
        self.btn_rec_finish.setEnabled(False)
        if hasattr(self, "studio_combo_cams"):
            self.studio_combo_cams.setEnabled(True)
        if hasattr(self, "btn_studio_toggle_camera"):
            self.btn_studio_toggle_camera.setEnabled(True)

        # Switch to live studio
        self.stack.setCurrentIndex(1)
        QTimer.singleShot(50, self._sync_pen_geometry)

    def _leave_studio(self):
        if self._is_recording_or_paused():
            reply = QMessageBox.question(
                self,
                "Gravação em Andamento",
                "A aula está sendo gravada. Deseja cancelar a gravação e voltar à configuração?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return
            self._stop_recording_discard()

        self.stack.setCurrentIndex(0)

    def _toggle_prompter_visibility(self):
        if self.prompter.isVisible():
            self.prompter.hide()
            self.btn_studio_toggle_prompter.setText("📝 Teleprompter Oculto")
        else:
            self.prompter.show()
            self.btn_studio_toggle_prompter.setText("📝 Teleprompter Visível")

    def _update_slide_display(self):
        if not self.pdf_info:
            return
        total = self.pdf_info.page_count
        self.lbl_slide_counter.setText(f"Slide {self.current_slide_idx + 1} de {total}")

        try:
            png_bytes = render_thumbnail(
                self.pdf_info.file_path,
                self.current_slide_idx,
                max_dimension=1080,
            )
            qimg = QImage.fromData(png_bytes)
            pix = QPixmap.fromImage(qimg)
            # Scale smoothly to display frame
            scaled = pix.scaled(
                self.slide_display_frame.size() - QSize(20, 20),
                Qt.KeepAspectRatio,
                Qt.SmoothTransformation,
            )
            self.lbl_live_slide.setPixmap(scaled)
        except Exception as e:
            logger.warning("Erro ao renderizar slide ao vivo: %s", e)

    def _go_next_slide(self):
        if not self.pdf_info:
            return
        if self.current_slide_idx < self.pdf_info.page_count - 1:
            if self.is_recording:
                active_now = self._active_recording_elapsed()
                dur = max(0.1, active_now - self._slide_active_start)
                self.recorded_slide_durations.append(dur)
                self._slide_active_start = active_now
                self.slide_start_time = time.time()

            self.current_slide_idx += 1
            self._update_slide_display()
            self._segment_boundary()

    def _go_prev_slide(self):
        if self.current_slide_idx > 0:
            if self.is_recording:
                active_now = self._active_recording_elapsed()
                dur = max(0.1, active_now - self._slide_active_start)
                self.recorded_slide_durations.append(dur)
                self._slide_active_start = active_now
                self.slide_start_time = time.time()

            self.current_slide_idx -= 1
            self._update_slide_display()
            self._segment_boundary()

    def _start_recording(self):
        if self.visual_mode == "screen":
            timestamp = int(time.time())
            title_text = self.edit_title.text().strip()
            safe_title = "".join(c for c in title_text if c.isalnum() or c in (" ", "_", "-")).strip() or "tutorial"
            safe_title = safe_title.replace(" ", "_")

            save_dir = Path.home() / "Videos"
            if not save_dir.exists():
                save_dir = Path.home()
            raw_vid = str(save_dir / f"{safe_title}_{timestamp}_raw.mp4")
            self.screen_tutorial_video_path = raw_vid

            res_data = self.combo_screen_res.currentData() or "1920x1080"
            self.screen_recorder = ScreenRecordingProcess(
                output_video_path=raw_vid,
                video_size=res_data,
                fps=25,
            )

            # 3-second countdown dialog
            msg = QMessageBox(self)
            msg.setWindowTitle("Preparar para Gravar")
            msg.setText(
                "⏳ Iniciando gravação em 3 segundos...\n\n"
                "Alterne agora para a janela do aplicativo que você deseja demonstrar!"
            )
            msg.setIcon(QMessageBox.Information)
            msg.setStandardButtons(QMessageBox.Ok)
            QTimer.singleShot(2500, msg.accept)
            msg.exec()

            self.screen_recorder.start()
            self.is_recording = True
            self._is_paused = False
            self.record_start_time = time.time()
            self._record_mono_start = time.monotonic()
            self._paused_total_sec = 0.0

            self.lbl_rec_indicator.setText("🔴 GRAVANDO TELA DO TUTORIAL")
            apply_style(self.lbl_rec_indicator, "font-weight: 800; color: @danger@; font-size: 13px;")
            self.record_timer.start()

            self.btn_rec_start.setEnabled(False)
            self.btn_rec_pause.setEnabled(False)
            self.btn_rec_finish.setEnabled(True)
        else:
            import tempfile

            stamp = int(time.time())
            self._audio_recording_error = None
            self.audio_temp_path = str(Path(tempfile.gettempdir()) / f"class_audio_{stamp}.m4a")
            self.camera_temp_path = None
            self.recorded_camera_path = None
            self._camera_recording_active = False

            media_format = QMediaFormat()
            media_format.setFileFormat(QMediaFormat.FileFormat.Mpeg4Audio)
            media_format.setAudioCodec(QMediaFormat.AudioCodec.AAC)
            self.recorder.setMediaFormat(media_format)
            self.recorder.setOutputLocation(QUrl.fromLocalFile(self.audio_temp_path))

            if hasattr(self, "lbl_studio_cam_warning"):
                self.lbl_studio_cam_warning.hide()

            # Start camera recording if camera is enabled and running
            if self.chk_enable_camera.isChecked():
                if not self.camera_controller.is_active and self.camera_controller.state != CameraState.STARTING:
                    self.camera_controller.start_camera(self._selected_camera_device())
                if self.camera_controller.state in (CameraState.ACTIVE, CameraState.STARTING):
                    cam_out = str(Path(tempfile.gettempdir()) / f"class_camera_{stamp}.mp4")
                    if self.camera_controller.start_recording(cam_out, fps=25):
                        self.camera_temp_path = cam_out
                        self._camera_recording_active = True

            self.recorder.record()
            self.is_recording = True
            self._is_paused = False
            self.record_start_time = time.time()
            self.slide_start_time = time.time()
            self._record_mono_start = time.monotonic()
            self._pause_mono_start = 0.0
            self._paused_total_sec = 0.0
            self._slide_active_start = 0.0
            self._segment_active_start = 0.0
            self.recorded_slide_durations = []
            self.has_scene_segments = self.studio_scene != "slide"
            self.segments = []
            self.segment_dir = None
            self.segment_start = time.time()
            try:
                self.segments.append({"image": self._frame_image_path(), "duration": 5.0})
            except Exception as exc:
                logger.warning("Failed to capture initial studio segment frame: %s", exc)
                self.segments = []

            if self._camera_recording_active:
                self.lbl_rec_indicator.setText("🔴 GRAVANDO AULA · 📷 Câmera gravando")
            else:
                self.lbl_rec_indicator.setText("🔴 GRAVANDO AULA (somente slides)")
            apply_style(self.lbl_rec_indicator, "font-weight: 800; color: @danger@; font-size: 13px;")
            self.record_timer.start()

            self.btn_rec_start.setEnabled(False)
            self.btn_rec_pause.setEnabled(True)
            self.btn_rec_pause.setText("⏸ Pausar")
            self.btn_rec_finish.setEnabled(True)
            if hasattr(self, "studio_combo_cams"):
                self.studio_combo_cams.setEnabled(False)
            if hasattr(self, "btn_studio_toggle_camera"):
                self.btn_studio_toggle_camera.setEnabled(False)

    def _pause_recording(self):
        if self.visual_mode == "screen":
            return
        if self.is_recording and not self._is_paused:
            self.recorder.pause()
            self.camera_controller.pause_recording()
            self._pause_mono_start = time.monotonic()
            self._is_paused = True
            self.is_recording = False
            self.lbl_rec_indicator.setText("⏸ PAUSADO")
            apply_style(self.lbl_rec_indicator, "font-weight: 800; color: @warning@; font-size: 13px;")
            self.btn_rec_pause.setText("▶ Retomar")
        elif self._is_paused:
            if self._pause_mono_start > 0.0:
                self._paused_total_sec += max(0.0, time.monotonic() - self._pause_mono_start)
                self._pause_mono_start = 0.0
            self._is_paused = False
            self.is_recording = True
            self.recorder.record()
            self.camera_controller.resume_recording()
            if self.camera_controller.is_recording:
                self.lbl_rec_indicator.setText("🔴 GRAVANDO AULA · 📷 Câmera gravando")
            else:
                self.lbl_rec_indicator.setText("🔴 GRAVANDO AULA (somente slides)")
            apply_style(self.lbl_rec_indicator, "font-weight: 800; color: @danger@; font-size: 13px;")
            self.btn_rec_pause.setText("⏸ Pausar")

    def _update_record_time_display(self):
        if self.is_recording:
            elapsed = self._active_recording_elapsed()
            self.lbl_rec_timer.setText(format_duration(elapsed))

    def _stop_recording_discard(self):
        self.record_timer.stop()
        if self.visual_mode == "screen":
            if self.screen_recorder:
                raw_path = self.screen_recorder.stop()
                self.screen_recorder = None
                if raw_path and os.path.exists(raw_path):
                    try:
                        os.remove(raw_path)
                    except Exception:
                        pass
        else:
            self.recorder.stop()
            self._wait_audio_recorder_stopped(timeout_ms=3000)
            self.camera_controller.stop_recording(discard=True)

        self.is_recording = False
        self._is_paused = False
        self._camera_recording_active = False
        self.lbl_rec_indicator.setText("⚪ Não Gravando")
        apply_style(self.lbl_rec_indicator, "color: @muted@;")
        self.btn_rec_start.setEnabled(True)
        self.btn_rec_pause.setEnabled(False)
        self.btn_rec_pause.setText("⏸ Pausar")
        self.btn_rec_finish.setEnabled(False)
        if hasattr(self, "studio_combo_cams"):
            self.studio_combo_cams.setEnabled(True)
        if hasattr(self, "btn_studio_toggle_camera"):
            self.btn_studio_toggle_camera.setEnabled(True)

    def _finish_recording(self):
        if self.visual_mode == "screen":
            self.record_timer.stop()
            self.is_recording = False
            self._is_paused = False
            raw_video = ""
            if self.screen_recorder:
                raw_video = self.screen_recorder.stop()
                self.screen_recorder = None
            elif self.screen_tutorial_video_path:
                raw_video = self.screen_tutorial_video_path

            # If background music was not chosen, ask if user wants it now
            if not self.bgm_path:
                reply = QMessageBox.question(
                    self,
                    "Fundo Musical Suave",
                    "Deseja adicionar uma música de fundo suave a este tutorial?",
                    QMessageBox.Yes | QMessageBox.No,
                )
                if reply == QMessageBox.Yes:
                    file_path, _ = QFileDialog.getOpenFileName(
                        self,
                        "Selecionar Música de Fundo",
                        "",
                        "Áudios (*.mp3 *.wav *.m4a *.aac *.ogg)",
                    )
                    if file_path:
                        self.bgm_path = file_path

            raw_p = Path(raw_video)
            final_video_name = raw_p.stem.replace("_raw", "") + ".mp4"
            final_out_path = str(raw_p.parent / final_video_name)

            self.stack.setCurrentIndex(2)
            self.lbl_result_icon.setText("⏳")
            self.lbl_result_title.setText("Processando seu Tutorial...")
            self.render_progress_bar.setValue(0)
            self.result_btn_container.hide()

            sub_lang = self.combo_sub_lang.currentData()
            self.worker = TutorialPostProcessWorker(
                raw_video_path=raw_video,
                output_path=final_out_path,
                bgm_path=self.bgm_path,
                enable_subtitles=self.chk_subtitles.isChecked(),
                subtitle_lang=sub_lang,
                parent=self,
            )
            self.worker.progress_changed.connect(self._on_render_progress)
            self.worker.render_finished.connect(self._on_render_finished)
            self.worker.render_error.connect(self._on_render_error)
            self.worker.render_cancelled.connect(self._on_render_cancelled)
            self.btn_cancel_render.show()
            self.worker.start()
            return

        # Slides mode: close active timers cleanly before stopping recorders
        active_total = self._active_recording_elapsed()
        if self.segments:
            self.segments[-1]["duration"] = max(0.5, active_total - self._segment_active_start)
        last_dur = max(0.5, active_total - self._slide_active_start)
        self.recorded_slide_durations.append(last_dur)

        self.record_timer.stop()
        self.is_recording = False
        self._is_paused = False
        self.btn_rec_start.setEnabled(True)
        self.btn_rec_pause.setEnabled(False)
        self.btn_rec_pause.setText("⏸ Pausar")
        self.btn_rec_finish.setEnabled(False)
        if hasattr(self, "studio_combo_cams"):
            self.studio_combo_cams.setEnabled(True)
        if hasattr(self, "btn_studio_toggle_camera"):
            self.btn_studio_toggle_camera.setEnabled(True)

        # Finalize camera MP4 first (preserving any already-captured footage on error)
        cam_stats = self.camera_controller.stop_recording(discard=False)
        self._camera_recording_active = False
        if cam_stats and cam_stats.has_valid_video:
            self.recorded_camera_path = cam_stats.output_path
        else:
            self.recorded_camera_path = None
            if cam_stats and cam_stats.had_error:
                logger.warning("Camera recording ended with error: %s", cam_stats.error_message)

        # Finalize audio recording and wait for QMediaRecorder to flush to disk
        self.recorder.stop()
        self._wait_audio_recorder_stopped(timeout_ms=5000)
        actual_audio = self.recorder.actualLocation().toLocalFile() or self.audio_temp_path
        if actual_audio and os.path.isfile(actual_audio):
            self.audio_temp_path = actual_audio

        # Align final segment duration with probed audio duration to prevent A/V cutoff
        if self.audio_temp_path and os.path.isfile(self.audio_temp_path) and self.segments:
            probed_audio_dur = get_video_duration(self.audio_temp_path)
            if probed_audio_dur > 0.5:
                prior_sum = sum(float(s["duration"]) for s in self.segments[:-1])
                if probed_audio_dur > prior_sum + 0.2:
                    self.segments[-1]["duration"] = round(probed_audio_dur - prior_sum, 3)

        # If background music was not chosen, ask if user wants it now
        if not self.bgm_path:
            reply = QMessageBox.question(
                self,
                "Fundo Musical Suave",
                "Deseja adicionar uma música de fundo suave a esta videoaula?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if reply == QMessageBox.Yes:
                file_path, _ = QFileDialog.getOpenFileName(
                    self,
                    "Selecionar Música de Fundo",
                    "",
                    "Áudios (*.mp3 *.wav *.m4a *.aac *.ogg)",
                )
                if file_path:
                    self.bgm_path = file_path

        # Generate target video path
        pdf_p = Path(self.pdf_info.file_path)
        if self.video_format in ("shorts", "reels"):
            suffix = f"{self.video_format}_{self.vertical_layout}"
        else:
            suffix = f"{self.video_format}"
        out_path = str(pdf_p.parent / f"{pdf_p.stem}_aula_gravada_{suffix}.mp4")

        # Switch to Result View and start worker
        self.stack.setCurrentIndex(2)
        self.lbl_result_icon.setText("⏳")
        self.lbl_result_title.setText(
            "Renderizando sua Videoaula (com câmera)..." if self.recorded_camera_path else "Renderizando sua Videoaula..."
        )
        self.render_progress_bar.setValue(0)
        self.result_btn_container.hide()

        if getattr(self, "has_scene_segments", False) and self.segments:
            self.lbl_result_title.setText(
                "Renderizando sua Videoaula (cenas + câmera)..."
                if self.recorded_camera_path
                else "Renderizando sua Videoaula (com cenas)..."
            )
            self.worker = StudioRenderWorker(
                self.segments,
                self.audio_temp_path,
                out_path,
                camera_video_path=self.recorded_camera_path,
                parent=self,
            )
            self.worker.progress_changed.connect(self._on_render_progress)
            self.worker.render_finished.connect(self._on_render_finished)
            self.worker.render_error.connect(self._on_render_error)
            self.worker.render_cancelled.connect(self._on_render_cancelled)
            self.btn_cancel_render.show()
            self.worker.start()
            return

        # Use recorded visual segments when available (preserves exact slides visited & duration)
        segment_images = None
        render_durations = list(self.recorded_slide_durations)
        if self.segments and all(os.path.isfile(s["image"]) for s in self.segments):
            segment_images = [s["image"] for s in self.segments]
            render_durations = [float(s["duration"]) for s in self.segments]
        else:
            count = self.pdf_info.page_count
            if len(render_durations) < count:
                while len(render_durations) < count:
                    render_durations.append(5.0)
            elif len(render_durations) > count:
                render_durations = render_durations[:count]

        sub_lang = self.combo_sub_lang.currentData()
        self.worker = ClassVideoRenderWorker(
            pdf_path=self.pdf_info.file_path,
            durations=render_durations,
            audio_path=self.audio_temp_path,
            output_path=out_path,
            class_title=self.edit_title.text().strip(),
            teacher_name=self.edit_teacher.text().strip(),
            cover_image=self.cover_image_path,
            bgm_path=self.bgm_path,
            enable_subtitles=self.chk_subtitles.isChecked(),
            subtitle_lang=sub_lang,
            video_format=self.video_format,
            vertical_layout=self.vertical_layout,
            intro_mode=self.intro_mode,
            intro_video_path=self.intro_video_path,
            outro_mode=self.outro_mode,
            outro_video_path=self.outro_video_path,
            avatar_video_path=self.recorded_camera_path,
            custom_bg_path=self.custom_bg_path,
            segment_images=segment_images,
            loop_avatar=False,
            parent=self,
        )
        self.worker.progress_changed.connect(self._on_render_progress)
        self.worker.render_finished.connect(self._on_render_finished)
        self.worker.render_error.connect(self._on_render_error)
        self.worker.render_cancelled.connect(self._on_render_cancelled)
        self.btn_cancel_render.show()
        self.worker.start()

    def _on_render_progress(self, frac: float, msg: str):
        val = int(frac * 100)
        self.render_progress_bar.setValue(val)
        self.lbl_result_status.setText(msg)

    def _cancel_render(self):
        if self.worker is not None:
            self.worker.cancel()
            self.lbl_result_status.setText("Cancelando renderização...")

    def _on_render_cancelled(self):
        self.output_video_path = None
        self.btn_cancel_render.hide()
        self.lbl_result_icon.setText("⏹")
        self.lbl_result_title.setText("Renderização Cancelada")
        self.lbl_result_status.setText("A renderização foi cancelada. Ajuste e tente novamente.")
        self.result_btn_container.show()

    def _on_render_finished(self, video_path: str):
        self.output_video_path = video_path
        self.btn_cancel_render.hide()
        self.render_progress_bar.setValue(100)
        self.lbl_result_icon.setText("🎉")
        if self.visual_mode == "screen":
            self.lbl_result_title.setText("Tutorial Gravado com Sucesso!")
        else:
            self.lbl_result_title.setText("Videoaula Gerada com Sucesso!")
        self.lbl_result_status.setText(f"Arquivo salvo em:\n{video_path}")
        self.result_btn_container.show()

    def _on_render_error(self, err: str):
        self.btn_cancel_render.hide()
        self.lbl_result_icon.setText("❌")
        self.lbl_result_title.setText("Erro na Renderização")
        self.lbl_result_status.setText(f"Ocorreu um erro:\n{err}")
        QMessageBox.critical(self, "Erro", f"Falha ao gerar vídeo:\n{err}")

    def _play_generated_video(self):
        if self.output_video_path and os.path.exists(self.output_video_path):
            try:
                if sys.platform == "win32":
                    os.startfile(self.output_video_path)
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", self.output_video_path])
                else:
                    subprocess.Popen(["xdg-open", self.output_video_path])
            except Exception as e:
                QMessageBox.warning(self, "Aviso", f"Não foi possível abrir o player:\n{e}")

    def _open_output_folder(self):
        if self.output_video_path:
            folder = str(Path(self.output_video_path).parent.resolve())
            try:
                if sys.platform == "win32":
                    subprocess.Popen(["explorer", folder])
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", folder])
                else:
                    subprocess.Popen(["xdg-open", folder])
            except Exception as e:
                QMessageBox.warning(self, "Aviso", f"Não foi possível abrir a pasta:\n{e}")

    def _reset_for_new_class(self):
        self.stack.setCurrentIndex(0)


    # --- SlideCast Studio: multi-PDF, scenes, ink, recorded segments -------
    def _sync_pen_geometry(self):
        if self.pen_overlay is not None and hasattr(self, "slide_display_frame"):
            self.pen_overlay.setGeometry(self.slide_display_frame.rect().adjusted(8, 8, -8, -8))
            self.pen_overlay.raise_()

    def _pick_pdf_slot(self, slot: int):
        file_path, _ = QFileDialog.getOpenFileName(self, f"Selecionar PDF {slot}", "", "Documentos PDF (*.pdf)")
        if not file_path:
            return
        try:
            info = inspect_pdf(file_path)
        except Exception as exc:
            QMessageBox.warning(self, "PDF inválido", str(exc)); return
        self.pdf_slots[slot] = {"info": info, "page": 0}
        self.studio = studio_core.set_pdf(self.studio, slot, file_path, info.page_count, Path(file_path).stem)
        if slot == 1:
            self.pdf_info = info
        self._switch_pdf_slot(slot)

    def _switch_pdf_slot(self, slot: int):
        if slot not in self.pdf_slots:
            self._pick_pdf_slot(slot); return
        if self.pdf_info is not None:
            self.pdf_slots[self.active_pdf_slot] = {"info": self.pdf_info, "page": self.current_slide_idx}
        self.active_pdf_slot = slot
        entry = self.pdf_slots[slot]
        self.pdf_info = entry["info"]; self.current_slide_idx = int(entry.get("page", 0))
        self.studio = studio_core.switch_pdf(self.studio, slot)
        self.studio_scene = "slide"
        self._update_slide_display(); self._segment_boundary()

    def _on_pen_changed(self, *_):
        modes = ["off", "temp", "perm", "highlight"]
        mode = modes[self.combo_pen.currentIndex()] if hasattr(self, "combo_pen") else "off"
        self.studio["temp_ttl"] = [3, 5, 8][self.combo_ttl.currentIndex()] if hasattr(self, "combo_ttl") else 5
        if self.pen_overlay is not None:
            self.pen_overlay.state = self.studio
            self.pen_overlay.set_enabled(mode, board=self.studio_scene == "whiteboard")

    def _show_scene(self, scene: str):
        self.studio_scene = scene
        if scene == "slide":
            self._update_slide_display()
        elif scene == "whiteboard":
            pix = QPixmap(1280, 720); pix.fill(Qt.white)
            self.lbl_live_slide.setPixmap(pix)
            self.lbl_slide_counter.setText("Quadro branco — desenhe com a caneta")
        else:
            import tempfile
            payloads = {
                "bible": dict(self.studio["bible"]),
                "quiz": dict(self.studio["quiz"]),
                "brainstorm": dict(self.studio["brainstorm"]),
                "title": {"text": self.edit_title.text().strip() or "SlideCast Studio"},
            }
            if scene == "bible" and not payloads["bible"].get("text"):
                text, ok = QInputDialog.getMultiLineText(self, "Bíblia", "Referência e texto do versículo (seu/licenciado):", "João 1:1\n")
                if ok and text:
                    lines = text.splitlines(); payloads["bible"] = {"reference": lines[0], "text": "\n".join(lines[1:]), "version": "Texto fornecido pela usuária"}
                    self.studio["bible"] = payloads["bible"]
            if scene == "quiz" and not payloads["quiz"].get("question"):
                q, ok = QInputDialog.getText(self, "Quiz", "Enunciado:")
                if ok and q:
                    opts, ok2 = QInputDialog.getMultiLineText(self, "Quiz", "Alternativas (uma por linha):", "")
                    if ok2:
                        payloads["quiz"] = {"question": q, "options": [o for o in opts.splitlines() if o.strip()], "correct": 0, "revealed": False}
                        self.studio["quiz"] = payloads["quiz"]
            if scene == "brainstorm" and not payloads["brainstorm"].get("cards"):
                cards, ok = QInputDialog.getMultiLineText(self, "Brainstorm", "Cards (um por linha):", "")
                if ok:
                    payloads["brainstorm"] = {"title": "Brainstorm", "cards": [c for c in cards.splitlines() if c.strip()]}
                    self.studio["brainstorm"] = payloads["brainstorm"]
            out = str(Path(tempfile.gettempdir()) / f"slidecast_scene_{scene}.png")
            try:
                studio_core.render_scene_card_png(scene, payloads.get(scene, {}), out)
                self.lbl_live_slide.setPixmap(QPixmap(out).scaled(self.lbl_live_slide.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))
                self.lbl_slide_counter.setText(f"Cena: {scene}")
            except Exception as exc:
                logger.warning("Scene render failed: %s", exc)
        if scene != "slide":
            self.has_scene_segments = True
        self._on_pen_changed()
        self._segment_boundary()

    def _frame_image_path(self) -> str:
        """Current stage frame as PNG (slide + visible ink, or scene card)."""
        import tempfile
        self.segment_dir = self.segment_dir or Path(tempfile.mkdtemp(prefix="slidecast_segments_"))
        out = Path(self.segment_dir) / f"frame_{len(self.segments):04d}.png"
        if self.studio_scene in ("bible", "quiz", "brainstorm", "title"):
            payload = dict(self.studio.get(self.studio_scene, {})) if self.studio_scene != "title" else {"text": self.edit_title.text().strip() or "SlideCast Studio"}
            studio_core.render_scene_card_png(self.studio_scene, payload, str(out))
            return str(out)
        png = render_thumbnail(self.pdf_info.file_path, self.current_slide_idx, max_dimension=1920)
        img = QImage.fromData(png)
        if self.studio_scene == "whiteboard":
            img = QImage(1920, 1080, QImage.Format_RGB32); img.fill(Qt.white)
        painter = QPainter(img)
        now = time.time()
        strokes = list(studio_core.visible_strokes(self.studio, now=now))
        if self.studio_scene == "whiteboard":
            strokes = [{"kind": "perm", "color": s.get("color", "#1d4ed8"), "width": 6, "points": s["points"]} for s in self.studio["whiteboard"]["strokes"]]
        for s in strokes:
            from PySide6.QtGui import QPen as _QP, QColor as _QC
            col = _QC(s.get("color", "#e11d48"))
            if s.get("kind") == "highlight": col.setAlpha(90)
            painter.setPen(_QP(col, int(s.get("width", 4)) * 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            pts = s.get("points", [])
            for a, b in zip(pts, pts[1:]):
                painter.drawLine(int(a[0] * img.width()), int(a[1] * img.height()), int(b[0] * img.width()), int(b[1] * img.height()))
        painter.end(); img.save(str(out))
        return str(out)

    def _segment_boundary(self):
        if not getattr(self, "is_recording", False) or self.visual_mode != "slides" or not self.pdf_info:
            return
        active_now = self._active_recording_elapsed()
        try:
            image = self._frame_image_path()
        except Exception as exc:
            logger.warning("Segment frame failed: %s", exc)
            return
        if self.segments:
            self.segments[-1]["duration"] = max(0.5, active_now - self._segment_active_start)
        self.segments.append({"image": image, "duration": 5.0})
        self._segment_active_start = active_now
        self.segment_start = time.time()

    # Keyboard navigation during live studio
    def keyPressEvent(self, event: QKeyEvent):
        if self.stack.currentIndex() == 1:  # In studio
            if event.key() == Qt.Key_Right:
                self._go_next_slide()
                event.accept()
                return
            elif event.key() == Qt.Key_Left:
                self._go_prev_slide()
                event.accept()
                return
            elif event.key() == Qt.Key_Space:
                # Toggle teleprompter play/pause with spacebar
                self.prompter.toggle_play()
                event.accept()
                return
        super().keyPressEvent(event)
