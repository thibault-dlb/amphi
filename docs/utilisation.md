# Utilisation

## La fenêtre

Au lancement, Amphi s'ouvre centré sur l'écran principal (ou à sa dernière position) avec
trois tuiles côte à côte : **Moodle**, **Enregistrement**, **File d'attente**. C'est une
fenêtre Windows normale (redimensionnable, `Win`+flèches, minimisation, icône dans la zone de
notification). **Affichage → Toujours au-dessus** garde Amphi devant les autres fenêtres.

Fermer la fenêtre ne quitte pas Amphi : utiliser **Fichier → Quitter** (`Ctrl+Q`) ou
l'icône de la zone de notification → **Quitter**.

## Enregistrer un cours

1. Gros bouton rouge : **démarrer**. La veille Windows est bloquée pendant l'enregistrement
   (réglage `prevent_sleep`).
2. Pendant le cours :
   - **⏸** ou `Ctrl+P` : pause / reprise. Le flux micro reste ouvert, aucune coupure audible à
     la reprise ; les pauses ne figurent pas dans l'enregistrement.
   - **＋** ou `Ctrl+M` : **marqueur « important »**. Il apparaît dans le transcript
     (`> ⭐ [hh:mm:ss] — marqueur « important »`) et dans une section récapitulative.
   - L'indicateur de niveau signale une source muette depuis 12 s (60 s pour le son de l'ordi seul), et les pertes
     d'audio (dépassements de buffer).
   - **Matière**, **titre** et **langue** du cours se renseignent à tout moment, avant ou pendant
     la capture (champs sous la source). Ils sont écrits dans `recording.json` : retrouvés après
     un plantage ou une reprise. Choisir une matière propose la langue de son dernier cours.
3. Bouton rouge à nouveau : **arrêter**.
   - **Matière renseignée** : classement automatique. Un bandeau annonce « Classé dans … » et
     l'enregistrement part en transcription au bout de 10 s ; **Classer maintenant** l'envoie tout
     de suite, **Modifier…** ouvre la fenêtre de classement. Titre vide : « Cours AAAA-MM-JJ ».
   - **Matière non renseignée** : un dialogue demande **matière**, **titre**, **date** et
     **langue** (fr / en), pré-rempli avec ce qui a été saisi.

Le dossier final est
`<dossier des cours>\<Niveau>\<Matière>\Enregistrements\<AAAA-MM-JJ>_<titre>\`.

### Enregistrer le son de l'ordi (visio, vidéo, replay)

Sous le VU-mètre, trois boutons choisissent la source avant de démarrer :

- **Micro** : comme avant, le micro seul ;
- **Ordi** : le son joué par l'ordinateur, sans le micro ;
- **Les deux** : le son de l'ordi mélangé au micro (pour un cours en visio où l'on parle aussi).

**Choisir…** ouvre la liste des applis ouvertes : **tout le son de l'ordi** (sauf Amphi), ou
**seulement les fenêtres cochées** (une ou plusieurs). 🔊 marque celles qui jouent du son en
ce moment ; les applis qui jouent du son sans fenêtre (ex. `AMPLibraryAgent` pour Apple Music)
apparaissent aussi.

Windows capte le son **par appli, pas par onglet** : cocher une fenêtre Chrome ou Edge
enregistre tous les onglets du navigateur. Le choix est mémorisé par nom d'appli (`chrome.exe`…)
et retrouvé au démarrage de l'enregistrement, même si l'appli a été relancée entre-temps.

Le gain micro ne s'applique qu'au micro. En mode **Ordi** seul, l'alerte « aucun son » attend
60 s (une vidéo en pause est normale) au lieu de 12 s.

### Si Amphi plante pendant un cours

La capture est écrite en continu dans `.staging\<id>\capture.wav`, avec un fichier
`recording.json` réécrit toutes les 2 s (durée, marqueurs). Au redémarrage, Amphi retrouve
l'enregistrement non classé et propose **Classer maintenant**, **Garder pour plus tard** ou
**Supprimer** ; un enregistrement suspendu peut aussi être **repris**. Le WAV est réparé par
ffmpeg si besoin.

## Deux ordinateurs

Si deux PC partagent le même dossier OneDrive des cours, ils se partagent la transcription
(détail dans [transcription.md](transcription.md#deux-pc-via-onedrive)) :

- à la fin d'un enregistrement, l'audio est déposé tout de suite dans le dossier du cours
  (`audio.flac` + `meta.json`) et ce PC transcrit aussitôt ;
- l'autre PC, s'il est allumé avec Amphi lancé, repère un cours déposé que personne ne transcrit
  (au bout d'une minute environ) et le prend en charge ; si le premier PC le transcrit déjà, la ligne
  reste visible, en attente (« 🔒 Verrouillé : pris par <PC> », bouton « Transcrire aussi ici »)
  et repart toute seule si le verrou est rendu ;
- le premier PC à finir gagne : l'autre abandonne son travail (« terminé par <PC> »).

Mêmes réglages sur les deux PC (dossier des cours, niveau, clé Gemini), et la même version d'Amphi.

## La file d'attente

Chaque enregistrement validé passe par les étapes affichées dans la tuile de droite :
`en attente` → `transcription hh:mm:ss / hh:mm:ss` → `transcript prêt` → `résumé…` →
`index des thèmes…` → `terminé`. Détail dans [transcription.md](transcription.md).

Pendant une transcription, l'en-tête de la tuile affiche la charge du GPU, par exemple
`GPU 74 % · 1,3/4,0 Go` (utilisation et VRAM, mesurées avec `nvidia-smi` toutes les 2 s ; rien
n'est interrogé hors transcription). Le Gestionnaire des tâches Windows ne montre pas le calcul
CUDA : le pilote ne l'expose pas.

Actions disponibles selon l'état :

| Bouton | Quand |
|---|---|
| ⏸ Pause / ▶ Reprendre | en attente ou en cours de transcription / en pause |
| Retranscrire | cours terminé : relit l'archive audio, remplace transcript, résumé et index (voir [transcription.md](transcription.md)) |
| ⚡ Transcrire maintenant (batterie) | file en pause parce que le laptop est sur batterie (dérogation ponctuelle) |
| Réessayer / Retirer | échec de transcription |
| Relancer le résumé | résumé en échec (saturation Gemini, quota…) |
| Relancer l'index | index des thèmes en échec |
| Ouvrir | transcript livré : ouvre le dossier de l'enregistrement |

## Raccourcis

| Action | Raccourci |
|---|---|
| Pause / reprise de l'enregistrement | `Ctrl+P` |
| Marqueur « important » | `Ctrl+M` |
| Réglages | `Ctrl+,` |
| Quitter | `Ctrl+Q` |
| Synchroniser Moodle | `Ctrl+D` |

## Ce qui est produit

```
<Matière>\Enregistrements\<date>_<titre>\
  audio.flac       audio recompressé sans perte (ou .wav / .opus / rien, selon le réglage)
  transcript.md    transcription horodatée par paragraphes + marqueurs
  resume.md        plan + synthèse + définitions/formules (Claude, ou Gemini en repli)
  meta.json        titre, matière, date, durée, marqueurs, réglages du moteur,
                   source de la capture (capture : micro et son nom, son de l'ordi)
<Matière>\INDEX.md                          index des thèmes de la matière
<Matière>\Enregistrements\index_themes.json données de l'index (ne pas éditer)
<Matière>\Enregistrements\vocabulaire.txt   vocabulaire technique (facultatif, voir transcription.md)
```

`transcript.md` commence par un en-tête YAML (`titre`, `matiere`, `niveau`, `date`,
`langue`, `duree`, `marqueurs`, `modele`) suivi de paragraphes `**[hh:mm:ss]** texte…`.
