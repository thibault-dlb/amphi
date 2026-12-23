"""Non-régression du mélangeur micro + son de l'ordi.

PortAudio réécrit la même mémoire à chaque bloc : le tampon doit garder une copie, sinon le
mixeur relit le dernier bloc reçu à la place des précédents (voix « robot », ~1/3 du micro perdu).

    python tests/test_mixer.py      (ou pytest)
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from amphi.audio.mixer import FrameBuffer  # noqa: E402


def test_push_copie_le_bloc() -> None:
    fb = FrameBuffer(48000)
    shared = np.zeros((480, 1), dtype=np.int16)  # comme `indata` dans le callback PortAudio
    ref = np.arange(480 * 20, dtype=np.int16)
    for i in range(20):
        shared[:, 0] = ref[i * 480:(i + 1) * 480]
        fb.push(shared)
    assert np.array_equal(fb.read(len(ref)), ref)


if __name__ == "__main__":
    test_push_copie_le_bloc()
    print("OK")
