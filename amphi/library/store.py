"""Index SQLite partagé entre l'UI et le worker (processus distincts, mode WAL)."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..models import Marker, RecordingMeta, Status
from ..paths import DB_PATH

_SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL,
    status         TEXT NOT NULL,

    titre          TEXT NOT NULL,
    matiere        TEXT NOT NULL,
    niveau         TEXT NOT NULL,
    date           TEXT NOT NULL,
    langue         TEXT NOT NULL DEFAULT 'fr',
    duree_s        REAL NOT NULL DEFAULT 0,
    sample_rate    INTEGER NOT NULL DEFAULT 16000,
    markers_json   TEXT NOT NULL DEFAULT '[]',

    staging_dir    TEXT,
    target_dir     TEXT,
    audio_path     TEXT,
    transcript_path TEXT,
    resume_path    TEXT,

    progress       REAL NOT NULL DEFAULT 0,
    stage          TEXT NOT NULL DEFAULT '',
    checkpoint_s   REAL NOT NULL DEFAULT 0,
    error          TEXT NOT NULL DEFAULT '',
    engine_json    TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_recordings_status ON recordings(status);
CREATE INDEX IF NOT EXISTS ix_recordings_created ON recordings(created_at);
"""

# Ordre de service du worker : les transcriptions passent avant les résumés
# IA. Un résumé ou un index (TRANSCRIBED / SUMMARIZING / INDEXING) est un appel
# réseau qui ne doit pas retarder la transcription suivante — il attend que la file
# de transcription soit vide.
_JOB_PRIORITY = {
    Status.TRANSCRIBING: 0,   # reprise d'une transcription entamée
    Status.PAUSED_NO_AC: 1,   # transcription en pause (batterie) à reprendre
    Status.QUEUED: 2,         # nouvelle transcription
    Status.SUMMARIZING: 3,    # reprise d'un résumé entamé
    Status.INDEXING: 3,       # reprise d'un index des thèmes entamé
    Status.TRANSCRIBED: 4,    # transcript livré, résumé à faire
}


@dataclass
class Recording:
    id: int
    created_at: float
    updated_at: float
    status: str
    titre: str
    matiere: str
    niveau: str
    date: str
    langue: str
    duree_s: float
    sample_rate: int
    markers_json: str
    staging_dir: str | None
    target_dir: str | None
    audio_path: str | None
    transcript_path: str | None
    resume_path: str | None
    progress: float
    stage: str
    checkpoint_s: float
    error: str
    engine_json: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Recording":
        return cls(**{k: row[k] for k in row.keys()})

    @property
    def markers(self) -> list[Marker]:
        return [Marker(**m) for m in json.loads(self.markers_json or "[]")]

    @property
    def engine(self) -> dict[str, Any]:
        return json.loads(self.engine_json or "{}")

    @property
    def ai_authors(self) -> dict[str, str]:
        """{"resume": auteur, "index": auteur} — qui a produit le résumé et l'index."""
        ia = self.engine.get("ia")
        return ia if isinstance(ia, dict) else {}

    @property
    def status_label(self) -> str:
        return Status.LABELS_FR.get(self.status, self.status)

    def meta(self) -> RecordingMeta:
        return RecordingMeta(
            titre=self.titre,
            matiere=self.matiere,
            niveau=self.niveau,
            date=self.date,
            langue=self.langue,
            duree_s=self.duree_s,
            sample_rate=self.sample_rate,
            markers=self.markers,
            created_at=self.created_at,
            capture=dict(self.engine.get("capture") or {}),
        )


class Store:
    def __init__(self, db_path: Path | None = None) -> None:
        self.path = db_path or DB_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(self.path, timeout=30.0)
        self._con.row_factory = sqlite3.Row
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.execute("PRAGMA busy_timeout=30000")
        self._con.execute("PRAGMA synchronous=NORMAL")
        self._con.executescript(_SCHEMA)
        self._con.commit()

    def close(self) -> None:
        try:
            self._con.close()
        except sqlite3.Error:
            pass

    # -- écriture ---------------------------------------------------------
    def add(
        self,
        meta: RecordingMeta,
        *,
        staging_dir: Path,
        target_dir: Path,
        engine: dict[str, Any],
        status: str = Status.QUEUED,
    ) -> int:
        now = time.time()
        if meta.capture:  # source de la capture : gardée pour meta.json (dépôt, transcript)
            engine = {**engine, "capture": meta.capture}
        markers = json.dumps(
            [{"offset_s": m.offset_s, "label": m.label, "note": m.note} for m in meta.markers],
            ensure_ascii=False,
        )
        cur = self._con.execute(
            """INSERT INTO recordings
               (created_at, updated_at, status, titre, matiere, niveau, date, langue,
                duree_s, sample_rate, markers_json, staging_dir, target_dir, engine_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                now, now, status, meta.titre, meta.matiere, meta.niveau, meta.date,
                meta.langue, meta.duree_s, meta.sample_rate, markers,
                str(staging_dir), str(target_dir), json.dumps(engine, ensure_ascii=False),
            ),
        )
        self._con.commit()
        return int(cur.lastrowid)

    def add_imported(
        self,
        meta: RecordingMeta,
        *,
        target_dir: Path,
        status: str,
        audio_path: Path | None,
        transcript_path: Path | None,
        resume_path: Path | None,
        engine: dict[str, Any],
        created_at: float = 0.0,
        stage: str = "",
    ) -> int:
        """Ligne pour un cours déjà livré (cf. library.importer).

        `staging_dir` est volontairement vide : l'interface le supprime (rmtree) quand on
        retire une ligne, il ne doit jamais désigner un dossier de cours."""
        now = time.time()
        markers = json.dumps(
            [{"offset_s": m.offset_s, "label": m.label, "note": m.note} for m in meta.markers],
            ensure_ascii=False,
        )
        cur = self._con.execute(
            """INSERT INTO recordings
               (created_at, updated_at, status, titre, matiere, niveau, date, langue,
                duree_s, sample_rate, markers_json, staging_dir, target_dir, audio_path,
                transcript_path, resume_path, progress, stage, engine_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                created_at or now, now, status, meta.titre, meta.matiere, meta.niveau,
                meta.date, meta.langue, meta.duree_s, meta.sample_rate, markers, "",
                str(target_dir),
                str(audio_path) if audio_path else "",
                str(transcript_path) if transcript_path else "",
                str(resume_path) if resume_path else "",
                1.0, stage, json.dumps(engine, ensure_ascii=False),
            ),
        )
        self._con.commit()
        return int(cur.lastrowid)

    def target_dirs(self) -> list[str]:
        """Dossiers de livraison déjà connus (pour ne pas importer deux fois)."""
        rows = self._con.execute(
            "SELECT target_dir FROM recordings WHERE target_dir IS NOT NULL AND target_dir != ''"
        ).fetchall()
        return [r[0] for r in rows]

    def update(self, rec_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        self._con.execute(
            f"UPDATE recordings SET {cols} WHERE id=?", (*fields.values(), rec_id)
        )
        self._con.commit()

    def set_ai_author(self, rec_id: int, kind: str, author: str) -> None:
        """Note qui a fait le résumé (kind="resume") ou l'index ("index"). Rangé dans
        engine_json pour ne pas changer le schéma de la base (lue par d'autres versions)."""
        rec = self.get(rec_id)
        if rec is None:
            return
        engine = rec.engine
        ia = engine.get("ia") if isinstance(engine.get("ia"), dict) else {}
        if author:
            ia[kind] = author
        else:
            ia.pop(kind, None)
        engine["ia"] = ia
        self.update(rec_id, engine_json=json.dumps(engine, ensure_ascii=False))

    def set_status(self, rec_id: int, status: str, *, error: str = "") -> None:
        self.update(rec_id, status=status, error=error)

    def restore_transcribing(self, rec_id: int) -> None:
        """Remet TRANSCRIBING si le statut a été repassé à « en attente » pendant que le
        worker transcrit (ex. clic sur Reprendre/Réessayer) ; ne touche pas à une pause."""
        self._con.execute(
            "UPDATE recordings SET status=?, updated_at=? WHERE id=? AND status=?",
            (Status.TRANSCRIBING, time.time(), rec_id, Status.QUEUED),
        )
        self._con.commit()

    def set_progress(
        self, rec_id: int, *, progress: float, stage: str, checkpoint_s: float | None = None
    ) -> None:
        fields: dict[str, Any] = {"progress": max(0.0, min(1.0, progress)), "stage": stage}
        if checkpoint_s is not None:
            fields["checkpoint_s"] = checkpoint_s
        self.update(rec_id, **fields)

    def delete(self, rec_id: int) -> None:
        self._con.execute("DELETE FROM recordings WHERE id=?", (rec_id,))
        self._con.commit()

    # -- lecture --------------------------------------------------------
    def get(self, rec_id: int) -> Recording | None:
        row = self._con.execute("SELECT * FROM recordings WHERE id=?", (rec_id,)).fetchone()
        return Recording.from_row(row) if row else None

    def all(self, limit: int | None = 300) -> list[Recording]:
        """Enregistrements du plus récent au plus ancien (`limit=None` : tous)."""
        rows = self._con.execute(
            "SELECT * FROM recordings ORDER BY created_at DESC LIMIT ?",
            (-1 if limit is None else limit,),  # LIMIT -1 = sans limite (SQLite)
        ).fetchall()
        return [Recording.from_row(r) for r in rows]

    def last_langue(self, matiere: str) -> str | None:
        """Langue du dernier enregistrement de cette matière (None si aucun)."""
        row = self._con.execute(
            "SELECT langue FROM recordings WHERE matiere=? COLLATE NOCASE "
            "ORDER BY created_at DESC LIMIT 1",
            (matiere.strip(),),
        ).fetchone()
        return row[0] if row else None

    def active(self) -> list[Recording]:
        marks = ",".join("?" * len(Status.ACTIONABLE))
        rows = self._con.execute(
            f"SELECT * FROM recordings WHERE status IN ({marks}) ORDER BY created_at",
            tuple(Status.ACTIONABLE),
        ).fetchall()
        return [Recording.from_row(r) for r in rows]

    def pending_exists(self) -> bool:
        return bool(self.active())

    def next_job(self) -> Recording | None:
        """Prochain enregistrement à traiter par le worker (None si file vide)."""
        jobs = self.active()
        if not jobs:
            return None
        jobs.sort(key=lambda r: (_JOB_PRIORITY.get(r.status, 9), r.created_at))
        return jobs[0]
