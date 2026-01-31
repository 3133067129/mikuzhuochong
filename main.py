# main.py
import sys
from PyQt6.QtWidgets import QApplication

from config import AppConfig
from audio_device import find_vbcable_input_device, dump_devices
from music_analyzer import MusicAnalyzer
from audio_engine import AudioEngine
from animation_bank import AnimationBank
from pet_window import PetWindow

from song_detector import SongDetector
from choreo_library import ChoreographyLibrary, ChoreoEntry


def main():
    cfg = AppConfig()
    app = QApplication(sys.argv)

    dump_devices()

    vb_in = find_vbcable_input_device()
    if vb_in is not None:
        device_index = vb_in
        use_loopback = False
        source_label = "VB-Cable"
        print(f"[Audio] Using VB-Cable input device index: {device_index}")
    else:
        device_index = None
        use_loopback = False
        source_label = "Mic"
        print("[Audio] VB-Cable not found, fallback to default input (Mic).")

    analyzer = MusicAnalyzer(
        samplerate=cfg.samplerate,
        energy_smooth_alpha=cfg.energy_smooth_alpha,
        music_gate_energy=cfg.music_gate_energy,
        music_hold_seconds=cfg.music_hold_seconds,
        beat_min_interval=cfg.beat_min_interval,
        bpm_smooth_alpha=cfg.bpm_smooth_alpha,
    )

    engine = AudioEngine(
        device_index=device_index,
        samplerate=cfg.samplerate,
        channels=cfg.channels,
        blocksize=cfg.blocksize,
        buffer_seconds=cfg.buffer_seconds,
        analysis_hz=cfg.analysis_hz,
        analyzer=analyzer,
        use_loopback=use_loopback,
        source_label=source_label,
    )

    bank = AnimationBank(cfg.assets_dir)

    # ✅ 新增：歌名识别器（系统媒体会话）
    detector = SongDetector(poll_hz=cfg.song_detect_poll_hz)

    # ✅ 新增：本地编曲库（你可以不断 add 更多歌曲）
    lib = ChoreographyLibrary()
    # 这里的 key 需要和 SongDetector 输出的 SongInfo.key 对齐（title - artist）
    # 不确定 artist 时也可以只写 title（下面 PetWindow 支持“仅 title 兜底匹配”）
    lib.add(ChoreoEntry(
        key="world is mine",
        frames_dir=cfg.assets_dir / "world_is_mine",
        fps=30.0,
        start_offset_sec=0.0,
    ))

    pet = PetWindow(
        bank=bank,
        engine=engine,
        default_size=cfg.default_size,
        target_fps=cfg.target_fps,
        song_detector=detector,
        choreo_lib=lib,
        auto_choreo_debounce_sec=cfg.auto_choreo_debounce_sec,
    )
    engine.music_state.connect(pet.on_music_state)

    pet.show()
    ret = app.exec()

    detector.close()
    engine.close()
    sys.exit(ret)


if __name__ == "__main__":
    main()
