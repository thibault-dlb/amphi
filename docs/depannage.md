# Dépannage

Premier réflexe : les journaux dans `logs\` — `amphi.log` (interface, synchro Moodle),
`worker.log` (transcription, résumés), `moodle.log` (ligne de commande Moodle).

## Enregistrement

| Symptôme | Cause probable / solution |
|---|---|
| Alerte « plus aucun signal micro » | micro coupé (touche muet, Réglages Windows) ou mauvais périphérique : Réglages → Micro & moteur |
| Son trop faible | augmenter `mic_gain_db` ; `normalize_speech` aide aussi la transcription |
| Son de l'ordi : on entend tous les onglets | normal : Windows capte par appli ; isoler la vidéo dans un autre navigateur |
| Son de l'ordi : l'appli cochée reste muette | elle joue son son depuis un autre processus : dans **Choisir…**, cocher la ligne 🔊 correspondante (ex. `AMPLibraryAgent`), ou « tout le son » |
| Boutons « Ordi » / « Les deux » grisés | Windows trop ancien (build 20348+ requis) ou `comtypes` absent : relancer `install.ps1` |
| « Ce micro ne sait pas enregistrer à 48000 Hz » | en mode mixte, choisir un micro « Windows WASAPI » dans Réglages → Micro & moteur |
| Compteur de pertes audio qui monte | CPU saturé : désactiver `transcribe_while_recording` pendant les cours |
| Amphi a planté pendant un cours | relancer : l'enregistrement est retrouvé dans `.staging\` et proposé au classement |

## Transcription

| Symptôme | Cause probable / solution |
|---|---|
| Reste « en pause (batterie) » | brancher le secteur, ou « ⚡ Transcrire maintenant (batterie) » |
| Reste « en attente » sans démarrer | worker arrêté ou bloqué : voir `worker.log` ; supprimer `.worker.lock` si aucun processus Python du worker ne tourne |
| « échec transcription » | lire l'erreur dans la file et `worker.log`, puis « Réessayer » |
| Texte inventé sur les silences | vérifier que `vad_filter` est actif |
| Termes techniques mal transcrits | ajouter `vocabulaire.txt` ou un prompt de matière (voir [transcription.md](transcription.md)) |
| Trop lent | garder `large-v3-turbo`, baisser `beam_size`, relancer le benchmark ; vérifier dans `worker.log` que le modèle est chargé « sur GPU » |
| `worker.log` : « Pas de GPU exploitable … — CPU » | la ligne indique pourquoi : wheels `nvidia-cublas-cu12` / `nvidia-cudnn-cu12` absents (`pip install -r requirements.txt`), pilote NVIDIA trop ancien ou absent |
| `worker.log` : « GPU inutilisable … — repli sur le CPU » | le modèle n'a pas pu se charger sur le GPU (souvent mémoire saturée : 4 Go de VRAM) ; fermer les applications gourmandes, ou `gpu_compute_type` = `int8_float16`, ou `model` plus petit |
| `worker.log` : « Erreur GPU en cours de transcription … bascule sur CPU » | CUDA a échoué en route ; le job reprend seul sur CPU depuis son checkpoint. Si ça se répète, mettre `device` à `cpu` ou mettre à jour le pilote |
| « GPU demandé mais indisponible » | `device` vaut `cuda` et le GPU est inutilisable : repasser sur `auto`, ou corriger la cause indiquée dans le message |

## Deux PC (OneDrive)

| Symptôme | Cause probable / solution |
|---|---|
| L'autre PC ne prend pas mon cours | il doit être allumé avec Amphi lancé, même niveau dans les Réglages ; attendre la synchro OneDrive et une minute ; vérifier que `audio.flac` et `meta.json` sont bien dans le dossier du cours |
| « pris par <PC> » qui ne bouge plus | l'autre PC est en veille : son verrou est ignoré au bout de 10 min sans signe de vie |
| Un cours transcrit deux fois | normal si les PC étaient hors ligne : le premier fini est gardé, l'autre jeu de fichiers est supprimé |
| Fichiers `transcript-<PC>.md` dans un cours | copies de conflit OneDrive : Amphi les résout au passage suivant (attendre 1 min, 1 h si le PC gagnant est éteint) |
| Dossier `.amphi` dans un cours | verrous du relais : sans danger, retirés par Amphi |

## Résumé et index

| Symptôme | Cause probable / solution |
|---|---|
| « résumé échoué » avec 503 / saturé | Gemini saturé : « Relancer le résumé » plus tard ; ajuster `fallback_models` |
| Quota du jour épuisé | attendre le lendemain, ou un autre modèle de repli |
| Pas de résumé du tout | pas de clé, `enabled` ou `auto_after_transcription` désactivé, ou transcript trop court |
| `INDEX.md` absent | `index_themes` désactivé, ou lancer `python -m amphi.transcribe.themes --all` |

## Moodle et agenda

| Message | Cause / solution |
|---|---|
| `Moodle injoignable : [Errno 11001] getaddrinfo failed` | le nom `moodle.ipsa.fr` n'a pas pu être résolu : pas d'Internet à ce moment (Wi-Fi qui se reconnecte, coupure). Amphi a déjà retenté 5 fois ; relancer « Synchroniser ». Si Internet marche, vérifier DNS / VPN |
| `Moodle injoignable : …` (autre erreur réseau) | coupure ou Moodle en panne ; réessayer plus tard |
| « token Moodle expiré » / « Token Moodle introuvable » | refaire l'étape A (README) |
| « Identifiants iCloud refusés » | refaire un mot de passe d'app Apple (étape B) |
| Moodle HTTP 4xx/5xx | problème côté Moodle ; réessayer plus tard |
| Un cours n'apparaît pas | le compte n'y est pas inscrit, ou ce n'est pas un cours de l'année courante |
| Les documents d'un cours vont dans un dossier inattendu | le nom du dossier vient du nom Moodle : ajouter une exception dans `MATIERES_FORCEES` (voir [moodle.md](moodle.md)) |
| Menu Moodle absent | Amphi n'a pas été relancé après une mise à jour : Quitter depuis l'icône de notification, puis rouvrir |
| 📥 Récupérer ne fait rien | la commande `claude` est introuvable dans le PATH |

Tester sans rien écrire :

```powershell
.\.venv\Scripts\python -m amphi.moodle sync --no-icloud   # lit Moodle, sans iCloud
.\.venv\Scripts\python -m amphi.moodle sync --dry-run     # simule contre le vrai agenda
```
