"""Camera capture, live frame monitoring, and FFmpeg-backed recording for SlideCast Studio.

Uses QtMultimedia (QCamera + QMediaCaptureSession + QVideoSink) for cross-platform
camera enumeration and frame acquisition on Linux and Windows, and pipes raw RGB
frames with monotonic active-time pacing into the bundled FFmpeg (libx264) encoder.

This avoids PySide6's LGPL FFmpeg limitation where QMediaRecorder fails with
``No valid video codecs found`` when encoding H.264 on Linux/Windows, while
preserving exact aspect ratio, clean pause/resume without A/V drift, and safe
recovery if a camera disconnects mid-recording.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import logging
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QImage
from PySide6.QtMultimedia import (
    QCamera,
    QCameraDevice,
    QMediaCaptureSession,
    QMediaDevices,
    QVideoFrame,
    QVideoSink,
)

from app.core.ffmpeg_utils import get_ffmpeg_paths

logger = logging.getLogger(__name__)


class CameraState(str, Enum):
    OFF = "off"
    STARTING = "starting"
    ACTIVE = "active"
    RECORDING = "recording"
    PAUSED = "paused"
    NO_CAMERA = "no_camera"
    PERMISSION_DENIED = "permission_denied"
    IN_USE = "in_use"
    ERROR = "error"


CAMERA_STATE_LABELS: Dict[CameraState, str] = {
    CameraState.OFF: "Câmera desligada",
    CameraState.STARTING: "Iniciando câmera...",
    CameraState.ACTIVE: "Câmera ativa",
    CameraState.RECORDING: "Câmera gravando",
    CameraState.PAUSED: "Câmera pausada",
    CameraState.NO_CAMERA: "Nenhuma câmera encontrada",
    CameraState.PERMISSION_DENIED: "Permissão de câmera negada",
    CameraState.IN_USE: "Câmera em uso por outro aplicativo",
    CameraState.ERROR: "Não foi possível receber imagem da câmera",
}


def classify_camera_error(error_message: str) -> Tuple[CameraState, str]:
    """Map raw Qt/OS error strings into actionable state + user-facing message."""
    raw = (error_message or "").strip()
    lowered = raw.lower()
    if any(tok in lowered for tok in ("permission", "denied", "permiss", "unauthorized", "privacy", "access denied", "eperm", "eacces")):
        return (
            CameraState.PERMISSION_DENIED,
            "Permissão de câmera negada. Libere o acesso à webcam nas configurações do sistema e tente novamente.",
        )
    if any(tok in lowered for tok in ("busy", "in use", "occupied", "resource busy", "ebusy", "em uso", "already in use")):
        return (
            CameraState.IN_USE,
            "Câmera em uso por outro aplicativo. Feche outros programas que estejam usando a webcam e tente novamente.",
        )
    if any(tok in lowered for tok in ("no camera", "not found", "no such device", "nenhuma câmera", "disconnected", "removed", "enodev")):
        return (
            CameraState.NO_CAMERA,
            "Nenhuma câmera encontrada ou o dispositivo foi desconectado.",
        )
    detail = f" ({raw})" if raw else ""
    return (
        CameraState.ERROR,
        f"Não foi possível receber imagem da câmera{detail}.",
    )


def compute_even_target_size(
    src_width: int,
    src_height: int,
    max_width: int = 1280,
    max_height: int = 720,
) -> Tuple[int, int]:
    """Compute even target dimensions preserving aspect ratio without upscaling."""
    if src_width <= 0 or src_height <= 0:
        raise ValueError(f"Invalid source frame size: {src_width}x{src_height}")

    scale = min(1.0, max_width / float(src_width), max_height / float(src_height))
    target_w = max(2, int(round(src_width * scale)) & ~1)
    target_h = max(2, int(round(src_height * scale)) & ~1)
    return target_w, target_h


def select_best_camera_format(
    video_formats: Sequence,
    max_width: int = 1280,
    max_height: int = 720,
    min_fps: float = 24.0,
):
    """Pick the best native camera format within resolution budget and smooth FPS.

    Never forces upscaling; prefers formats <= 1280x720 with >= 24 fps, then
    falls back to highest FPS / resolution available.
    """
    candidates_in_budget = []
    fallback_candidates = []
    for fmt in video_formats:
        res = fmt.resolution()
        w, h = int(res.width()), int(res.height())
        if w <= 0 or h <= 0:
            continue
        fps = float(fmt.maxFrameRate() or 0.0)
        area = w * h
        if w <= max_width and h <= max_height and fps >= min_fps:
            candidates_in_budget.append(((area, fps), fmt))
        else:
            fallback_candidates.append(((min(fps, 30.0), -abs(area - (1280 * 720))), fmt))

    if candidates_in_budget:
        candidates_in_budget.sort(key=lambda item: item[0], reverse=True)
        return candidates_in_budget[0][1]
    if fallback_candidates:
        fallback_candidates.sort(key=lambda item: item[0], reverse=True)
        return fallback_candidates[0][1]
    return None


def qimage_to_rgb24_bytes(image: QImage, target_w: int, target_h: int) -> bytes:
    """Convert QImage to tightly packed RGB888 bytes of exact size (target_w, target_h)."""
    work = image
    if work.width() != target_w or work.height() != target_h:
        work = work.scaled(target_w, target_h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    if work.format() != QImage.Format.Format_RGB888:
        work = work.convertToFormat(QImage.Format.Format_RGB888)

    row_bytes = target_w * 3
    stride = work.bytesPerLine()
    raw = work.constBits().tobytes()
    if stride == row_bytes:
        return raw[: row_bytes * target_h]
    # Strip per-row alignment padding added by Qt
    out = bytearray(row_bytes * target_h)
    mv = memoryview(raw)
    for y in range(target_h):
        src_off = y * stride
        dst_off = y * row_bytes
        out[dst_off : dst_off + row_bytes] = mv[src_off : src_off + row_bytes]
    return bytes(out)


@dataclass
class CameraRecordingStats:
    output_path: str
    width: int = 0
    height: int = 0
    fps: int = 25
    frames_written: int = 0
    unique_frames: int = 0
    duration_sec: float = 0.0
    had_error: bool = False
    error_message: str = ""

    @property
    def has_valid_video(self) -> bool:
        return (
            bool(self.output_path)
            and self.frames_written > 0
            and os.path.isfile(self.output_path)
            and os.path.getsize(self.output_path) > 0
        )


class CameraVideoWriter:
    """Thread-safe FFmpeg raw-frame recorder with monotonic active-time pacing.

    Pacing guarantees that frame ``k`` corresponds to active recording time
    ``k / fps``, keeping webcam video tightly synchronized with audio across
    long lessons and pause/resume transitions.
    """

    def __init__(
        self,
        output_path: str,
        fps: int = 25,
        max_width: int = 1280,
        max_height: int = 720,
        clock: Callable[[], float] = time.monotonic,
        on_error: Optional[Callable[[str], None]] = None,
    ):
        self.output_path = str(Path(output_path).resolve())
        self.fps = max(10, min(60, int(fps)))
        self.max_width = max_width
        self.max_height = max_height
        self._clock = clock
        self._on_error = on_error

        self._lock = threading.Lock()
        self._queue: queue.Queue[Optional[QImage]] = queue.Queue(maxsize=45)
        self._stop_event = threading.Event()
        self._paused = False
        self._started_at: Optional[float] = None
        self._pause_started_at: Optional[float] = None
        self._paused_total: float = 0.0

        self._width = 0
        self._height = 0
        self._frames_written = 0
        self._unique_frames = 0
        self._last_frame_bytes: Optional[bytes] = None
        self._had_error = False
        self._error_message = ""
        self._process: Optional[subprocess.Popen] = None
        self._stderr_file = None
        self._thread: Optional[threading.Thread] = None
        self._closed = False

    def start(self) -> None:
        Path(self.output_path).parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._started_at = self._clock()
            self._paused = False
            self._pause_started_at = None
            self._paused_total = 0.0
            self._closed = False
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="SlideCastCameraWriter", daemon=True)
        self._thread.start()

    def active_elapsed(self) -> float:
        with self._lock:
            if self._started_at is None:
                return 0.0
            now = self._pause_started_at if (self._paused and self._pause_started_at is not None) else self._clock()
            return max(0.0, (now - self._started_at) - self._paused_total)

    def pause(self) -> None:
        with self._lock:
            if not self._paused and self._started_at is not None:
                self._paused = True
                self._pause_started_at = self._clock()

    def resume(self) -> None:
        with self._lock:
            if self._paused and self._pause_started_at is not None:
                self._paused_total += max(0.0, self._clock() - self._pause_started_at)
                self._pause_started_at = None
                self._paused = False

    def push_frame(self, image: QImage) -> None:
        if self._stop_event.is_set() or self._closed or image.isNull():
            return
        with self._lock:
            if self._paused:
                return
        # Copy handle is cheap (Qt implicit sharing) and avoids cross-thread mutation.
        frame_copy = image.copy()
        try:
            self._queue.put_nowait(frame_copy)
        except queue.Full:
            # Drop oldest queued frame so latency never builds up.
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(frame_copy)
            except queue.Full:
                pass

    def _spawn_ffmpeg(self, width: int, height: int) -> subprocess.Popen:
        ffmpeg_exe, _ = get_ffmpeg_paths()
        if not ffmpeg_exe:
            raise RuntimeError("FFmpeg não encontrado para gravar o vídeo da câmera.")

        cmd = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-loglevel", "error",
            "-f", "rawvideo",
            "-pix_fmt", "rgb24",
            "-s", f"{width}x{height}",
            "-r", str(self.fps),
            "-i", "pipe:0",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-tune", "zerolatency",
            "-crf", "22",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            self.output_path,
        ]
        startupinfo = None
        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

        self._stderr_file = tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")
        return subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=self._stderr_file,
            startupinfo=startupinfo,
        )

    def _write_paced_frames(self, frame_bytes: bytes) -> None:
        if self._process is None or self._process.stdin is None:
            return
        target_count = max(self._frames_written + 1, int(round(self.active_elapsed() * self.fps)))
        # Cap burst catch-up to avoid memory/CPU spikes if thread woke late
        frames_to_write = min(max(1, target_count - self._frames_written), self.fps * 2)
        for _ in range(frames_to_write):
            self._process.stdin.write(frame_bytes)
            self._frames_written += 1

    def _record_error(self, message: str) -> None:
        self._had_error = True
        self._error_message = message
        logger.error("CameraVideoWriter error: %s", message)
        if self._on_error:
            try:
                self._on_error(message)
            except Exception:
                pass

    def _run_loop(self) -> None:
        frame_interval = 1.0 / float(self.fps)
        try:
            while not self._stop_event.is_set() or not self._queue.empty():
                try:
                    item = self._queue.get(timeout=frame_interval)
                except queue.Empty:
                    # Keep cadence steady while active and not paused
                    with self._lock:
                        paused = self._paused
                    if not paused and self._last_frame_bytes is not None and self._process is not None:
                        expected = int(round(self.active_elapsed() * self.fps))
                        if expected > self._frames_written:
                            self._write_paced_frames(self._last_frame_bytes)
                    continue

                if item is None:
                    break

                with self._lock:
                    paused = self._paused
                if paused:
                    continue

                if self._process is None:
                    w, h = compute_even_target_size(
                        item.width(), item.height(), self.max_width, self.max_height
                    )
                    self._width, self._height = w, h
                    self._process = self._spawn_ffmpeg(w, h)
                    logger.info(
                        "Camera recording started: %s (%dx%d @ %dfps)",
                        self.output_path,
                        w,
                        h,
                        self.fps,
                    )

                raw = qimage_to_rgb24_bytes(item, self._width, self._height)
                self._last_frame_bytes = raw
                self._unique_frames += 1
                self._write_paced_frames(raw)

            # Flush up to active duration before closing pipe
            if self._last_frame_bytes is not None and self._process is not None and self._process.stdin is not None:
                expected = int(round(self.active_elapsed() * self.fps))
                while self._frames_written < expected:
                    self._process.stdin.write(self._last_frame_bytes)
                    self._frames_written += 1
        except BrokenPipeError:
            self._record_error("O codificador de vídeo da câmera foi interrompido inesperadamente.")
        except Exception as exc:
            self._record_error(f"Falha ao gravar vídeo da câmera: {exc}")
        finally:
            self._finalize_ffmpeg()

    def _finalize_ffmpeg(self) -> None:
        proc = self._process
        self._process = None
        if proc is not None:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.flush()
                    proc.stdin.close()
            except Exception:
                pass
            try:
                ret = proc.wait(timeout=15.0)
                if ret != 0 and not self._had_error:
                    err_txt = ""
                    if self._stderr_file is not None:
                        try:
                            self._stderr_file.seek(0)
                            err_txt = self._stderr_file.read().strip()[-300:]
                        except Exception:
                            pass
                    self._record_error(f"FFmpeg finalizou com código {ret}: {err_txt}")
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3.0)
                self._record_error("Tempo esgotado ao finalizar gravação da câmera.")
        if self._stderr_file is not None:
            try:
                self._stderr_file.close()
            except Exception:
                pass
            self._stderr_file = None

    def stop(self, discard: bool = False) -> CameraRecordingStats:
        if not self._closed:
            self._closed = True
            self._stop_event.set()
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
            if self._thread is not None and self._thread.is_alive():
                self._thread.join(timeout=20.0)

        if discard and os.path.isfile(self.output_path):
            try:
                os.remove(self.output_path)
            except OSError:
                pass

        return CameraRecordingStats(
            output_path=self.output_path,
            width=self._width,
            height=self._height,
            fps=self.fps,
            frames_written=self._frames_written,
            unique_frames=self._unique_frames,
            duration_sec=round(self._frames_written / float(self.fps), 3) if self._frames_written > 0 else 0.0,
            had_error=self._had_error,
            error_message=self._error_message,
        )


class CameraCaptureController(QObject):
    """Manages webcam selection, verified live frame streaming, and recording.

    Guarantees:
    - Never declares the camera active until real frames are actually received.
    - Tracks monotonic frame timestamps and detects stalls/disconnects.
    - Releases previous camera resources cleanly before switching or stopping.
    - Never deletes already-recorded video if the camera fails mid-session.
    """

    state_changed = Signal(object, str)  # (CameraState, human_message)
    frame_ready = Signal(QImage)
    devices_changed = Signal(list)
    recording_error = Signal(str)
    metrics_updated = Signal(dict)

    STARTUP_TIMEOUT_MS = 5000
    STALL_TIMEOUT_MS = 4000

    def __init__(
        self,
        parent: Optional[QObject] = None,
        device_provider: Optional[Callable[[], List[QCameraDevice]]] = None,
    ):
        super().__init__(parent)
        self._device_provider = device_provider
        self._media_devices = QMediaDevices(self)
        try:
            self._media_devices.videoInputsChanged.connect(self._on_devices_changed)
        except Exception as exc:
            logger.debug("videoInputsChanged connection skipped: %s", exc)

        self._session = QMediaCaptureSession(self)
        self._sink = QVideoSink(self)
        self._sink.videoFrameChanged.connect(self._on_video_frame)
        self._session.setVideoSink(self._sink)

        self._camera: Optional[QCamera] = None
        self._current_device: Optional[QCameraDevice] = None
        self._state: CameraState = CameraState.OFF
        self._status_message: str = CAMERA_STATE_LABELS[CameraState.OFF]

        self._writer: Optional[CameraVideoWriter] = None
        self._last_frame_image: Optional[QImage] = None
        self._last_frame_monotonic: float = 0.0
        self._last_frame_ts_us: Optional[int] = None
        self._frame_count: int = 0
        self._fps_window_start: float = 0.0
        self._fps_window_frames: int = 0
        self._measured_fps: float = 0.0
        self._frame_size: Tuple[int, int] = (0, 0)
        self._last_release_monotonic: float = 0.0
        self._transient_retry_count: int = 0
        self._retry_timer: Optional[QTimer] = None

        self._watchdog = QTimer(self)
        self._watchdog.setInterval(1000)
        self._watchdog.timeout.connect(self._check_watchdog)

    @property
    def state(self) -> CameraState:
        return self._state

    @property
    def status_message(self) -> str:
        return self._status_message

    @property
    def current_device(self) -> Optional[QCameraDevice]:
        return self._current_device

    @property
    def is_active(self) -> bool:
        return self._state in (CameraState.ACTIVE, CameraState.RECORDING, CameraState.PAUSED)

    @property
    def is_recording(self) -> bool:
        return self._writer is not None and self._state in (CameraState.RECORDING, CameraState.PAUSED)

    @property
    def last_frame(self) -> Optional[QImage]:
        return self._last_frame_image

    @property
    def frame_count(self) -> int:
        return self._frame_count

    @property
    def frame_size(self) -> Tuple[int, int]:
        return self._frame_size

    @property
    def measured_fps(self) -> float:
        return self._measured_fps

    def _set_state(self, new_state: CameraState, message: Optional[str] = None) -> None:
        msg = message if message is not None else CAMERA_STATE_LABELS[new_state]
        if new_state != self._state or msg != self._status_message:
            self._state = new_state
            self._status_message = msg
            self.state_changed.emit(new_state, msg)

    def list_devices(self) -> List[QCameraDevice]:
        if self._device_provider is not None:
            return list(self._device_provider())
        try:
            return list(QMediaDevices.videoInputs())
        except Exception as exc:
            logger.warning("Failed to enumerate video inputs: %s", exc)
            return []

    def _on_devices_changed(self) -> None:
        devs = self.list_devices()
        self.devices_changed.emit(devs)
        if self._current_device is not None and self._camera is not None:
            curr_id = bytes(self._current_device.id())
            if not any(bytes(d.id()) == curr_id for d in devs):
                self.handle_camera_error(
                    QCamera.Error.CameraError,
                    "Câmera desconectada durante o uso (no such device).",
                )

    def _release_camera_object(self) -> None:
        self._watchdog.stop()
        if self._retry_timer is not None:
            try:
                self._retry_timer.stop()
            except Exception:
                pass
            self._retry_timer = None
        if self._camera is not None:
            cam = self._camera
            self._camera = None
            try:
                cam.errorOccurred.disconnect()
            except Exception:
                pass
            try:
                self._session.setCamera(None)
            except Exception:
                pass
            try:
                cam.stop()
            except Exception as exc:
                logger.debug("Error stopping QCamera: %s", exc)
            cam.deleteLater()
            try:
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            except Exception:
                pass
            self._last_release_monotonic = time.monotonic()

    def start_camera(self, device: Optional[QCameraDevice] = None, _is_retry: bool = False) -> bool:
        """Start capturing from the selected camera (or default available)."""
        self._release_camera_object()
        if not _is_retry:
            self._transient_retry_count = 0

        devices = self.list_devices()
        if device is None:
            if not devices:
                self._current_device = None
                self._set_state(
                    CameraState.NO_CAMERA,
                    "Nenhuma câmera encontrada. Você pode continuar gravando a aula apenas com slides e áudio.",
                )
                return False
            device = devices[0]

        self._current_device = device
        self._frame_count = 0
        self._last_frame_ts_us = None
        self._last_frame_monotonic = time.monotonic()
        self._fps_window_start = time.monotonic()
        self._fps_window_frames = 0
        self._measured_fps = 0.0
        self._frame_size = (0, 0)
        self._last_frame_image = None

        self._set_state(CameraState.STARTING, f"Iniciando câmera ({device.description()})...")

        try:
            cam = QCamera(device, self)
            best_fmt = select_best_camera_format(device.videoFormats())
            if best_fmt is not None:
                cam.setCameraFormat(best_fmt)
            cam.errorOccurred.connect(self.handle_camera_error)
            self._camera = cam
            self._session.setCamera(cam)
            cam.start()
            if cam.error() != QCamera.Error.NoError:
                self.handle_camera_error(cam.error(), cam.errorString())
                return False
            self._watchdog.start()
            logger.info("Camera start requested: %s", device.description())
            return True
        except Exception as exc:
            self.handle_camera_error(QCamera.Error.CameraError, str(exc))
            return False

    def switch_camera(self, device: Optional[QCameraDevice]) -> bool:
        """Release the current camera and start the newly chosen one."""
        return self.start_camera(device)

    def stop_camera(self) -> None:
        """Stop live camera capture and release hardware cleanly."""
        self._transient_retry_count = 0
        self._release_camera_object()
        self._last_frame_image = None
        self._frame_size = (0, 0)
        self._measured_fps = 0.0
        if self._writer is None:
            self._set_state(CameraState.OFF, CAMERA_STATE_LABELS[CameraState.OFF])

    def handle_camera_error(self, error_code, error_string: str) -> None:
        """Surface camera errors explicitly without discarding any active recording."""
        state, user_msg = classify_camera_error(error_string)

        # On Linux V4L2 / Windows MF, rapid OFF->ON toggles or camera switches can briefly
        # see EBUSY while the OS finishes releasing the file descriptor from our own stop().
        just_released = (
            self._last_release_monotonic > 0.0
            and (time.monotonic() - self._last_release_monotonic) < 1.5
        )
        if (
            state == CameraState.IN_USE
            and just_released
            and self._current_device is not None
            and self._transient_retry_count < 3
            and self._writer is None
        ):
            self._transient_retry_count += 1
            retry_dev = self._current_device
            logger.info(
                "Camera briefly busy after local release; scheduling retry %d/3",
                self._transient_retry_count,
            )
            self._release_camera_object()
            self._set_state(CameraState.STARTING, "Reiniciando câmera...")
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda d=retry_dev: self.start_camera(d, _is_retry=True))
            self._retry_timer = timer
            timer.start(300)
            return

        logger.warning("Camera error (%s): %s -> %s", error_code, error_string, state.value)
        was_recording = self._writer is not None
        self._release_camera_object()
        self._set_state(state, user_msg)
        if was_recording:
            # Finalize safely so already-captured video is preserved on disk
            self.recording_error.emit(
                f"{user_msg} O trecho já capturado foi preservado e a gravação de slides/áudio continua."
            )

    def _on_video_frame(self, frame: QVideoFrame) -> None:
        if not frame.isValid():
            return
        image = frame.toImage()
        if image.isNull() or image.width() <= 0 or image.height() <= 0:
            return
        ts_us = int(frame.startTime()) if frame.startTime() >= 0 else None
        self.inject_frame(image, timestamp_us=ts_us)

    def inject_frame(self, image: QImage, timestamp_us: Optional[int] = None) -> bool:
        """Process a received (or synthetic test) camera frame.

        Returns False if the frame is invalid or has a non-monotonic timestamp.
        """
        if image.isNull() or image.width() <= 0 or image.height() <= 0:
            return False

        now = time.monotonic()
        if timestamp_us is not None:
            if self._last_frame_ts_us is not None and timestamp_us < self._last_frame_ts_us:
                logger.debug(
                    "Ignoring out-of-order camera frame timestamp: %d < %d",
                    timestamp_us,
                    self._last_frame_ts_us,
                )
                return False
            self._last_frame_ts_us = timestamp_us

        self._frame_count += 1
        self._last_frame_monotonic = now
        self._frame_size = (image.width(), image.height())
        self._last_frame_image = image

        # Update measured FPS once per second
        self._fps_window_frames += 1
        win_dt = now - self._fps_window_start
        if win_dt >= 1.0:
            self._measured_fps = round(self._fps_window_frames / win_dt, 1)
            self._fps_window_start = now
            self._fps_window_frames = 0
            self.metrics_updated.emit(
                {
                    "width": image.width(),
                    "height": image.height(),
                    "fps": self._measured_fps,
                    "frames": self._frame_count,
                }
            )

        # Confirm camera is genuinely active only once real frames arrive
        if self._state in (CameraState.STARTING, CameraState.OFF, CameraState.ERROR):
            if self._writer is not None:
                self._set_state(
                    CameraState.RECORDING,
                    f"Câmera gravando ({image.width()}×{image.height()})",
                )
            else:
                self._set_state(
                    CameraState.ACTIVE,
                    f"Câmera ativa ({image.width()}×{image.height()})",
                )

        if self._writer is not None and self._state == CameraState.RECORDING:
            self._writer.push_frame(image)

        self.frame_ready.emit(image)
        return True

    def _check_watchdog(self) -> None:
        if self._camera is None:
            return
        elapsed_ms = (time.monotonic() - self._last_frame_monotonic) * 1000.0
        if self._state == CameraState.STARTING and elapsed_ms >= self.STARTUP_TIMEOUT_MS:
            self.handle_camera_error(
                QCamera.Error.CameraError,
                "Tempo esgotado aguardando imagem da câmera.",
            )
        elif self._state in (CameraState.ACTIVE, CameraState.RECORDING) and elapsed_ms >= self.STALL_TIMEOUT_MS:
            self.handle_camera_error(
                QCamera.Error.CameraError,
                "A câmera parou de enviar frames.",
            )

    def start_recording(self, output_path: str, fps: int = 25) -> bool:
        """Start writing live camera frames to an intermediate MP4 file."""
        if self._writer is not None:
            self.stop_recording(discard=False)

        if self._state not in (CameraState.ACTIVE, CameraState.STARTING):
            logger.info("Camera not ready for recording (state=%s).", self._state.value)
            return False

        writer = CameraVideoWriter(
            output_path=output_path,
            fps=fps,
            on_error=lambda msg: self.recording_error.emit(msg),
        )
        writer.start()
        self._writer = writer

        # Immediately seed the writer if we already have a fresh frame
        if self._last_frame_image is not None and not self._last_frame_image.isNull():
            writer.push_frame(self._last_frame_image)

        if self._state == CameraState.ACTIVE:
            w, h = self._frame_size
            suffix = f" ({w}×{h})" if w > 0 else ""
            self._set_state(CameraState.RECORDING, f"Câmera gravando{suffix}")
        return True

    def pause_recording(self) -> None:
        if self._writer is not None and self._state == CameraState.RECORDING:
            self._writer.pause()
            self._set_state(CameraState.PAUSED, "Câmera pausada")

    def resume_recording(self) -> None:
        if self._writer is not None and self._state == CameraState.PAUSED:
            self._writer.resume()
            w, h = self._frame_size
            suffix = f" ({w}×{h})" if w > 0 else ""
            self._set_state(CameraState.RECORDING, f"Câmera gravando{suffix}")
            if self._last_frame_image is not None and not self._last_frame_image.isNull():
                self._writer.push_frame(self._last_frame_image)

    def stop_recording(self, discard: bool = False) -> Optional[CameraRecordingStats]:
        """Finalize camera MP4 recording and return verified capture stats."""
        writer = self._writer
        self._writer = None
        stats: Optional[CameraRecordingStats] = None
        if writer is not None:
            stats = writer.stop(discard=discard)
            logger.info(
                "Camera recording finalized: path=%s frames=%d unique=%d dur=%.2fs valid=%s",
                stats.output_path,
                stats.frames_written,
                stats.unique_frames,
                stats.duration_sec,
                stats.has_valid_video,
            )

        if self._camera is not None and self._frame_count > 0:
            w, h = self._frame_size
            suffix = f" ({w}×{h})" if w > 0 else ""
            self._set_state(CameraState.ACTIVE, f"Câmera ativa{suffix}")
        elif self._state in (CameraState.RECORDING, CameraState.PAUSED):
            self._set_state(CameraState.OFF, CAMERA_STATE_LABELS[CameraState.OFF])
        return stats
