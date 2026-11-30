"""Choix du son de l'ordi à enregistrer : tout, ou seulement certaines applis/fenêtres."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
)

from ..audio.windows import CaptureTarget, list_capture_targets
from ..config import Config
from .theme import COLORS


class CaptureDialog(QDialog):
    """Accept → cfg.system_scope / cfg.capture_exes mis à jour (sauvegarde par l'appelant)."""

    def __init__(self, cfg: Config, parent=None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.setWindowTitle("Son de l'ordi à enregistrer")
        self.setMinimumWidth(460)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        self._all = QRadioButton("Tout le son de l'ordi (sauf Amphi)")
        self._apps = QRadioButton("Seulement ces fenêtres / applis :")
        root.addWidget(self._all)
        root.addWidget(self._apps)

        self._list = QListWidget()
        self._list.setMinimumHeight(220)
        root.addWidget(self._list)

        row = QHBoxLayout()
        note = QLabel(
            "Windows capte le son par appli, pas par onglet : cocher une fenêtre de "
            "navigateur enregistre tous ses onglets. 🔊 = joue du son en ce moment."
        )
        note.setWordWrap(True)
        note.setStyleSheet(f"color:{COLORS['dim']};font-size:11px;")
        row.addWidget(note, 1)
        refresh = QPushButton("Actualiser")
        refresh.clicked.connect(self._fill)
        row.addWidget(refresh, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(row)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._apps.toggled.connect(self._list.setEnabled)
        self._list.itemChanged.connect(lambda _i: self._apps.setChecked(True))
        (self._apps if cfg.system_scope == "apps" else self._all).setChecked(True)
        self._list.setEnabled(self._apps.isChecked())
        self._fill()

    def _checked_exes(self) -> list[str]:
        out = []
        for i in range(self._list.count()):
            item = self._list.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                out.append(item.data(Qt.ItemDataRole.UserRole))
        return out

    def _fill(self) -> None:
        keep = {e.casefold() for e in (self._checked_exes() if self._list.count()
                                        else self.cfg.capture_exes)}
        self._list.blockSignals(True)
        self._list.clear()
        try:
            targets = list_capture_targets()
        except Exception as exc:  # noqa: BLE001
            targets = []
            self._list.addItem(f"(liste des fenêtres impossible : {exc})")
        seen: set[str] = set()
        for t in targets:
            key = t.exe.casefold()
            if key in seen:  # deux instances d'une même appli : une seule ligne (même exe)
                continue
            seen.add(key)
            item = QListWidgetItem(_describe(t))
            item.setData(Qt.ItemDataRole.UserRole, t.exe)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                Qt.CheckState.Checked if key in keep else Qt.CheckState.Unchecked
            )
            item.setToolTip("\n".join(t.titles) or t.exe)
            self._list.addItem(item)
        self._list.blockSignals(False)

    def _accept(self) -> None:
        exes = self._checked_exes()
        if self._apps.isChecked() and not exes:
            self._all.setChecked(True)  # rien de coché = tout le son
        self.cfg.system_scope = "apps" if self._apps.isChecked() else "all"
        if exes:
            self.cfg.capture_exes = exes
        self.accept()


def _describe(t: CaptureTarget) -> str:
    head = ("🔊  " if t.playing else "      ") + t.app_name
    if not t.titles:
        return f"{head}  —  sans fenêtre"
    first = t.titles[0] if len(t.titles[0]) <= 60 else t.titles[0][:57] + "…"
    more = f"  (+{len(t.titles) - 1})" if len(t.titles) > 1 else ""
    return f"{head}  —  {first}{more}"
