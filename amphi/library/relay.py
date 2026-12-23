"""Relais OneDrive : deux PC se partagent la transcription des cours.

Le dossier d'un cours (`<racine>\\<niveau>\\<matière>\\Enregistrements\\<date>_<titre>\\`) sert de
boîte aux lettres, synchronisée par OneDrive :

- **dépôt** : dès la fin de l'enregistrement, l'audio (`audio.flac`) et un `meta.json`
  (`etat = a_transcrire`) y sont déposés. Le PC qui a enregistré transcrit aussitôt ;
- **verrou** : le PC qui transcrit pose `.amphi\\verrou-<PC>.json` et le rafraîchit toutes les
  30 s. Un verrou par PC, jamais partagé : OneDrive ne peut donc pas créer de conflit dessus.
  Il est rendu sur pause, batterie et fermeture d'Amphi ; sans signe de vie depuis 10 min
  (veille, crash), il est ignoré ;
- **prise en charge** : l'autre PC repère les cours avec audio mais sans `transcript.md` ni verrou
  actif, les ajoute à sa file et transcrit depuis le début ;
- **premier fini gagne** : `meta.json` porte `finished_by` / `finished_at`. Un PC qui voit un
  transcript arrivé d'ailleurs abandonne son travail. Hors ligne, les deux finissent et OneDrive
  crée des copies de conflit (`transcript-<PC>.md`…) : on garde le jeu du premier fini, on
  supprime l'autre (`resolve_conflicts`).

Aucune dépendance Qt : utilisé par l'interface et par le worker.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from ..audio import encode
from ..models import RecordingMeta, Status
from ..paths import STAGING_DIR, ensure_dirs
from . import scan
from .retranscribe import RETRANSCRIBE_MARK

log = logging.getLogger(__name__)

HIDDEN_DIR = ".amphi"
LOCK_STALE_S = 600.0     # verrou sans battement depuis 10 min : abandonné
HEARTBEAT_S = 30.0       # fréquence de rafraîchissement du verrou
SETTLE_S = 45.0          # délai laissé au déposant pour poser son verrou avant qu'un autre prenne
CONFLICT_GRACE_S = 3600.0  # au-delà, n'importe quel PC peut trancher un conflit
AUDIO_NAMES = ("audio.flac", "audio.wav", "audio.opus", "audio.ogg", "audio.m4a")

ETAT_A_TRANSCRIRE = "a_transcrire"
ETAT_TRANSCRIT = "transcrit"

MODE_LOCAL = "local"                # enregistrement fait sur ce PC (capture.wav en staging)
MODE_RELAY = "relay"                # cours déposé par l'autre PC, repris ici
MODE_RETRANSCRIBE = "retranscribe"  # retranscription demandée à la main (library/retranscribe.py)

# Cours déposé par l'autre PC mais que celui-ci est en train de transcrire : la ligne reste
# affichée, en attente (PAUSED_USER + ce texte), et repart toute seule si le verrou est rendu.
STAGE_HELD = "verrouillé : pris par "
# Reprise demandée à la main sur un cours verrouillé : on transcrit quand même (le premier fini gagne)
STAGE_FORCED = "reprise forcée"

_KINDS = (("transcript", "transcript", ".md"), ("meta", "meta", ".json"), ("resume", "resume", ".md"))


def pc_name() -> str:
    """Nom de ce PC (surchargeable par AMPHI_PC_NAME pour les tests)."""
    return (os.environ.get("AMPHI_PC_NAME") or os.environ.get("COMPUTERNAME") or "PC").strip()


def norm(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


# --------------------------------------------------------------------------- #
#  Fichiers                                                                   #
# --------------------------------------------------------------------------- #
def write_json(path: Path, data: dict) -> None:
    """Écriture atomique (fichier temporaire puis replace, avec relances si OneDrive le tient)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    for i in range(5):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if i == 4:
                raise
            time.sleep(0.5 * (i + 1))


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_meta(target: Path) -> dict:
    return _read_json(target / "meta.json")


def find_audio(target: Path) -> Path | None:
    for name in AUDIO_NAMES:
        p = target / name
        try:
            if p.is_file() and p.stat().st_size > 0:
                return p
        except OSError:
            continue
    return None


def copy_atomic(src: Path, dst: Path) -> None:
    """Copie `src` vers `dst` sans jamais laisser de fichier tronqué sous le nom final (un crash
    en cours de copie laisserait sinon un transcript incomplet, pris pour livré par les deux PC)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_name(dst.name + ".part")
    shutil.copy2(src, part)
    for i in range(5):
        try:
            os.replace(part, dst)
            return
        except PermissionError:  # OneDrive tient le fichier un instant
            if i == 4:
                raise
            time.sleep(0.5 * (i + 1))


def _move(src: Path, dst: Path) -> None:
    """Déplace `src` vers `dst` sans jamais laisser de fichier partiel sous le nom final."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src, dst)
        return
    except OSError:
        pass  # autre volume : copie vers un nom temporaire voisin, puis renommage
    part = dst.with_name(dst.name + ".part")
    shutil.copy2(src, part)
    os.replace(part, dst)
    src.unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
#  Verrous                                                                    #
# --------------------------------------------------------------------------- #
# cible -> (dernier battement monotonic, début de la prise en charge)
_CLAIMED: dict[str, tuple[float, float]] = {}
# claim / heartbeat / release sont appelés par le thread principal du worker, par ses threads de
# résumé et par le thread de battement : sans verrou, un battement tardif recréerait un verrou
# qu'un release vient de rendre
_MUTEX = threading.RLock()


def _lock_path(target: Path, pc: str | None = None) -> Path:
    return target / HIDDEN_DIR / f"verrou-{pc or pc_name()}.json"


def _write_lock(target: Path, started: float) -> None:
    write_json(
        _lock_path(target),
        {"pc": pc_name(), "pid": os.getpid(), "started_at": started, "heartbeat": time.time()},
    )
    _CLAIMED[str(target)] = (time.monotonic(), started)


def claim(target: Path) -> None:
    """Pose (ou renouvelle) le verrou de ce PC sur le cours."""
    with _MUTEX:
        try:
            started = _CLAIMED.get(str(target), (0.0, time.time()))[1]
            _write_lock(target, started)
        except OSError:
            log.warning("Verrou impossible sur %s", target, exc_info=True)


def heartbeat(target: Path) -> None:
    """Rafraîchit le verrou s'il est à nous et vieux de plus de HEARTBEAT_S (appel peu coûteux)."""
    with _MUTEX:
        cur = _CLAIMED.get(str(target))
        if cur is None or time.monotonic() - cur[0] < HEARTBEAT_S:
            return
        claim(target)


def heartbeat_all() -> None:
    with _MUTEX:
        for t in list(_CLAIMED):
            heartbeat(Path(t))


def start_heartbeat_thread(period_s: float = 10.0) -> threading.Event:
    """Rafraîchit en tâche de fond les verrous tenus par ce processus.

    Sans lui, le verrou n'est rafraîchi qu'à chaque segment transcrit : un premier chargement du
    modèle (téléchargement) ou un long silence avant le premier segment le laisserait vieillir
    au-delà de LOCK_STALE_S, et l'autre PC reprendrait le cours. Renvoie l'événement à
    déclencher (`.set()`) pour arrêter le thread."""
    stop = threading.Event()

    def _loop() -> None:
        while not stop.wait(period_s):
            try:
                heartbeat_all()
            except Exception:  # noqa: BLE001
                log.debug("Battement des verrous", exc_info=True)

    threading.Thread(target=_loop, name="amphi-relay-heartbeat", daemon=True).start()
    return stop


def release(target: Path) -> None:
    """Rend le verrou : l'autre PC peut prendre le cours."""
    with _MUTEX:
        _CLAIMED.pop(str(target), None)
        try:
            _lock_path(target).unlink(missing_ok=True)
        except OSError:
            log.debug("Verrou non retiré sur %s", target, exc_info=True)


def release_all() -> None:
    with _MUTEX:
        for t in list(_CLAIMED):
            release(Path(t))


def foreign_claim(target: Path, *, now: float | None = None) -> str | None:
    """Nom d'un autre PC dont le verrou est vivant, sinon None."""
    now = time.time() if now is None else now
    d = target / HIDDEN_DIR
    try:
        locks = list(d.glob("verrou-*.json"))
    except OSError:
        return None
    me = pc_name()
    for p in locks:
        data = _read_json(p)
        pc = str(data.get("pc") or p.stem[len("verrou-"):])
        if pc == me:
            continue
        try:
            age = now - float(data.get("heartbeat") or 0.0)
        except (TypeError, ValueError):
            continue
        if -300.0 < age < LOCK_STALE_S:  # un battement très en avance (horloge fausse) est suspect
            return pc
    return None


# --------------------------------------------------------------------------- #
#  Dépôt                                                                      #
# --------------------------------------------------------------------------- #
@contextmanager
def _deposit_lock(work: Path):
    """Un seul dépôt à la fois par enregistrement (l'UI et le worker peuvent se croiser)."""
    path = work / ".deposit.lock"
    deadline = time.monotonic() + 900.0
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break
        except FileExistsError:
            try:
                stale = time.time() - path.stat().st_mtime > 900.0
            except OSError:
                stale = False
            if stale:
                path.unlink(missing_ok=True)
                continue
            if time.monotonic() > deadline:
                raise TimeoutError("dépôt déjà en cours") from None
            time.sleep(0.5)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def deposit(target: Path, capture_wav: Path, meta: RecordingMeta, fmt: str) -> Path | None:
    """Dépose l'audio de l'enregistrement et son `meta.json` dans le dossier du cours.

    Idempotent : si l'audio est déjà là (et complet), ne refait rien. L'audio est encodé dans le
    staging puis renommé d'un coup dans le dossier du cours : OneDrive ne voit jamais de fichier
    partiel sous le nom final, et `meta.json` n'arrive qu'après l'audio."""
    def _already() -> Path | None:
        existing = find_audio(target)
        if existing is None:
            return None
        m = read_meta(target)
        try:
            complete = m.get("deposited_at") and int(m.get("audio_bytes", -1)) == existing.stat().st_size
        except (OSError, TypeError, ValueError):
            complete = False
        return existing if (complete or (target / "transcript.md").exists()) else None

    if (done := _already()) is not None:
        return done
    with _deposit_lock(capture_wav.parent):
        if (done := _already()) is not None:
            return done
        fmt = "flac" if fmt in ("", "none") else fmt  # l'autre PC a besoin de l'audio
        tmpdir = capture_wav.parent / "deposit"
        shutil.rmtree(tmpdir, ignore_errors=True)
        src = encode.archive_audio(capture_wav, tmpdir, fmt)
        if src is None:
            return None
        target.mkdir(parents=True, exist_ok=True)
        dst = target / src.name
        _move(src, dst)
        shutil.rmtree(tmpdir, ignore_errors=True)
        if read_meta(target).get("etat") != ETAT_TRANSCRIT:  # transcript déjà livré : on ne recule pas
            data = asdict(meta)
            data.update(
                etat=ETAT_A_TRANSCRIRE,
                deposited_by=pc_name(),
                deposited_at=time.time(),
                audio=dst.name,
                audio_bytes=dst.stat().st_size,
            )
            write_json(target / "meta.json", data)
        log.info("Cours déposé sur OneDrive : %s", target)
        return dst


def stamp_finished(payload: dict, previous: dict) -> dict:
    """Ajoute à `payload` (meta.json final) les champs du relais : on garde ceux du dépôt et on
    signe le transcript (qui l'a fini, quand)."""
    for key in ("deposited_by", "deposited_at", "audio", "audio_bytes"):
        if key in previous and key not in payload:
            payload[key] = previous[key]
    if not payload.get("capture") and previous.get("capture"):  # source de la capture
        payload["capture"] = previous["capture"]
    payload["etat"] = ETAT_TRANSCRIT
    payload["finished_by"] = pc_name()
    payload["finished_at"] = time.time()
    return payload


# --------------------------------------------------------------------------- #
#  Premier fini gagne                                                         #
# --------------------------------------------------------------------------- #
def finished_elsewhere(target: Path) -> str | None:
    """Nom du PC qui a livré le transcript de ce cours, si ce n'est pas nous."""
    me = pc_name()
    try:
        has_transcript = (target / "transcript.md").is_file()
        copies = _conflict_copies(target) if target.is_dir() else {}
    except OSError:
        return None
    if has_transcript:
        by = str(read_meta(target).get("finished_by") or "")
        if by and by == me:
            return None
        return by or "un autre PC"
    for suffix in copies:
        if suffix != me:
            return suffix
    return None


def _conflict_copies(target: Path) -> dict[str, dict[str, Path]]:
    """Copies de conflit OneDrive (`transcript-<PC>.md`, `meta-<PC>.json`, `resume-<PC>.md`),
    regroupées par PC."""
    out: dict[str, dict[str, Path]] = {}
    for kind, stem, ext in _KINDS:
        rx = re.compile(rf"^{re.escape(stem)}-(.+){re.escape(ext)}$")
        for p in target.glob(f"{stem}-*{ext}"):
            m = rx.match(p.name)
            if m:
                out.setdefault(m.group(1), {})[kind] = p
    return out


def _finished_at(meta: dict, files: list[Path]) -> float:
    try:
        return float(meta["finished_at"])
    except (KeyError, TypeError, ValueError):
        pass
    mt = []
    for f in files:
        try:
            mt.append(f.stat().st_mtime)
        except OSError:
            pass
    return min(mt) if mt else float("inf")


def resolve_conflicts(target: Path, *, now: float | None = None) -> bool:
    """Garde le jeu de fichiers (transcript, meta, résumé) du premier fini, supprime l'autre.

    Renvoie True si un conflit a été traité. Seul le PC gagnant tranche, sauf si le conflit
    dure depuis plus d'une heure (le gagnant n'est alors peut-être plus jamais en ligne)."""
    now = time.time() if now is None else now
    copies = _conflict_copies(target)
    if not copies:
        return False

    originals = {kind: target / f"{stem}{ext}" for kind, stem, ext in _KINDS}
    present = {k: p for k, p in originals.items() if p.is_file()}
    candidates: list[tuple[float, str, dict[str, Path], bool]] = []
    if present:
        meta = _read_json(originals["meta"])
        candidates.append(
            (_finished_at(meta, list(present.values())), str(meta.get("finished_by") or "?"), present, True)
        )
    for suffix, files in copies.items():
        meta = _read_json(files["meta"]) if "meta" in files else {}
        candidates.append(
            (_finished_at(meta, list(files.values())), str(meta.get("finished_by") or suffix), files, False)
        )

    winner = min(candidates, key=lambda c: (c[0], c[1]))
    newest = 0.0
    for files in copies.values():
        for p in files.values():
            try:
                newest = max(newest, p.stat().st_mtime)
            except OSError:
                pass
    if winner[1] != pc_name() and now - newest < CONFLICT_GRACE_S:
        return False

    try:
        if not winner[3]:  # une copie a gagné : elle prend la place des fichiers d'origine
            for kind, orig in originals.items():
                src = winner[2].get(kind)
                if src is not None:
                    os.replace(src, orig)
                else:
                    orig.unlink(missing_ok=True)
        for files in copies.values():  # tout ce qui reste est le travail du perdant
            for p in files.values():
                p.unlink(missing_ok=True)
    except OSError:
        log.warning("Conflit OneDrive non résolu sur %s", target, exc_info=True)
        return False
    log.info("Conflit OneDrive sur %s : transcript de %s conservé", target.name, winner[1])
    return True


def cleanup_index_copies(subject_dir: Path, recordings_subdir: str) -> int:
    """Supprime les copies de conflit de l'index des thèmes (le PC gagnant le réécrira)."""
    n = 0
    for folder, pattern in (
        (subject_dir, "INDEX-*.md"),
        (subject_dir / recordings_subdir, "index_themes-*.json"),
    ):
        try:
            for p in folder.glob(pattern):
                p.unlink(missing_ok=True)
                n += 1
        except OSError:
            pass
    if n:
        log.warning("%d copie(s) de conflit de l'index supprimée(s) dans %s", n, subject_dir.name)
    return n


# --------------------------------------------------------------------------- #
#  Détection des cours à transcrire                                           #
# --------------------------------------------------------------------------- #
@dataclass
class Pending:
    target: Path
    audio: Path
    meta: RecordingMeta
    holder: str | None = None  # autre PC qui le transcrit en ce moment (verrou vivant)


_SIZES: dict[str, tuple[int, float]] = {}  # audio -> (taille, vu stable depuis) pour un dossier sans meta
_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(.*)$")


def _meta_for(folder: Path, raw: dict, niveau: str, matiere: str, langue: str) -> RecordingMeta:
    data = dict(raw) if raw.get("titre") else {}
    m = _NAME_RE.match(folder.name)
    data.setdefault("titre", (m.group(2) if m else folder.name).strip() or folder.name)
    data.setdefault("date", m.group(1) if m else time.strftime("%Y-%m-%d"))
    data.setdefault("langue", langue)
    data["matiere"], data["niveau"] = matiere, niveau  # le dossier fait foi
    return RecordingMeta.from_dict(data)


def _candidate(
    folder: Path, niveau: str, matiere: str, langue: Callable[[str], str], now: float
) -> Pending | None:
    if (folder / "transcript.md").exists() or _conflict_copies(folder):
        return None
    audio = find_audio(folder)
    if audio is None:
        return None
    raw = read_meta(folder)
    if raw.get("etat") == ETAT_TRANSCRIT:
        return None
    try:
        size, mtime = audio.stat().st_size, audio.stat().st_mtime
    except OSError:
        return None

    key = str(audio)
    prev = _SIZES.get(key)
    _SIZES[key] = (size, prev[1] if prev and prev[0] == size else now)
    if "audio_bytes" in raw:
        try:
            if int(raw["audio_bytes"]) != size:
                return None  # audio pas encore entièrement arrivé
        except (TypeError, ValueError):
            return None
    elif prev is None or prev[0] != size:
        return None  # sans meta : il faut le voir stable sur deux passages

    try:
        deposited = float(raw.get("deposited_at") or mtime)
    except (TypeError, ValueError):
        deposited = mtime
    if now - deposited < SETTLE_S:
        return None  # laisse au déposant le temps de poser son verrou
    return Pending(
        folder, audio, _meta_for(folder, raw, niveau, matiere, langue(matiere)),
        holder=foreign_claim(folder, now=now),
    )


def pending_courses(
    courses_root: Path,
    niveau: str,
    recordings_subdir: str,
    known_targets: set[str],
    langue: Callable[[str], str],
    *,
    now: float | None = None,
) -> list[Pending]:
    """Cours du niveau déposés sur OneDrive, à transcrire, que ce PC ne connaît pas encore (y
    compris ceux qu'un autre PC transcrit déjà : `holder`, à afficher comme verrouillés).
    Résout au passage les conflits de copies et nettoie les copies d'index."""
    now = time.time() if now is None else now
    out: list[Pending] = []
    if not niveau:
        return out
    for matiere in scan.discover_subjects(courses_root, niveau):
        rec_root = courses_root / niveau / matiere / recordings_subdir
        if not rec_root.is_dir():
            continue
        try:
            cleanup_index_copies(rec_root.parent, recordings_subdir)
            folders = sorted(rec_root.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for folder in folders:
            if not folder.is_dir() or folder.name.startswith("."):
                continue
            try:
                resolve_conflicts(folder, now=now)
                if norm(folder) in known_targets:
                    continue
                cand = _candidate(folder, niveau, matiere, langue, now)
            except OSError:
                log.debug("Cours illisible : %s", folder, exc_info=True)
                continue
            if cand is not None:
                out.append(cand)
    return out


def adopt(store, p: Pending, engine: dict) -> int:
    """Ajoute à la file locale un cours déposé par l'autre PC. Le dossier de travail ne contient
    qu'une marque qui pointe vers l'audio sur OneDrive (rien n'est copié ni décodé d'avance)."""
    ensure_dirs()
    # `relay_*` (et non `rec_*`) : le balayage des captures orphelines ne le touche jamais.
    # Le dossier est complet avant d'être inscrit en base : le worker ne le voit pas à moitié prêt.
    work = STAGING_DIR / f"relay_{uuid.uuid4().hex[:8]}"
    work.mkdir(parents=True, exist_ok=True)
    (work / RETRANSCRIBE_MARK).write_text(
        json.dumps({"audio": str(p.audio), "mode": MODE_RELAY}, ensure_ascii=False),
        encoding="utf-8",
    )
    # verrouillé par l'autre PC : affiché, mais en attente (le worker n'y touche pas)
    rec_id = store.add(
        p.meta, staging_dir=work, target_dir=p.target, engine=engine,
        status=Status.PAUSED_USER if p.holder else Status.QUEUED,
    )
    store.update(
        rec_id, audio_path=str(p.audio),
        stage=f"{STAGE_HELD}{p.holder}" if p.holder else "pris en charge depuis OneDrive",
    )
    log.info("Cours pris en charge depuis OneDrive (%d) : %s", rec_id, p.target)
    return rec_id


def mark_superseded(store, rec, by: str) -> bool:
    """Passe la ligne à « terminé par <PC> » : l'autre PC a livré le transcript avant nous.

    Renvoie True si le dossier de travail local peut être supprimé sans perdre l'audio
    (l'audio est sur OneDrive, ou le cours vient de là)."""
    fields: dict = {"status": Status.DONE, "stage": f"terminé par {by}", "progress": 1.0, "error": ""}
    audio = None
    if rec.target_dir:
        target = Path(rec.target_dir)
        audio = find_audio(target)
        for key, name in (("transcript_path", "transcript.md"), ("resume_path", "resume.md")):
            if (target / name).is_file():
                fields[key] = str(target / name)
        if audio:
            fields["audio_path"] = str(audio)
    store.update(rec.id, **fields)
    work = Path(rec.staging_dir) if rec.staging_dir else None
    return audio is not None or job_mode(work)[1] is not None


_LIVE = (Status.QUEUED, Status.TRANSCRIBING, Status.PAUSED_NO_AC, Status.PAUSED_USER)
_WAITING = (Status.QUEUED, Status.PAUSED_NO_AC, Status.PAUSED_USER)


def sync_tick(store, cfg) -> bool:
    """Un passage du relais (toutes les 30 s, hors thread UI, avec sa propre connexion).

    1. dépose sur OneDrive les enregistrements locaux qui n'y sont pas encore ;
    2. prend en charge les cours déposés par l'autre PC ;
    3. met à jour les lignes en attente : « pris par <PC> » / « terminé par <PC> » ;
    4. importe dans l'historique les cours finis par l'autre PC.

    Renvoie True si la file locale a changé."""
    from .importer import import_existing

    changed = False
    root = cfg.courses_root_path()

    for rec in store.all(limit=300):
        if rec.status not in _LIVE or not rec.target_dir or not rec.staging_dir:
            continue
        work = Path(rec.staging_dir)
        capture = work / "capture.wav"
        if job_mode(work)[1] is None and capture.is_file() and find_audio(Path(rec.target_dir)) is None:
            try:
                deposit(Path(rec.target_dir), capture, rec.meta(), cfg.keep_audio_format)
            except Exception:  # noqa: BLE001
                log.exception("Dépôt sur OneDrive impossible (%s)", rec.target_dir)

    engine = {
        "model": cfg.engine.model,
        "compute_type": cfg.engine.compute_type,
        "cpu_threads": cfg.engine.cpu_threads,
    }
    try:
        known = {norm(t) for t in store.target_dirs()}
        for p in pending_courses(
            root, cfg.niveau, cfg.recordings_subdir, known,
            lambda m: store.last_langue(m) or cfg.default_langue,
        ):
            adopt(store, p, engine)
            changed = True
    except Exception:  # noqa: BLE001
        log.exception("Recherche des cours déposés sur OneDrive")

    for rec in store.all(limit=300):
        if rec.status not in _WAITING or not rec.target_dir:
            continue
        work = Path(rec.staging_dir) if rec.staging_dir else None
        if job_mode(work)[0] == MODE_RETRANSCRIBE:
            continue
        target = Path(rec.target_dir)
        by = finished_elsewhere(target)
        if by:
            if mark_superseded(store, rec, by) and work is not None:
                shutil.rmtree(work, ignore_errors=True)
                if not work.exists():
                    store.update(rec.id, staging_dir="")
            changed = True
            continue
        holder = foreign_claim(target)
        held = rec.status == Status.PAUSED_USER and rec.stage.startswith(STAGE_HELD)
        if (
            holder
            and job_mode(work)[0] == MODE_RELAY
            and rec.status in (Status.QUEUED, Status.PAUSED_NO_AC)
            and rec.checkpoint_s <= 0
            and rec.stage != STAGE_FORCED
        ):
            # repris d'OneDrive, pas commencé ici, et l'autre PC le transcrit : la ligne reste
            # affichée mais en attente
            store.update(rec.id, status=Status.PAUSED_USER, stage=f"{STAGE_HELD}{holder}")
            changed = True
        elif held:
            if holder and rec.stage != f"{STAGE_HELD}{holder}":
                store.update(rec.id, stage=f"{STAGE_HELD}{holder}")
                changed = True
            elif not holder:  # verrou rendu (pause, batterie, fermeture) ou périmé : on prend le relais
                store.update(rec.id, status=Status.QUEUED, stage="")
                changed = True
        elif holder and rec.stage != f"pris par {holder}":
            store.update(rec.id, stage=f"pris par {holder}")
            changed = True
        elif not holder and rec.stage.startswith("pris par "):
            store.update(rec.id, stage="")
            changed = True

    try:
        if cfg.niveau and import_existing(store, root, cfg.niveau, cfg.recordings_subdir).imported:
            changed = True
    except Exception:  # noqa: BLE001
        log.exception("Import de l'historique depuis OneDrive")
    return changed


def job_mode(work: Path | None) -> tuple[str, Path | None]:
    """(mode, audio d'archive) d'un dossier de travail du worker."""
    if work is None:
        return MODE_LOCAL, None
    data = _read_json(work / RETRANSCRIBE_MARK)
    audio = data.get("audio")
    if not audio:
        return MODE_LOCAL, None
    return (MODE_RELAY if data.get("mode") == MODE_RELAY else MODE_RETRANSCRIBE), Path(audio)
