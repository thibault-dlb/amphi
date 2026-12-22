"""Worker de transcription — processus autonome, découplé de l'UI.

Lancé par l'app (`python -m amphi.transcribe.worker`) quand la file n'est pas vide.
Tourne en priorité basse, ne transcrit que sur secteur (si cfg.ac_only), écrit un
checkpoint après chaque segment (`segments.jsonl`) et reprend là où il s'était arrêté.
Sort de lui-même après quelques minutes d'inactivité ; l'app le relance au besoin.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import logging
from collections.abc import Callable
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

import psutil

from ..audio import encode
from ..config import Config
from ..library import relay
from ..library.store import Recording, Store
from ..logging_setup import setup
from ..models import RecordingMeta, Status
from ..paths import FORCE_BATTERY_FLAG, RECORDING_FLAG, WORKER_LOCK, WORKER_STOP_FLAG
from ..power import on_ac_power
from . import summarize as summ
from . import themes
from .engine import GpuError, Segment, TranscriptionInterrupted, WhisperEngine
from .markdown import build_transcript_md

log = logging.getLogger(__name__)

IDLE_EXIT_S = 180.0
BATTERY_POLL_S = 20.0
SUMMARY_THREADS = 64  # pas de limite pratique : un thread par cours en attente de résumé

# Le dossier de travail peut contenir RETRANSCRIBE_MARK, {"audio": "<archive audio du cours>"} :
# le worker lit alors cet audio au lieu de capture.wav et ne le réécrit jamais. Deux cas
# (library/relay.job_mode) :
#  - retranscription demandée à la main : remplace transcript.md, resume.md et l'entrée de l'index ;
#  - cours déposé par l'autre PC (mode « relay ») : première transcription, avec verrou OneDrive.


def _retranscribe_source(work: Path | None) -> Path | None:
    """Audio d'archive à lire à la place de capture.wav (retranscription ou cours repris de
    l'autre PC), sinon None (enregistrement normal)."""
    return relay.job_mode(work)[1]


class Superseded(TranscriptionInterrupted):
    """L'autre PC a livré le transcript avant nous : on abandonne notre travail."""

    def __init__(self, by: str) -> None:
        super().__init__(by)
        self.by = by


class TakenElsewhere(Exception):
    """Cours repris de OneDrive, mais un autre PC l'a verrouillé entre-temps : on le lui laisse."""

    def __init__(self, by: str) -> None:
        super().__init__(by)
        self.by = by


# --------------------------------------------------------------------------- #
#  Verrou d'instance                                                          #
# --------------------------------------------------------------------------- #
def _acquire_lock() -> bool:
    """Un seul worker à la fois. Création atomique (O_EXCL) pour éviter la course
    entre deux workers lancés dans la même fenêtre de 15 s par l'app."""
    me = str(os.getpid()).encode()
    for _ in range(2):
        try:
            fd = os.open(WORKER_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, me)
            os.close(fd)
            return True
        except FileExistsError:
            try:
                pid = int(WORKER_LOCK.read_text().strip() or "-1")
            except (ValueError, OSError):
                pid = -1
            if pid == os.getpid():
                return True
            if pid > 0 and psutil.pid_exists(pid):
                return False
            # verrou périmé (process mort) : on le retire et on retente
            try:
                WORKER_LOCK.unlink()
            except OSError:
                return False
        except OSError:
            return False
    return False


def _touch_lock() -> None:
    try:
        os.utime(WORKER_LOCK, None)
    except OSError:
        pass


def _release_lock() -> None:
    try:
        if WORKER_LOCK.exists() and WORKER_LOCK.read_text().strip() == str(os.getpid()):
            WORKER_LOCK.unlink()
    except OSError:
        pass


def _lower_priority() -> None:
    try:
        p = psutil.Process()
        p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        try:
            p.ionice(psutil.IOPRIO_LOW)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        log.debug("Impossible d'abaisser la priorité", exc_info=True)


# --------------------------------------------------------------------------- #
#  Checkpoint JSONL                                                           #
# --------------------------------------------------------------------------- #
def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            break  # ligne tronquée (crash) : on s'arrête là, le reste sera refait
    return out


def _append_jsonl(path: Path, obj: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


# --------------------------------------------------------------------------- #
#  Étapes                                                                     #
# --------------------------------------------------------------------------- #
def _make_engine(cfg: Config) -> WhisperEngine:
    e = cfg.engine
    return WhisperEngine(
        model_name=e.model,
        compute_type=e.compute_type,
        cpu_threads=e.cpu_threads,
        beam_size=e.beam_size,
        vad_filter=e.vad_filter,
        device=e.device,
        gpu_compute_type=e.gpu_compute_type,
        gpu_index=e.gpu_index,
    )


def _on_battery_blocked(cfg: Config) -> bool:
    """Sur batterie sans dérogation explicite de l'utilisateur (drapeau .force_battery)."""
    return cfg.ac_only and not on_ac_power() and not FORCE_BATTERY_FLAG.exists()


def _recording_blocks(cfg: Config) -> bool:
    return RECORDING_FLAG.exists() and not cfg.transcribe_while_recording


def _should_stand_down(cfg: Config) -> bool:
    """Le worker doit s'effacer : arrêt demandé, sur batterie, ou (selon réglage)
    enregistrement en cours — la transcription vole du CPU à la capture audio."""
    if WORKER_STOP_FLAG.exists() or _recording_blocks(cfg):
        return True
    return _on_battery_blocked(cfg)


def _user_paused(store: Store, job_id: int) -> bool:
    fresh = store.get(job_id)
    return fresh is not None and fresh.status == Status.PAUSED_USER


def _cancel_fn(cfg: Config, store: Store, job_id: int, target: Path | None = None):
    """Interrompt la passe en cours si le worker doit s'effacer (batterie /
    enregistrement / arrêt) ou si l'utilisateur a cliqué « Pause ».

    Avec `target` (relais OneDrive), rafraîchit aussi le verrou et lève `Superseded` dès que
    l'autre PC a livré le transcript (contrôle toutes les 20 s au plus)."""
    last = 0.0

    def _cancel() -> bool:
        nonlocal last
        if _should_stand_down(cfg) or _user_paused(store, job_id):
            return True
        if target is not None and time.monotonic() - last > 20.0:
            last = time.monotonic()
            relay.heartbeat(target)
            by = relay.finished_elsewhere(target)
            if by:
                raise Superseded(by)
        return False

    return _cancel


def _transcribe(
    job: Recording, cfg: Config, store: Store, engine: WhisperEngine, work: Path,
    tick: Callable[[], None] | None = None,
) -> None:
    """Transcrit un job. Si le GPU lâche en cours de route, le moteur est déjà repassé
    sur CPU : on relance une fois, la reprise se fait depuis le checkpoint."""
    try:
        _transcribe_once(job, cfg, store, engine, work, tick)
    except GpuError:
        log.warning("Job %d : GPU en échec, reprise sur CPU depuis le checkpoint", job.id)
        _transcribe_once(job, cfg, store, engine, work, tick)


def _transcribe_once(
    job: Recording, cfg: Config, store: Store, engine: WhisperEngine, work: Path,
    tick: Callable[[], None] | None = None,
) -> None:
    store.set_status(job.id, Status.TRANSCRIBING)
    capture = _retranscribe_source(work) or work / "capture.wav"
    if not capture.exists():
        raise FileNotFoundError(f"audio introuvable : {capture}")

    jsonl = work / "segments.jsonl"
    done = _read_jsonl(jsonl)
    checkpoint = float(done[-1]["end"]) if done else 0.0
    duration = job.duree_s or encode.probe_duration(capture) or 0.0

    src = capture
    resume_from = 0.0
    prompt = cfg.matiere_prompt(job.matiere)
    hotwords = cfg.matiere_vocabulaire(job.matiere, job.niveau)

    # Reprise seulement si le checkpoint est assez loin ET que le trim réussit ;
    # sinon on repart de zéro avec un jsonl vierge (pas de segments en double).
    if checkpoint > 15.0:
        trimmed = work / "resume.wav"
        if encode.trim_from(capture, trimmed, checkpoint):
            src = trimmed
            resume_from = checkpoint
            tail = " ".join(s["text"] for s in done[-3:])[-400:]
            prompt = f"{prompt} {tail}".strip()
            log.info("Reprise du job %d à %s", job.id, RecordingMeta.hhmmss(checkpoint))
        else:
            log.warning("Trim impossible — reprise depuis le début")

    if resume_from == 0.0 and done:
        jsonl.unlink(missing_ok=True)  # on recommence proprement

    # remonte la parole (locuteur lointain / micro peu sensible) avant Whisper —
    # sur un fichier temporaire, l'archive FLAC reste faite à partir de l'original
    if cfg.engine.normalize_speech:
        normed = work / "norm.wav"
        if encode.normalize_speech(src, normed):
            src = normed
            log.info("Parole normalisée pour la transcription (job %d)", job.id)

    seen_end = resume_from
    last_tick = time.monotonic()

    def _on_seg(seg: Segment) -> None:
        nonlocal seen_end, last_tick
        record = {
            "start": round(seg.start + resume_from, 3),
            "end": round(seg.end + resume_from, 3),
            "text": seg.text,
        }
        _append_jsonl(jsonl, record)
        seen_end = record["end"]
        store.restore_transcribing(job.id)
        # la boucle principale est bloquée ici pendant des heures : on y relance
        # les résumés devenus prêts entre-temps (ex. clic sur « Relancer le résumé »)
        if tick is not None and time.monotonic() - last_tick > 10.0:
            last_tick = time.monotonic()
            try:
                tick()
            except Exception:  # noqa: BLE001
                log.exception("Relance des résumés pendant la transcription")
        if duration > 0:
            store.set_progress(
                job.id,
                progress=seen_end / duration,
                stage=(
                    f"transcription {RecordingMeta.hhmmss(seen_end)}"
                    f" / {RecordingMeta.hhmmss(duration)}"
                ),
                checkpoint_s=seen_end,
            )

    seg_iter, _info = engine.transcribe(
        src,
        language=(job.langue or cfg.default_langue or "fr"),
        initial_prompt=prompt,
        hotwords=hotwords,
        on_segment=_on_seg,
        should_cancel=_cancel_fn(
            cfg, store, job.id,
            Path(job.target_dir)
            if job.target_dir and relay.job_mode(work)[0] != relay.MODE_RETRANSCRIBE
            else None,
        ),
    )
    for _ in seg_iter:  # la consommation déclenche _on_seg ; l'interruption remonte
        pass

    segments = [Segment(**d) for d in _read_jsonl(jsonl)]
    meta = job.meta()
    meta.duree_s = duration or seen_end
    engine_desc = engine.describe()
    (work / "transcript.md").write_text(
        build_transcript_md(meta, segments, engine_desc=engine_desc), encoding="utf-8"
    )
    store.set_progress(job.id, progress=1.0, stage="transcript prêt", checkpoint_s=seen_end)
    log.info("Transcription terminée (job %d, %d segments)", job.id, len(segments))


def _finalize(
    job: Recording, cfg: Config, store: Store, work: Path, target: Path,
    engine: WhisperEngine | None = None,
) -> None:
    target.mkdir(parents=True, exist_ok=True)
    mode, source = relay.job_mode(work)  # source None = enregistrement normal
    if mode != relay.MODE_RETRANSCRIBE:
        by = relay.finished_elsewhere(target)  # dernier contrôle avant d'écrire : premier fini gagne
        if by:
            raise Superseded(by)
    if source is None:
        # dépose l'audio sur OneDrive s'il n'y est pas déjà (l'interface s'en charge en général)
        audio_path = relay.deposit(target, work / "capture.wav", job.meta(), cfg.keep_audio_format)
    else:
        audio_path = source  # l'archive audio n'est jamais réécrite

    transcript_target = target / "transcript.md"

    from .. import __version__

    meta = job.meta()
    meta.duree_s = (
        job.duree_s or encode.probe_duration(source or work / "capture.wav") or meta.duree_s
    )
    meta.app_version = __version__
    payload = asdict(meta)
    job_hotwords = cfg.matiere_vocabulaire(job.matiere, job.niveau)
    payload["engine"] = {
        "model": cfg.engine.model,
        # périphérique réellement utilisé (le moteur peut être retombé sur CPU)
        "device": (engine.active_device if engine and engine.active_device else cfg.engine.device),
        "compute_type": (
            engine.active_compute_type
            if engine and engine.active_compute_type
            else cfg.engine.compute_type
        ),
        "cpu_threads": cfg.engine.cpu_threads,
        "beam_size": cfg.engine.beam_size,
        "hotwords": job_hotwords,
        # cf. WhisperEngine.transcribe : désactivé dès qu'un hotwords est fourni,
        # pour laisser la place au vocabulaire plutôt qu'au texte précédent.
        "condition_on_previous_text": not bool(job_hotwords),
    }
    payload["finalized_at"] = time.time()
    if mode == relay.MODE_RETRANSCRIBE:
        payload["retranscribed_at"] = payload["finalized_at"]
    relay.stamp_finished(payload, relay.read_meta(target))  # qui a fini, quand
    # meta.json AVANT transcript.md : dès que le transcript existe, on sait déjà qui l'a signé
    relay.write_json(target / "meta.json", payload)
    relay.copy_atomic(work / "transcript.md", transcript_target)
    if mode == relay.MODE_RETRANSCRIBE:
        # l'ancien résumé décrit l'ancien transcript : il est remplacé (l'IA le refait,
        # puis l'index — merge_course écarte les anciens passages de ce cours)
        (target / "resume.md").unlink(missing_ok=True)
        store.set_ai_author(job.id, "resume", "")
        store.set_ai_author(job.id, "index", "")

    store.update(
        job.id,
        target_dir=str(target),
        audio_path=str(audio_path) if audio_path else "",
        transcript_path=str(transcript_target),
        status=Status.TRANSCRIBED,
    )
    log.info("Livré : %s", target)


def _stage_fn(store: Store, job_id: int):
    """Détail d'une requête IA (moteur, essai, attente) → champ `stage` affiché dans la file."""
    last = ""

    def _set(text: str) -> None:
        nonlocal last
        if text != last:  # même texte : on garde updated_at, base du temps écoulé affiché
            last = text
            store.update(job_id, stage=text)

    return _set


def _maybe_summarize(job: Recording, cfg: Config, store: Store, target: Path) -> None:
    resume_md = target / "resume.md"
    if resume_md.exists():  # déjà fait (reprise, relance de l'index) : on passe à l'index
        store.update(job.id, resume_path=str(resume_md))
        if not job.ai_authors.get("resume"):
            try:
                author = summ.author_of(resume_md.read_text(encoding="utf-8"))
            except OSError:
                author = ""
            if author:
                store.set_ai_author(job.id, "resume", author)
        _maybe_index(job, cfg, store, target)
        return

    if not (summ.ai_ready(cfg.gemini) and cfg.gemini.auto_after_transcription):
        store.update(job.id, status=Status.DONE, stage="terminé")
        return

    transcript_text = (target / "transcript.md").read_text(encoding="utf-8")
    # rien de transcrit (silence, test, amphi inaudible) -> inutile d'appeler l'IA
    if not summ.has_speech(transcript_text):
        store.update(job.id, status=Status.DONE, stage="terminé (rien à résumer)")
        return

    if _on_battery_blocked(cfg):
        raise TranscriptionInterrupted  # on attend le secteur pour le résumé aussi

    store.set_status(job.id, Status.SUMMARIZING)
    store.set_progress(job.id, progress=1.0, stage="préparation de la requête…")
    try:
        content, author = summ.summarize(
            transcript_text, job.meta(), cfg.gemini, status=_stage_fn(store, job.id)
        )
    except summ.SummarySkipped as exc:
        log.info("Résumé non disponible (%s) — transcript livré seul", exc)
        store.update(job.id, status=Status.DONE, stage="terminé (sans résumé)")
        return
    except summ.SummaryError as exc:
        log.warning("Résumé en échec (job %d) : %s", job.id, exc)
        store.set_status(job.id, Status.SUMMARY_FAILED, error=str(exc)[:500])
        return
    resume_md.write_text(content, encoding="utf-8")
    store.update(job.id, resume_path=str(resume_md))
    store.set_ai_author(job.id, "resume", author)
    log.info("Résumé écrit par %s : %s", author, resume_md)
    _maybe_index(job, cfg, store, target)


def _maybe_index(job: Recording, cfg: Config, store: Store, target: Path) -> None:
    """2ᵉ requête IA, après le résumé : met à jour l'index des thèmes de la matière."""
    transcript = target / "transcript.md"
    g = cfg.gemini
    if not (summ.ai_ready(g) and g.auto_after_transcription and g.index_themes):
        store.update(job.id, status=Status.DONE, stage="terminé")
        return
    if themes.is_indexed(transcript):
        store.update(job.id, status=Status.DONE, stage="terminé")
        return

    if _on_battery_blocked(cfg):
        raise TranscriptionInterrupted  # comme le résumé : on attend le secteur

    store.set_status(job.id, Status.INDEXING)
    store.set_progress(job.id, progress=1.0, stage="lecture de l'index de la matière…")
    try:
        count, author = themes.index_course(
            transcript, job.meta(), g, status=_stage_fn(store, job.id)
        )
    except summ.SummarySkipped as exc:
        log.info("Index des thèmes non mis à jour (%s)", exc)
        store.update(job.id, status=Status.DONE, stage="terminé (sans index)")
        return
    except summ.SummaryError as exc:
        log.warning("Index des thèmes en échec (job %d) : %s", job.id, exc)
        store.set_status(job.id, Status.INDEX_FAILED, error=str(exc)[:500])
        return
    store.set_ai_author(job.id, "index", author)
    store.update(job.id, status=Status.DONE, stage="terminé")
    log.info("Index des thèmes à jour par %s (job %d, %d thème(s))", author, job.id, count)


def _remove_tree(path: Path, attempts: int = 6) -> bool:
    """rmtree tolérant aux verrous de fichiers transitoires (ffmpeg/PyAV qui relâchent)."""
    for i in range(attempts):
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if i == attempts - 1:
                log.warning("Nettoyage de %s impossible (verrou) — réessai plus tard", path)
                return False
            time.sleep(1.0 + i)
    return False


def _cleanup(store: Store, job_id: int, work: Path | None) -> None:
    if work and work.exists() and not _remove_tree(work):
        return  # on garde staging_dir en base : balayé au prochain démarrage du worker
    store.update(job_id, staging_dir="")


def _sweep_done_staging(store: Store) -> None:
    """Au démarrage : supprime les dossiers de staging des enregistrements terminés
    dont le nettoyage a échoué la fois précédente (verrou transitoire)."""
    for rec in store.all(limit=500):
        if rec.status == Status.DONE and rec.staging_dir:
            d = Path(rec.staging_dir)
            if not d.exists() or _remove_tree(d):
                store.update(rec.id, staging_dir="")


# Étapes servies par la boucle principale (CPU : faster-whisper) vs. par le pool
# de résumés (I/O : Claude ou Gemini, résumé puis index des thèmes) — voir run().
_TRANSCRIPTION_WORK = {Status.TRANSCRIBING, Status.PAUSED_NO_AC, Status.QUEUED}
_SUMMARY_WORK = {Status.TRANSCRIBED, Status.SUMMARIZING, Status.INDEXING}


def _process(
    job: Recording, cfg: Config, store: Store, engine: WhisperEngine,
    tick: Callable[[], None] | None = None,
) -> None:
    """Transcrit puis livre le transcript (statut → TRANSCRIBED). Le résumé IA
    est traité à part, en parallèle (cf. _run_summary)."""
    work = Path(job.staging_dir) if job.staging_dir else None
    if not job.target_dir:
        raise RuntimeError(f"job {job.id} sans dossier cible")
    target = Path(job.target_dir)
    mode = relay.job_mode(work)[0]
    shared = mode != relay.MODE_RETRANSCRIBE  # relais OneDrive (une retranscription est voulue)

    if shared:
        by = relay.finished_elsewhere(target)
        if by:
            raise Superseded(by)  # l'autre PC a déjà livré : rien à faire
        # pas commencé ici : en attente, ou en pause batterie (cours repris sur batterie, puis
        # verrouillé par l'autre PC pendant qu'on attendait le secteur)
        if (
            mode == relay.MODE_RELAY
            and job.status in (Status.QUEUED, Status.PAUSED_NO_AC)
            and job.checkpoint_s <= 0
            and job.stage != relay.STAGE_FORCED  # « Transcrire aussi ici » : on y va malgré le verrou
        ):
            holder = relay.foreign_claim(target)
            if holder:
                raise TakenElsewhere(holder)  # pas commencé ici, l'autre PC s'en occupe

    if work and not (work / "transcript.md").exists():
        if _user_paused(store, job.id):
            raise TranscriptionInterrupted  # pause demandée pile avant le démarrage
        if shared:
            relay.claim(target)  # verrou posé avant le premier segment
        _transcribe(job, cfg, store, engine, work, tick)

    # retranscription : on livre toujours, même si un ancien transcript est déjà dans la cible
    if not shared or not (target / "transcript.md").exists():
        if not work:
            raise FileNotFoundError("staging nettoyé mais transcript absent de la cible")
        _finalize(job, cfg, store, work, target, engine)  # pose le statut TRANSCRIBED
    elif job.status != Status.TRANSCRIBED:
        store.set_status(job.id, Status.TRANSCRIBED)  # reprise après crash post-livraison
    if shared:
        relay.release(target)  # transcript livré : le verrou n'a plus lieu d'être


def _staging_of(job: Recording) -> Path | None:
    return Path(job.staging_dir) if job.staging_dir else None


def _superseded(store: Store, job: Recording, by: str) -> None:
    """Un autre PC a livré le transcript avant nous (premier fini gagne) : on garde le sien,
    on jette notre travail."""
    safe = relay.mark_superseded(store, job, by)
    if job.target_dir:  # PAS release_all : ce thread peut être celui d'un résumé, pendant que le
        relay.release(Path(job.target_dir))  # thread principal transcrit (et verrouille) un autre cours
    # l'audio de notre propre enregistrement n'est jeté que s'il est bien sur OneDrive
    if safe:
        _cleanup(store, job.id, _staging_of(job))
    log.info("Job %d : transcript déjà livré par %s — travail abandonné", job.id, by)


def _drop_taken(store: Store, job: Recording, by: str) -> None:
    """Cours repris de OneDrive que l'autre PC a verrouillé avant qu'on commence : on l'oublie
    (il sera repris plus tard si l'autre PC l'abandonne)."""
    work = _staging_of(job)
    if work is not None:
        _remove_tree(work)
    store.delete(job.id)
    log.info("Job %d laissé à %s (verrou actif)", job.id, by)


def _run_summary(job_id: int, cfg: Config) -> None:
    """Résumé puis index des thèmes d'un job, dans un thread dédié (connexion SQLite propre)."""
    store = Store()
    try:
        job = store.get(job_id)
        if job is None or not job.target_dir:
            return
        if relay.job_mode(_staging_of(job))[0] != relay.MODE_RETRANSCRIBE:
            by = relay.finished_elsewhere(Path(job.target_dir))
            if by:  # le transcript retenu est celui de l'autre PC : c'est lui qui résume
                _superseded(store, job, by)
                return
        try:
            _maybe_summarize(job, cfg, store, Path(job.target_dir))
        except TranscriptionInterrupted:
            store.set_status(job_id, Status.TRANSCRIBED)  # reporté (batterie) — retenté plus tard
            log.info("Résumé du job %d reporté", job_id)
            return
        fresh = store.get(job_id)
        if fresh and fresh.status in (Status.DONE, Status.SUMMARY_FAILED, Status.INDEX_FAILED):
            _cleanup(store, job_id, Path(job.staging_dir) if job.staging_dir else None)
    except Exception as exc:  # noqa: BLE001
        log.exception("Résumé ou index du job %d en échec", job_id)
        try:
            current = store.get(job_id)
            failed = (
                Status.INDEX_FAILED
                if current and current.status == Status.INDEXING
                else Status.SUMMARY_FAILED
            )
            store.set_status(job_id, failed, error=f"{type(exc).__name__}: {exc}"[:500])
        except Exception:  # noqa: BLE001
            pass
    finally:
        store.close()


def _submit_summaries(
    store: Store, cfg: Config, pool: ThreadPoolExecutor, in_flight: dict[int, Future]
) -> None:
    """Envoie au pool tout transcript livré en attente de résumé."""
    if _should_stand_down(cfg):
        return
    for rec in store.active():
        if rec.status in _SUMMARY_WORK and rec.id not in in_flight:
            log.info("Résumé du job %d lancé en parallèle", rec.id)
            in_flight[rec.id] = pool.submit(_run_summary, rec.id, cfg)


def _reap(in_flight: dict[int, Future]) -> None:
    for jid, fut in list(in_flight.items()):
        if fut.done():
            in_flight.pop(jid)
            try:
                fut.result()
            except CancelledError:
                log.info("Résumé du job %d annulé (arrêt du worker) — retenté au prochain lancement", jid)
            except Exception:  # noqa: BLE001
                log.exception("Thread de résumé du job %d terminé sur erreur", jid)


def _fail(store: Store, job: Recording, exc: Exception) -> None:
    current = store.get(job.id)
    stage = current.status if current else job.status
    failed_status = (
        Status.SUMMARY_FAILED if stage == Status.SUMMARIZING else Status.TRANSCRIBE_FAILED
    )
    store.set_status(job.id, failed_status, error=f"{type(exc).__name__}: {exc}"[:500])


# --------------------------------------------------------------------------- #
#  Boucle principale                                                          #
# --------------------------------------------------------------------------- #
def run(idle_exit: float = IDLE_EXIT_S, once: bool = False) -> int:
    setup("worker", console=True)
    if not _acquire_lock():
        log.info("Un worker est déjà actif — sortie.")
        return 0

    _lower_priority()
    log.info("Worker démarré (pid %d).", os.getpid())
    stop_heartbeat = relay.start_heartbeat_thread()
    store = Store()
    _sweep_done_staging(store)
    engine: WhisperEngine | None = None
    idle_since = time.monotonic()

    # Les résumés (claude.exe ou Gemini : attente réseau, peu de CPU) tournent dans des threads
    # à part pour ne pas bloquer la transcription suivante. Autant de cours en parallèle
    # que de transcripts prêts (SUMMARY_THREADS n'est qu'un garde-fou) ; un seul thread par
    # cours (in_flight), qui enchaîne résumé puis index.
    summary_pool = ThreadPoolExecutor(
        max_workers=SUMMARY_THREADS, thread_name_prefix="amphi-summary"
    )
    in_flight: dict[int, Future] = {}

    try:
        while True:
            if WORKER_STOP_FLAG.exists():
                log.info("Arrêt demandé — sortie.")
                break
            _touch_lock()
            _reap(in_flight)

            cfg = Config.load()
            _submit_summaries(store, cfg, summary_pool, in_flight)

            job = store.next_job()
            if job is not None and job.status not in _TRANSCRIPTION_WORK:
                job = None  # les résumés partent dans le pool, pas dans la boucle

            if job is None:
                if in_flight:
                    time.sleep(1.5)  # un résumé tourne encore : on reste en vie et on récolte
                    continue
                if once or time.monotonic() - idle_since > idle_exit:
                    log.info("Plus rien à traiter — sortie.")
                    FORCE_BATTERY_FLAG.unlink(missing_ok=True)  # dérogation batterie consommée
                    break
                time.sleep(4.0)
                continue
            idle_since = time.monotonic()

            if _recording_blocks(cfg):
                if job.status == Status.TRANSCRIBING:
                    store.set_status(job.id, Status.PAUSED_NO_AC)
                log.info("Enregistrement en cours — worker en retrait")
                relay.heartbeat_all()  # pendant une capture, le verrou est gardé
                if once:
                    break
                time.sleep(5.0)
                continue

            if _on_battery_blocked(cfg):
                relay.release_all()  # sur batterie, l'autre PC peut prendre le cours
                if job.status not in (Status.PAUSED_NO_AC,) and job.status in Status.ACTIONABLE:
                    store.set_status(job.id, Status.PAUSED_NO_AC)
                    log.info("Sur batterie — job %d en pause", job.id)
                if once:
                    break
                time.sleep(BATTERY_POLL_S)
                continue

            try:
                if engine is None:
                    engine = _make_engine(cfg)
                _process(
                    job, cfg, store, engine,
                    tick=lambda: (
                        _reap(in_flight),
                        _submit_summaries(store, Config.load(), summary_pool, in_flight),
                    ),
                )
            except Superseded as exc:
                _superseded(store, job, exc.by)
            except TakenElsewhere as exc:
                _drop_taken(store, job, exc.by)
            except TranscriptionInterrupted:
                if WORKER_STOP_FLAG.exists():
                    log.info("Interrompu par l'arrêt — checkpoint conservé.")
                    break  # le verrou est rendu par le « finally »
                if _user_paused(store, job.id):
                    relay.release_all()  # pause manuelle : l'autre PC peut prendre le cours
                    log.info("Job %d mis en pause par l'utilisateur — checkpoint conservé.", job.id)
                    if once:
                        break
                    continue
                if _on_battery_blocked(cfg):
                    relay.release_all()  # (pause pour une capture : le verrou est gardé)
                store.set_status(job.id, Status.PAUSED_NO_AC)
                log.info("Job %d interrompu (batterie/enregistrement) — reprise plus tard", job.id)
                time.sleep(BATTERY_POLL_S)
            except Exception as exc:  # noqa: BLE001
                log.exception("Échec du job %d", job.id)
                relay.release_all()
                _fail(store, job, exc)

            if once:
                break
    finally:
        stop_heartbeat.set()
        relay.release_all()  # d'abord : l'autre PC peut reprendre sans attendre la fin d'un résumé
        # on laisse le résumé en cours se terminer (transcript déjà livré de toute
        # façon) ; ceux encore en file d'attente du pool sont annulés.
        summary_pool.shutdown(wait=True, cancel_futures=True)
        _reap(in_flight)
        store.close()
        _release_lock()
        log.info("Worker terminé.")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="Worker de transcription Amphi")
    ap.add_argument("--idle-exit", type=float, default=IDLE_EXIT_S,
                    help="secondes d'inactivité avant sortie (0 = jamais)")
    ap.add_argument("--once", action="store_true", help="traiter un job puis sortir")
    args = ap.parse_args()

    WORKER_STOP_FLAG.unlink(missing_ok=True)
    idle = args.idle_exit if args.idle_exit > 0 else 10**9
    sys.exit(run(idle_exit=idle, once=args.once))


if __name__ == "__main__":
    main()
