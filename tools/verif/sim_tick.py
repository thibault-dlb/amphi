"""Passage périodique du relais (dépôt, adoption, « pris par / terminé par »).

Racines et bases temporaires : rien n'est écrit dans OneDrive ni dans .staging.
"""
import json, os, sys, tempfile, time, wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # racine du dépôt
from amphi.config import Config
from amphi.library import relay
relay.STAGING_DIR = Path(tempfile.mkdtemp(prefix="amphi_stg_"))
from amphi.library.store import Store
from amphi.models import RecordingMeta, Status

fails = []


def check(label, cond):
    print(("OK   " if cond else "ECHEC"), label)
    if not cond:
        fails.append(label)


def as_pc(n):
    os.environ["AMPHI_PC_NAME"] = n


tmp = Path(tempfile.mkdtemp(prefix="amphi_simt_"))
cfg = Config(); cfg.courses_root = str(tmp / "Cours"); cfg.niveau = "B3"
rec_root = tmp / "Cours" / "B3" / "Maths" / "Enregistrements"
rec_root.mkdir(parents=True)
store = Store(tmp / "t.db")
meta = RecordingMeta(titre="Cours", matiere="Maths", niveau="B3", date="2026-12-01", duree_s=3.0)

# ligne locale en attente, audio pas encore déposé
as_pc("A")
work = tmp / "staging" / "rec_1"; work.mkdir(parents=True)
with wave.open(str(work / "capture.wav"), "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(b"\0\0" * 16000 * 3)
target = rec_root / "2026-12-01_Cours"
rid = store.add(meta, staging_dir=work, target_dir=target, engine={})
relay.sync_tick(store, cfg)
check("tick : l'audio est déposé", relay.find_audio(target) is not None)
check("tick : meta etat=a_transcrire", relay.read_meta(target).get("etat") == "a_transcrire")

# B a posé un verrou -> « pris par B »
as_pc("B"); relay.claim(target); as_pc("A")
check("tick : changement signalé", relay.sync_tick(store, cfg) is True)
check("tick : stage « pris par B »", store.get(rid).stage == "pris par B")
as_pc("B"); relay.release(target); as_pc("A")  # B rend le verrou
relay.sync_tick(store, cfg)
check("tick : verrou rendu -> stage vidé", store.get(rid).stage == "")

# B livre -> « terminé par B »
as_pc("B")
(target / "meta.json").write_text(json.dumps({"finished_by": "B", "finished_at": time.time(), "etat": "transcrit"}))
(target / "transcript.md").write_text("transcript de B")
as_pc("A")
relay.sync_tick(store, cfg)
r = store.get(rid)
check("tick : ligne DONE « terminé par B »", r.status == Status.DONE and r.stage == "terminé par B")
check("tick : staging local supprimé (audio sur OneDrive)", not work.exists())

# cours déposé par B, jamais vu par A -> adopté (après le délai d'attente)
as_pc("B")
d2 = rec_root / "2026-12-02_Autre"; d2.mkdir()
(d2 / "audio.flac").write_bytes(b"x" * 4000)
(d2 / "meta.json").write_text(json.dumps({"titre": "Autre", "matiere": "Maths", "niveau": "B3", "date": "2026-12-02",
                                           "etat": "a_transcrire", "audio_bytes": 4000, "deposited_at": time.time() - 600}))
as_pc("A")
check("tick : cours de B adopté", relay.sync_tick(store, cfg) is True)
adopted = [x for x in store.all() if x.target_dir and Path(x.target_dir) == d2]
check("tick : ligne QUEUED en mode relay", len(adopted) == 1 and adopted[0].status == Status.QUEUED
      and relay.job_mode(Path(adopted[0].staging_dir))[0] == relay.MODE_RELAY)
check("tick : pas d'adoption en double", relay.sync_tick(store, cfg) in (True, False)
      and len([x for x in store.all() if x.target_dir and Path(x.target_dir) == d2]) == 1)
# --- cours verrouillé par A : B l'affiche quand même, « verrouillé » -------------------------
as_pc("A")
d3 = rec_root / "2026-12-03_Verrouille"; d3.mkdir()
(d3 / "audio.flac").write_bytes(b"x" * 4000)
(d3 / "meta.json").write_text(json.dumps({"titre": "Verrouille", "matiere": "Maths", "niveau": "B3", "date": "2026-12-03",
                                           "etat": "a_transcrire", "audio_bytes": 4000, "deposited_at": time.time() - 600}))
relay.claim(d3)                                    # A transcrit : verrou vivant
as_pc("B")
relay.sync_tick(store, cfg)


def rows_of(d):
    return [x for x in store.all() if x.target_dir and Path(x.target_dir) == d]


r3 = rows_of(d3)
check("B affiche un cours verrouillé par A", len(r3) == 1)
check("verrouillé : en attente « verrouillé : pris par A »",
      len(r3) == 1 and r3[0].status == Status.PAUSED_USER and r3[0].stage == relay.STAGE_HELD + "A")
check("verrouillé : le worker n'y touche pas", r3[0].status not in Status.ACTIONABLE)
relay.sync_tick(store, cfg)
check("verrouillé : pas de doublon au passage suivant", len(rows_of(d3)) == 1)

as_pc("A"); relay.release(d3); as_pc("B")          # A met en pause : verrou rendu
relay.sync_tick(store, cfg)
r3 = rows_of(d3)[0]
check("verrou rendu : B prend le relais (en attente de transcription)", r3.status == Status.QUEUED and r3.stage == "")

as_pc("A"); relay.claim(d3); as_pc("B")            # A reprend : de nouveau verrouillé
relay.sync_tick(store, cfg)
check("verrouillé de nouveau avant le départ du worker", rows_of(d3)[0].status == Status.PAUSED_USER)
store.update(rows_of(d3)[0].id, status=Status.QUEUED, stage=relay.STAGE_FORCED)   # « Transcrire aussi ici »
relay.sync_tick(store, cfg)
check("reprise forcée : la ligne n'est pas remise en attente", rows_of(d3)[0].status == Status.QUEUED)

as_pc("A")                                          # A finit en premier
(d3 / "meta.json").write_text(json.dumps({"finished_by": "A", "finished_at": time.time(), "etat": "transcrit"}))
(d3 / "transcript.md").write_text("transcript de A")
as_pc("B")
relay.sync_tick(store, cfg)
r3 = rows_of(d3)[0]
check("A a fini : la ligne de B passe à « terminé par A »", r3.status == Status.DONE and r3.stage == "terminé par A")

print("\nRESULTAT :", "tout est OK" if not fails else f"{len(fails)} échec(s) : {fails}")
sys.exit(1 if fails else 0)
