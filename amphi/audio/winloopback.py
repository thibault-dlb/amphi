"""Capture du son joué par l'ordi (WASAPI « process loopback », Windows 10 20348+).

Windows ne sait pas capter le son d'une *fenêtre* : il capte celui d'un *processus et
de ses enfants*. On s'en sert dans les deux sens :
- INCLUDE <pid racine d'une appli> → seulement cette appli (tout le navigateur, tout Teams…) ;
- EXCLUDE <pid d'Amphi>            → tout le son de l'ordi, quelle que soit la sortie active.

Chaque source tourne dans son propre thread (apartment COM MTA) et livre du PCM
int16 mono 48 kHz dans un `FrameBuffer`, que le mixeur de l'enregistreur vide.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from ctypes import POINTER, byref, c_long, c_ubyte, c_uint32, c_uint64, c_ulong, c_ushort, c_void_p
from ctypes.wintypes import DWORD, HANDLE, LPCWSTR

import numpy as np

from .mixer import FrameBuffer

log = logging.getLogger(__name__)

LOOPBACK_RATE = 48000
_CHANNELS = 2
_MIN_BUILD = 20348

try:  # pragma: no cover - Windows uniquement
    import comtypes
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    _AVAILABLE = True
except Exception:  # noqa: BLE001
    _AVAILABLE = False


def is_supported() -> bool:
    if not _AVAILABLE or sys.platform != "win32":
        return False
    try:
        return sys.getwindowsversion().build >= _MIN_BUILD
    except Exception:  # noqa: BLE001
        return False


class LoopbackError(RuntimeError):
    pass


if _AVAILABLE:

    class _WAVEFORMATEX(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("wFormatTag", c_ushort),
            ("nChannels", c_ushort),
            ("nSamplesPerSec", DWORD),
            ("nAvgBytesPerSec", DWORD),
            ("nBlockAlign", c_ushort),
            ("wBitsPerSample", c_ushort),
            ("cbSize", c_ushort),
        ]

    class _ACTIVATION_PARAMS(ctypes.Structure):
        # AUDIOCLIENT_ACTIVATION_PARAMS { type ; { TargetProcessId ; ProcessLoopbackMode } }
        _fields_ = [("ActivationType", c_long), ("TargetProcessId", DWORD), ("Mode", c_long)]

    class _PROPVARIANT_BLOB(ctypes.Structure):
        _fields_ = [
            ("vt", c_ushort), ("r1", c_ushort), ("r2", c_ushort), ("r3", c_ushort),
            ("cbSize", c_ulong), ("pBlobData", c_void_p),
        ]

    class IAudioCaptureClient(IUnknown):
        _iid_ = GUID("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetBuffer",
                      (["out"], POINTER(POINTER(c_ubyte)), "ppData"),
                      (["out"], POINTER(c_uint32), "pNumFramesToRead"),
                      (["out"], POINTER(DWORD), "pdwFlags"),
                      (["out"], POINTER(c_uint64), "pu64DevicePosition"),
                      (["out"], POINTER(c_uint64), "pu64QPCPosition")),
            COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], c_uint32, "NumFramesRead")),
            COMMETHOD([], HRESULT, "GetNextPacketSize",
                      (["out"], POINTER(c_uint32), "pNumFramesInNextPacket")),
        ]

    class IAudioClient(IUnknown):
        _iid_ = GUID("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Initialize",
                      (["in"], c_long, "ShareMode"),
                      (["in"], DWORD, "StreamFlags"),
                      (["in"], ctypes.c_longlong, "hnsBufferDuration"),
                      (["in"], ctypes.c_longlong, "hnsPeriodicity"),
                      (["in"], POINTER(_WAVEFORMATEX), "pFormat"),
                      (["in"], POINTER(GUID), "AudioSessionGuid")),
            COMMETHOD([], HRESULT, "GetBufferSize", (["out"], POINTER(c_uint32), "n")),
            COMMETHOD([], HRESULT, "GetStreamLatency", (["out"], POINTER(ctypes.c_longlong), "l")),
            COMMETHOD([], HRESULT, "GetCurrentPadding", (["out"], POINTER(c_uint32), "n")),
            COMMETHOD([], HRESULT, "IsFormatSupported",
                      (["in"], c_long, "m"), (["in"], c_void_p, "f"), (["in"], c_void_p, "c")),
            COMMETHOD([], HRESULT, "GetMixFormat", (["in"], c_void_p, "ppFormat")),
            COMMETHOD([], HRESULT, "GetDevicePeriod", (["in"], c_void_p, "a"), (["in"], c_void_p, "b")),
            COMMETHOD([], HRESULT, "Start"),
            COMMETHOD([], HRESULT, "Stop"),
            COMMETHOD([], HRESULT, "Reset"),
            COMMETHOD([], HRESULT, "SetEventHandle", (["in"], HANDLE, "eventHandle")),
            COMMETHOD([], HRESULT, "GetService",
                      (["in"], POINTER(GUID), "riid"), (["out"], POINTER(POINTER(IUnknown)), "ppv")),
        ]

    class IActivateAudioInterfaceAsyncOperation(IUnknown):
        _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetActivateResult",
                      (["out"], POINTER(c_long), "activateResult"),
                      (["out"], POINTER(POINTER(IUnknown)), "activatedInterface")),
        ]

    class IActivateAudioInterfaceCompletionHandler(IUnknown):
        _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
        _methods_ = [
            COMMETHOD([], HRESULT, "ActivateCompleted",
                      (["in"], POINTER(IActivateAudioInterfaceAsyncOperation), "operation")),
        ]

    class IAgileObject(IUnknown):
        _iid_ = GUID("{94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90}")
        _methods_ = []

    class _CompletionHandler(comtypes.COMObject):
        # Agile obligatoire : Windows rappelle ce handler depuis un thread à lui.
        _com_interfaces_ = [IActivateAudioInterfaceCompletionHandler, IAgileObject]

        def __init__(self) -> None:
            super().__init__()
            self.done = threading.Event()

        def ActivateCompleted(self, operation):  # noqa: N802 (nom COM)
            self.done.set()
            return 0

    _mmdevapi = ctypes.WinDLL("Mmdevapi.dll")
    _ActivateAsync = _mmdevapi.ActivateAudioInterfaceAsync
    _ActivateAsync.restype = HRESULT
    _ActivateAsync.argtypes = [
        LPCWSTR, POINTER(GUID), POINTER(_PROPVARIANT_BLOB),
        POINTER(IActivateAudioInterfaceCompletionHandler),
        POINTER(POINTER(IActivateAudioInterfaceAsyncOperation)),
    ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateEventW.restype = HANDLE
    _k32.CreateEventW.argtypes = [c_void_p, ctypes.c_int, ctypes.c_int, LPCWSTR]
    _k32.WaitForSingleObject.restype = DWORD
    _k32.WaitForSingleObject.argtypes = [HANDLE, DWORD]
    _k32.CloseHandle.argtypes = [HANDLE]

_VAD_PROCESS_LOOPBACK = "VAD\\Process_Loopback"
_ACTIVATION_TYPE_PROCESS_LOOPBACK = 1
_MODE_INCLUDE_TREE = 0
_MODE_EXCLUDE_TREE = 1
_VT_BLOB = 65
_SHAREMODE_SHARED = 0
_FLAG_LOOPBACK = 0x00020000
_FLAG_EVENTCALLBACK = 0x00040000
_FLAG_AUTOCONVERTPCM = 0x80000000
_FLAG_SRC_DEFAULT_QUALITY = 0x08000000
_BUFFERFLAG_SILENT = 0x2
_BUFFER_HNS = 2_000_000  # 200 ms de tampon côté Windows


class ProcessLoopbackSource:
    """Son d'un arbre de processus (ou de tout sauf lui, `exclude=True`)."""

    def __init__(self, pid: int, *, exclude: bool = False, label: str = "") -> None:
        self.pid = int(pid)
        self.exclude = exclude
        self.label = label or (f"tout sauf {pid}" if exclude else f"pid {pid}")
        self.buffer = FrameBuffer(LOOPBACK_RATE)
        self.failed: str | None = None   # message si la capture s'est arrêtée en route
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._start_error: Exception | None = None
        self._thread: threading.Thread | None = None

    def start(self, timeout: float = 5.0) -> None:
        if not is_supported():
            raise LoopbackError(
                "Capture du son de l'ordi indisponible (Windows 10 20348+ et comtypes requis)."
            )
        self._thread = threading.Thread(
            target=self._run, name=f"amphi-loopback-{self.pid}", daemon=True
        )
        self._thread.start()
        if not self._ready.wait(timeout):
            self._stop.set()
            raise LoopbackError(f"Capture du son de « {self.label} » : pas de réponse de Windows.")
        if self._start_error is not None:
            raise LoopbackError(
                f"Capture du son de « {self.label} » impossible : {self._start_error}"
            ) from self._start_error

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None

    # -- thread de capture --------------------------------------------------
    def _activate(self):
        params = _ACTIVATION_PARAMS(
            _ACTIVATION_TYPE_PROCESS_LOOPBACK, self.pid,
            _MODE_EXCLUDE_TREE if self.exclude else _MODE_INCLUDE_TREE,
        )
        pv = _PROPVARIANT_BLOB(vt=_VT_BLOB, cbSize=ctypes.sizeof(params),
                               pBlobData=ctypes.cast(byref(params), c_void_p))
        handler = _CompletionHandler()
        op = POINTER(IActivateAudioInterfaceAsyncOperation)()
        _ActivateAsync(
            _VAD_PROCESS_LOOPBACK, byref(IAudioClient._iid_), byref(pv),
            handler.QueryInterface(IActivateAudioInterfaceCompletionHandler), byref(op),
        )
        if not handler.done.wait(5):
            raise LoopbackError("activation expirée")
        hr, unk = op.GetActivateResult()
        if hr < 0:
            raise ctypes.WinError(hr)
        return unk.QueryInterface(IAudioClient)

    def _run(self) -> None:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        event = None
        client = None
        try:
            try:
                client = self._activate()
                fmt = _WAVEFORMATEX(
                    wFormatTag=1, nChannels=_CHANNELS, nSamplesPerSec=LOOPBACK_RATE,
                    nAvgBytesPerSec=LOOPBACK_RATE * _CHANNELS * 2,
                    nBlockAlign=_CHANNELS * 2, wBitsPerSample=16, cbSize=0,
                )
                client.Initialize(
                    _SHAREMODE_SHARED,
                    _FLAG_LOOPBACK | _FLAG_EVENTCALLBACK | _FLAG_AUTOCONVERTPCM
                    | _FLAG_SRC_DEFAULT_QUALITY,
                    _BUFFER_HNS, 0, byref(fmt), None,
                )
                event = _k32.CreateEventW(None, 0, 0, None)
                client.SetEventHandle(event)
                capture = client.GetService(byref(IAudioCaptureClient._iid_))
                capture = capture.QueryInterface(IAudioCaptureClient)
                client.Start()
            except Exception as exc:  # noqa: BLE001
                self._start_error = exc
                return
            finally:
                self._ready.set()

            log.info("Capture du son de l'ordi : %s", self.label)
            try:
                while not self._stop.is_set():
                    _k32.WaitForSingleObject(event, 100)
                    self._drain(capture)
            except Exception as exc:  # noqa: BLE001
                log.exception("Capture loopback %s", self.label)
                self.failed = f"Son de « {self.label} » perdu : {exc}"
            finally:
                try:
                    client.Stop()
                except Exception:  # noqa: BLE001
                    pass
        finally:
            if event:
                _k32.CloseHandle(event)
            client = None
            comtypes.CoUninitialize()

    def _drain(self, capture) -> None:
        while capture.GetNextPacketSize() > 0:
            data, frames, flags, _dev, _qpc = capture.GetBuffer()
            if frames:
                if flags & _BUFFERFLAG_SILENT or not data:
                    mono = np.zeros(frames, dtype=np.int16)
                else:
                    st = np.frombuffer(
                        ctypes.string_at(data, frames * _CHANNELS * 2), dtype=np.int16
                    ).reshape(-1, _CHANNELS)
                    mono = (st.astype(np.int32).sum(axis=1) // _CHANNELS).astype(np.int16)
                self.buffer.push(mono)
            capture.ReleaseBuffer(frames)
