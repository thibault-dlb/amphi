# Amphi

Enregistreur de cours + transcription locale (Faster-Whisper) + résumé automatique
(Claude, Gemini en repli). Adapté à un **Dell XPS 15 9510** (i7-11800H, 32 Go, **GPU NVIDIA RTX 3050 Ti
Laptop 4 Go**) : transcription sur GPU (CUDA) avec repli automatique sur CPU, fenêtre
Windows classique, rangement dans `OneDrive\Cours\<Niveau>\<Matière>\`.

Documentation détaillée : [`docs/`](docs/README.md).

## Installation

```powershell
cd $env:USERPROFILE\amphi
powershell -ExecutionPolicy Bypass -File install.ps1
```

Options : `-Quick` (benchmark court), `-SkipBenchmark`, `-SkipModel`.

Le script crée `.venv`, installe les dépendances (dont cuBLAS/cuDNN pour le GPU, via pip :
pas de toolkit CUDA ni de droits administrateur), télécharge le modèle (`large-v3-turbo`,
~1,6 Go), mesure la vitesse GPU et CPU sur la machine, et pose un raccourci **Amphi** sur le
Bureau et dans le menu Démarrer.

## Premier lancement

1. Ouvre **Réglages** (⚙ dans la barre de titre).
2. **Rangement** : vérifie le dossier des cours, choisis ton **niveau**, clique
   « Scanner les matières ».
3. **Résumé IA** (facultatif) : par défaut, Claude Code fait le résumé et l'index
   (`claudepro` avec Opus, puis `claude` avec Sonnet), sans clé API. En repli, colle une clé
   API Gemini créée sur
   <https://aistudio.google.com/apikey>, puis « Tester ».
   ⚠️ L'abonnement **Google AI Plus ne fournit pas** de clé — c'est un produit
   développeur distinct, gratuit pour les modèles Flash.
   Modèle par défaut : `gemini-flash-latest`. En cas de saturation Google (503, 504, délai dépassé)
   ou de quota du jour épuisé, l'app bascule seule sur `gemini-3.5-flash`, `gemini-3.7-flash`,
   `gemini-3-flash-preview` puis `gemini-flash-lite-latest` ; si tout est
   saturé, le résumé est reporté (bouton « Relancer le résumé » dans la file).

## Usage

Fenêtre Windows normale : redimensionnable, `Win`+flèches (snap), minimisation,
menus **Fichier** / **Affichage**, icône dans la zone de notification.

Au lancement, l'app s'ouvre centrée sur l'écran principal (trois tuiles Moodle /
Enregistrement / File d'attente côte à côte), ou à la dernière position enregistrée.

| Action | Où |
|---|---|
| Démarrer / arrêter | gros bouton rouge |
| Pause / reprise | bouton **⏸** ou `Ctrl+P` |
| Marqueur « important » | bouton **＋** ou `Ctrl+M` |
| Classer à l'arrêt | dialogue matière / titre / date / langue |
| Suivi transcription | panneau de droite |
| Réglages | menu **Fichier** ou `Ctrl+,` |
| Toujours au-dessus | menu **Affichage** |
| Synchroniser les devoirs Moodle → agenda Apple | bouton **⟳ Synchroniser Moodle** (tuile « MOODLE », à gauche) ou `Ctrl+D` |

À l'arrêt, l'enregistrement part en file. La transcription (puis le résumé) se
lance **quand le laptop est sur secteur** ; sur batterie elle se met en pause et
reprend au branchement, sans reperdre le travail déjà fait.

### Vitesse (mesurée sur le XPS 15, `large-v3-turbo`, beam 5, échantillon de français technique de 55 s)

| Calcul | RTF | 1 h 30 de cours ≈ | Mémoire |
|---|---|---|---|
| **GPU RTX 3050 Ti, `int8_float16`** (**défaut mesuré**) | **0,04** (22,9× temps réel) | **~4 min** | 1,2 Go de VRAM |
| GPU RTX 3050 Ti, `float16` | 0,05 (20,4×) | ~4,5 min | 2,2 Go de VRAM |
| CPU i7-11800H, `int8`, 8 threads (repli) | 0,38 (2,65×) | ~34 min | 2,1 Go de RAM |
| CPU, `int8`, 4 threads | 0,51 (1,96×) | ~46 min | 2,0 Go de RAM |
| CPU, `int8`, 12 threads | 0,39 (2,55×) | ~35 min | 2,1 Go de RAM |

Le GPU est ~9× plus rapide que le CPU. Le calcul est en **Auto** : GPU NVIDIA s'il est
utilisable, sinon CPU, avec repli automatique si CUDA échoue (au chargement du modèle ou en
cours de route : la transcription reprend alors sur CPU depuis son checkpoint). Réglages >
Micro & moteur > Calcul permet de forcer GPU ou CPU. Avec 4 Go de VRAM, `large-v3` n'est
envisageable qu'en `int8_float16` (non mesuré ici) ; `large-v3-turbo` reste le choix par
défaut (même texte sur du cours d'ingénierie). Baisser le *beam size* à 1–2 accélère encore
(léger coût en précision).

Résultat dans `OneDrive\Cours\<Niveau>\<Matière>\Enregistrements\<date>_<titre>\` :

```
audio.flac       enregistrement recompressé sans perte
transcript.md    transcription horodatée + marqueurs
resume.md        plan + synthèse + formules (Claude, ou Gemini en repli)
meta.json        métadonnées
```

### Index des thèmes

Après le résumé, une 2ᵉ requête IA met à jour l'index des thèmes de la matière, pensé pour
qu'un agent IA (Claude Code…) retrouve où chaque notion est traitée sans relire les transcripts :

```
<Matière>\INDEX.md                          thèmes → passages (cours, lignes du transcript, nature, note)
<Matière>\Enregistrements\index_themes.json données de l'index (ne pas éditer)
```

Le modèle reçoit la liste des thèmes déjà indexés et le transcript du nouveau cours, lignes
numérotées ; il ne renvoie que l'apport de ce cours, que l'app fusionne dans l'index. Les
références des cours précédents ne repassent jamais par le modèle. Désactivable dans
Réglages > Résumé IA. En cas d'échec, bouton « Relancer l'index » dans la file.

Cours transcrits avant l'activation : Réglages > Résumé IA > « Indexer les cours déjà
transcrits… », ou

```powershell
.\.venv\Scripts\python -m amphi.transcribe.themes --all   # --matiere NOM · --force · --dry-run
```

## Devoirs Moodle → agenda Apple

Amphi copie les devoirs Moodle (IPSA, **campus Paris uniquement**) dans un calendrier iCloud
« Moodle IPSA », visible sur l'iPhone, avec 3 rappels (J-3, J-1, 3 h avant). Un devoir rendu
reste dans l'agenda, marqué ✅, sans rappel. Deux connexions à faire une seule fois : Moodle,
puis Apple.

### Étape A — Connexion à Moodle (token)

Le token se récupère par le navigateur, car la connexion IPSA passe par le compte Microsoft
(Office 365). Les étapes valent pour Opera, Chrome ou Edge.

1. Ouvrir le navigateur et se connecter normalement sur **https://moodle.ipsa.fr** (bouton
   Office 365, compte Microsoft IPSA). Attendre d'être sur le tableau de bord.
2. Dans un **nouvel onglet** du même navigateur, ouvrir cette adresse (une seule ligne) :

   ```
   https://moodle.ipsa.fr/admin/tool/mobile/launch.php?service=moodle_mobile_app&passport=12345&urlscheme=moodlemobile&confirmed=1
   ```

   Une page Moodle « Votre enregistrement a été confirmé » s'affiche, avec un bouton pour
   lancer l'application. **Ne pas cliquer dessus.**
3. Sur cette page, faire **Ctrl+U** : le code source s'ouvre dans un nouvel onglet.
4. Faire **Ctrl+F** et chercher `token=`. On tombe sur `moodlemobile://token=…`.
5. Sélectionner à la souris le texte de `moodlemobile://token=` jusqu'au guillemet `"` qui suit
   (déborder un peu n'est pas grave), puis **Ctrl+C**. Ne rien copier d'autre ensuite.
6. Ouvrir **PowerShell** (touche Windows, taper `powershell`, Entrée), coller ce bloc puis
   Entrée. Il décode le presse-papiers et enregistre le token **sans l'afficher** :

   ```powershell
   $raw = (Get-Clipboard) -join ''
   $b64 = ($raw -replace '^.*token=', '') -replace '["''<>\s].*$', ''
   $parts = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b64)) -split ':::'
   $parts[1] | Set-Content -NoNewline "$env:USERPROFILE\Amphi\.moodle_token"
   "Token enregistré ($($parts[1].Length) caractères)"
   ```

   Résultat attendu : **« Token enregistré (32 caractères) »**. Si « 0 caractères » : la copie
   de l'étape 5 n'a pas été prise, la refaire.
7. Vérifier (lecture seule, rien n'est écrit dans iCloud) :

   ```powershell
   cd $env:USERPROFILE\Amphi
   .\.venv\Scripts\python -m amphi.moodle sync --no-icloud
   ```

   La liste des devoirs Paris de l'année doit s'afficher.

Le token est stocké dans `.moodle_token` (ignoré par git). Il donne accès au compte Moodle :
ne jamais le partager. S'il expire, Amphi affiche « token Moodle expiré » : refaire les
étapes 1 à 6. Pour le révoquer : Moodle → Préférences → Clés de sécurité.

### Étape B — Connexion à Apple (iCloud)

Amphi écrit dans iCloud par CalDAV avec un **mot de passe d'application** Apple (le mot de
passe habituel du compte ne fonctionne pas).

1. Sur le PC, ouvrir **https://account.apple.com** et se connecter avec l'identifiant Apple
   (valider le code reçu sur l'iPhone).
2. Aller dans **Connexion et sécurité** → **Mots de passe pour app**.
3. Cliquer sur **+** / « Générer un mot de passe », le nommer **Amphi**.
4. Apple affiche un code `xxxx-xxxx-xxxx-xxxx` : le **copier tout de suite** (il n'est
   montré qu'une fois).
5. Dans Amphi : menu **Moodle → Configurer l'agenda Apple…**
6. Renseigner :
   - **Identifiant Apple** : l'adresse mail du compte Apple ;
   - **Mot de passe d'app** : le code de l'étape 4 ;
   - laisser cochée **Synchroniser au démarrage d'Amphi**.
7. Cliquer **Tester** → « ✓ Connexion iCloud OK — calendrier « Moodle IPSA » prêt ». Le
   calendrier est créé dans iCloud s'il n'existait pas.
8. Cliquer **Enregistrer**. Le mot de passe va dans le Gestionnaire d'identifiants Windows
   (jamais dans `config.json`).
9. Lancer une première synchro : bouton **⟳ Synchroniser Moodle** dans la tuile « MOODLE »
   (à gauche de l'écran d'accueil, ou **Ctrl+D**). Le texte sous le bouton affiche l'étape en
   cours (« Moodle : état des dépôts (3/9)… », « Apple : connexion à iCloud… »…), puis le tableau
   « Devoirs | Documents non synchronisés » se met à jour (aucune fenêtre ne s'ouvre ; le détail
   est dans `amphi.log`).
10. Sur l'iPhone : app Calendrier → **Calendriers** (en bas) → vérifier que **Moodle IPSA**
    est coché.

### Ensuite

- À chaque lancement, Amphi synchronise en arrière-plan (5 s après l'ouverture), sans fenêtre ;
  une erreur s'affiche sous le bouton. **Ctrl+D** force une synchro.
- La tuile « MOODLE » garde le tableau de la dernière synchro entre deux lancements (fichier
  `moodle_last.json`, ignoré par git) ; double-clic sur un devoir ouvre sa page Moodle.
- Moodle fait foi : un événement modifié ou supprimé à la main dans l'agenda est rétabli ; une
  échéance décalée par le prof est déplacée ; un devoir retiré de Moodle est supprimé.
- Ne sont **pas** mis dans l'agenda : les devoirs sans date limite et ceux déjà en retard
  (ils restent dans le tableau). Tous les devoirs des cours de l'année sont lus, sections
  sans campus comprises ; seules les sections d'un autre campus (Toulouse) sont ignorées.
- **Nouveaux documents** : chaque synchro compare aussi les fichiers publiés sur Moodle (campus
  Paris) avec le dossier des cours défini dans les Réglages (`<dossier des cours>\<niveau>`).
  S'il en manque, ils apparaissent dans la colonne « Documents non synchronisés ». Le skill
  Claude Code `/maj-moodle` (`.claude/skills/maj-moodle/`) les télécharge et les range
  (`Cours/`, `TP/TPn/`, `TD/TDn/`, `Projet/`, `DM/`) en tenant un registre
  `.moodle_sync.json` dans le dossier des cours. Le bouton **📥 Récupérer** (à côté de « Synchroniser Moodle ») de la tuile
  MOODLE ouvre une console où Claude Code (Sonnet le plus récent, `--model sonnet`) exécute
  `/maj-moodle` **en mode automatique** (`claude -p`) : aucune question (documents ambigus →
  `À classer/`), permissions limitées au script du skill et à la lecture, console fermée dès la
  fin ; Amphi resynchronise alors avec Moodle et met le tableau à jour. **Clic droit** sur le
  bouton : session Claude interactive (elle se ferme quand tu quittes Claude). Il faut la
  commande `claude` installée. Pour rendre le skill disponible depuis n'importe quel
  dossier, copier ce dossier dans `%USERPROFILE%\.claude\skills\maj-moodle\`. Utilisable aussi
  sans Claude :

  ```powershell
  .\.venv\Scripts\python .claude\skills\maj-moodle\driver.py plan    # rapport, sans écriture
  .\.venv\Scripts\python .claude\skills\maj-moodle\driver.py apply   # télécharge et range
  ```
- Dépannage :
  - « Identifiants iCloud refusés » → refaire un mot de passe d'app (étape B) ;
  - « token Moodle expiré » → refaire l'étape A ;
  - menu Moodle absent → Amphi n'a pas été relancé (Quitter depuis l'icône de la barre des
    tâches, puis rouvrir) ;
  - simulation sans rien écrire : `.\.venv\Scripts\python -m amphi.moodle sync --dry-run`.

## Architecture

```
amphi/
  audio/       capture (pause/marqueurs/anti-crash), encodage FLAC
  transcribe/  moteur faster-whisper, worker autonome, rendu Markdown, résumé + index des thèmes (Claude, Gemini en repli)
  library/     index SQLite, découverte des matières
  moodle/      devoirs Moodle (lecture seule, campus Paris) → calendrier iCloud (CalDAV)
  ui/          fenêtre compacte, dialogues
tools/
  benchmark.py mesure le débit réel et fixe compute_type / cpu_threads
  make_icon.py génère l'icône
```

Le **worker** (`python -m amphi.transcribe.worker`) est un processus séparé : l'UI
reste fluide, un plantage n'emporte pas un enregistrement en cours, la priorité est
basse. Il écrit un checkpoint (`segments.jsonl`) après chaque segment et sait
reprendre. L'app le relance au besoin ; il s'arrête seul quand la file est vide.

## Journaux

`logs\amphi.log` (UI) et `logs\worker.log` (transcription).

## Relancer un benchmark

Réglages → *Micro & moteur* → « Lancer un benchmark », ou
`.\.venv\Scripts\python tools\benchmark.py`.
