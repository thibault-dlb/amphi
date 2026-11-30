"""Simulation à deux PC du relais OneDrive (racine temporaire, aucune écriture hors de celle-ci)."""
import json, os, sys, tempfile, time, wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # racine du dépôt
from amphi.library import relay
from amphi.models import RecordingMeta

fails = []


def check(label, cond):
    print(("OK   " if cond else "ECHEC"), label)
    if not cond:
        fails.append(label)


def as_pc(name):
    os.environ["AMPHI_PC_NAME"] = name


tmp = Path(tempfile.mkdtemp(prefix="amphi_sim_"))
root = tmp / "Cours"
rec = root / "B3" / "Maths" / "Enregistrements"
target = rec / "2026-12-01_Cours test"
wav = tmp / "staging" / "capture.wav"
wav.parent.mkdir(parents=True)
with wave.open(str(wav), "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
    w.writeframes(b"\x00\x00" * 16000 * 3)

langue = lambda m: "fr"
meta = RecordingMeta(titre="Cours test", matiere="Maths", niveau="B3", date="2026-12-01")

# 1. dépôt par A
as_pc("A")
audio = relay.deposit(target, wav, meta, "flac")
check("dépôt : audio.flac présent", audio is not None and audio.name == "audio.flac")
m = relay.read_meta(target)
check("dépôt : meta etat=a_transcrire, taille OK",
      m.get("etat") == "a_transcrire" and m.get("audio_bytes") == audio.stat().st_size)
check("dépôt idempotent", relay.deposit(target, wav, meta, "flac") == audio)

# 2. verrous
relay.claim(target)
as_pc("B")
check("B voit le verrou de A", relay.foreign_claim(target) == "A")
now = time.time() + 300
pl = relay.pending_courses(root, "B3", "Enregistrements", set(), langue, now=now)
check("cours verrouillé par A : B le voit, avec son porteur (affiché « verrouillé »)",
      len(pl) == 1 and pl[0].holder == "A")
as_pc("A")
check("A ne voit pas son propre verrou", relay.foreign_claim(target) is None)
relay.release(target)
as_pc("B")
check("verrou rendu : plus de verrou étranger", relay.foreign_claim(target) is None)
check("trop tôt (délai d'attente) : pas encore pris",
      relay.pending_courses(root, "B3", "Enregistrements", set(), langue, now=time.time()) == [])
p = relay.pending_courses(root, "B3", "Enregistrements", set(), langue, now=now)
check("B prend le cours déposé", len(p) == 1 and p[0].meta.titre == "Cours test" and p[0].meta.matiere == "Maths")
check("cours déjà connu : ignoré",
      relay.pending_courses(root, "B3", "Enregistrements", {relay.norm(target)}, langue, now=now) == [])

# 3. verrou périmé
lock = target / ".amphi" / "verrou-A.json"
lock.parent.mkdir(parents=True, exist_ok=True)
lock.write_text(json.dumps({"pc": "A", "heartbeat": time.time() - 700}))
check("verrou de 11 min : abandonné", relay.foreign_claim(target) is None)
lock.write_text(json.dumps({"pc": "A", "heartbeat": time.time() - 100}))
check("verrou de moins de 10 min : actif", relay.foreign_claim(target) == "A")
lock.unlink()

# 4. premier fini gagne
as_pc("A")
payload = relay.stamp_finished({"titre": "Cours test"}, relay.read_meta(target))
(target / "meta.json").write_text(json.dumps(payload))
(target / "transcript.md").write_text("A")
check("A : pas 'fini ailleurs' pour son propre transcript", relay.finished_elsewhere(target) is None)
as_pc("B")
check("B voit que A a fini", relay.finished_elsewhere(target) == "A")
check("meta garde les champs de dépôt", payload.get("deposited_by") == "A" and "audio_bytes" in payload)
check("cours fini : plus candidat",
      relay.pending_courses(root, "B3", "Enregistrements", set(), langue, now=now) == [])


def write_set(dirp, pc, at, suffix=""):
    (dirp / f"transcript{suffix}.md").write_text(f"transcript de {pc}")
    (dirp / f"meta{suffix}.json").write_text(json.dumps({"finished_by": pc, "finished_at": at}))


# 5. conflit : A est le premier fini (original), copie de B
for f in list(target.glob("transcript*")) + list(target.glob("meta*")) + list(target.glob("resume*")):
    f.unlink()
t0 = time.time()
write_set(target, "A", t0)
write_set(target, "B", t0 + 600, "-B")
(target / "resume-B.md").write_text("résumé de B")
as_pc("B")
check("B (perdant) ne tranche pas un conflit récent", relay.resolve_conflicts(target) is False)
as_pc("A")
check("A (gagnant) tranche", relay.resolve_conflicts(target) is True)
check("A garde son transcript", (target / "transcript.md").read_text() == "transcript de A")
check("copies supprimées", not list(target.glob("*-B*")))

# 6. conflit : la copie de B a fini la première
write_set(target, "A", t0 + 900)
write_set(target, "B", t0, "-B")
(target / "resume.md").write_text("résumé de A (à jeter)")
as_pc("A")
check("A (perdant) ne tranche pas un conflit récent", relay.resolve_conflicts(target) is False)
as_pc("B")
check("B (gagnant) tranche", relay.resolve_conflicts(target) is True)
check("transcript de B conservé", (target / "transcript.md").read_text() == "transcript de B")
check("meta de B conservée", json.loads((target / "meta.json").read_text())["finished_by"] == "B")
check("résumé du perdant supprimé", not (target / "resume.md").exists())
check("aucune copie restante", not list(target.glob("*-B*")))

# 7. conflit ancien : n'importe quel PC tranche
write_set(target, "A", t0 + 900)
write_set(target, "B", t0, "-B")
as_pc("A")
check("conflit de plus d'1 h : le perdant peut trancher", relay.resolve_conflicts(target, now=time.time() + 7200) is True)
check("transcript de B conservé (cas ancien)", (target / "transcript.md").read_text() == "transcript de B")

# 8. dossier avec audio seul (sans meta.json) : meta déduite, vu stable sur deux passages
as_pc("B")
d2 = rec / "2026-12-02_TP Python"
d2.mkdir()
(d2 / "audio.flac").write_bytes(b"x" * 5000)
old = time.time() - 3600
os.utime(d2 / "audio.flac", (old, old))
first = [x for x in relay.pending_courses(root, "B3", "Enregistrements", set(), langue) if x.target == d2]
check("sans meta : pas pris au premier passage", first == [])
second = [x for x in relay.pending_courses(root, "B3", "Enregistrements", set(), langue) if x.target == d2]
check("sans meta : pris au second passage", len(second) == 1)
if second:
    mm = second[0].meta
    check("meta déduite du nom (date, titre, matière, niveau)",
          (mm.date, mm.titre, mm.matiere, mm.niveau, mm.langue) == ("2026-12-02", "TP Python", "Maths", "B3", "fr"))

# 9. audio incomplet (taille différente de meta)
d3 = rec / "2026-12-03_Partiel"
d3.mkdir()
(d3 / "audio.flac").write_bytes(b"x" * 100)
(d3 / "meta.json").write_text(json.dumps({"titre": "Partiel", "date": "2026-12-03", "audio_bytes": 9999,
                                           "deposited_at": time.time() - 3600}))
check("audio incomplet : ignoré", not [x for x in relay.pending_courses(root, "B3", "Enregistrements", set(), langue) if x.target == d3])

# 10. copies d'index supprimées
(rec.parent / "INDEX-A.md").write_text("x")
(rec / "index_themes-A.json").write_text("{}")
relay.pending_courses(root, "B3", "Enregistrements", set(), langue)
check("copies d'index supprimées", not (rec.parent / "INDEX-A.md").exists() and not (rec / "index_themes-A.json").exists())

# 11. copie atomique : jamais de .part restant, contenu identique
src = tmp / "src.md"; src.write_text("contenu du transcript")
dst = target / "copie.md"
relay.copy_atomic(src, dst)
check("copie atomique : contenu copié, pas de .part", dst.read_text() == "contenu du transcript"
      and not list(target.glob("*.part")))

# 12. battement en tâche de fond : le verrou reste vivant, et un verrou rendu n'est jamais recréé
as_pc("A")
old_hb = relay.HEARTBEAT_S
relay.HEARTBEAT_S = 0.0
d4 = rec / "2026-12-04_Battement"; d4.mkdir()
relay.claim(d4)
first = json.loads(relay._lock_path(d4).read_text())["heartbeat"]
stop = relay.start_heartbeat_thread(period_s=0.05)
time.sleep(0.4)
second = json.loads(relay._lock_path(d4).read_text())["heartbeat"]
check("battement : le verrou est rafraîchi sans segment", second > first)
relay.release(d4)
time.sleep(0.3)
check("battement : un verrou rendu n'est pas recréé", not relay._lock_path(d4).exists())
stop.set()
relay.HEARTBEAT_S = old_hb

print("\nRESULTAT :", "tout est OK" if not fails else f"{len(fails)} échec(s) : {fails}")
sys.exit(1 if fails else 0)
