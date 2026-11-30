"""Worker + relais : faux moteur Whisper, racine temporaire, base temporaire."""
import json, os, sys, tempfile, time, types, wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # racine du dépôt
from amphi.config import Config
from amphi.library import relay
relay.STAGING_DIR = Path(tempfile.mkdtemp(prefix="amphi_stg_"))
from amphi.library.store import Store
from amphi.models import RecordingMeta, Status
from amphi.transcribe import worker
from amphi.transcribe.engine import Segment

fails = []


def check(label, cond):
    print(("OK   " if cond else "ECHEC"), label)
    if not cond:
        fails.append(label)


def as_pc(n):
    os.environ["AMPHI_PC_NAME"] = n


class FakeEngine:
    active_device = None
    active_compute_type = None

    def describe(self):
        return 'faux moteur'

    def __init__(self, hook=None):
        self.hook = hook

    def transcribe(self, src, language, initial_prompt, hotwords, on_segment, should_cancel):
        def it():
            for i in range(4):
                if should_cancel and should_cancel():
                    raise worker.TranscriptionInterrupted
                seg = Segment(start=i * 2.0, end=i * 2.0 + 1.5, text=f"phrase {i} de test")
                on_segment(seg)
                if self.hook:
                    self.hook(i)
                yield seg
        return it(), None


def wav(p, seconds=8):
    p.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 16000 * seconds)


tmp = Path(tempfile.mkdtemp(prefix="amphi_simw_"))
# drapeaux du worker dans un dossier temporaire : le résultat ne dépend pas de l'état d'Amphi
# (un .worker.stop ou un .recording resté dans le dépôt arrêterait le faux moteur)
FLAGS = tmp / "flags"; FLAGS.mkdir()
worker.WORKER_STOP_FLAG = FLAGS / ".worker.stop"
worker.RECORDING_FLAG = FLAGS / ".recording"
worker.FORCE_BATTERY_FLAG = FLAGS / ".force_battery"
store = Store(tmp / "t.db")
cfg = Config()
cfg.engine.normalize_speech = False
cfg.ac_only = False  # le résultat ne doit pas dépendre du secteur / de la batterie du PC
meta = RecordingMeta(titre="Cours", matiere="Maths", niveau="B3", date="2026-12-01", duree_s=8.0)


def new_local(name):
    target = tmp / "Cours" / "B3" / "Maths" / "Enregistrements" / name
    work = tmp / "staging" / f"rec_{name}"
    wav(work / "capture.wav")
    rid = store.add(meta, staging_dir=work, target_dir=target, engine={})
    return rid, target, work


# --- A : enregistrement local, tout se passe bien ------------------------------------
as_pc("A")
rid, target, work = new_local("2026-12-01_A")
worker._process(store.get(rid), cfg, store, FakeEngine())
m = relay.read_meta(target)
check("A : transcript livré", (target / "transcript.md").is_file())
check("A : audio déposé", relay.find_audio(target) is not None)
check("A : meta signée par A", m.get("finished_by") == "A" and m.get("etat") == "transcrit")
check("A : champs de dépôt conservés", m.get("deposited_by") == "A" and m.get("audio_bytes"))
check("A : verrou rendu", not list((target / ".amphi").glob("verrou-*.json")))
check("A : statut TRANSCRIBED", store.get(rid).status == Status.TRANSCRIBED)

# --- B reprend un cours déposé par A (relay), sans verrou -----------------------------
as_pc("A")
rid2, target2, work2 = new_local("2026-12-01_B")
relay.deposit(target2, work2 / "capture.wav", meta, "flac")  # A dépose puis s'éteint
store.delete(rid2)
shutil_rm = __import__("shutil").rmtree
shutil_rm(work2, ignore_errors=True)
as_pc("B")
pend = relay.pending_courses(tmp / "Cours", "B3", "Enregistrements", set(), lambda m: "fr", now=time.time() + 600)
p = [x for x in pend if x.target == target2]
check("B détecte le cours de A", len(p) == 1)
rid3 = relay.adopt(store, p[0], {})
worker._process(store.get(rid3), cfg, store, FakeEngine())
m2 = relay.read_meta(target2)
check("B : transcript livré, signé B", (target2 / "transcript.md").is_file() and m2.get("finished_by") == "B")
check("B : garde deposited_by=A", m2.get("deposited_by") == "A")
check("B : audio d'origine intact", relay.find_audio(target2) is not None)
check("B : verrou rendu", not list((target2 / ".amphi").glob("verrou-*.json")))

# --- cours repris mais verrouillé par A entre-temps -----------------------------------
as_pc("A")
rid4, target4, work4 = new_local("2026-12-01_C")
relay.deposit(target4, work4 / "capture.wav", meta, "flac")
store.delete(rid4)
as_pc("B")
p4 = [x for x in relay.pending_courses(tmp / "Cours", "B3", "Enregistrements", set(), lambda m: "fr", now=time.time() + 600) if x.target == target4]
rid5 = relay.adopt(store, p4[0], {})
as_pc("A")
relay.claim(target4)  # A se réveille et verrouille avant que le worker de B démarre
as_pc("B")
try:
    worker._process(store.get(rid5), cfg, store, FakeEngine())
    check("B : cours verrouillé -> TakenElsewhere", False)
except worker.TakenElsewhere as e:
    check("B : cours verrouillé -> TakenElsewhere (par A)", e.by == "A")
    worker._drop_taken(store, store.get(rid5), e.by)
check("B : ligne locale oubliée", store.get(rid5) is None)
as_pc("A"); relay.release(target4)

# --- A transcrit, B livre en premier -> A abandonne -----------------------------------
as_pc("A")
rid6, target6, work6 = new_local("2026-12-01_D")


def b_finishes(i):
    if i == 1:  # pendant la transcription de A, B livre son transcript (l'audio de A était déposé)
        as_pc("A"); relay.deposit(target6, work6 / "capture.wav", meta, "flac")
        (target6).mkdir(parents=True, exist_ok=True)
        (target6 / "meta.json").write_text(json.dumps({"finished_by": "B", "finished_at": time.time(), "etat": "transcrit"}))
        (target6 / "transcript.md").write_text("transcript de B")


fake_time = types.SimpleNamespace(
    monotonic=lambda c=[0.0]: c.__setitem__(0, c[0] + 60) or c[0],  # chaque appel = +60 s
    time=time.time, sleep=time.sleep,
)
real_time = worker.time
worker.time = fake_time
try:
    worker._process(store.get(rid6), cfg, store, FakeEngine(b_finishes))
    check("A : doit être supplanté", False)
except worker.Superseded as e:
    worker.time = real_time
    check("A supplanté par B", e.by == "B")
    worker._superseded(store, store.get(rid6), e.by)
finally:
    worker.time = real_time
r6 = store.get(rid6)
check("A : ligne DONE « terminé par B »", r6.status == Status.DONE and "terminé par B" in r6.stage)
check("A : le transcript de B est intact", (target6 / "transcript.md").read_text() == "transcript de B")
check("A : verrou rendu", not list((target6 / ".amphi").glob("verrou-A.json")))
check("A : travail jeté (staging supprimé)", not work6.exists())

# --- retranscription demandée à la main : jamais supplantée ---------------------------
as_pc("A")
target7 = target  # cours de A, déjà transcrit par A
audio7 = relay.find_audio(target7)
work7 = tmp / "staging" / "retrans_1"
work7.mkdir(parents=True)
(work7 / "retranscribe.json").write_text(json.dumps({"audio": str(audio7)}))
(target7 / "meta.json").write_text(json.dumps({**relay.read_meta(target7), "finished_by": "B"}))  # signé par B
rid7 = store.add(meta, staging_dir=work7, target_dir=target7, engine={})
worker._process(store.get(rid7), cfg, store, FakeEngine())
check("retranscription : livrée malgré un transcript signé B", relay.read_meta(target7).get("finished_by") == "A")
check("retranscription : pas de verrou posé", not list((target7 / ".amphi").glob("verrou-*.json")))

# --- cours repris sur batterie (PAUSED_NO_AC) puis verrouillé par l'autre PC -----------------
as_pc("A")
rid8, target8, work8 = new_local("2026-12-01_E")
relay.deposit(target8, work8 / "capture.wav", meta, "flac")
store.delete(rid8)
as_pc("B")
p8 = [x for x in relay.pending_courses(tmp / "Cours", "B3", "Enregistrements", set(), lambda m: "fr", now=time.time() + 600) if x.target == target8]
rid9 = relay.adopt(store, p8[0], {})
store.set_status(rid9, Status.PAUSED_NO_AC)  # le worker l'a mis en pause : sur batterie
as_pc("A"); relay.claim(target8)             # A rebranche et verrouille
as_pc("B")
try:
    worker._process(store.get(rid9), cfg, store, FakeEngine())
    check("pause batterie : cours verrouillé -> TakenElsewhere", False)
except worker.TakenElsewhere as e:
    check("pause batterie : cours verrouillé -> TakenElsewhere (par A)", e.by == "A")
as_pc("A"); relay.release(target8)

# --- un résumé supplanté ne rend pas le verrou du cours en cours de transcription ---------
as_pc("B")
rid10, target10, work10 = new_local("2026-12-01_F")   # cours que B transcrit (verrou tenu)
relay.claim(target10)
rid11, target11, work11 = new_local("2026-12-01_G")   # autre cours, dont A a livré le transcript
relay.deposit(target11, work11 / "capture.wav", meta, "flac")
as_pc("A")
(target11 / "meta.json").write_text(json.dumps({"finished_by": "A", "finished_at": time.time(), "etat": "transcrit"}))
(target11 / "transcript.md").write_text("transcript de A")
as_pc("B")
worker._superseded(store, store.get(rid11), "A")
check("résumé supplanté : le verrou du cours en cours est conservé", relay._lock_path(target10).exists())
check("résumé supplanté : la ligne passe à « terminé par A »", store.get(rid11).stage == "terminé par A")
relay.release(target10)

# --- reprise forcée (« Transcrire aussi ici ») d'un cours verrouillé par A : B transcrit quand même ---
as_pc("A")
rid12, target12, work12 = new_local("2026-12-01_H")
relay.deposit(target12, work12 / "capture.wav", meta, "flac")
store.delete(rid12)
relay.claim(target12)                                # A transcrit
as_pc("B")
p12 = [x for x in relay.pending_courses(tmp / "Cours", "B3", "Enregistrements", set(), lambda m: "fr", now=time.time() + 300) if x.target == target12]
check("verrouillé : détecté avec son porteur", len(p12) == 1 and p12[0].holder == "A")
rid13 = relay.adopt(store, p12[0], {})
check("verrouillé : adopté en attente", store.get(rid13).status == Status.PAUSED_USER
      and store.get(rid13).stage == relay.STAGE_HELD + "A")
store.update(rid13, status=Status.QUEUED, stage=relay.STAGE_FORCED)
worker._process(store.get(rid13), cfg, store, FakeEngine())
check("reprise forcée : B livre son transcript malgré le verrou de A",
      (target12 / "transcript.md").is_file() and relay.read_meta(target12).get("finished_by") == "B")
as_pc("A"); relay.release(target12)

print("\nRESULTAT :", "tout est OK" if not fails else f"{len(fails)} échec(s) : {fails}")
sys.exit(1 if fails else 0)
