"""Colonne gauche : chrono, VU-mètre, source (micro / son de l'ordi / les deux),
boutons Enregistrer / Pause / Marqueur."""

from __future__ import annotations

import json
from datetime import datetime

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from ..audio import winloopback, winmic
from ..audio.devices import pick_microphone
from ..audio.recorder import SIDECAR, CaptureSpec, Recorder, RecorderState, RecordingResult
from ..audio.windows import resolve_apps
from ..config import Config
from ..models import RecordingMeta
from ..paths import STAGING_DIR
from .capture_dialog import CaptureDialog
from .theme import COLORS
from .widgets import VUMeter


_MODES = (("mic", "Micro"), ("system", "Ordi"), ("both", "Les deux"))


class RecorderPane(QFrame):
    recording_started = Signal()
    recording_finished = Signal(object)   # RecordingResult
    state_changed = Signal(str)
    silence_alert = Signal(bool)          # relayé à la fenêtre (notification tray)
    glitch_alert = Signal(int)            # coupures audio (buffer overflow)

    def __init__(self, cfg: Config, store=None, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self.cfg = cfg
        self.store = store          # pour proposer la langue du dernier cours de la matière
        self.recorder = Recorder(self)
        self._lang_touched = False  # langue choisie à la main : on ne la change plus toute seule
        self._info_timer = QTimer(self)  # regroupe les frappes avant d'écrire dans le sidecar
        self._info_timer.setSingleShot(True)
        self._info_timer.setInterval(600)
        self._info_timer.timeout.connect(self._push_info)

        self._build()
        self._wire()
        self.refresh_source_label()
        self._apply_state(RecorderState.IDLE)

    # -- construction ----------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        header = QLabel("ENREGISTREMENT")
        header.setObjectName("PaneHeader")
        root.addWidget(header)

        self._chrono = QLabel("00:00:00")
        self._chrono.setObjectName("Chrono")
        self._chrono.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self._chrono)

        self._sub = QLabel("Prêt")
        self._sub.setObjectName("ChronoSub")
        self._sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self._sub)

        self._vu = VUMeter()
        root.addWidget(self._vu)

        self._alert = QLabel("")
        self._alert.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._alert.setWordWrap(True)
        self._alert.setStyleSheet(
            f"color:white;background:{COLORS['rec']};border-radius:8px;"
            "padding:6px 8px;font-weight:700;font-size:12px;"
        )
        self._alert.setVisible(False)
        root.addWidget(self._alert)

        seg = QHBoxLayout()
        seg.setSpacing(4)
        self._mode_group = QButtonGroup(self)
        supported = winloopback.is_supported()
        for key, text in _MODES:
            b = QPushButton(text)
            b.setObjectName("Seg")
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setProperty("mode", key)
            if key != "mic" and not supported:
                b.setEnabled(False)
                b.setToolTip("Capture du son de l'ordi : Windows 10 (20348+) requis")
            self._mode_group.addButton(b)
            seg.addWidget(b)
            if key == (self.cfg.capture_mode if supported else "mic"):
                b.setChecked(True)
        root.addLayout(seg)

        src = QHBoxLayout()
        src.setSpacing(4)
        self._mic = QLabel("Micro : —")
        self._mic.setObjectName("MicName")
        self._mic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._mic.setWordWrap(True)   # nom de micro long : ne pas imposer la largeur de la tuile
        src.addWidget(self._mic, 1)
        self._choose_btn = QPushButton("Choisir…")
        self._choose_btn.setObjectName("LinkBtn")
        self._choose_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._choose_btn.setToolTip("Tout le son de l'ordi, ou seulement certaines fenêtres")
        src.addWidget(self._choose_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(src)

        # Le cours : matière, titre et langue se renseignent avant ou pendant la capture.
        # Matière renseignée => classement automatique à l'arrêt (cf. MainWindow).
        self._matiere = QComboBox()
        self._matiere.setEditable(True)
        self._matiere.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._matiere.addItems(self.cfg.matieres)
        self._matiere.setCurrentText("")
        self._matiere.lineEdit().setPlaceholderText("Matière")
        self._matiere.setToolTip("Matière du cours — peut se renseigner pendant l'enregistrement")
        root.addWidget(self._matiere)

        self._titre = QLineEdit()
        self._titre.setPlaceholderText("Titre du cours (facultatif)")
        root.addWidget(self._titre)

        lang = QHBoxLayout()
        lang.setSpacing(4)
        self._lang_group = QButtonGroup(self)
        for key, text in (("fr", "Français"), ("en", "Anglais")):
            b = QPushButton(text)
            b.setObjectName("Seg")
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setProperty("langue", key)
            self._lang_group.addButton(b)
            lang.addWidget(b)
            b.setChecked(key == ("en" if self.cfg.default_langue == "en" else "fr"))
        root.addLayout(lang)

        root.addStretch(1)

        self._record_btn = QPushButton("●  Enregistrer")
        self._record_btn.setObjectName("Record")
        self._record_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        root.addWidget(self._record_btn)

        row = QHBoxLayout()
        row.setSpacing(8)
        self._pause_btn = QPushButton("⏸  Pause")
        self._pause_btn.setObjectName("Pause")
        self._pause_btn.setProperty("paused", False)
        self._marker_btn = QPushButton("＋  Marqueur")
        for b in (self._pause_btn, self._marker_btn):
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            row.addWidget(b)
        root.addLayout(row)

        self._hint = QLabel("Ctrl+M : marqueur · Ctrl+P : pause")
        self._hint.setObjectName("Hint")
        self._hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self._hint)

    def _wire(self) -> None:
        self.recorder.level.connect(self._vu.set_level)
        self.recorder.tick.connect(self._on_tick)
        self.recorder.state_changed.connect(self._apply_state)
        self.recorder.silence.connect(self._on_silence)
        self.recorder.glitch.connect(self._on_glitch)
        self.recorder.error.connect(self._on_error)

        self._mode_group.buttonClicked.connect(self._on_mode_clicked)
        self._choose_btn.clicked.connect(self._choose_system)
        self._record_btn.clicked.connect(self._on_record_clicked)
        self._pause_btn.clicked.connect(self.recorder.toggle_pause)
        self._marker_btn.clicked.connect(self._on_marker)

        self._matiere.currentTextChanged.connect(self._on_matiere_changed)
        self._titre.textChanged.connect(lambda _t: self._info_timer.start())
        self._lang_group.buttonClicked.connect(self._on_lang_clicked)

        self._sc_marker = QShortcut(QKeySequence("Ctrl+M"), self)
        self._sc_marker.activated.connect(self._on_marker)
        self._sc_pause = QShortcut(QKeySequence("Ctrl+P"), self)
        self._sc_pause.activated.connect(self._toggle_pause_if_recording)

    # -- actions -------------------------------------------------------
    def is_recording(self) -> bool:
        return self.recorder.state in (RecorderState.RECORDING, RecorderState.PAUSED)

    def _on_record_clicked(self) -> None:
        if self.is_recording():
            self._stop()
        else:
            self._start()

    def _mode(self) -> str:
        b = self._mode_group.checkedButton()
        return b.property("mode") if b is not None else "mic"

    def _on_mode_clicked(self, _button) -> None:
        self.cfg.capture_mode = self._mode()
        self.cfg.save()
        self.refresh_source_label()

    def _choose_system(self) -> None:
        if CaptureDialog(self.cfg, self).exec():
            if self._mode() == "mic":  # choisir une source de l'ordi = vouloir l'enregistrer
                for b in self._mode_group.buttons():
                    b.setChecked(b.property("mode") == "both")
                self.cfg.capture_mode = "both"
            self.cfg.save()
            self.refresh_source_label()

    def _build_spec(self, mode: str, scope: str, exes: list[str]) -> CaptureSpec | None:
        """Résout micro + applis. None si l'utilisateur annule ou si rien n'est captable."""
        spec = CaptureSpec()
        if mode in ("mic", "both"):
            try:
                spec.mic_index = pick_microphone(
                    self.cfg.mic_name_hint, self.cfg.mic_device_id
                ).index
            except RuntimeError as exc:
                QMessageBox.critical(self, "Micro", str(exc))
                return None
        if mode in ("system", "both"):
            spec.system = scope
            if scope == "apps":
                spec.apps = resolve_apps(exes)
                if not spec.apps:
                    resp = QMessageBox.question(
                        self, "Son de l'ordi",
                        f"Aucune des applis choisies n'est ouverte ({', '.join(exes) or '—'}).\n\n"
                        "Enregistrer tout le son de l'ordi à la place ?",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    )
                    if resp != QMessageBox.StandardButton.Yes:
                        return None
                    spec.system = "all"
        return spec

    def _check_mic_muted(self) -> bool:
        """Propose de réactiver un micro coupé. False = l'utilisateur annule."""
        if winmic.is_muted() is True:
            resp = QMessageBox.question(
                self,
                "Micro coupé",
                "Ton micro est coupé dans Windows — l'enregistrement serait silencieux.\n\n"
                "Le réactiver et enregistrer ?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            )
            if resp != QMessageBox.StandardButton.Yes:
                return False
            if not winmic.set_muted(False):
                QMessageBox.warning(
                    self, "Micro",
                    "Impossible de réactiver le micro automatiquement — fais-le dans "
                    "les paramètres son de Windows, ou avec la touche micro du clavier.",
                )
        return True

    def _start(self) -> None:
        spec = self._build_spec(self._mode(), self.cfg.system_scope, self.cfg.capture_exes)
        if spec is None:
            return
        if spec.has_mic and not self._check_mic_muted():
            return

        self.recorder.set_gain_db(self.cfg.mic_gain_db)
        staging = STAGING_DIR / f"rec_{datetime.now():%Y%m%d_%H%M%S}"
        try:
            self.recorder.start(spec, staging)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Enregistrement", f"Démarrage impossible :\n{exc}")
            return
        self.refresh_source_label(spec)
        self._push_info()  # ce qui a été saisi avant le départ part dans le sidecar
        self.recording_started.emit()

    def _stop(self) -> None:
        self._info_timer.stop()
        self._push_info()  # dernière frappe comprise
        try:
            result: RecordingResult = self.recorder.stop()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Enregistrement", f"Arrêt impossible :\n{exc}")
            return
        self._vu.reset()
        # champs vidés AVANT d'émettre : « Reprendre l'enregistrement » les restaure depuis le
        # sidecar, et le cours suivant ne doit pas hériter de cette matière
        self._reset_info_fields()
        self.recording_finished.emit(result)

    # -- matière / titre / langue du cours ------------------------------------
    def current_info(self) -> dict:
        b = self._lang_group.checkedButton()
        return {
            "matiere": self._matiere.currentText().strip(),
            "titre": self._titre.text().strip(),
            "langue": b.property("langue") if b is not None else "fr",
        }

    def _push_info(self) -> None:
        if self.recorder.state in (RecorderState.RECORDING, RecorderState.PAUSED):
            self.recorder.set_info(**self.current_info())

    def _set_langue(self, langue: str) -> None:
        for b in self._lang_group.buttons():
            b.setChecked(b.property("langue") == langue)

    def _on_lang_clicked(self, _button) -> None:
        self._lang_touched = True
        self._info_timer.start()

    def _on_matiere_changed(self, text: str) -> None:
        self._info_timer.start()
        if self._lang_touched or not text.strip() or self.store is None:
            return
        langue = self.store.last_langue(text)  # langue du dernier cours de cette matière
        if langue in ("fr", "en"):
            self._set_langue(langue)

    def _reset_info_fields(self) -> None:
        for w in (self._matiere, self._titre):
            w.blockSignals(True)
        self._matiere.setCurrentText("")
        self._titre.clear()
        for w in (self._matiere, self._titre):
            w.blockSignals(False)
        self._lang_touched = False
        self._set_langue("en" if self.cfg.default_langue == "en" else "fr")

    def _restore_info(self, info: dict) -> None:
        """Remet dans les champs ce qui avait été saisi (reprise d'un enregistrement)."""
        for w in (self._matiere, self._titre):
            w.blockSignals(True)
        self._matiere.setCurrentText(str(info.get("matiere") or ""))
        self._titre.setText(str(info.get("titre") or ""))
        for w in (self._matiere, self._titre):
            w.blockSignals(False)
        if info.get("langue") in ("fr", "en"):
            self._set_langue(info["langue"])
            self._lang_touched = True

    def refresh_matieres(self) -> None:
        """Après les Réglages : liste de matières à jour, saisie en cours conservée."""
        current = self._matiere.currentText()
        self._matiere.blockSignals(True)
        self._matiere.clear()
        self._matiere.addItems(self.cfg.matieres)
        self._matiere.setCurrentText(current)
        self._matiere.blockSignals(False)

    def resume_recording(self, staging_dir) -> bool:
        """Reprend un enregistrement suspendu (session précédente), avec les mêmes sources
        qu'au départ (lues dans le sidecar). Renvoie True si OK."""
        try:
            side = json.loads((staging_dir / SIDECAR).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            side = {}
        cap = side.get("capture") or {"mic": True, "system": "off"}  # schema 1 : micro seul
        system = cap.get("system", "off")
        mode = ("both" if cap.get("mic", True) else "system") if system != "off" else "mic"
        spec = self._build_spec(mode, system if system != "off" else "all", cap.get("apps", []))
        if spec is None:
            return False
        if spec.has_mic and winmic.is_muted() is True:
            winmic.set_muted(False)
        self.recorder.set_gain_db(self.cfg.mic_gain_db)
        try:
            self.recorder.resume_recording(spec, staging_dir)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Reprendre", f"Reprise impossible :\n{exc}")
            return False
        self.refresh_source_label(spec)
        self._restore_info(self.recorder.info)
        self.recording_started.emit()
        return True

    def suspend(self):
        """Ferme le fichier mais garde l'enregistrement reprenable. Renvoie le staging."""
        self._info_timer.stop()
        self._push_info()
        try:
            path = self.recorder.suspend()
        except Exception:  # noqa: BLE001
            return None
        self._vu.reset()
        self._reset_info_fields()  # restaurés depuis le sidecar à la reprise
        return path

    def _on_marker(self) -> None:
        offset = self.recorder.add_marker()
        if offset is None:
            return
        self._marker_btn.setText(f"＋  Marqueur  ({self.recorder.marker_count})")
        self._flash(self._marker_btn)

    def _toggle_pause_if_recording(self) -> None:
        if self.is_recording():
            self.recorder.toggle_pause()

    # -- vue ---------------------------------------------------------
    def _on_tick(self, seconds: float) -> None:
        self._chrono.setText(RecordingMeta.hhmmss(seconds))

    def _apply_state(self, state: str) -> None:
        recording = state in (RecorderState.RECORDING, RecorderState.PAUSED)
        paused = state == RecorderState.PAUSED

        self._record_btn.setText("■  Arrêter" if recording else "●  Enregistrer")
        self._record_btn.setProperty("recording", recording)
        self._restyle(self._record_btn)

        self._pause_btn.setEnabled(recording)
        self._marker_btn.setEnabled(recording)
        supported = winloopback.is_supported()
        for b in self._mode_group.buttons():
            b.setEnabled(not recording and (supported or b.property("mode") == "mic"))
        self._choose_btn.setEnabled(not recording and supported)
        self._pause_btn.setText("▶  Reprendre" if paused else "⏸  Pause")
        self._pause_btn.setProperty("paused", paused)
        self._restyle(self._pause_btn)

        if state == RecorderState.RECORDING:
            self._sub.setText("●  Enregistrement en cours")
        elif state == RecorderState.PAUSED:
            self._sub.setText("⏸  En pause")
        else:
            self._chrono.setText("00:00:00")
            self._sub.setText("Prêt")
            self._marker_btn.setText("＋  Marqueur")
            self._vu.reset()
            self._alert.setVisible(False)
            self.refresh_source_label()

        self.state_changed.emit(state)

    def _on_silence(self, silent: bool) -> None:
        self._alert.setVisible(silent)
        mic = self.recorder.spec.has_mic
        if silent:
            self._alert.setText(
                "⚠  AUCUN SON DÉTECTÉ\n"
                + ("micro coupé ou mauvais périphérique ?" if mic
                   else "l'appli choisie joue-t-elle du son ?")
            )
        if self.recorder.state == RecorderState.RECORDING:
            self._sub.setStyleSheet(
                f"color:{COLORS['rec']};font-weight:700;" if silent else ""
            )
            self._sub.setText(
                ("⚠  micro muet — vérifie !" if mic else "⚠  aucun son de l'ordi — vérifie !")
                if silent else "●  Enregistrement en cours"
            )
        self.silence_alert.emit(silent)

    def _on_glitch(self, total: int) -> None:
        self._alert.setVisible(True)
        self._alert.setText(
            f"⚠  {total} coupure(s) audio — CPU saturé.\n"
            "Décoche « transcription pendant l'enregistrement » (Réglages)."
        )
        self.glitch_alert.emit(total)

    def refresh_source_label(self, spec: CaptureSpec | None = None) -> None:
        """Sans `spec` : ce qui sera enregistré d'après la config ; avec : ce qui l'est."""
        if spec is not None:
            mode = ("both" if spec.has_mic else "system") if spec.mixed else "mic"
            scope = spec.system
            apps = sorted({exe for _pid, exe in spec.apps})
        else:
            mode, scope, apps = self._mode(), self.cfg.system_scope, self.cfg.capture_exes
        lines = []
        if mode in ("mic", "both"):
            try:
                device = pick_microphone(self.cfg.mic_name_hint, self.cfg.mic_device_id)
                lines.append(f"Micro : {device.name}")
            except RuntimeError:
                lines.append("Micro : aucun détecté")
        if mode in ("system", "both"):
            if scope == "apps" and apps:
                names = ", ".join(a.removesuffix(".exe").removesuffix(".EXE") for a in apps)
                lines.append(f"Son de : {names}")
            else:
                lines.append("Son de l'ordi : tout")
        self._mic.setText("\n".join(lines))

    def _on_error(self, message: str) -> None:
        QMessageBox.warning(self, "Audio", message)

    @staticmethod
    def _restyle(w) -> None:
        w.style().unpolish(w)
        w.style().polish(w)

    def _flash(self, widget) -> None:
        widget.setStyleSheet("background:#2f6b3a;border:1px solid #22c55e;")
        from PySide6.QtCore import QTimer

        QTimer.singleShot(220, lambda: widget.setStyleSheet(""))
