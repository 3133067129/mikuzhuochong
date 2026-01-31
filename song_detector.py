# song_detector.py
from __future__ import annotations

import asyncio
import re
import threading
import time
from dataclasses import dataclass
from typing import Optional, Tuple


@dataclass(frozen=True)
class SongInfo:
    title: str
    artist: str
    source_app: str = ""

    @property
    def key(self) -> str:
        t = " ".join((self.title or "").strip().lower().split())
        a = " ".join((self.artist or "").strip().lower().split())
        return f"{t} - {a}" if a else t


def _norm(s: str) -> str:
    return " ".join((s or "").strip().lower().split())


class SongDetector:
    """
    多后端歌曲信息探测：
    1) SMTC（系统媒体会话）
    2) AIMP Remote API（pyaimp，后台/最小化也能拿到）
    3) AIMP：枚举窗口标题（兜底）

    ✅ 稳定滤波（保留你原逻辑）
    - AIMP 最小化/窗口抢占/标题异常时，拒绝坏标题并保持 stable
    """

    def __init__(self, poll_hz: float = 2.0):
        self.poll_hz = float(poll_hz)
        self._lock = threading.Lock()

        self._latest: Optional[SongInfo] = None

        # debug（给 PetWindow 的面板用）
        self._status: str = "init"
        self._last_best_title: str = ""
        self._last_candidate_count: int = 0

        # stability
        self._stable: Optional[SongInfo] = None
        self._stable_score: int = -10_000
        self._stable_t: float = 0.0
        self._hold_bad_sec: float = 20.0  # 最小化/后台短时间取不到时，允许保持上一次曲名

        # AIMP Remote API client（lazy init）
        self._aimp_client = None
        self._aimp_api_available: Optional[bool] = None
        self._aimp_lock = threading.Lock()  # pyaimp 调用串行化（避免非线程安全风险）

        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    def close(self):
        self._stop.set()

    def latest(self) -> Optional[SongInfo]:
        with self._lock:
            return self._latest

    def status(self) -> str:
        with self._lock:
            return self._status

    def last_best_title(self) -> str:
        with self._lock:
            return self._last_best_title

    def last_candidate_count(self) -> int:
        with self._lock:
            return self._last_candidate_count

    def _set_latest(self, info: Optional[SongInfo]):
        with self._lock:
            self._latest = info

    def _set_debug(self, status: str, best_title: str = "", cand_count: int = 0):
        with self._lock:
            self._status = status
            self._last_best_title = best_title
            self._last_candidate_count = cand_count

    def _worker(self):
        try:
            asyncio.run(self._loop())
        except Exception as e:
            self._set_debug(f"worker crashed: {type(e).__name__}")
            self._set_latest(None)

    async def _loop(self):
        # 1) SMTC
        smtc_ok = False
        mgr = None
        try:
            from winsdk.windows.media.control import (
                GlobalSystemMediaTransportControlsSessionManager as SM,
            )
            mgr = await SM.request_async()
            smtc_ok = True
        except Exception:
            smtc_ok = False

        while not self._stop.is_set():
            # 1) 先试 SMTC
            if smtc_ok and mgr is not None:
                info = await self._try_smtc(mgr)
                if info is not None:
                    self._accept_stable(info, score=10_000)
                    self._set_debug("SMTC ok", best_title="(SMTC)", cand_count=0)
                    await asyncio.sleep(max(0.2, 1.0 / max(0.1, self.poll_hz)))
                    continue

            # 2) 再试 AIMP Remote API（后台也能拿）
            info, dbg, status, score = self._try_aimp_remote_api()
            if info is not None and score >= 0:
                self._accept_stable(info, score=score)
                self._set_debug(status, best_title=dbg, cand_count=0)
                await asyncio.sleep(max(0.2, 1.0 / max(0.1, self.poll_hz)))
                continue

            # 3) 最后兜底：旧 AIMP 窗口标题抓取
            info2, best_title, cand_count, status2, score2 = self._try_aimp_best_candidate()
            self._set_debug(status2 if status2 else status, best_title=best_title or dbg, cand_count=cand_count)

            now = time.time()
            if info2 is None:
                stable = self._get_stable_or_none(now)
                self._set_latest(stable)
            else:
                if score2 < 0:
                    stable = self._get_stable_or_none(now)
                    self._set_latest(stable)
                else:
                    self._accept_stable(info2, score=score2)

            await asyncio.sleep(max(0.2, 1.0 / max(0.1, self.poll_hz)))

    async def _try_smtc(self, mgr) -> Optional[SongInfo]:
        try:
            session = mgr.get_current_session()
            if session is None:
                return None
            props = await session.try_get_media_properties_async()
            title = (getattr(props, "title", "") or "").strip()
            artist = (getattr(props, "artist", "") or "").strip()
            source_app = ""
            try:
                source_app = getattr(session, "source_app_user_model_id", "") or ""
            except Exception:
                pass
            if title:
                return SongInfo(title=title, artist=artist, source_app=source_app)
            return None
        except Exception:
            return None

    # ---------------- AIMP Remote API backend (pyaimp) ----------------

    def _try_aimp_remote_api(self) -> Tuple[Optional[SongInfo], str, str, int]:
        """
        返回: (SongInfo|None, debug_str, status, score)
        score < 0 表示不可用/空/坏数据
        """
        client = self._get_or_create_aimp_client()
        if client is None:
            # 不报错，返回不可用（会自动走窗口标题兜底）
            if self._aimp_api_available is False:
                return None, "", "AIMP API: not installed", -10_000
            return None, "", "AIMP API: not available", -10_000

        try:
            with self._aimp_lock:
                # pyaimp 返回枚举/字符串都可能，统一转 str 做判断
                state = client.get_playback_state()
                st = str(state).lower()

                # stopped/paused/playing：我们只在 stopped 时直接返回 None
                if "stopped" in st:
                    return None, "", "AIMP API: stopped", -2_000

                info = client.get_current_track_info() or {}

            title = (info.get("title") or "").strip()
            artist = (info.get("artist") or "").strip()
            filename = (info.get("filename") or "").strip()

            # 有些流/文件没有 tag：用文件名兜底
            if not title and filename:
                title = filename

            if not title:
                return None, filename, "AIMP API: empty title", -2_000

            # debug 用 filename（方便你在面板里看真实来源）
            dbg = filename or title
            return SongInfo(title=title, artist=artist, source_app="AIMP(remote-api)"), dbg, "AIMP API ok", 10_000

        except Exception as e:
            # AIMP 重启、句柄失效等：清理 client，下次再 lazy init
            self._aimp_client = None
            return None, "", f"AIMP API error: {type(e).__name__}", -10_000

    def _get_or_create_aimp_client(self):
        if self._aimp_client is not None:
            return self._aimp_client

        # 只尝试一次 import，避免每次轮询都触发 ImportError
        if self._aimp_api_available is False:
            return None

        try:
            import pyaimp  # pip install pyaimp pywin32
            self._aimp_api_available = True
            self._aimp_client = pyaimp.Client()
            return self._aimp_client
        except Exception:
            self._aimp_api_available = False
            self._aimp_client = None
            return None

    # ---------------- AIMP backend (window title fallback) ----------------

    def _try_aimp_best_candidate(self) -> Tuple[Optional[SongInfo], str, int, str, int]:
        """
        返回: (SongInfo|None, best_title, candidate_count, status, score)
        score < 0 表示“坏标题”（可视化等）应被拒绝
        """
        try:
            windows = self._enum_windows_with_pid_title_rect_exstyle()
            aimp = [w for w in windows if w["exe"].lower() == "aimp.exe" and w["title"].strip()]
            if not aimp:
                return None, "", 0, "AIMP.exe window not found", -10_000

            # 先过滤明显小窗/工具窗
            filtered = []
            for w in aimp:
                title = w["title"].strip()
                tl = title.lower()
                ww, hh = w["w"], w["h"]
                ex = w["exstyle"]

                WS_EX_TOOLWINDOW = 0x00000080
                if ex & WS_EX_TOOLWINDOW:
                    continue
                if ww < 220 or hh < 100:
                    continue
                if "traycontrol" in tl or "notification" in tl or "提示" in tl:
                    continue
                filtered.append(w)

            cand = filtered if filtered else aimp
            cand_count = len(cand)

            # 主窗口优先（面积最大），评分兜底
            best = max(cand, key=lambda w: (w["w"] * w["h"], self._score_title(w["title"])))
            best_title = best["title"].strip()

            score = self._score_title(best_title)
            title, artist = self._parse_title_artist(best_title)

            if not title:
                return None, best_title, cand_count, "AIMP chosen but empty title", -10_000

            info = SongInfo(title=title, artist=artist, source_app="AIMP(window-title)")
            return info, best_title, cand_count, "AIMP title ok", score
        except Exception as e:
            return None, "", 0, f"AIMP title backend error: {type(e).__name__}", -10_000

    def _score_title(self, title: str) -> int:
        """
        >=0: 认为像曲名（可以更新）
        <0 : 认为是坏标题（可视化/设置等），拒绝更新
        """
        t = title.strip()
        tl = t.lower()

        bad_exact = {
            "aimp", "aimp3", "traycontrol", "traycontrol 1",
            "visualization", "visualiser", "visualizer",
            "可视化", "频谱", "均衡器", "equalizer",
            "playlist", "播放列表", "library", "媒体库",
            "settings", "options", "converter",
        }
        if tl in bad_exact:
            return -10_000
        if any(k in tl for k in ["traycontrol", "visual", "equalizer", "playlist", "library", "设置", "选项", "可视化"]):
            return -2_000

        L = len(t)
        if L < 2:
            return -10_000
        score = 0
        if 3 <= L <= 60:
            score += 80
        elif L <= 100:
            score += 20
        else:
            score -= 20

        if re.search(r"\s[-—|/]\s", t):
            score += 20

        if re.fullmatch(r"[\W_]+", t) or re.fullmatch(r"\d+", t):
            return -2_000

        if "aimp" in tl:
            score -= 10

        return score

    def _parse_title_artist(self, window_title: str) -> Tuple[str, str]:
        s = window_title.strip()
        parts = re.split(r"\s*[-—|/]\s*", s)
        parts = [p.strip() for p in parts if p.strip()]
        if not parts:
            return "", ""

        if len(parts) >= 2:
            left = parts[0].lower()
            right = parts[1]
            junk_left = (
                left.startswith("winamp")
                or left.startswith("traycontrol")
                or left in {"aimp", "aimp3", "player", "control"}
            )
            if junk_left:
                return right, ""
            # 默认 artist - title
            return parts[1], parts[0]

        return parts[0], ""

    def _enum_windows_with_pid_title_rect_exstyle(self):
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        EnumWindows = user32.EnumWindows
        EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        GetWindowTextW = user32.GetWindowTextW
        GetWindowTextLengthW = user32.GetWindowTextLengthW
        GetWindowThreadProcessId = user32.GetWindowThreadProcessId
        GetWindowRect = user32.GetWindowRect
        GetWindowLongW = user32.GetWindowLongW

        GWL_EXSTYLE = -20

        OpenProcess = kernel32.OpenProcess
        CloseHandle = kernel32.CloseHandle
        QueryFullProcessImageNameW = kernel32.QueryFullProcessImageNameW
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

        class RECT(ctypes.Structure):
            _fields_ = [
                ("left", wintypes.LONG),
                ("top", wintypes.LONG),
                ("right", wintypes.LONG),
                ("bottom", wintypes.LONG),
            ]

        def get_exe_name(pid: int) -> str:
            h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return ""
            try:
                buf_len = wintypes.DWORD(520)
                buf = ctypes.create_unicode_buffer(buf_len.value)
                ok = QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(buf_len))
                if not ok:
                    return ""
                return buf.value.split("\\")[-1]
            finally:
                CloseHandle(h)

        results = []

        def foreach(hwnd, lParam):
            length = GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True

            buf = ctypes.create_unicode_buffer(length + 1)
            GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value or ""
            if not title.strip():
                return True

            pid = wintypes.DWORD()
            GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            exe = get_exe_name(int(pid.value))
            if not exe:
                return True

            rc = RECT()
            if not GetWindowRect(hwnd, ctypes.byref(rc)):
                return True
            w = int(rc.right - rc.left)
            h = int(rc.bottom - rc.top)

            exstyle = int(GetWindowLongW(hwnd, GWL_EXSTYLE))

            results.append({"hwnd": int(hwnd), "title": title, "exe": exe, "w": w, "h": h, "exstyle": exstyle})
            return True

        EnumWindows(EnumWindowsProc(foreach), 0)
        return results

    # ---------------- stability ----------------

    def _get_stable_or_none(self, now: float) -> Optional[SongInfo]:
        with self._lock:
            stable = self._stable
            t = self._stable_t
        if stable and (now - t) <= self._hold_bad_sec:
            return stable
        return None

    def _accept_stable(self, info: SongInfo, score: int, best_title: str = ""):
        now = time.time()
        with self._lock:
            self._stable = info
            self._stable_score = score
            self._stable_t = now
        self._set_latest(info)

