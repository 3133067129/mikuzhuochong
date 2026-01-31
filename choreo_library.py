# choreo_library.py
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional


def _norm(s: str) -> str:
    return " ".join((s or "").strip().lower().split())


@dataclass(frozen=True)
class ChoreoEntry:
    key: str               # 规范化后的匹配 key，例如 "world is mine - hatsune miku"
    frames_dir: Path       # 例如 assets/world_is_mine
    fps: float = 30.0
    start_offset_sec: float = 0.0  # 需要的话可用来对齐音画


class ChoreographyLibrary:
    def __init__(self):
        self._map: Dict[str, ChoreoEntry] = {}

    def add(self, entry: ChoreoEntry):
        self._map[_norm(entry.key)] = entry

    def match(self, song_key: str) -> Optional[ChoreoEntry]:
        return self._map.get(_norm(song_key))
