"""Automated tests for live camera capture, preview, recording, and MP4 export in Gravar aula.

Covers all 11 scenarios required by the camera correction specification:
1. Missing camera -> graceful message & recovery without crash.
2. Device enumeration & selection -> chosen source initialized.
3. Permission denied / camera busy -> specific error state + retry control.
4. Monotonic frame timestamps -> preview updates & out-of-order rejection.
5. Stop / restart / switch camera -> clean resource release & consistent state.
6. Start, pause, resume, stop recording -> camera frames written with synced timing.
7. PDF + camera scene -> exported MP4 contains both slide content and live camera PiP.
8. Scene/page switching during recording -> camera persists across all slides/scenes.
9. Camera failure mid-recording -> non-destructive error, recorded media preserved & exportable.
10. Exported MP4 validation -> ffprobe streams/duration + real pixel motion across frames.
11. Regression without camera -> slides-only class recording & export still works cleanly.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import struct
import subprocess
import time
import wave

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pymupdf
import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QSize
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtMultimedia import QCamera
from PySide6.QtWidgets import QApplication

from app.core.camera_capture import (
    CameraCaptureController,
    CameraState,
    CameraVideoWriter,
    classify_camera_error,
    compute_even_target_size,
    select_best_camera_format,
)
from app.core.class_video_builder import build_class_video
from app.core.ffmpeg_utils import get_ffmpeg_paths
from app.core.video_generator import generate_video
from app.ui.camera_preview_widget import CameraPreviewWidget
from app.ui.views.record_class_view import RecordClassView


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _make_synthetic_frame(width: int, height: int, step: int) -> QImage:
    """Create a distinct synthetic camera frame with a moving bright marker."""
    img = QImage(width, height, QImage.Format.Format_RGB888)
    img.fill(QColor(25, 40, 75))
    painter = QPainter(img)
    # Moving colored block so frame-to-frame pixel variation is unmistakable
    x = int((step * 27) % max(1, width - 120))
    y = int((step * 13) % max(1, height - 90))
    painter.fillRect(x, y, 120, 90, QColor(240, 80 + (step * 17) % 150, 40))
    painter.fillRect(12, 12, 60, 60, QColor((step * 31) % 255, 220, 110))
    painter.end()
    return img


def _make_wav(path: Path, duration_sec: float = 3.0, freq: float = 440.0) -> Path:
    sr = 16000
    n = int(sr * duration_sec)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(
            b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * freq * i / sr))) for i in range(n))
        )
    return path


def _make_slide_images(tmp_path: Path, colors: list[tuple[float, float, float]]) -> list[Path]:
    paths: list[Path] = []
    for idx, rgb in enumerate(colors):
        doc = pymupdf.open()
        page = doc.new_page(width=1280, height=720)
        page.draw_rect(pymupdf.Rect(0, 0, 1280, 720), color=rgb, fill=rgb)
        page.insert_text((80, 120), f"Slide {idx + 1}", fontsize=64, color=(1, 1, 1))
        out = tmp_path / f"slide_{idx + 1}.png"
        page.get_pixmap(dpi=72).save(str(out))
        doc.close()
        paths.append(out)
    return paths


def _ffprobe_json(media_path: Path) -> dict:
    _, ffprobe = get_ffmpeg_paths()
    assert ffprobe, "ffprobe is required for media verification"
    res = subprocess.run(
        [
            ffprobe,
            "-v", "error",
            "-show_entries", "format=duration:stream=codec_type,codec_name,width,height,r_frame_rate,nb_frames,sample_aspect_ratio",
            "-of", "json",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(res.stdout)


def _extract_frame_image(video_path: Path, timestamp_sec: float, out_png: Path) -> QImage:
    ffmpeg_exe, _ = get_ffmpeg_paths()
    assert ffmpeg_exe, "ffmpeg is required"
    subprocess.run(
        [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-loglevel", "error",
            "-ss", f"{timestamp_sec:.2f}",
            "-i", str(video_path),
            "-frames:v", "1",
            str(out_png),
        ],
        check=True,
    )
    img = QImage(str(out_png))
    assert not img.isNull()
    return img


def _region_mean_abs_diff(img_a: QImage, img_b: QImage, x0: int, y0: int, w: int, h: int) -> float:
    a = img_a.convertToFormat(QImage.Format.Format_RGB888)
    b = img_b.convertToFormat(QImage.Format.Format_RGB888)
    total = 0
    count = 0
    for y in range(y0, min(y0 + h, a.height(), b.height()), 4):
        for x in range(x0, min(x0 + w, a.width(), b.width()), 4):
            ca = a.pixelColor(x, y)
            cb = b.pixelColor(x, y)
            total += abs(ca.red() - cb.red()) + abs(ca.green() - cb.green()) + abs(ca.blue() - cb.blue())
            count += 3
    return total / max(1, count)


class _FakeFormat:
    def __init__(self, w: int, h: int, fps: float):
        self._size = QSize(w, h)
        self._fps = fps

    def resolution(self):
        return self._size

    def maxFrameRate(self):
        return self._fps


class _FakeDevice:
    def __init__(self, dev_id: bytes, description: str):
        self._id = dev_id
        self._description = description

    def id(self):
        return self._id

    def description(self):
        return self._description

    def videoFormats(self):
        return [_FakeFormat(640, 480, 30.0), _FakeFormat(1280, 720, 30.0)]


def test_format_selection_and_even_size_no_upscale():
    fmts = [
        _FakeFormat(1920, 1080, 30.0),
        _FakeFormat(1280, 720, 30.0),
        _FakeFormat(640, 480, 30.0),
        _FakeFormat(1280, 720, 10.0),
    ]
    chosen = select_best_camera_format(fmts)
    assert chosen.resolution().width() == 1280
    assert chosen.resolution().height() == 720
    assert chosen.maxFrameRate() == 30.0

    # Never upscales a low-res camera (640x480 stays 640x480)
    assert compute_even_target_size(640, 480) == (640, 480)
    # Downscales 1080p cleanly preserving 16:9 and even dimensions
    assert compute_even_target_size(1920, 1080) == (1280, 720)
    # Preserves odd dimensions rounded down to even
    assert compute_even_target_size(641, 481) == (640, 480)


def test_1_missing_camera_graceful_state_and_recovery(qapp):
    """Scenario 1: No camera detected -> explicit message, studio stays usable without crash."""
    view = RecordClassView()
    try:
        view.camera_controller._device_provider = lambda: []
        view._refresh_audio_and_video_devices()
        assert view.combo_cams.count() == 1
        assert "Nenhuma câmera" in view.combo_cams.itemText(0)

        view.chk_enable_camera.setChecked(True)
        assert view.camera_controller.state == CameraState.NO_CAMERA
        assert "Nenhuma câmera encontrada" in view.lbl_cam_status.text()
        assert not view.btn_retry_camera.isHidden()

        # Disable cleanly recovers to OFF
        view.chk_enable_camera.setChecked(False)
        assert view.camera_controller.state == CameraState.OFF
    finally:
        view.release_camera()


def test_2_and_5_device_enumeration_selection_and_switching(qapp, monkeypatch):
    """Scenarios 2 & 5: Enumerate devices, select target, stop/restart/switch cleanly."""
    fake_a = _FakeDevice(b"/dev/video0", "Webcam Principal")
    fake_b = _FakeDevice(b"/dev/video2", "Webcam USB Secundária")

    started_devices: list[str] = []
    stopped_count = [0]

    class _StubCamera:
        Error = QCamera.Error

        def __init__(self, device, parent=None):
            self.device = device
            self._fmt = None
            self.errorOccurred = type("_Sig", (), {"connect": lambda s, fn: None, "disconnect": lambda s: None})()

        def setCameraFormat(self, fmt):
            self._fmt = fmt

        def start(self):
            started_devices.append(self.device.description())

        def stop(self):
            stopped_count[0] += 1

        def error(self):
            return QCamera.Error.NoError

        def errorString(self):
            return ""

        def deleteLater(self):
            pass

    monkeypatch.setattr("app.core.camera_capture.QCamera", _StubCamera)

    ctrl = CameraCaptureController(device_provider=lambda: [fake_a, fake_b])
    monkeypatch.setattr(ctrl._session, "setCamera", lambda cam: None)

    devs = ctrl.list_devices()
    assert [d.description() for d in devs] == ["Webcam Principal", "Webcam USB Secundária"]

    # Must stay STARTING until an actual frame arrives (never falsely ACTIVE)
    assert ctrl.start_camera(devs[0]) is True
    assert ctrl.state == CameraState.STARTING
    assert started_devices == ["Webcam Principal"]

    # Confirming real frame transitions to ACTIVE
    assert ctrl.inject_frame(_make_synthetic_frame(640, 480, 1), timestamp_us=100_000) is True
    assert ctrl.state == CameraState.ACTIVE

    # Switching camera stops old instance and initializes second device
    assert ctrl.switch_camera(devs[1]) is True
    assert stopped_count[0] >= 1
    assert started_devices[-1] == "Webcam USB Secundária"
    assert ctrl.state == CameraState.STARTING

    # Stopping camera releases hardware and returns to OFF
    ctrl.stop_camera()
    assert stopped_count[0] >= 2
    assert ctrl.state == CameraState.OFF


def test_3_permission_and_busy_errors_offer_retry(qapp):
    """Scenario 3: Permission denied & device busy map to clear messages and retry UI."""
    st_perm, msg_perm = classify_camera_error("Permission denied opening /dev/video0")
    assert st_perm == CameraState.PERMISSION_DENIED
    assert "Permissão de câmera negada" in msg_perm

    st_busy, msg_busy = classify_camera_error("Device or resource busy (EBUSY)")
    assert st_busy == CameraState.IN_USE
    assert "em uso por outro aplicativo" in msg_busy

    view = RecordClassView()
    try:
        view.camera_controller.handle_camera_error(QCamera.Error.CameraError, "Permission denied")
        assert view.camera_controller.state == CameraState.PERMISSION_DENIED
        assert "Permissão de câmera negada" in view.lbl_cam_status.text()
        assert not view.btn_retry_camera.isHidden()

        view.camera_controller.handle_camera_error(QCamera.Error.CameraError, "Device busy")
        assert view.camera_controller.state == CameraState.IN_USE
        assert "em uso" in view.lbl_cam_status.text()
    finally:
        view.release_camera()


def test_4_monotonic_frames_update_preview_and_reject_out_of_order(qapp):
    """Scenario 4: Monotonic timestamps update preview; regressive timestamps are rejected."""
    ctrl = CameraCaptureController(device_provider=lambda: [])
    preview = CameraPreviewWidget(mirror_preview=True)
    ctrl.frame_ready.connect(preview.set_frame)
    ctrl.state_changed.connect(preview.set_state)

    assert ctrl.inject_frame(_make_synthetic_frame(640, 480, 0), timestamp_us=1_000_000) is True
    assert ctrl.inject_frame(_make_synthetic_frame(640, 480, 1), timestamp_us=1_040_000) is True
    # Out-of-order frame must be rejected
    assert ctrl.inject_frame(_make_synthetic_frame(640, 480, 2), timestamp_us=1_020_000) is False
    assert ctrl.inject_frame(_make_synthetic_frame(640, 480, 3), timestamp_us=1_080_000) is True

    assert ctrl.state == CameraState.ACTIVE
    assert ctrl.frame_count == 3
    assert preview.frame_updates == 3
    # Verify paintEvent renders without error
    preview.resize(320, 180)
    assert not preview.grab().isNull()


def test_6_pause_resume_camera_recording_sync_and_motion(qapp, tmp_path):
    """Scenario 6: Start, pause, resume, stop recording produces valid MP4 with active duration & motion."""
    cam_mp4 = tmp_path / "camera_pause_resume.mp4"
    ctrl = CameraCaptureController(device_provider=lambda: [])

    # Seed first frame so controller is ACTIVE
    assert ctrl.inject_frame(_make_synthetic_frame(640, 480, 0), timestamp_us=0) is True
    assert ctrl.start_recording(str(cam_mp4), fps=20) is True
    assert ctrl.state == CameraState.RECORDING

    # Record ~1.2s of moving frames
    for step in range(1, 25):
        ctrl.inject_frame(_make_synthetic_frame(640, 480, step), timestamp_us=step * 50_000)
        time.sleep(0.05)

    # Pause for 0.8s (frames arriving during pause must NOT advance recorded video)
    ctrl.pause_recording()
    assert ctrl.state == CameraState.PAUSED
    for step in range(25, 33):
        ctrl.inject_frame(_make_synthetic_frame(640, 480, step), timestamp_us=step * 50_000)
        time.sleep(0.10)

    # Resume for ~1.2s more
    ctrl.resume_recording()
    assert ctrl.state == CameraState.RECORDING
    for step in range(33, 57):
        ctrl.inject_frame(_make_synthetic_frame(640, 480, step), timestamp_us=step * 50_000)
        time.sleep(0.05)

    stats = ctrl.stop_recording(discard=False)
    assert stats is not None
    assert stats.has_valid_video
    assert stats.width == 640 and stats.height == 480
    assert stats.unique_frames >= 35
    # Active recording was ~2.4s (excluding 0.8s pause)
    info = _ffprobe_json(cam_mp4)
    duration = float(info["format"]["duration"])
    assert 1.8 <= duration <= 3.1, f"Unexpected active duration (pause leaked?): {duration}"

    # Verify real pixel motion (not frozen single frame)
    f_early = _extract_frame_image(cam_mp4, 0.3, tmp_path / "cam_early.png")
    f_late = _extract_frame_image(cam_mp4, max(0.8, duration - 0.3), tmp_path / "cam_late.png")
    diff = _region_mean_abs_diff(f_early, f_late, 0, 0, 640, 480)
    assert diff > 8.0, f"Camera video appears static/frozen (diff={diff})"


def test_7_8_10_pdf_plus_camera_and_scene_switch_export(qapp, tmp_path):
    """Scenarios 7, 8, 10: PDF + camera export & multi-scene switch keep moving webcam in final MP4."""
    # 1. Generate a 4-second synthetic moving 4:3 webcam clip via CameraVideoWriter
    cam_mp4 = tmp_path / "live_cam_4x3.mp4"
    writer = CameraVideoWriter(str(cam_mp4), fps=20)
    writer.start()
    for step in range(80):
        writer.push_frame(_make_synthetic_frame(640, 480, step))
        time.sleep(0.05)
    stats = writer.stop(discard=False)
    assert stats.has_valid_video

    # 2. Generate 2 visually distinct slides + 4s narration audio
    slides = _make_slide_images(tmp_path, [(0.08, 0.16, 0.45), (0.10, 0.42, 0.24)])
    audio_wav = _make_wav(tmp_path / "narration.wav", duration_sec=4.0)

    # 3. Export via build_class_video (standard ClassVideoRenderWorker pipeline, no auto intro/outro)
    out_class = tmp_path / "lesson_with_cam.mp4"
    build_class_video(
        slide_images=slides,
        durations=[2.0, 2.0],
        narration_audio_path=str(audio_wav),
        output_path=str(out_class),
        intro_mode="none",
        outro_mode="none",
        avatar_video_path=str(cam_mp4),
        loop_avatar=False,
        fps=25,
    )
    info = _ffprobe_json(out_class)
    v_streams = [s for s in info["streams"] if s["codec_type"] == "video"]
    a_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
    assert len(v_streams) == 1 and len(a_streams) == 1
    assert v_streams[0]["width"] == 1920 and v_streams[0]["height"] == 1080
    dur = float(info["format"]["duration"])
    assert 3.5 <= dur <= 4.5

    # Inspect frames at t=0.5s (Slide 1), t=1.5s (Slide 1), t=3.0s (Slide 2)
    f05 = _extract_frame_image(out_class, 0.5, tmp_path / "f05.png")
    f15 = _extract_frame_image(out_class, 1.5, tmp_path / "f15.png")
    f30 = _extract_frame_image(out_class, 3.0, tmp_path / "f30.png")

    # Slide background changed between t=1.5 (blue) and t=3.0 (green)
    bg_diff_slide_change = _region_mean_abs_diff(f15, f30, 100, 100, 400, 300)
    assert bg_diff_slide_change > 25.0, "Slide transition did not appear in exported MP4"

    # PiP corner (bottom-right: x in [1560..1900], y in [830..1060]) moved EVEN WITHIN Slide 1 (0.5s -> 1.5s)!
    pip_diff_same_slide = _region_mean_abs_diff(f05, f15, 1600, 840, 280, 210)
    assert pip_diff_same_slide > 5.0, f"Webcam PiP did not animate during Slide 1 (diff={pip_diff_same_slide})"

    # PiP corner also remains present and animated on Slide 2 (1.5s -> 3.0s)!
    pip_diff_next_slide = _region_mean_abs_diff(f15, f30, 1600, 840, 280, 210)
    assert pip_diff_next_slide > 5.0, f"Webcam PiP disappeared or froze after slide switch (diff={pip_diff_next_slide})"

    # 4. Export via generate_video (StudioRenderWorker pipeline for scenes: slide + whiteboard/quiz)
    out_scenes = tmp_path / "scenes_with_cam.mp4"
    generate_video(
        slide_images=slides,
        durations=[2.0, 2.0],
        audio_path=str(audio_wav),
        output_path=str(out_scenes),
        resolution=(1280, 720),
        fps=25,
        camera_video_path=str(cam_mp4),
    )
    sc_info = _ffprobe_json(out_scenes)
    assert any(s["codec_type"] == "video" for s in sc_info["streams"])
    assert any(s["codec_type"] == "audio" for s in sc_info["streams"])
    sf05 = _extract_frame_image(out_scenes, 0.5, tmp_path / "sf05.png")
    sf15 = _extract_frame_image(out_scenes, 1.5, tmp_path / "sf15.png")
    sf_pip_diff = _region_mean_abs_diff(sf05, sf15, 1020, 540, 220, 150)
    assert sf_pip_diff > 5.0, f"Studio scenes MP4 missing live camera PiP motion (diff={sf_pip_diff})"


def test_9_camera_failure_mid_recording_preserves_footage_and_recovers(qapp, tmp_path):
    """Scenario 9: Mid-recording camera disconnect notifies user, preserves video, and exports cleanly."""
    cam_mp4 = tmp_path / "partial_cam.mp4"
    ctrl = CameraCaptureController(device_provider=lambda: [])
    warnings_received: list[str] = []
    ctrl.recording_error.connect(warnings_received.append)

    assert ctrl.inject_frame(_make_synthetic_frame(640, 480, 0), timestamp_us=0) is True
    assert ctrl.start_recording(str(cam_mp4), fps=20) is True
    for step in range(1, 25):
        ctrl.inject_frame(_make_synthetic_frame(640, 480, step), timestamp_us=step * 50_000)
        time.sleep(0.04)

    # Simulate USB webcam unplugged mid-class
    ctrl.handle_camera_error(QCamera.Error.CameraError, "Camera disconnected (no such device)")
    assert ctrl.state == CameraState.NO_CAMERA
    assert warnings_received, "Mid-recording camera error must be surfaced to user"

    # Stopping recording finalizes the already-captured footage WITHOUT deleting it
    stats = ctrl.stop_recording(discard=False)
    assert stats is not None and stats.has_valid_video
    assert cam_mp4.is_file() and cam_mp4.stat().st_size > 0

    # Exporting a longer 3.5s lesson with a ~1.0s partial camera clip succeeds cleanly (eof_action=pass)
    slides = _make_slide_images(tmp_path, [(0.12, 0.20, 0.40)])
    audio_wav = _make_wav(tmp_path / "full_audio.wav", duration_sec=3.5)
    out_recovered = tmp_path / "recovered_lesson.mp4"
    build_class_video(
        slide_images=slides,
        durations=[3.5],
        narration_audio_path=str(audio_wav),
        output_path=str(out_recovered),
        intro_mode="none",
        outro_mode="none",
        avatar_video_path=str(cam_mp4),
        loop_avatar=False,
        fps=25,
    )
    info = _ffprobe_json(out_recovered)
    assert 3.0 <= float(info["format"]["duration"]) <= 4.0


def test_11_slides_only_without_camera_regression(qapp, tmp_path):
    """Scenario 11: Slides-only recording without camera still exports cleanly."""
    slides = _make_slide_images(tmp_path, [(0.20, 0.20, 0.28), (0.30, 0.18, 0.18)])
    audio_wav = _make_wav(tmp_path / "slides_only.wav", duration_sec=2.0)
    out_mp4 = tmp_path / "slides_only.mp4"
    build_class_video(
        slide_images=slides,
        durations=[1.0, 1.0],
        narration_audio_path=str(audio_wav),
        output_path=str(out_mp4),
        intro_mode="none",
        outro_mode="none",
        avatar_video_path=None,
        fps=25,
    )
    info = _ffprobe_json(out_mp4)
    assert 1.7 <= float(info["format"]["duration"]) <= 2.4
    assert any(s["codec_type"] == "video" for s in info["streams"])
    assert any(s["codec_type"] == "audio" for s in info["streams"])
