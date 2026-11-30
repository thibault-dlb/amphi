"""Fenêtres dont on peut capter le son, et applis qui jouent du son en ce moment.

Windows capte le son par *processus* : une fenêtre est ramenée à son processus racine
(on remonte les parents de même exe), dont l'arbre contient aussi le processus audio
séparé de Chrome/Edge/Teams. Deux fenêtres d'une même appli = une seule capture.
"""

from __future__ import annotations

import ctypes
import logging
import os
from ctypes import POINTER, byref, c_int, c_uint32, c_void_p
from ctypes.wintypes import BOOL, DWORD, HWND, LPARAM
from dataclasses import dataclass

import psutil

log = logging.getLogger(__name__)

_FRAME_HOST = "applicationframehost.exe"   # cadre des applis du Store (le vrai pid est un enfant)
_IGNORED_EXES = {"textinputhost.exe", "shellexperiencehost.exe", "searchhost.exe",
                 "startmenuexperiencehost.exe", "systemsettings.exe", "lockapp.exe"}


@dataclass
class CaptureWindow:
    hwnd: int
    title: str
    pid: int
    root_pid: int
    exe: str          # ex. "chrome.exe"


def root_pid(pid: int) -> int:
    """Remonte tant que le parent a le même exe (chrome → chrome → … racine)."""
    try:
        proc = psutil.Process(pid)
        name = proc.name().casefold()
        while True:
            parent = proc.parent()
            if parent is None or parent.name().casefold() != name:
                return proc.pid
            proc = parent
    except psutil.Error:
        return pid


def _exe(pid: int) -> str:
    try:
        return psutil.Process(pid).name()
    except psutil.Error:
        return ""


def list_capture_windows() -> list[CaptureWindow]:
    """Fenêtres visibles de premier niveau, avec titre, hors Amphi et coquilles Windows."""
    user32 = ctypes.windll.user32
    dwmapi = ctypes.windll.dwmapi
    own = {os.getpid(), root_pid(os.getpid())}
    out: list[CaptureWindow] = []

    def pid_of(hwnd) -> int:
        pid = DWORD()
        user32.GetWindowThreadProcessId(hwnd, byref(pid))
        return pid.value

    def real_pid(hwnd, pid: int) -> int:
        """Applis du Store : le cadre appartient à ApplicationFrameHost, l'appli à un enfant."""
        found = []

        @ctypes.WINFUNCTYPE(BOOL, HWND, LPARAM)
        def child(ch, _lp):
            p = pid_of(ch)
            if p != pid:
                found.append(p)
                return False
            return True

        user32.EnumChildWindows(hwnd, child, 0)
        return found[0] if found else pid

    @ctypes.WINFUNCTYPE(BOOL, HWND, LPARAM)
    def visit(hwnd, _lp):
        try:
            if not user32.IsWindowVisible(hwnd) or user32.GetWindow(hwnd, 4):  # GW_OWNER
                return True
            if user32.GetWindowLongW(hwnd, -20) & 0x80:  # WS_EX_TOOLWINDOW
                return True
            cloaked = c_int(0)
            dwmapi.DwmGetWindowAttribute(hwnd, 14, byref(cloaked), 4)  # DWMWA_CLOAKED
            if cloaked.value:
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            pid = pid_of(hwnd)
            exe = _exe(pid)
            if exe.casefold() == _FRAME_HOST:
                pid = real_pid(hwnd, pid)
                exe = _exe(pid) or exe
            if pid in own or exe.casefold() in _IGNORED_EXES or not exe:
                return True
            root = root_pid(pid)
            if root in own:
                return True
            out.append(CaptureWindow(int(hwnd), buf.value, pid, root, exe))
        except Exception:  # noqa: BLE001
            log.debug("Fenêtre ignorée", exc_info=True)
        return True

    user32.EnumWindows(visit, 0)
    return out


# --- applis qui jouent du son (sessions audio actives) ------------------------
try:  # pragma: no cover - Windows uniquement
    import comtypes
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    class _IAudioSessionControl2(IUnknown):
        _iid_ = GUID("{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetState", (["out"], POINTER(c_int), "state")),
            *[COMMETHOD([], HRESULT, f"_r{i}") for i in range(8)],  # IAudioSessionControl
            COMMETHOD([], HRESULT, "GetSessionIdentifier", (["in"], c_void_p, "p")),
            COMMETHOD([], HRESULT, "GetSessionInstanceIdentifier", (["in"], c_void_p, "p")),
            COMMETHOD([], HRESULT, "GetProcessId", (["out"], POINTER(DWORD), "pid")),
        ]

    class _IAudioSessionEnumerator(IUnknown):
        _iid_ = GUID("{E2F5BB11-0570-40CA-ACDD-3AA01277DEE8}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_int), "n")),
            COMMETHOD([], HRESULT, "GetSession",
                      (["in"], c_int, "i"), (["out"], POINTER(POINTER(IUnknown)), "s")),
        ]

    class _IAudioSessionManager2(IUnknown):
        _iid_ = GUID("{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}")
        _methods_ = [
            COMMETHOD([], HRESULT, "_GetAudioSessionControl"),
            COMMETHOD([], HRESULT, "_GetSimpleAudioVolume"),
            COMMETHOD([], HRESULT, "GetSessionEnumerator",
                      (["out"], POINTER(POINTER(_IAudioSessionEnumerator)), "e")),
        ]

    class _IMMDevice(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Activate",
                      (["in"], POINTER(GUID), "iid"), (["in"], DWORD, "ctx"),
                      (["in"], c_void_p, "params"), (["out"], POINTER(POINTER(IUnknown)), "out")),
        ]

    class _IMMDeviceCollection(IUnknown):
        _iid_ = GUID("{0BD7A1BE-7A1A-44DB-8397-CC5392387B5E}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_uint32), "n")),
            COMMETHOD([], HRESULT, "Item",
                      (["in"], c_uint32, "i"), (["out"], POINTER(POINTER(_IMMDevice)), "d")),
        ]

    class _IMMDeviceEnumerator(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [
            COMMETHOD([], HRESULT, "EnumAudioEndpoints",
                      (["in"], c_int, "flow"), (["in"], DWORD, "mask"),
                      (["out"], POINTER(POINTER(_IMMDeviceCollection)), "c")),
        ]

    _CLSID_MMDeviceEnumerator = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
    _HAVE_COM = True
except Exception:  # noqa: BLE001
    _HAVE_COM = False


def playing_root_pids() -> set[int]:
    """Processus racines ayant une session audio active sur une sortie. Échec → vide."""
    if not _HAVE_COM:
        return set()
    pids: set[int] = set()
    try:
        enum = comtypes.CoCreateInstance(
            _CLSID_MMDeviceEnumerator, _IMMDeviceEnumerator, comtypes.CLSCTX_ALL
        )
        devices = enum.EnumAudioEndpoints(0, 1)  # eRender, DEVICE_STATE_ACTIVE
        for i in range(devices.GetCount()):
            unk = devices.Item(i).Activate(
                byref(_IAudioSessionManager2._iid_), comtypes.CLSCTX_ALL, None
            )
            sessions = unk.QueryInterface(_IAudioSessionManager2).GetSessionEnumerator()
            for j in range(sessions.GetCount()):
                ctl = sessions.GetSession(j).QueryInterface(_IAudioSessionControl2)
                if ctl.GetState() == 1:  # AudioSessionStateActive
                    pid = ctl.GetProcessId()
                    if pid:
                        pids.add(root_pid(pid))
    except Exception:  # noqa: BLE001
        log.debug("Sessions audio illisibles", exc_info=True)
    return pids


@dataclass
class CaptureTarget:
    """Une appli à capter : son processus racine et ses fenêtres (éventuellement aucune)."""

    root_pid: int
    exe: str
    titles: list[str]
    playing: bool = False

    @property
    def app_name(self) -> str:
        return self.exe.removesuffix(".exe").removesuffix(".EXE")


def list_capture_targets() -> list[CaptureTarget]:
    """Applis à fenêtre(s) + applis sans fenêtre qui jouent du son, celles qui jouent d'abord."""
    playing = playing_root_pids()
    by_root: dict[int, CaptureTarget] = {}
    for w in list_capture_windows():
        t = by_root.setdefault(w.root_pid, CaptureTarget(w.root_pid, w.exe, []))
        t.titles.append(w.title)
    own = root_pid(os.getpid())
    for pid in playing - by_root.keys() - {own, os.getpid()}:
        exe = _exe(pid)
        if exe:
            by_root[pid] = CaptureTarget(pid, exe, [])
    for t in by_root.values():
        t.playing = t.root_pid in playing
    return sorted(by_root.values(), key=lambda t: (not t.playing, t.exe.casefold()))


def resolve_apps(exes: list[str]) -> list[tuple[int, str]]:
    """(pid racine, exe) de toutes les instances en cours des exe donnés, même sans son."""
    wanted = {e.casefold() for e in exes}
    roots: dict[int, str] = {}
    for proc in psutil.process_iter(["name"]):
        name = proc.info.get("name") or ""
        if name.casefold() in wanted:
            roots.setdefault(root_pid(proc.pid), name)
    return sorted(roots.items())
