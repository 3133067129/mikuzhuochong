# pet_window.py
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from PyQt6.QtWidgets import QWidget, QLabel, QGraphicsDropShadowEffect, QFrame, QSlider
from PyQt6.QtCore import Qt, QTimer, QPoint, QSize
from PyQt6.QtGui import QColor, QPixmap, QFont, QKeyEvent

from music_analyzer import MusicState
from animation_bank import AnimationBank
from choreography_player import ChoreographyPlayer
from sequence_source import SequenceDiskSource

from song_detector import SongDetector, SongInfo
from choreo_library import ChoreographyLibrary, ChoreoEntry


class SettingsPanel(QFrame):
    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setStyleSheet(
            "QFrame { background: rgba(0,0,0,140); border-radius: 12px; }"
            "QLabel { color: rgba(255,255,255,230); }"
        )

        self.title = QLabel("Tuning", self)
        tf = QFont()
        tf.setPointSize(10)
        tf.setBold(True)
        self.title.setFont(tf)
        self.title.move(12, 10)

        self.lab_gate = QLabel("Sensitivity (Gate)", self)
        self.lab_gate.move(12, 38)

        self.s_gate = QSlider(Qt.Orientation.Horizontal, self)
        self.s_gate.setGeometry(12, 58, 210, 18)
        self.s_gate.setMinimum(1)    # 0.001
        self.s_gate.setMaximum(80)   # 0.080

        self.val_gate = QLabel("", self)
        self.val_gate.move(230, 54)

        self.lab_hold = QLabel("Hold (s)", self)
        self.lab_hold.move(12, 82)

        self.s_hold = QSlider(Qt.Orientation.Horizontal, self)
        self.s_hold.setGeometry(12, 102, 210, 18)
        self.s_hold.setMinimum(2)    # 0.2
        self.s_hold.setMaximum(80)   # 8.0

        self.val_hold = QLabel("", self)
        self.val_hold.move(230, 98)

        self.setFixedSize(280, 132)

    @staticmethod
    def _gate_slider_to_value(v: int) -> float:
        return v / 1000.0

    @staticmethod
    def _hold_slider_to_value(v: int) -> float:
        return v / 10.0

    @staticmethod
    def _gate_value_to_slider(x: float) -> int:
        return int(round(min(max(x, 0.001), 0.080) * 1000))

    @staticmethod
    def _hold_value_to_slider(x: float) -> int:
        return int(round(min(max(x, 0.2), 8.0) * 10))

    def set_values(self, gate: float, hold: float):
        self.s_gate.setValue(self._gate_value_to_slider(gate))
        self.s_hold.setValue(self._hold_value_to_slider(hold))

    def update_labels(self):
        self.val_gate.setText(f"{self._gate_slider_to_value(self.s_gate.value()):.3f}")
        self.val_hold.setText(f"{self._hold_slider_to_value(self.s_hold.value()):.1f}")


def _norm(s: str) -> str:
    return " ".join((s or "").strip().lower().split())


class PetWindow(QWidget):
    """
    - 跟拍模式（默认）：idle / dance_slow / dance_mid / dance_fast + accent
    - 编舞模式（自动/手动）：按 SongDetector 识别到的歌曲，匹配 ChoreographyLibrary 后播放连续帧

    快捷键：
    - F1：Debug Overlay
    - F2：Tuning 面板
    - F3：手动强制：如果当前歌曲命中库 -> 进编舞；否则退出编舞（用于测试）
    """
    def __init__(
        self,
        bank: AnimationBank,
        engine,
        default_size: int = 300,
        target_fps: int = 60,
        *,
        song_detector: Optional[SongDetector] = None,
        choreo_lib: Optional[ChoreographyLibrary] = None,
        auto_choreo_debounce_sec: float = 1.2,
    ):
        super().__init__()
        self.bank = bank
        self.engine = engine
        self.default_size = int(default_size)

        self.song_detector = song_detector
        self.choreo_lib = choreo_lib or ChoreographyLibrary()
        self.auto_choreo_debounce_sec = float(auto_choreo_debounce_sec)

        self.scale = 1.0
        self.drag_offset = QPoint()

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.resize(self.default_size, self.default_size)

        # 动画层
        self.label = QLabel(self)
        self.label.setGeometry(0, 0, self.default_size, self.default_size)
        self.label.setScaledContents(False)

        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(22)
        shadow.setOffset(6, 6)
        shadow.setColor(QColor(0, 0, 0, 150))
        self.label.setGraphicsEffect(shadow)

        # Debug overlay
        self.debug_visible = True
        self.debug = QLabel(self)
        self.debug.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.debug.setWordWrap(True)
        self.debug.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.debug.setStyleSheet(
            "QLabel { color: rgba(255,255,255,220); background: rgba(0,0,0,90); "
            "border-radius: 8px; padding: 6px; }"
        )
        font = QFont()
        font.setPointSize(9)
        self.debug.setFont(font)
        self.debug.move(10, 10)
        self.debug.resize(320, 200)

        # Tuning panel
        self.panel = SettingsPanel(self)
        self.panel.hide()
        self.panel.s_gate.valueChanged.connect(self._on_gate_changed)
        self.panel.s_hold.valueChanged.connect(self._on_hold_changed)

        # 跟拍 clip
        for clip in ("idle", "dance_slow", "dance_mid", "dance_fast", "accent"):
            self.bank.load_clip(clip)

        # 编舞播放组件（通用）
        self._seq_source: Optional[SequenceDiskSource] = None
        self._seq_player = ChoreographyPlayer()
        self._seq_fps = 30.0
        self._seq_entry_key = ""
        self._seq_offset_sec = 0.0

        # 自动切歌防抖 / 状态
        self._last_song_key = ""
        self._last_song_title_only = ""
        self._last_auto_switch_t = 0.0

        self._current_clip = "idle"
        self._frame_index = 0
        self._scaled_frames: list[QPixmap] = []
        self._last_size: QSize | None = None

        self._accent_frames_left = 0
        self._music_state = MusicState()
        self._source = "?"
        self._beat_flash = 0

        # FPS
        self._fps = 0.0
        self._fps_count = 0
        self._fps_last_t = time.time()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._ui_tick)
        self.timer.start(int(1000 / max(1, int(target_fps))))

        # 初次刷新（跟拍模式）
        self._refresh_scaled_frames(force=True)

        # 初始化 panel
        self.panel.set_values(self.engine.get_gate(), self.engine.get_hold())
        self.panel.update_labels()

    # engine.music_state.connect(pet.on_music_state)
    def on_music_state(self, state: MusicState, source: str):
        self._music_state = state
        self._source = source
        if state.beat:
            self._accent_frames_left = 8
            self._beat_flash = 6

    def _choose_clip_follow_music(self) -> str:
        s = self._music_state
        if self._accent_frames_left > 0:
            return "accent"
        if not s.in_session:
            return "idle"

        bpm = s.bpm
        if bpm <= 0:
            return "dance_mid"
        if bpm < 110:
            return "dance_slow"
        elif bpm < 150:
            return "dance_mid"
        else:
            return "dance_fast"

    def _update_overlay_layout_only(self):
        size = self.size()
        w = min(360, max(200, size.width() - 20))
        self.debug.resize(w, 220)
        self.debug.move(10, 10)

        px = max(10, size.width() - self.panel.width() - 10)
        py = max(10, size.height() - self.panel.height() - 10)
        self.panel.move(px, py)

    def _refresh_scaled_frames(self, force: bool = False):
        """
        只用于跟拍模式小动画。
        编舞模式绝不能调用这里，否则会对大量帧全量 scaled，必卡死。
        """
        size = self.size()
        if (not force) and self._last_size == size and self._scaled_frames:
            return

        self._last_size = size
        self._scaled_frames = self.bank.get_scaled_frames(self._current_clip, size)
        self._update_overlay_layout_only()

    def _match_song_to_entry(self, info: SongInfo) -> Optional[ChoreoEntry]:
        # 1) 严格匹配：title - artist
        e = self.choreo_lib.match(info.key)
        if e:
            return e
        # 2) 兜底：只按 title 匹配（AIMP 很常见）
        return self.choreo_lib.match(_norm(info.title))

    def _start_choreo(self, entry: ChoreoEntry):
        # 关闭旧 source
        if self._seq_source:
            try:
                self._seq_source.close()
            except Exception:
                pass
            self._seq_source = None

        self._seq_entry_key = entry.key
        self._seq_fps = float(entry.fps)
        self._seq_offset_sec = float(entry.start_offset_sec)

        self._seq_source = SequenceDiskSource(Path(entry.frames_dir), fps=self._seq_fps)
        self._seq_source.clear_cache(keep_images=True)

        self._seq_player.start()
        self._frame_index = 0

    def _stop_choreo(self):
        if self._seq_player.active:
            self._seq_player.stop()
        if self._seq_source:
            try:
                self._seq_source.close()
            except Exception:
                pass
            self._seq_source = None

        self._seq_entry_key = ""
        self._frame_index = 0
        self._current_clip = "idle"
        self.bank.clear_scaled_cache()
        self._refresh_scaled_frames(force=True)

    def _auto_choreo_tick(self):
        if not self.song_detector:
            return

        info = self.song_detector.latest()
        if not info:
            return

        song_key = _norm(info.key)
        title_only = _norm(info.title)

        same_song = (song_key == self._last_song_key and title_only == self._last_song_title_only)

        # ✅ 关键修复：
        # 同一首歌时：
        # - 如果已经在编舞：不用做任何事
        # - 如果还没在编舞：也要继续尝试命中库（避免第一次被弹窗/错误标题污染导致错过切换）
        if same_song and self._seq_player.active:
            return

        entry = self._match_song_to_entry(info)

        # 更新“上一次歌曲”
        self._last_song_key = song_key
        self._last_song_title_only = title_only

        if not entry:
            # 如果当前正在编舞，但现在识别结果不在库里：退出回跟拍
            if self._seq_player.active:
                self._stop_choreo()
            return

        now = time.time()
        if now - self._last_auto_switch_t < self.auto_choreo_debounce_sec:
            return

        # 已经在播同一条 entry，就不重启
        if self._seq_player.active and _norm(self._seq_entry_key) == _norm(entry.key):
            return

        self._last_auto_switch_t = now
        self._start_choreo(entry)

    def _format_debug(self) -> str:
        s = self._music_state
        bpm = f"{s.bpm:5.1f}" if s.bpm > 0 else "  -- "
        beat = "YES" if s.beat else "no"
        session = "YES" if s.in_session else "no"
        gate = self.engine.get_gate()
        hold = self.engine.get_hold()

        mode = "CHOREO" if self._seq_player.active else "Follow"
        t = self._seq_player.elapsed() if self._seq_player.active else 0.0

        song_line = "\nSong: <none>"
        match_line = "\nMatch: <n/a>"
        det_line = ""
        best_title_line = ""
        if self.song_detector:
            st = self.song_detector.status()
            cc = self.song_detector.last_candidate_count()
            best = self.song_detector.last_best_title()
            det_line = f"\nDet: {st}  cand={cc}"
            if best:
                best_title_line = f"\nBestTitle: {best}"

            info = self.song_detector.latest()
            if info:
                song_line = f"\nSong: {info.title} / {info.artist} ({info.source_app})"
                e = self._match_song_to_entry(info)
                match_line = f"\nMatch: {'YES -> ' + e.key if e else 'NO'}"

        cache_line = ""
        if self._seq_player.active and self._seq_source:
            stt = self._seq_source.stats
            cache_line = f"\nSeq cache img:{stt.image_cache} pix:{stt.pixmap_cache} io:{stt.last_io_ms:.1f}ms"

        return (
            f"Mode: {mode}\n"
            f"Input: {self._source}   FPS: {self._fps:4.0f}\n"
            f"Clip: {self._current_clip}   Frame: {self._frame_index}\n"
            f"Energy: {s.energy:.3f}  Smooth: {s.energy_smooth:.3f}\n"
            f"BPM: {bpm}  InSession: {session}  Beat: {beat}\n"
            f"Gate: {gate:.3f}  Hold: {hold:.1f}s\n"
            f"Seq: {self._seq_entry_key}  t={t:.2f}s\n"
            f"F1 Debug | F2 Tuning | F3 Force toggle"
            f"{song_line}{match_line}{det_line}{best_title_line}{cache_line}"
        )

    def _ui_tick(self):
        # FPS
        self._fps_count += 1
        now = time.time()
        if now - self._fps_last_t >= 1.0:
            self._fps = self._fps_count / (now - self._fps_last_t)
            self._fps_count = 0
            self._fps_last_t = now

        # ✅ 自动识别 → 自动切入/切出编舞
        self._auto_choreo_tick()

        # 编舞模式
        if self._seq_player.active and self._seq_source:
            idx = self._seq_player.frame_index(self._seq_fps)
            if self._seq_offset_sec != 0:
                idx += int(round(self._seq_offset_sec * self._seq_fps))

            if idx >= self._seq_source.frame_count():
                self._stop_choreo()
            else:
                self._frame_index = idx
                pix = self._seq_source.get_frame(idx, self.size())
                self.label.setPixmap(pix)
                if self.debug_visible:
                    self.debug.setText(self._format_debug())
            return

        # 跟拍模式
        next_clip = self._choose_clip_follow_music()
        if next_clip != self._current_clip:
            self._current_clip = next_clip
            self._frame_index = 0
            self._refresh_scaled_frames(force=True)
        else:
            self._refresh_scaled_frames(force=False)

        frames = self._scaled_frames or [QPixmap(self.width(), self.height())]
        pix = frames[self._frame_index % len(frames)]
        self._frame_index += 1
        self.label.setPixmap(pix)

        if self._accent_frames_left > 0:
            self._accent_frames_left -= 1

        if self.debug_visible:
            self.debug.setText(self._format_debug())
            if self._beat_flash > 0:
                self._beat_flash -= 1
                self.debug.setStyleSheet(
                    "QLabel { color: rgba(255,255,255,235); background: rgba(0,0,0,140); "
                    "border-radius: 8px; padding: 6px; }"
                )
            else:
                self.debug.setStyleSheet(
                    "QLabel { color: rgba(255,255,255,220); background: rgba(0,0,0,90); "
                    "border-radius: 8px; padding: 6px; }"
                )

        if self.panel.isVisible():
            self.panel.update_labels()

    def _on_gate_changed(self, v: int):
        self.engine.set_gate(SettingsPanel._gate_slider_to_value(v))

    def _on_hold_changed(self, v: int):
        self.engine.set_hold(SettingsPanel._hold_slider_to_value(v))

    def keyPressEvent(self, e: QKeyEvent):
        if e.key() == Qt.Key.Key_F1:
            self.debug_visible = not self.debug_visible
            self.debug.setVisible(self.debug_visible)
            e.accept()
            return

        if e.key() == Qt.Key.Key_F2:
            self.panel.setVisible(not self.panel.isVisible())
            e.accept()
            return

        if e.key() == Qt.Key.Key_F3:
            # 手动强制：如果当前识别到的歌命中库 -> 进编舞；否则退出编舞
            if self._seq_player.active:
                self._stop_choreo()
            else:
                if self.song_detector:
                    info = self.song_detector.latest()
                    if info:
                        entry = self._match_song_to_entry(info)
                        if entry:
                            self._start_choreo(entry)
            e.accept()
            return

        super().keyPressEvent(e)

    # ===== 拖拽 / 缩放 =====
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag_offset = event.globalPosition().toPoint() - self.pos()
            self.setFocus()

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self.drag_offset)

    def wheelEvent(self, event):
        """
        ✅ 缩放后窗口中心保持不变
        """
        old_center = self.geometry().center()

        factor = 1.1 if event.angleDelta().y() > 0 else 0.9
        raw_scale = self.scale * factor

        target_size = int(round(self.default_size * raw_scale))
        target_size = max(80, min(target_size, 2000))

        if target_size == self.width() and target_size == self.height():
            event.accept()
            return

        self.scale = target_size / float(self.default_size)

        rect = self.geometry()
        rect.setSize(QSize(target_size, target_size))
        rect.moveCenter(old_center)
        self.setGeometry(rect)

        self.label.resize(target_size, target_size)

        # 清缓存（尺寸变了）
        self.bank.clear_scaled_cache()
        if self._seq_source:
            self._seq_source.clear_cache(keep_images=True)

        # 编舞模式不要触发 AnimationBank 的全量缩放
        if self._seq_player.active:
            self._update_overlay_layout_only()
            event.accept()
            return

        self._refresh_scaled_frames(force=True)

    def closeEvent(self, event):
        self.timer.stop()
        if self._seq_source:
            try:
                self._seq_source.close()
            except Exception:
                pass
        event.accept()
