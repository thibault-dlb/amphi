"""Lance les vérifications du relais OneDrive (4 scripts). Code de sortie 0 = tout est OK.

    .\\.venv\\Scripts\\python tools\\verif\\run_all.py

Dossiers et bases temporaires uniquement : ni OneDrive, ni .staging, ni config.json ne sont
touchés. Aucun enregistrement, aucun modèle Whisper, aucun appel réseau.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = ("sim_relay.py", "sim_worker.py", "sim_tick.py", "sim_ui.py")


def main() -> int:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    failed = []
    for name in SCRIPTS:
        print(f"=== {name}", flush=True)
        cp = subprocess.run([sys.executable, "-I", "-X", "utf8", str(HERE / name)], env=env, text=True,
                            encoding="utf-8", capture_output=True)
        out = cp.stdout + cp.stderr
        print(out.rstrip())
        if cp.returncode != 0:
            failed.append(name)
    print()
    print("TOUT EST OK" if not failed else f"ÉCHEC : {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
