"""Fenêtre principale — fenêtre Windows classique (redimensionnable, Win+flèches,
minimisation, menus). Colonne enregistrement + colonne file d'attente, séparées par
une poignée déplaçable. La transcription tourne dans un worker séparé.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import psutil
from PySide6.QtCore import QByteArray, Qt, QTimer
from PySide6.QtGui import QAction, QGuiApplication, QIcon, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from .. import power
from ..audio.recorder import CAPTURE_WAV, SIDECAR, RecorderState, RecordingResult
from ..config import Config
from ..library.store import Store
from ..models import Marker, RecordingMeta, Status
from ..moodle.sync import charger_tableau, sauver_tableau
from ..paths import (
    APP_DIR,
    ASSETS_DIR,
    FORCE_BATTERY_FLAG,
    RECORDING_FLAG,
    STAGING_DIR,
    WORKER_LOCK,
    WORKER_STOP_FLAG,
)
from .async_task import ProgressRelay, run_async
from .moodle_dialog import MoodleDialog
from .moodle_pane import MoodlePane
from .queue_pane import QueuePane
from .recorder_pane import RecorderPane
from .screens import snap_to_screenpad
from .settings_dialog import SettingsDialog
from .validate_dialog import ValidateDialog

log = logging.getLogger(__name__)

_DETACHED = 0x00000008 | 0x08000000 | 0x00000200  # DETACHED | NO_WINDOW | NEW_GROUP
_STACK_BELOW_WIDTH = 960  # en dessous : les trois tuiles s'empilent verticalement
_AUTO_CLASS_DELAY_S = 10  # délai avant le classement automatique (matière saisie pendant la capture)


class MainWindow(QMainWindow):
    def __init__(self, cfg: Config, store: Store) -> None:
        super().__init__()
        self.cfg = cfg
        self.store = store
        self._quitting = False
        self._last_spawn = 0.0
        self._sleep_held = False
        self._glitch_seen = False
        self._sync_task = None
        self._relay_task = None
        self._relay_busy = False
        self._auto: tuple[RecordingResult, RecordingMeta] | None = None  # classement en attente
        self._auto_left = 0
        self._repartir_tailles = False   # tailles par défaut à appliquer au premier redimensionnement

        self.setWindowTitle("Amphi")
        self.setMinimumSize(440, 400)
        icon = ASSETS_DIR / "amphi.ico"
        if icon.exists():
            self.setWindowIcon(QIcon(str(icon)))

        RECORDING_FLAG.unlink(missing_ok=True)  # nettoie un drapeau resté après un crash
        FORCE_BATTERY_FLAG.unlink(missing_ok=True)  # option de session, jamais persistée

        self._build_menus()
        self._build_central()
        self._wire()
        self._build_tray()
        self._apply_always_on_top()
        self._restore_window()

        QTimer.singleShot(100, self._import_existing)
        QTimer.singleShot(400, self._recover_orphans)
        self._housekeeping = QTimer(self)
        self._housekeeping.setInterval(5000)
        self._housekeeping.timeout.connect(self._tick)
        self._housekeeping.start()
        # relais OneDrive : dépôt des enregistrements, prise en charge des cours de l'autre PC
        self._relay_timer = QTimer(self)
        self._relay_timer.setInterval(30_000)
        self._relay_timer.timeout.connect(self._relay_tick)
        self._relay_timer.start()
        QTimer.singleShot(3000, self._relay_tick)
        if self.store.pending_exists():
            self.ensure_worker()
        if self.cfg.moodle.enabled and self.cfg.moodle.sync_on_startup:
            QTimer.singleShot(5000, lambda: self._sync_devoirs(manual=False))

    # ------------------------------------------------------------------ UI
    def _build_menus(self) -> None:
        m_file = self.menuBar().addMenu("&Fichier")
        act_settings = QAction("&Réglages…", self)
        act_settings.setShortcut(QKeySequence("Ctrl+,"))
        act_settings.triggered.connect(self._open_settings)
        m_file.addAction(act_settings)
        m_file.addSeparator()
        act_quit = QAction("&Quitter", self)
        act_quit.setShortcut(QKeySequence("Ctrl+Q"))
        act_quit.triggered.connect(self.close)
        m_file.addAction(act_quit)

        m_view = self.menuBar().addMenu("&Affichage")
        self._act_ontop = QAction("Toujours au-&dessus", self, checkable=True)
        self._act_ontop.setChecked(self.cfg.always_on_top)
        self._act_ontop.toggled.connect(self._set_pinned)
        m_view.addAction(self._act_ontop)
        act_recenter = QAction("Ancrer sur le &ScreenPad", self)
        act_recenter.setShortcut(QKeySequence("Ctrl+Home"))
        act_recenter.triggered.connect(self._snap_screenpad)
        m_view.addAction(act_recenter)

        m_moodle = self.menuBar().addMenu("&Moodle")
        act_sync = QAction("&Synchroniser les devoirs", self)
        self._act_sync = act_sync
        act_sync.setShortcut(QKeySequence("Ctrl+D"))     # Ctrl+M = marqueur (recorder_pane)
        act_sync.triggered.connect(lambda *_: self._sync_devoirs(manual=True))
        m_moodle.addAction(act_sync)
        m_moodle.addSeparator()
        act_apple = QAction("Configurer l'agenda &Apple…", self)
        act_apple.triggered.connect(self._open_moodle_dialog)
        m_moodle.addAction(act_apple)

    def _snap_screenpad(self) -> None:
        snap_to_screenpad(self, self.cfg.screenpad_side)

    # ------------------------------------------------------------ devoirs Moodle
    def _open_moodle_dialog(self) -> None:
        dlg = MoodleDialog(self.cfg, self)
        dlg.exec()
        if self._sync_task is None:
            self.moodle_pane.set_status(self._sync_idle_text())

    def _lancer_maj_moodle(self, interactif: bool = False) -> None:
        """Console Claude Code sur /maj-moodle : automatique (se ferme seule) ou interactive."""
        if self._claude_proc is not None and self._claude_proc.poll() is None:
            QMessageBox.information(self, "Documents Moodle", "Claude Code est déjà ouvert pour /maj-moodle.")
            return
        from ..moodle import claude_launch

        try:
            self._claude_proc = claude_launch.lancer(interactif)
        except FileNotFoundError:
            QMessageBox.warning(
                self, "Documents Moodle",
                "Claude Code (commande « claude ») est introuvable sur ce PC.\n"
                "Installe-le, ou lance /maj-moodle à la main depuis un terminal.",
            )
            return
        except OSError as exc:
            log.exception("Lancement de Claude Code impossible")
            QMessageBox.warning(self, "Documents Moodle", f"Lancement de Claude Code impossible : {exc}")
            return
        log.info("Claude Code lancé pour /maj-moodle (%s, pid %s).",
                 "interactif" if interactif else "automatique", self._claude_proc.pid)
        self.moodle_pane.set_fetch_running(True)
        self._claude_watch.start()

    def _surveiller_claude(self) -> None:
        """Console Claude fermée -> resynchronise pour mettre le tableau à jour."""
        if self._claude_proc is None or self._claude_proc.poll() is not None:
            self._claude_watch.stop()
            self._claude_proc = None
            self.moodle_pane.set_fetch_running(False)
            log.info("Claude Code fermé : resynchronisation Moodle.")
            self._sync_devoirs(manual=False)

    def _sync_devoirs(self, manual: bool) -> None:
        if self._sync_task is not None:
            if manual:
                QMessageBox.information(self, "Devoirs Moodle", "Synchronisation déjà en cours.")
            return
        if not self.cfg.moodle.enabled:
            if manual:
                self._open_moodle_dialog()
            return

        from ..moodle.sync import run_sync

        relay = ProgressRelay(self)
        relay.message.connect(self._show_sync_step)
        self._act_sync.setEnabled(False)
        self._act_sync.setText("Synchronisation en cours…")
        self.moodle_pane.set_busy(True)
        self._show_sync_step("démarrage…")

        def _fin(texte: str) -> None:
            self._sync_task = None
            relay.deleteLater()
            self._act_sync.setEnabled(True)
            self._act_sync.setText("&Synchroniser les devoirs")
            self.moodle_pane.set_busy(False)
            self.moodle_pane.set_status(texte or self._sync_idle_text())

        def _on_done(report) -> None:
            # Pas de fenêtre de résumé : le tableau et la ligne d'état suffisent.
            if not report.erreurs:
                self.cfg.moodle.last_sync = datetime.now().isoformat(timespec="seconds")
                self.cfg.save()
                _fin("")
            else:
                _fin(f"Synchro terminée avec {len(report.erreurs)} erreur(s) : {report.erreurs[0]}")
            if not report.erreurs or report.a_faire or report.documents:
                self.moodle_pane.set_data(report.a_faire, report.documents)
                try:
                    sauver_tableau(report)
                except OSError:
                    log.exception("Synchronisation des devoirs : tableau non enregistré.")
            if report.erreurs:
                log.warning("Synchronisation des devoirs : %d erreur(s).", len(report.erreurs))
            else:
                log.info("Synchronisation des devoirs terminée.")
            for ligne in report.to_text().splitlines():
                log.info("  %s", ligne)

        def _on_error(msg: str) -> None:
            _fin(f"Échec de la synchro : {msg}")
            log.error("Synchronisation des devoirs impossible : %s", msg)

        self._sync_task = run_async(
            lambda: run_sync(self.cfg, progress=relay.message.emit), _on_done, _on_error, self
        )

    def _show_sync_step(self, etape: str) -> None:
        """Affiche l'étape de synchro en cours (Moodle…, Apple…) sous le bouton."""
        self.moodle_pane.set_status(etape)

    def _sync_idle_text(self) -> str:
        """Texte au repos : configuration à faire, ou date de la dernière synchro réussie."""
        if not self.cfg.moodle.enabled:
            return "Agenda Apple non configuré — clique pour le configurer."
        if not self.cfg.moodle.last_sync:
            return "Jamais synchronisé."
        try:
            quand = datetime.fromisoformat(self.cfg.moodle.last_sync).strftime("%d/%m %H:%M")
        except ValueError:
            return ""
        return f"Dernière synchro : {quand}."

    def _build_central(self) -> None:
        central = QWidget()
        v = QVBoxLayout(central)
        v.setContentsMargins(8, 6, 8, 8)
        v.setSpacing(6)

        self._banner = self._make_banner()
        v.addWidget(self._banner)
        self._auto_timer = QTimer(self)
        self._auto_timer.setInterval(1000)
        self._auto_timer.timeout.connect(self._auto_tick)
        self._auto_bar = self._make_auto_bar()
        v.addWidget(self._auto_bar)

        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setHandleWidth(6)
        self.moodle_pane = MoodlePane()
        self.moodle_pane.sync_requested.connect(lambda: self._sync_devoirs(manual=True))
        self.moodle_pane.fetch_requested.connect(lambda: self._lancer_maj_moodle(interactif=False))
        self.moodle_pane.fetch_interactive_requested.connect(lambda: self._lancer_maj_moodle(interactif=True))
        self._claude_proc: subprocess.Popen | None = None
        self._claude_watch = QTimer(self)
        self._claude_watch.setInterval(2000)
        self._claude_watch.timeout.connect(self._surveiller_claude)
        self.recorder_pane = RecorderPane(self.cfg, self.store)
        self.queue_pane = QueuePane(self.store)
        self._splitter.addWidget(self.moodle_pane)
        self._splitter.addWidget(self.recorder_pane)
        self._splitter.addWidget(self.queue_pane)
        self._splitter.setStretchFactor(0, 4)
        self._splitter.setStretchFactor(1, 5)
        self._splitter.setStretchFactor(2, 4)
        v.addWidget(self._splitter, 1)

        # Dernier tableau de synchro Moodle, conservé entre deux lancements
        ancien = charger_tableau()
        if ancien:
            self.moodle_pane.set_data(ancien["a_faire"], ancien["documents"])
        self.moodle_pane.set_status(self._sync_idle_text())

        self.setCentralWidget(central)
        self._refresh_banner()

    def _make_banner(self) -> QFrame:
        f = QFrame()
        lay = QHBoxLayout(f)
        lay.setContentsMargins(10, 6, 8, 6)
        lay.setSpacing(8)
        self._banner_text = QLabel()
        self._banner_text.setObjectName("Banner")
        self._banner_text.setWordWrap(True)
        lay.addWidget(self._banner_text, 1)
        act = QPushButton("Configurer")
        act.setObjectName("Primary")
        act.clicked.connect(self._open_settings)
        lay.addWidget(act)
        dismiss = QPushButton("×")
        dismiss.setObjectName("IconBtn")
        dismiss.clicked.connect(self._dismiss_banner)
        lay.addWidget(dismiss)
        return f

    def _refresh_banner(self) -> None:
        problems = []
        if not self.cfg.niveau:
            problems.append("ton niveau")
        if not self.cfg.matieres:
            problems.append("tes matières")
        if self.cfg.gemini.enabled and not self.cfg.gemini.api_key and not self.cfg.gemini.claude_enabled:
            problems.append("ta clé Gemini (résumés)")
        show = bool(problems) and not self.cfg.onboarding_done
        self._banner.setVisible(show)
        if show:
            self._banner_text.setText("À configurer : " + ", ".join(problems) + ".")

    def _dismiss_banner(self) -> None:
        self.cfg.onboarding_done = True
        self.cfg.save()
        self._banner.setVisible(False)

    def _wire(self) -> None:
        self.recorder_pane.recording_started.connect(self._on_recording_started)
        self.recorder_pane.state_changed.connect(self._on_recorder_state)
        self.recorder_pane.recording_finished.connect(self._on_recording_finished)
        self.recorder_pane.silence_alert.connect(self._on_silence_alert)
        self.recorder_pane.glitch_alert.connect(self._on_glitch_alert)

        self.queue_pane.open_folder_requested.connect(self._open_folder)
        self.queue_pane.retry_requested.connect(self._retry)
        self.queue_pane.retry_summary_requested.connect(self._retry_summary)
        self.queue_pane.retranscribe_requested.connect(self._retranscribe)
        self.queue_pane.remove_requested.connect(self._remove)
        self.queue_pane.pause_requested.connect(self._pause_transcription)
        self.queue_pane.resume_requested.connect(self._resume_transcription)
        self.queue_pane.work_available.connect(self.ensure_worker)
        self.queue_pane.force_battery_toggled.connect(self.set_force_battery)

    # -------------------------------------------------------------- fenêtre
    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        want = (
            Qt.Orientation.Vertical
            if self.width() < _STACK_BELOW_WIDTH
            else Qt.Orientation.Horizontal
        )
        if self._splitter.orientation() != want:
            self._splitter.setOrientation(want)
            self._repartir_tailles = True
        if self._repartir_tailles:
            self._repartir_tailles = False
            self._repartir_splitter()

    def _repartir_splitter(self) -> None:
        """Tailles par défaut des trois tuiles (Moodle, enregistrement, file), selon l'orientation.
        Calculées sur la taille réelle du splitter (poignées retirées) pour qu'elles soient tenues."""
        marge = self._splitter.handleWidth() * 2
        if self._splitter.orientation() == Qt.Orientation.Vertical:
            total = self._splitter.height() - marge
            # L'enregistrement garde au moins sa hauteur utile (bouton Enregistrer non rogné).
            enreg = max(self.recorder_pane.sizeHint().height(), total * 38 // 100)
            reste = max(total - enreg, 0)
            self._splitter.setSizes([reste * 55 // 100, enreg, reste - reste * 55 // 100])
        else:
            total = self._splitter.width() - marge
            self._splitter.setSizes([total * 30 // 100, total * 32 // 100, total * 38 // 100])

    def _apply_always_on_top(self) -> None:
        was_visible = self.isVisible()
        self.setWindowFlag(
            Qt.WindowType.WindowStaysOnTopHint, self.cfg.always_on_top
        )
        if was_visible:
            self.show()  # setWindowFlag masque la fenêtre native

    def _set_pinned(self, pinned: bool) -> None:
        self.cfg.always_on_top = pinned
        self.cfg.save()
        self._apply_always_on_top()

    def _restore_window(self) -> None:
        restaure = False
        if self.cfg.splitter_state_b64:
            etat = QByteArray.fromBase64(self.cfg.splitter_state_b64.encode())
            # une sauvegarde à 2 tuiles (ancienne version) n'a pas la taille de l'état à 3 : ignorée
            if etat.size() == self._splitter.saveState().size():
                try:
                    restaure = self._splitter.restoreState(etat)
                except Exception:  # noqa: BLE001
                    restaure = False
        if not restaure:
            # pas de sauvegarde valide : tailles par défaut, appliquées au premier redimensionnement
            # (quand la taille du splitter est connue)
            self._repartir_tailles = True

        if self.cfg.snap_screenpad_on_launch:
            snap_to_screenpad(self, self.cfg.screenpad_side)
            return

        restored = False
        if self.cfg.window_geometry_b64:
            try:
                restored = self.restoreGeometry(
                    QByteArray.fromBase64(self.cfg.window_geometry_b64.encode())
                )
            except Exception:  # noqa: BLE001
                restored = False
        if restored and self._on_a_screen():
            self.show()
        else:
            snap_to_screenpad(self, self.cfg.screenpad_side)

    def _on_a_screen(self) -> bool:
        centre = self.frameGeometry().center()
        return any(s.availableGeometry().contains(centre) for s in QGuiApplication.screens())

    def _save_window(self) -> None:
        self.cfg.window_geometry_b64 = bytes(self.saveGeometry().toBase64()).decode()
        self.cfg.splitter_state_b64 = bytes(self._splitter.saveState().toBase64()).decode()
        self.cfg.save()

    # ---------------------------------------------------------------- tray
    def _build_tray(self) -> None:
        icon_path = ASSETS_DIR / "amphi.ico"
        icon = (
            QIcon(str(icon_path))
            if icon_path.exists()
            else self.style().standardIcon(self.style().StandardPixmap.SP_MediaVolume)
        )
        self._tray = QSystemTrayIcon(icon, self)
        self._tray.setToolTip("Amphi")
        menu = QMenu()
        menu.addAction(QAction("Afficher", self, triggered=self._reveal))
        menu.addAction(QAction("Réglages…", self, triggered=self._open_settings))
        menu.addSeparator()
        menu.addAction(QAction("Quitter", self, triggered=self.close))
        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.show()

    def _on_tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self._reveal()

    def _reveal(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    # -------------------------------------------------------- enregistrement
    def _on_recording_started(self) -> None:
        self._update_sleep_lock(True)
        self._glitch_seen = False
        if self.cfg.transcribe_while_recording:
            self.ensure_worker()  # on laisse la file avancer pendant la capture

    def _on_silence_alert(self, silent: bool) -> None:
        if silent:
            rec = self.recorder_pane.recorder
            mic = rec.spec.has_mic
            self.setWindowTitle("Amphi  ⚠  micro muet ?" if mic else "Amphi  ⚠  aucun son ?")
            self._tray.setToolTip("Amphi — ⚠ aucun son détecté")
            self._tray.showMessage(
                "Amphi — aucun son détecté",
                f"Rien n'est capté depuis {rec.silence_seconds:.0f} s. "
                + ("Vérifie que le micro n'est pas coupé "
                   "(touche micro du clavier / paramètres son Windows)." if mic
                   else "Vérifie que l'appli choisie joue bien du son."),
                QSystemTrayIcon.MessageIcon.Warning,
                8000,
            )
            QApplication.alert(self)  # fait clignoter le bouton dans la barre des tâches
        else:
            self.setWindowTitle("Amphi  ●  enregistrement")
            self._tray.setToolTip("Amphi — ● enregistrement")

    def _on_glitch_alert(self, total: int) -> None:
        QApplication.alert(self)
        if not self._glitch_seen:
            self._glitch_seen = True
            self._tray.showMessage(
                "Amphi — coupures audio",
                "Le CPU sature : des bribes de l'enregistrement en cours sont perdues. "
                "Décoche « Continuer la transcription pendant l'enregistrement » "
                "dans Réglages > Comportement.",
                QSystemTrayIcon.MessageIcon.Warning,
                10000,
            )

    def _on_recorder_state(self, state: str) -> None:
        recording = state in (RecorderState.RECORDING, RecorderState.PAUSED)
        self._update_sleep_lock(recording)
        self._set_recording_flag(recording)
        if state == RecorderState.RECORDING:
            self.setWindowTitle("Amphi  ●  enregistrement")
        elif state == RecorderState.PAUSED:
            self.setWindowTitle("Amphi  ⏸  en pause")
        else:
            self.setWindowTitle("Amphi")
        self._tray.setToolTip(self.windowTitle())

    def _set_recording_flag(self, recording: bool) -> None:
        """Signale au worker de s'effacer pendant la capture (protège l'audio)."""
        try:
            if recording:
                RECORDING_FLAG.write_text("1", encoding="utf-8")
            else:
                RECORDING_FLAG.unlink(missing_ok=True)
        except OSError:
            log.debug("drapeau .recording", exc_info=True)

    def _update_sleep_lock(self, active: bool) -> None:
        want = active and self.cfg.prevent_sleep
        if want and not self._sleep_held:
            power.inhibit_sleep(keep_display_on=True)
            self._sleep_held = True
        elif not want and self._sleep_held:
            power.release_sleep()
            self._sleep_held = False

    def _on_recording_finished(self, result: RecordingResult) -> None:
        self._flush_auto_class()  # un classement encore en attente part tout de suite
        meta = self._auto_meta(result)
        if meta is None:
            self._classify_dialog(result)  # matière pas renseignée : fenêtre de classement
            return
        # matière renseignée pendant la capture : classement automatique après un court délai,
        # avec « Modifier… » pour corriger (rien n'est mis en file avant la fin du délai)
        self._auto = (result, meta)
        self._auto_left = _AUTO_CLASS_DELAY_S
        self._auto_refresh_text()
        self._auto_bar.setVisible(True)
        self._auto_timer.start()

    # -- classement automatique -------------------------------------------------
    def _auto_meta(self, result: RecordingResult) -> RecordingMeta | None:
        info = result.info or {}
        matiere = str(info.get("matiere") or "").strip()
        niveau = self.cfg.niveau.strip()
        if not matiere or not niveau:
            return None
        jour = datetime.now().strftime("%Y-%m-%d")
        return RecordingMeta(
            titre=str(info.get("titre") or "").strip() or f"Cours {jour}",
            matiere=matiere,
            niveau=niveau,
            date=jour,
            langue="en" if info.get("langue") == "en" else "fr",
            duree_s=result.duration_s,
            sample_rate=result.sample_rate,
            markers=list(result.markers),
        )

    def _make_auto_bar(self) -> QFrame:
        f = QFrame()
        lay = QHBoxLayout(f)
        lay.setContentsMargins(10, 6, 8, 6)
        lay.setSpacing(8)
        self._auto_text = QLabel()
        self._auto_text.setObjectName("Banner")
        self._auto_text.setWordWrap(True)
        lay.addWidget(self._auto_text, 1)
        now = QPushButton("Classer maintenant")
        now.setObjectName("Primary")
        now.clicked.connect(self._flush_auto_class)
        lay.addWidget(now)
        edit = QPushButton("Modifier…")
        edit.clicked.connect(self._edit_auto_class)
        lay.addWidget(edit)
        f.setVisible(False)
        return f

    def _auto_refresh_text(self) -> None:
        if self._auto is None:
            return
        meta = self._auto[1]
        langue = "anglais" if meta.langue == "en" else "français"
        self._auto_text.setText(
            f"Classé dans « {meta.matiere} » ({meta.niveau}) — « {meta.titre} », {langue} "
            f"· transcription dans {self._auto_left} s"
        )

    def _auto_tick(self) -> None:
        self._auto_left -= 1
        if self._auto_left <= 0:
            self._flush_auto_class()
        else:
            self._auto_refresh_text()

    def _clear_auto(self) -> None:
        self._auto_timer.stop()
        self._auto_bar.setVisible(False)
        self._auto = None

    def _flush_auto_class(self) -> None:
        """Met l'enregistrement en attente de classement automatique dans la file, maintenant."""
        if self._auto is None:
            return
        result, meta = self._auto
        self._clear_auto()
        if meta.matiere not in self.cfg.matieres:  # comme la case cochée par défaut du dialogue
            self.cfg.matieres = sorted({*self.cfg.matieres, meta.matiere}, key=str.casefold)
            self.cfg.save()
            self.recorder_pane.refresh_matieres()
        self._queue_recording(meta, result.staging_dir)

    def _edit_auto_class(self) -> None:
        if self._auto is None:
            return
        result, _meta = self._auto
        self._clear_auto()
        self._classify_dialog(result)

    def _classify_dialog(self, result: RecordingResult) -> None:
        """Fenêtre « Classer l'enregistrement », pré-remplie avec ce qui a été saisi."""
        dlg = ValidateDialog(self.cfg, result, self.store, self)
        code = dlg.exec()
        if code == ValidateDialog.RESUME:
            if self.recorder_pane.is_recording():
                QMessageBox.information(
                    self, "Reprendre", "Termine d'abord l'enregistrement en cours."
                )
                self._classify_dialog(result)  # rouvre le classement
            elif self.recorder_pane.resume_recording(result.staging_dir):
                self.recorder_pane.recorder.resume()  # repart tout de suite (pas en pause)
            else:
                self._classify_dialog(result)
            return
        if code == ValidateDialog.DELETE:
            shutil.rmtree(result.staging_dir, ignore_errors=True)
            return
        if code != ValidateDialog.DialogCode.Accepted or dlg.result_meta is None:
            log.info("Enregistrement %s laissé en staging (plus tard).", result.staging_dir.name)
            return
        self._queue_recording(dlg.result_meta, result.staging_dir)

    def _queue_recording(self, meta: RecordingMeta, staging_dir: Path) -> None:
        from ..paths import unique_dir

        target = self.cfg.target_dir_for(
            meta.matiere, meta.date, meta.titre, niveau=meta.niveau
        )
        target = unique_dir(target.parent, target.name)
        if not meta.capture:  # source(s) enregistrées : notées par l'enregistreur dans le sidecar
            try:
                side = json.loads((staging_dir / SIDECAR).read_text(encoding="utf-8"))
                meta.capture = dict(side.get("capture") or {})
            except (OSError, ValueError, TypeError):
                pass
        engine = {
            "model": self.cfg.engine.model,
            "compute_type": self.cfg.engine.compute_type,
            "cpu_threads": self.cfg.engine.cpu_threads,
        }
        rec_id = self.store.add(
            meta, staging_dir=staging_dir, target_dir=target, engine=engine
        )
        log.info("Enregistrement %d mis en file → %s", rec_id, target)
        self.queue_pane.refresh()
        self.ensure_worker()
        self._relay_tick()  # dépose tout de suite l'audio sur OneDrive pour l'autre PC

    def _relay_tick(self) -> None:
        """Relais OneDrive (library/relay.py), hors thread UI : dépôt de l'audio, cours
        déposés par l'autre PC, « pris par / terminé par <PC> »."""
        if self._relay_busy:
            return
        from ..library import relay

        self._relay_busy = True
        cfg = self.cfg

        def work() -> bool:
            store = Store()  # connexion propre : celle de l'UI n'est pas partageable entre threads
            try:
                return relay.sync_tick(store, cfg)
            finally:
                store.close()

        def done(changed: bool) -> None:
            self._relay_busy = False
            if changed:
                self.queue_pane.refresh()
                self.ensure_worker()

        def failed(msg: str) -> None:
            self._relay_busy = False
            log.warning("Relais OneDrive : %s", msg)

        self._relay_task = run_async(work, done, failed, parent=self)

    # ------------------------------------------------------------- worker
    def is_worker_running(self) -> bool:
        try:
            pid = int(WORKER_LOCK.read_text().strip())
            proc = psutil.Process(pid)
            return "python" in proc.name().lower()
        except (OSError, ValueError, psutil.Error):
            return False

    def _stop_worker(self, grace_s: float = 8.0) -> None:
        """Fermer Amphi arrête aussi le worker : arrêt propre (drapeau, checkpoint conservé),
        puis kill si un résumé IA ou un segment tarde. Tout est repris au prochain lancement."""
        try:
            pid = int(WORKER_LOCK.read_text().strip())
            proc = psutil.Process(pid)
            if "python" not in proc.name().lower():
                return
        except (OSError, ValueError, psutil.Error):
            return
        try:
            WORKER_STOP_FLAG.touch()
            try:
                proc.wait(timeout=grace_s)
            except psutil.TimeoutExpired:
                log.warning("Worker %d toujours actif après %.0f s — arrêt forcé.", pid, grace_s)
                for child in proc.children(recursive=True):
                    child.kill()
                proc.kill()
                proc.wait(timeout=5)
                WORKER_LOCK.unlink(missing_ok=True)
        except (OSError, psutil.Error):
            log.exception("Arrêt du worker à la fermeture")

    def ensure_worker(self) -> None:
        if not self.store.pending_exists():
            return
        if RECORDING_FLAG.exists() and not self.cfg.transcribe_while_recording:
            return  # priorité à la capture audio
        if (
            self.cfg.ac_only
            and not power.on_ac_power()
            and not FORCE_BATTERY_FLAG.exists()
        ):
            return  # inutile : il se mettrait en pause immédiatement
        if time.monotonic() - self._last_spawn < 15:
            return
        if self.is_worker_running():
            return
        WORKER_STOP_FLAG.unlink(missing_ok=True)
        try:
            subprocess.Popen(
                [sys.executable, "-m", "amphi.transcribe.worker"],
                cwd=str(APP_DIR),
                creationflags=_DETACHED,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            self._last_spawn = time.monotonic()
            log.info("Worker de transcription lancé.")
        except OSError as exc:
            log.error("Lancement du worker impossible : %s", exc)

    def _tick(self) -> None:
        pending = self.store.pending_exists()
        if pending and (power.on_ac_power() or FORCE_BATTERY_FLAG.exists()):
            self.ensure_worker()
        if not pending and FORCE_BATTERY_FLAG.exists():
            FORCE_BATTERY_FLAG.unlink(missing_ok=True)  # file vide -> retour au mode normal

    def set_force_battery(self, enabled: bool) -> None:
        try:
            if enabled:
                FORCE_BATTERY_FLAG.write_text("1", encoding="utf-8")
                log.info("Transcription forcée sur batterie activée.")
                self.ensure_worker()
            else:
                FORCE_BATTERY_FLAG.unlink(missing_ok=True)
                log.info("Transcription forcée sur batterie désactivée.")
        except OSError:
            log.debug("drapeau .force_battery", exc_info=True)

    # ------------------------------------------------------------ actions file
    def _open_folder(self, path: str) -> None:
        p = Path(path)
        if not p.exists():
            QMessageBox.information(self, "Dossier", "Ce dossier n'existe pas (encore).")
            return
        try:
            os.startfile(str(p))  # noqa: S606  (Windows)
        except OSError as exc:
            QMessageBox.warning(self, "Dossier", str(exc))

    def _retry(self, rec_id: int) -> None:
        rec = self.store.get(rec_id)
        if not rec:
            return
        if rec.staging_dir and (Path(rec.staging_dir) / "segments.jsonl").exists():
            (Path(rec.staging_dir) / "segments.jsonl").unlink(missing_ok=True)
        self.store.update(rec_id, status=Status.QUEUED, error="", progress=0.0, stage="")
        self.queue_pane.refresh()
        self.ensure_worker()

    def _retranscribe(self, rec_id: int) -> None:
        """Retranscrit un cours déjà livré avec le moteur actuel (library/retranscribe.py)."""
        from ..library import retranscribe

        rec = self.store.get(rec_id)
        if rec is None or not retranscribe.can_retranscribe(rec):
            QMessageBox.warning(
                self, "Retranscrire",
                "Ce cours ne peut pas être retranscrit (archive audio introuvable ?).",
            )
            return
        text = (
            f"Retranscrire « {rec.titre} » ({rec.date}) ?\n\n"
            "• le transcript actuel est remplacé ;\n"
            "• le résumé et l'index des thèmes sont refaits par l'IA (les anciens sont "
            "remplacés) ;\n"
            "• l'archive audio n'est pas modifiée."
        )
        if RECORDING_FLAG.exists():
            text += (
                "\n\nUn enregistrement est en cours : la transcription tournera en même "
                "temps, ce qui peut ralentir la capture."
            )
        if QMessageBox.question(self, "Retranscrire", text) != QMessageBox.StandardButton.Yes:
            return
        try:
            retranscribe.prepare(self.store, rec_id, paused=False)
        except ValueError as exc:
            QMessageBox.warning(self, "Retranscrire", str(exc))
            return
        log.info("Retranscription du cours %d demandée.", rec_id)
        self.queue_pane.refresh()
        self.ensure_worker()

    def _retry_summary(self, rec_id: int) -> None:
        self.store.update(rec_id, status=Status.TRANSCRIBED, error="", stage="")
        self.queue_pane.refresh()
        self.ensure_worker()

    def _remove(self, rec_id: int) -> None:
        rec = self.store.get(rec_id)
        if rec and rec.staging_dir:
            shutil.rmtree(rec.staging_dir, ignore_errors=True)
        self.store.delete(rec_id)
        self.queue_pane.refresh()

    def _pause_transcription(self, rec_id: int) -> None:
        rec = self.store.get(rec_id)
        if not rec or rec.status not in Status.PAUSABLE:
            return
        # Le worker relit le statut après chaque segment : il s'arrête de lui-même,
        # le checkpoint (segments.jsonl) est déjà sur disque.
        self.store.set_status(rec_id, Status.PAUSED_USER)
        log.info("Transcription %d mise en pause par l'utilisateur.", rec_id)
        self.queue_pane.refresh()

    def _resume_transcription(self, rec_id: int) -> None:
        rec = self.store.get(rec_id)
        if not rec or rec.status != Status.PAUSED_USER:
            return
        from ..library import relay

        if rec.stage.startswith(relay.STAGE_HELD):
            # cours verrouillé par l'autre PC : reprise voulue, on transcrit aussi (premier fini gagne)
            self.store.update(rec_id, status=Status.QUEUED, error="", stage=relay.STAGE_FORCED)
        else:
            self.store.update(rec_id, status=Status.QUEUED, error="")
        log.info("Transcription %d reprise.", rec_id)
        self.queue_pane.refresh()
        self.ensure_worker()

    # ----------------------------------------------------------- réglages
    def _open_settings(self) -> None:
        dlg = SettingsDialog(self.cfg, self)
        dlg.applied.connect(self._on_settings_applied)
        dlg.exec()

    def _on_settings_applied(self) -> None:
        self.recorder_pane.refresh_source_label()
        self.recorder_pane.refresh_matieres()
        self.recorder_pane.recorder.set_gain_db(self.cfg.mic_gain_db)  # live, même en cours
        self._act_ontop.setChecked(self.cfg.always_on_top)
        self._apply_always_on_top()
        self._refresh_banner()
        self.ensure_worker()

    # ------------------------------------------- historique depuis OneDrive
    def _import_existing(self) -> None:
        """Les cours déjà livrés dans OneDrive (autre PC, base réinitialisée) rejoignent
        l'historique local. Lecture seule sur OneDrive, sans doublon (library/importer.py)."""
        if not self.cfg.niveau:
            return
        from ..library.importer import import_existing

        try:
            report = import_existing(
                self.store, self.cfg.courses_root_path(), self.cfg.niveau,
                self.cfg.recordings_subdir,
            )
        except Exception:  # noqa: BLE001
            log.exception("Import de l'historique depuis OneDrive")
            return
        if report.imported:
            self.queue_pane.refresh()

    # -------------------------------------------------- récupération crash
    def _recover_orphans(self) -> None:
        if not STAGING_DIR.exists():
            return
        rows = self.store.all(limit=500)

        for r in rows:  # staging des jobs terminés dont le nettoyage avait échoué
            if r.status == Status.DONE and r.staging_dir and Path(r.staging_dir).exists():
                shutil.rmtree(r.staging_dir, ignore_errors=True)
                if not Path(r.staging_dir).exists():
                    self.store.update(r.id, staging_dir="")

        known = {str(Path(r.staging_dir).resolve()) for r in rows if r.staging_dir}
        # les enregistrements suspendus d'abord (on peut en reprendre un)
        orphans = sorted(
            (d for d in STAGING_DIR.glob("rec_*") if d.is_dir() and str(d.resolve()) not in known),
            key=lambda d: not (d / SIDECAR).exists()
            or "suspended" not in (d / SIDECAR).read_text(encoding="utf-8", errors="ignore"),
        )
        for d in orphans:
            if not (d / CAPTURE_WAV).exists():
                shutil.rmtree(d, ignore_errors=True)
                continue
            if self._offer_recovery(d):  # a repris un enregistrement -> on s'arrête là
                break

    def _offer_recovery(self, d: Path) -> bool:
        """Renvoie True si l'utilisateur a repris cet enregistrement (capture active)."""
        meta_side = {}
        if (d / SIDECAR).exists():
            try:
                meta_side = json.loads((d / SIDECAR).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                meta_side = {}
        dur = float(meta_side.get("captured_seconds", 0.0))
        markers = [Marker(**m) for m in meta_side.get("markers", [])]
        sr = int(meta_side.get("sample_rate", self.cfg.sample_rate))
        suspended = bool(meta_side.get("suspended"))

        box = QMessageBox(self)
        if suspended:
            box.setWindowTitle("Reprendre l'enregistrement")
            box.setText(
                "Un enregistrement mis en pause a été retrouvé :\n\n"
                f"• {d.name}\n• {RecordingMeta.hhmmss(dur)} déjà enregistrés"
                f"\n• {len(markers)} marqueur(s)"
            )
            resume = box.addButton("Reprendre", QMessageBox.ButtonRole.AcceptRole)
            classify = box.addButton("Terminer et classer", QMessageBox.ButtonRole.ActionRole)
        else:
            box.setWindowTitle("Enregistrement récupéré")
            box.setText(
                "Un enregistrement non classé a été retrouvé :\n\n"
                f"• {d.name}\n• durée ~ {RecordingMeta.hhmmss(dur)}\n• {len(markers)} marqueur(s)"
            )
            resume = None
            classify = box.addButton("Classer maintenant", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Garder pour plus tard", QMessageBox.ButtonRole.RejectRole)
        drop = box.addButton("Supprimer", QMessageBox.ButtonRole.DestructiveRole)
        box.exec()
        clicked = box.clickedButton()

        if clicked is drop:
            shutil.rmtree(d, ignore_errors=True)
        elif clicked is resume:
            if self.recorder_pane.is_recording():
                QMessageBox.information(
                    self, "Reprendre", "Termine d'abord l'enregistrement en cours."
                )
                return False
            return self.recorder_pane.resume_recording(d)
        elif clicked is classify:
            from ..audio import encode

            wav = d / CAPTURE_WAV
            if encode.probe_duration(wav) is None:
                fixed = d / "capture_fixed.wav"
                if encode.repair_wav(wav, fixed):
                    fixed.replace(wav)
            self._classify_dialog(  # « Classer maintenant » : fenêtre pré-remplie, pas de délai
                RecordingResult(
                    staging_dir=d,
                    wav_path=wav,
                    duration_s=dur or (encode.probe_duration(wav) or 0.0),
                    sample_rate=sr,
                    markers=markers,
                    info=dict(meta_side.get("info") or {}),
                )
            )
        return False

    # -------------------------------------------------------------- quitter
    def closeEvent(self, event) -> None:
        self._flush_auto_class()  # un classement automatique en attente ne reste pas en suspens
        if self._quitting:
            event.accept()
            return
        if self.recorder_pane.is_recording():
            box = QMessageBox(self)
            box.setWindowTitle("Quitter Amphi")
            box.setText(
                "Un enregistrement est en cours.\n\n"
                "« Reprendre plus tard » le met en pause : tu pourras le continuer au "
                "prochain lancement d'Amphi."
            )
            later = box.addButton("Reprendre plus tard", QMessageBox.ButtonRole.AcceptRole)
            stop_it = box.addButton("Arrêter et classer", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton("Annuler", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            clicked = box.clickedButton()
            if clicked is later:
                try:
                    self.recorder_pane.suspend()
                except Exception:  # noqa: BLE001
                    log.exception("Suspension à la fermeture")
            elif clicked is stop_it:
                try:
                    self.recorder_pane.recorder.stop()  # reste en staging -> récup au prochain lancement
                except Exception:  # noqa: BLE001
                    log.exception("Arrêt à la fermeture")
            else:
                event.ignore()
                return

        self._quitting = True
        self._update_sleep_lock(False)
        self._save_window()
        self._stop_worker()
        if self._sync_task is not None:     # synchro Moodle en cours : ne pas détruire le thread
            self._sync_task.wait(15000)
        self._tray.hide()
        event.accept()
        QApplication.quit()
