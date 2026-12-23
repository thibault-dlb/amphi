# Architecture

Python 3.11+, interface Qt (PySide6), Windows uniquement (API `kernel32`, Gestionnaire
d'identifiants).

## Arborescence

```
amphi/
  app.py            point d'entrée : instance unique (QLocalServer), AppUserModelID, fenêtre
  config.py         dataclasses de config.json (sans dépendance lourde : lu aussi par le worker)
  models.py         Status (cycle de vie), Marker, RecordingMeta
  paths.py          emplacements (APP_DIR, base, staging, drapeaux), nommage des dossiers
  power.py          secteur / batterie, blocage de la veille (ctypes)
  logging_setup.py  journaux par processus, rotation
  audio/
    recorder.py     capture (micro / son de l'ordi / les deux) : pause sans coupure,
                    marqueurs, sidecar anti-crash
    mixer.py        tampons anti-gigue + thread qui mélange les sources à 48 kHz
    winloopback.py  son d'un arbre de processus (WASAPI process loopback, comtypes)
    windows.py      fenêtres / applis captables, applis qui jouent du son
    devices.py      liste et choix du micro
    winmic.py       état muet / niveau du micro Windows (COM)
    encode.py       ffmpeg : FLAC/Opus, réparation WAV, découpe, normalisation
  transcribe/
    worker.py       processus de transcription (file, reprise, pool des résumés)
    engine.py       enveloppe faster-whisper (GPU/CPU, repli, annulation, segments)
    cuda.py         détection du GPU NVIDIA, DLL cuBLAS/cuDNN venues de pip
    markdown.py     transcript.md (en-tête YAML, paragraphes, marqueurs)
    summarize.py    chaîne Claude → Gemini (generate_any), appels Gemini, resume.md
    claude_cli.py   appel de claude.exe sans fenêtre (claudepro, claude)
    themes.py       index des thèmes : prompt, fusion, INDEX.md, CLI de rattrapage
  library/
    store.py        base SQLite partagée (mode WAL)
    scan.py         découverte des niveaux et matières dans OneDrive\Cours
    relay.py        relais entre deux PC via OneDrive : dépôt, verrou par PC, prise en charge,
                    premier fini gagne, copies de conflit
    importer.py     historique : recrée les lignes de la file à partir des cours déjà livrés
    retranscribe.py retranscription d'un cours depuis son archive audio
  moodle/
    client.py       API REST Moodle (lecture), nom de matière, sections Paris, relances réseau
    model.py        Devoir, EventSpec, EventInfo
    sync.py         synchro devoirs → calendrier (logique pure + run_sync), rapport
    icloud.py       calendrier iCloud par CalDAV
    secrets.py      identifiants Apple (keyring)
    fichiers.py     documents Moodle ↔ dossier local, registre .moodle_sync.json
    claude_launch.py  console Claude Code pour /maj-moodle
    __main__.py     CLI : python -m amphi.moodle sync
  ui/               fenêtre principale, tuiles (Moodle, enregistrement, file), dialogues
.claude/skills/maj-moodle/   skill Claude Code (SKILL.md + driver.py)
tools/
  benchmark.py      mesure le débit réel (GPU + CPU), écrit device / gpu_compute_type / compute_type / cpu_threads
  make_icon.py      génère l'icône
install.ps1         installation complète
run.pyw             lanceur sans console
```

## Processus

| Processus | Lancement | Rôle |
|---|---|---|
| UI | `run.pyw` / `python -m amphi` | fenêtre, capture audio, synchro Moodle (thread), lance le worker |
| Worker | `python -m amphi.transcribe.worker` | transcription (thread principal, GPU ou CPU), résumés et index (pool de threads, réseau) |
| Claude Code | bouton 📥 Récupérer | `/maj-moodle` dans une console PowerShell |

L'UI et le worker communiquent uniquement par la **base SQLite** et des **fichiers
drapeaux** ; aucun socket entre eux.

### Fichiers drapeaux

| Fichier | Posé par | Effet |
|---|---|---|
| `.worker.lock` | worker | un seul worker ; contient son PID, retiré s'il est périmé |
| `.worker.stop` | UI | le worker s'arrête proprement |
| `.recording` | UI | une capture est en cours (le worker s'efface si `transcribe_while_recording` est faux) |
| `.force_battery` | UI | transcrire malgré la batterie ; retiré quand la file est vide |
| `.index.lock` | worker / CLI | écriture de l'index des thèmes en cours |

Dans OneDrive, chaque dossier de cours peut contenir `.amphi\verrou-<PC>.json` (verrou du PC qui
transcrit, voir [transcription.md](transcription.md#deux-pc-via-onedrive)).

## Base SQLite (`amphi.db`)

Une table, `recordings`, en mode WAL (UI et worker y accèdent en même temps,
`busy_timeout` de 30 s).

| Colonnes | Contenu |
|---|---|
| `id`, `created_at`, `updated_at`, `status` | identité et état (voir [transcription.md](transcription.md)) |
| `titre`, `matiere`, `niveau`, `date`, `langue`, `duree_s`, `sample_rate`, `markers_json` | métadonnées saisies et mesurées |
| `staging_dir`, `target_dir`, `audio_path`, `transcript_path`, `resume_path` | chemins de travail et livrables |
| `progress`, `stage`, `checkpoint_s`, `error` | avancement affiché, point de reprise, dernière erreur |
| `engine_json` | réglages du moteur au moment de la validation, source de la capture (`capture`), auteurs du résumé et de l'index (`ia`) |

Ordre de service du worker : transcription entamée → en pause batterie → nouvelle
transcription → résumé ou index entamé → résumé à faire ; à égalité, le plus ancien d'abord.

## Parcours d'un enregistrement

1. `Recorder` écrit `.staging\rec_<…>\capture.wav` depuis un thread dédié (jamais dans le
   callback audio) et réécrit `recording.json` toutes les 2 s (avec les sources, clé `capture`,
   pour reprendre à l'identique).
   - Micro seul : le callback PortAudio alimente directement le writer.
   - Son de l'ordi : une `ProcessLoopbackSource` par appli (mode INCLUDE de son arbre de
     processus) ou une seule en mode EXCLUDE du processus d'Amphi pour « tout le son ». Chaque
     source et le micro remplissent un `FrameBuffer` ; le `Mixer` les somme toutes les 20 ms sur
     l'horloge système (silence si une source ne livre rien, rognage si elle dérive).
   Matière, titre et langue saisis pendant la capture sont dans la clé `info` du sidecar.
2. À la validation (automatique après 10 s si la matière est renseignée), une ligne `queued` est
   ajoutée dans `amphi.db` ; l'UI lance le worker et dépose l'audio sur OneDrive (`relay.deposit`).
   Toutes les 30 s, `relay.sync_tick` (thread) dépose ce qui manque, prend en charge les cours
   de l'autre PC (dossier de travail `.staging\relay_<id>` qui pointe vers l'audio) et met à jour
   les lignes (« pris par / terminé par <PC> »).
3. Le worker transcrit (`segments.jsonl` après chaque segment), écrit `transcript.md`, puis
   **livre** : audio archivé, `transcript.md` et `meta.json` dans le dossier de la matière
   (statut `transcribed`).
4. Le pool de résumés appelle Claude (Gemini en repli) : `resume.md`, puis l'index des thèmes. Statut `done`,
   le dossier de staging est supprimé (avec relances si un fichier est encore verrouillé ; sinon
   balayé au prochain démarrage).

## Dépendances

| Paquet | Usage |
|---|---|
| `faster-whisper`, `av` (<17) | transcription ; PyAV 17+ casse faster-whisper 1.2.1 |
| `nvidia-cublas-cu12`, `nvidia-cudnn-cu12` | bibliothèques CUDA pour CTranslate2 (GPU NVIDIA), sans toolkit CUDA |
| `PySide6` | interface |
| `sounddevice`, `soundfile`, `numpy` | capture, écriture WAV, niveaux |
| `psutil` | priorité du worker, verrou, benchmark, processus racine des applis captées |
| `comtypes` | capture du son de l'ordi (WASAPI process loopback, sessions audio) |
| `google-genai` | Gemini (facultatif à l'usage) |
| `httpx` | API Moodle |
| `caldav`, `icalendar` | agenda iCloud |
| `keyring` | identifiants Apple |

Outils externes : `ffmpeg` / `ffprobe` (PATH), `claude` (facultatif).
