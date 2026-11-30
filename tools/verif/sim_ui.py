"""Tuile d'enregistrement, dialogue de classement, classement automatique (Qt hors écran).

Racines et bases temporaires : rien n'est écrit dans OneDrive ni dans .staging.
"""
import json, os, sys, tempfile, types
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # racine du dépôt
from PySide6.QtWidgets import QApplication

app = QApplication([])
from amphi.audio.recorder import RecorderState, RecordingResult
from amphi.config import Config
from amphi.library.store import Store
from amphi.models import RecordingMeta
from amphi.ui.recorder_pane import RecorderPane
from amphi.ui.validate_dialog import ValidateDialog
from amphi.ui.main_window import MainWindow

fails = []


def check(label, cond):
    print(("OK   " if cond else "ECHEC"), label)
    if not cond:
        fails.append(label)


tmp = Path(tempfile.mkdtemp(prefix="amphi_simui_"))
cfg = Config(); cfg.courses_root = str(tmp / "Cours"); cfg.niveau = "B3"; cfg.matieres = ["Maths", "Physique"]
store = Store(tmp / "t.db")
meta = RecordingMeta(titre="x", matiere="Physique", niveau="B3", date="2026-12-01", langue="en")
store.add(meta, staging_dir=tmp / "s", target_dir=tmp / "t", engine={})

pane = RecorderPane(cfg, store)
check("tuile : champs vides au départ", pane.current_info() == {"matiere": "", "titre": "", "langue": "fr"})
pane._matiere.setCurrentText("Physique")
check("tuile : langue du dernier cours de la matière (en)", pane.current_info()["langue"] == "en")
pane._set_langue("fr"); pane._on_lang_clicked(None)
pane._matiere.setCurrentText("Maths"); pane._matiere.setCurrentText("Physique")
check("tuile : langue choisie à la main conservée", pane.current_info()["langue"] == "fr")
pane._titre.setText("Chapitre 3")
check("tuile : titre lu", pane.current_info()["titre"] == "Chapitre 3")

# sidecar : set_info écrit dans recording.json (staging temporaire, aucune capture démarrée)
staging = tmp / "rec_test"; staging.mkdir()
rec = pane.recorder
rec._staging_dir = staging; rec._state = RecorderState.RECORDING
rec._sr = 48000
pane._push_info()
side = json.loads((staging / "recording.json").read_text(encoding="utf-8"))
check("sidecar : info écrite", side["info"] == {"matiere": "Physique", "titre": "Chapitre 3", "langue": "fr"})
pane._titre.setText("Chapitre 4"); pane._push_info()
check("sidecar : info mise à jour", json.loads((staging / "recording.json").read_text(encoding="utf-8"))["info"]["titre"] == "Chapitre 4")

# restauration (reprise) puis remise à zéro
pane._reset_info_fields()
check("tuile : champs vidés après l'arrêt", pane.current_info() == {"matiere": "", "titre": "", "langue": "fr"})
pane._restore_info(side["info"])
check("tuile : champs restaurés depuis le sidecar", pane.current_info() == side["info"])
pane.refresh_matieres()
check("tuile : refresh_matieres garde la saisie", pane.current_info()["matiere"] == "Physique")

# dialogue pré-rempli
res = RecordingResult(staging_dir=staging, wav_path=staging / "capture.wav", duration_s=60.0, sample_rate=16000,
                      info={"matiere": "Maths", "titre": "Algèbre", "langue": "en"})
dlg = ValidateDialog(cfg, res, store)
check("dialogue : matière/titre/langue pré-remplis",
      (dlg._matiere.currentText(), dlg._titre.text(), dlg._en.isChecked()) == ("Maths", "Algèbre", True))
dlg._on_accept()
check("dialogue : validation directe", dlg.result_meta is not None and dlg.result_meta.titre == "Algèbre"
      and dlg.result_meta.matiere == "Maths" and dlg.result_meta.langue == "en")
dlg2 = ValidateDialog(cfg, RecordingResult(staging_dir=staging, wav_path=staging / "c.wav", duration_s=1, sample_rate=16000), store)
check("dialogue sans info : vide comme avant", dlg2._matiere.currentText() == "" and dlg2._titre.text() == "")

# classement automatique (logique pure)
fake = types.SimpleNamespace(cfg=cfg)
m = MainWindow._auto_meta(fake, res)
check("auto : meta construite", m is not None and (m.matiere, m.niveau, m.titre, m.langue) == ("Maths", "B3", "Algèbre", "en"))
res2 = RecordingResult(staging_dir=staging, wav_path=staging / "c.wav", duration_s=1, sample_rate=16000,
                       info={"matiere": "Maths", "titre": "", "langue": "fr"})
m2 = MainWindow._auto_meta(fake, res2)
check("auto : titre vide -> « Cours <date> »", m2 is not None and m2.titre.startswith("Cours 20"))
check("auto : pas de matière -> dialogue", MainWindow._auto_meta(fake, RecordingResult(
    staging_dir=staging, wav_path=staging / "c.wav", duration_s=1, sample_rate=16000, info={"titre": "x"})) is None)
cfg_sans_niveau = Config(); cfg_sans_niveau.niveau = ""
check("auto : pas de niveau -> dialogue", MainWindow._auto_meta(types.SimpleNamespace(cfg=cfg_sans_niveau), res) is None)

print("\nRESULTAT :", "tout est OK" if not fails else f"{len(fails)} échec(s) : {fails}")
sys.exit(1 if fails else 0)
