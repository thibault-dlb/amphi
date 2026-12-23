"""Mélange de plusieurs sources audio (micro + son de l'ordi) en un flux mono int16.

Chaque source pousse ses blocs dans un `FrameBuffer` à son rythme. Le mixeur tourne
sur l'horloge système : toutes les 20 ms il prélève exactement le nombre de frames
dues dans chaque tampon et les additionne.

Le tampon est un petit « jitter buffer » : il n'est relu qu'une fois amorcé (~100 ms
d'avance), ce qui absorbe la livraison par paquets. Une source muette (la loopback ne
livre rien quand rien ne joue) donne du silence ; une source qui prend trop d'avance
(dérive d'horloge) est rognée.
"""

from __future__ import annotations

import collections
import threading
import time
from typing import Callable

import numpy as np

_PRIME_S = 0.10      # avance à accumuler avant de relire une source
_MAX_LAG_S = 0.40    # au-delà, on jette le plus ancien (dérive / à-coups)
_TICK_S = 0.02


class FrameBuffer:
    """File de frames int16 mono, thread-safe (un producteur, un consommateur)."""

    def __init__(self, sample_rate: int) -> None:
        self._blocks: collections.deque[np.ndarray] = collections.deque()
        self._count = 0
        self._lock = threading.Lock()
        self._prime = int(_PRIME_S * sample_rate)
        self._max = int(_MAX_LAG_S * sample_rate)
        self._primed = False

    def push(self, block: np.ndarray) -> None:
        # copie obligatoire : PortAudio réécrit la même mémoire à chaque bloc ; garder une vue
        # ferait relire au mixeur le dernier bloc reçu à la place des précédents (voix hachée)
        block = np.array(block, dtype=np.int16).reshape(-1)
        if not block.size:
            return
        with self._lock:
            self._blocks.append(block)
            self._count += block.size
            if self._count > self._max:
                self._drop(self._count - self._prime)

    def _drop(self, n: int) -> None:
        while n > 0 and self._blocks:
            head = self._blocks[0]
            if head.size <= n:
                self._blocks.popleft()
                self._count -= head.size
                n -= head.size
            else:
                self._blocks[0] = head[n:]
                self._count -= n
                n = 0

    def read(self, n: int) -> np.ndarray:
        """Renvoie exactement n frames (complétées par du silence si besoin)."""
        out = np.zeros(n, dtype=np.int16)
        with self._lock:
            if not self._primed:
                if self._count < self._prime:
                    return out
                self._primed = True
            pos = 0
            while pos < n and self._blocks:
                head = self._blocks[0]
                take = min(head.size, n - pos)
                out[pos:pos + take] = head[:take]
                if take == head.size:
                    self._blocks.popleft()
                else:
                    self._blocks[0] = head[take:]
                self._count -= take
                pos += take
            if pos < n:  # sous-alimentée : on attendra de nouveau ~100 ms d'avance
                self._primed = False
        return out


class Mixer:
    """Thread qui somme les tampons et livre chaque bloc mélangé à `sink(block)`."""

    def __init__(
        self, sample_rate: int, buffers: list[FrameBuffer], sink: Callable[[np.ndarray], None]
    ) -> None:
        self._sr = sample_rate
        self._buffers = buffers
        self._sink = sink
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="amphi-mixer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None

    def _run(self) -> None:
        t0 = time.monotonic()
        emitted = 0
        while not self._stop.wait(_TICK_S):
            due = int((time.monotonic() - t0) * self._sr) - emitted
            if due <= 0:
                continue
            acc = np.zeros(due, dtype=np.int32)
            for buf in self._buffers:
                acc += buf.read(due)
            emitted += due
            self._sink(np.clip(acc, -32768, 32767).astype(np.int16).reshape(-1, 1))
