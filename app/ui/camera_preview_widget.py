"""Live camera preview widget with aspect-ratio preservation and real status badge.

Renders QImage frames directly with QPainter so preview works reliably on Linux
(X11, Wayland, offscreen) and Windows without opaque native surface glitches,
never stretches the presenter's face, and optionally mirrors preview only.
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QSizePolicy, QWidget

from app.core.camera_capture import CAMERA_STATE_LABELS, CameraState


class CameraPreviewWidget(QWidget):
    """Aspect-ratio-preserving live webcam preview with status overlay."""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        mirror_preview: bool = True,
        compact: bool = False,
    ):
        super().__init__(parent)
        self._mirror_preview = mirror_preview
        self._compact = compact
        self._state: CameraState = CameraState.OFF
        self._status_text: str = CAMERA_STATE_LABELS[CameraState.OFF]
        self._current_image: Optional[QImage] = None
        self._frame_updates: int = 0

        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        if compact:
            self.setMinimumSize(192, 118)
        else:
            self.setMinimumSize(280, 168)

    @property
    def frame_updates(self) -> int:
        return self._frame_updates

    @property
    def mirror_preview(self) -> bool:
        return self._mirror_preview

    def set_mirror_preview(self, enabled: bool) -> None:
        self._mirror_preview = bool(enabled)
        self.update()

    def set_state(self, state: CameraState, message: Optional[str] = None) -> None:
        self._state = state
        self._status_text = message if message is not None else CAMERA_STATE_LABELS[state]
        if state in (
            CameraState.OFF,
            CameraState.NO_CAMERA,
            CameraState.PERMISSION_DENIED,
            CameraState.IN_USE,
            CameraState.ERROR,
        ):
            self._current_image = None
        self.update()

    def set_frame(self, image: QImage) -> None:
        if image.isNull():
            return
        self._current_image = image
        self._frame_updates += 1
        self.update()

    def clear_frame(self) -> None:
        self._current_image = None
        self.update()

    def _badge_colors(self) -> tuple[QColor, QColor]:
        if self._state == CameraState.RECORDING:
            return QColor(220, 38, 38, 225), QColor(255, 255, 255)
        if self._state == CameraState.ACTIVE:
            return QColor(22, 163, 74, 215), QColor(255, 255, 255)
        if self._state == CameraState.PAUSED:
            return QColor(217, 119, 6, 220), QColor(255, 255, 255)
        if self._state == CameraState.STARTING:
            return QColor(37, 99, 235, 215), QColor(255, 255, 255)
        if self._state in (CameraState.ERROR, CameraState.PERMISSION_DENIED, CameraState.IN_USE):
            return QColor(185, 28, 28, 225), QColor(255, 255, 255)
        return QColor(30, 41, 59, 205), QColor(226, 232, 240)

    def _short_badge_label(self) -> str:
        if self._state == CameraState.RECORDING:
            return "● GRAVANDO CÂMERA"
        if self._state == CameraState.ACTIVE:
            return "● CÂMERA ATIVA"
        if self._state == CameraState.PAUSED:
            return "⏸ PAUSADA"
        if self._state == CameraState.STARTING:
            return "⏳ INICIANDO..."
        if self._state == CameraState.NO_CAMERA:
            return "SEM CÂMERA"
        if self._state == CameraState.PERMISSION_DENIED:
            return "SEM PERMISSÃO"
        if self._state == CameraState.IN_USE:
            return "EM USO"
        if self._state == CameraState.ERROR:
            return "ERRO"
        return "DESLIGADA"

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        rect = self.rect().adjusted(1, 1, -1, -1)
        radius = 8.0

        clip_path = QPainterPath()
        clip_path.addRoundedRect(rect, radius, radius)
        painter.save()
        painter.setClipPath(clip_path)

        # Dark neutral stage backdrop
        painter.fillRect(rect, QColor(15, 23, 42))

        if self._current_image is not None and not self._current_image.isNull():
            img = self._current_image
            if self._mirror_preview:
                if hasattr(img, "flipped"):
                    img = img.flipped(Qt.Orientation.Horizontal)
                else:
                    img = img.mirrored(True, False)
            pix = QPixmap.fromImage(img)
            scaled = pix.scaled(rect.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            x = rect.x() + (rect.width() - scaled.width()) // 2
            y = rect.y() + (rect.height() - scaled.height()) // 2
            painter.drawPixmap(x, y, scaled)
        else:
            # Clear state message when no live frames are displayed
            painter.setPen(QColor(203, 213, 225))
            font = QFont(self.font())
            font.setPointSize(9 if self._compact else 10)
            font.setBold(True)
            painter.setFont(font)
            text_rect = rect.adjusted(12, 28, -12, -12)
            painter.drawText(text_rect, Qt.AlignCenter | Qt.TextWordWrap, self._status_text)

        # Top-left real status pill
        bg_col, fg_col = self._badge_colors()
        badge_text = self._short_badge_label()
        badge_font = QFont(self.font())
        badge_font.setPointSize(8 if self._compact else 9)
        badge_font.setBold(True)
        painter.setFont(badge_font)
        fm = painter.fontMetrics()
        tw = fm.horizontalAdvance(badge_text)
        th = fm.height()
        badge_rect = QRect(rect.x() + 8, rect.y() + 8, tw + 14, th + 6)
        painter.setBrush(bg_col)
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(badge_rect, 5, 5)
        painter.setPen(fg_col)
        painter.drawText(badge_rect, Qt.AlignCenter, badge_text)

        painter.restore()

        # Subtle frame border (red when recording, green when active)
        if self._state == CameraState.RECORDING:
            border_color = QColor(239, 68, 68)
        elif self._state == CameraState.ACTIVE:
            border_color = QColor(34, 197, 94)
        else:
            border_color = QColor(71, 85, 105)
        painter.setPen(QPen(border_color, 1.5))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(rect, radius, radius)
        painter.end()
