# Configuration

Toute la configuration est dans **`config.json`**, à la racine d'Amphi (ignoré par git). Il
est écrit par les Réglages ; on peut l'éditer à la main, Amphi fermé. Une clé inconnue est
ignorée ; une clé absente prend sa valeur par défaut (`amphi/config.py`).

## Rangement

| Clé | Défaut | Rôle |
|---|---|---|
| `courses_root` | `OneDrive\Cours` (détecté) | racine des cours |
| `niveau` | — | sous-dossier du niveau (`B3`…) |
| `matieres` | — | liste des matières proposées (scan + ajouts manuels) |
| `matiere_prompts` | `{}` | prompt initial Whisper par matière |
| `recordings_subdir` | `Enregistrements` | sous-dossier des enregistrements dans chaque matière |

Chemin d'un enregistrement :
`<courses_root>\<niveau>\<matière>\<recordings_subdir>\<date>_<titre>\`. Un niveau ou une
matière vide donne `Divers`.

Tout sous-dossier d'un niveau est une matière (import, relais entre PC, index des thèmes),
`Divers` compris, sauf ceux qui commencent par `.` (`.git`, `.claude`…).

## Audio

| Clé | Défaut | Rôle |
|---|---|---|
| `mic_name_hint` | `""` | sous-chaîne pour choisir le micro ; vide = entrée par défaut de Windows |
| `mic_device_id` | `null` | périphérique imposé (sinon `mic_name_hint`, puis entrée par défaut) |
| `mic_gain_db` | `0` | gain numérique à la capture (0 à 24 dB), micro uniquement |
| `capture_mode` | `mic` | `mic`, `system` (son de l'ordi) ou `both` (les deux mélangés) |
| `system_scope` | `all` | `all` (tout le son sauf Amphi) ou `apps` (applis de `capture_exes`) |
| `capture_exes` | `[]` | applis à capter, par nom d'exe (ex. `["chrome.exe", "Teams.exe"]`) |
| `keep_audio_format` | `flac` | `flac`, `wav` ou `opus` (`none` est traité comme `flac` : l'autre PC a besoin de l'audio) |
| `sample_rate` | `16000` | fréquence enregistrée dans les métadonnées (la capture se fait à la fréquence native du micro, ou à 48 kHz avec le son de l'ordi) |

## Comportement

| Clé | Défaut | Rôle |
|---|---|---|
| `ac_only` | `true` | transcrire et résumer seulement sur secteur |
| `prevent_sleep` | `true` | bloquer la veille pendant un enregistrement |
| `transcribe_while_recording` | `true` | le worker continue pendant une capture |
| `default_langue` | `fr` | langue proposée à la validation |

## Fenêtre

| Clé | Défaut | Rôle |
|---|---|---|
| `always_on_top` | `false` | toujours au-dessus |
| `window_geometry_b64`, `window_state_b64`, `splitter_state_b64` | — | état de la fenêtre (géré par Amphi) |
| `onboarding_done` | `false` | masque les bandeaux de première configuration |

## `engine` — transcription

| Clé | Défaut | Rôle |
|---|---|---|
| `model` | `large-v3-turbo` | modèle faster-whisper |
| `device` | `auto` | `auto` = GPU NVIDIA (CUDA) si utilisable, sinon CPU ; `cuda` = GPU obligatoire (erreur sinon) ; `cpu` = jamais le GPU |
| `gpu_compute_type` | `float16` | quantification sur GPU : `float16`, `int8_float16` (moins de VRAM) ou `float32` (benchmark) |
| `gpu_index` | `0` | numéro du GPU CUDA |
| `compute_type` | `int8` | quantification sur CPU : `int8`, `int8_float32` ou `float32` (benchmark) |
| `cpu_threads` | `8` | threads CPU, repli sans GPU (benchmark) |
| `beam_size` | `5` | largeur du faisceau |
| `vad_filter` | `true` | filtre de silences |
| `word_timestamps` | `true` | horodatage par mot |
| `normalize_speech` | `true` | normalisation de la parole avant Whisper |
| `benchmarked`, `benchmark_notes` | — | résultat du dernier benchmark |

## `gemini` — résumé et index (Claude, Gemini en repli)

Malgré son nom, la section règle toute l'IA du résumé et de l'index.

| Clé | Défaut | Rôle |
|---|---|---|
| `api_key` | `""` | clé Google AI Studio (en clair dans `config.json`) |
| `model` | `gemini-flash-latest` | modèle principal |
| `fallback_models` | liste | modèles de repli, dans l'ordre |
| `enabled` | `true` | active le résumé (inactif sans Claude ni clé Gemini) |
| `claude_enabled` | `true` | Claude Code en priorité, avant Gemini |
| `claude_pro_model` | `opus` | modèle de claudepro (`~\.claude-2`) |
| `claude_model` | `sonnet` | modèle de claude (compte par défaut) |
| `claude_timeout_s` | `600` | sans réponse au-delà : moteur suivant |
| `auto_after_transcription` | `true` | lancer le résumé seul après la transcription |
| `index_themes` | `true` | 2ᵉ requête : `INDEX.md` de la matière |
| `thinking_budget` | `4096` | `-1` dynamique, `0` désactivé |
| `prompt_override` | `""` | remplace le prompt système du résumé |
| `acknowledged_privacy` | `false` | avertissement « envoi en ligne » vu |

## `moodle`

| Clé | Défaut | Rôle |
|---|---|---|
| `enabled` | `false` | `true` une fois iCloud configuré |
| `base_url` | `https://moodle.ipsa.fr` | instance Moodle |
| `calendar_name` | `Moodle IPSA` | calendrier iCloud cible (créé s'il manque) |
| `sync_on_startup` | `true` | synchro silencieuse au lancement |
| `last_sync` | — | horodatage de la dernière synchro réussie |
| `docs_signales` | `[]` | plus utilisé (servait à ne pas rouvrir le rapport de synchro) |

## Fichiers locaux d'Amphi

Tous à la racine d'Amphi, ignorés par git :

| Fichier | Rôle |
|---|---|
| `config.json` | configuration (contient la clé Gemini) |
| `amphi.db` (+ `-wal`, `-shm`) | file d'attente et historique des enregistrements (SQLite) |
| `.staging\` | captures en cours et travail du worker, nettoyé après livraison |
| `logs\` | `amphi.log` (UI), `worker.log` (transcription), `moodle.log` (CLI) ; rotation 2 Mo × 5 |
| `.moodle_token`, `.moodle_ical_url` | secrets Moodle |
| `moodle_last.json` | dernier tableau de synchro Moodle |
| `.worker.lock`, `.worker.stop`, `.recording`, `.force_battery`, `.index.lock` | drapeaux entre processus (voir [architecture.md](architecture.md)) |
| `amphi\assets\` | icône générée |

À sauvegarder si on change de PC : `config.json` et `.moodle_token`. Les livrables (audio,
transcripts, résumés, index) sont dans OneDrive. `amphi.db` (file d'attente et historique) est
**local** : sur un nouveau PC ou après une réinstallation, il est vide, mais Amphi le
reconstruit au démarrage à partir des dossiers `<matière>\Enregistrements\*\meta.json` de
OneDrive (`amphi/library/importer.py`, lecture seule, sans doublon). Les cours importés
apparaissent « terminé » (ou « résumé échoué » s'il n'y a pas de `resume.md`, avec le bouton
« Relancer le résumé » : rien n'est envoyé à Gemini sans clic). Import manuel ou simulation :

```powershell
.\.venv\Scripts\python -m amphi.library.importer --dry-run     # voir sans écrire
.\.venv\Scripts\python -m amphi.library.importer               # niveau des Réglages
.\.venv\Scripts\python -m amphi.library.importer --all-levels  # B1, B2, B3…
```
