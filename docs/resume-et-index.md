# Résumé et index des thèmes (Claude, Gemini en repli)

Facultatif : sans Claude Code ni clé Gemini, Amphi livre seulement le transcript. Le
transcript est envoyé en ligne (Anthropic, ou Google en repli) ; Amphi l'indique une fois
(`acknowledged_privacy`).

## Qui fait le résumé : claudepro → claude → Gemini

Chaque requête (résumé, puis index) essaie dans l'ordre, et le premier qui répond l'emporte :

1. **claudepro** : `claude.exe` lancé avec `CLAUDE_CONFIG_DIR=~\.claude-2` (compte pro), modèle
   `opus` (`claude_pro_model`). C'est ce que fait la fonction `claudepro` du profil
   PowerShell, que Python ne peut pas appeler directement. Disponible si `claude.exe` et le
   dossier `~\.claude-2` existent.
2. **claude** : `claude.exe` sans `CLAUDE_CONFIG_DIR` (compte par défaut), modèle `sonnet`
   (`claude_model`).
3. **Gemini** : la chaîne Gemini décrite plus bas, si une clé est renseignée.

On passe au suivant au moindre échec : commande introuvable, quota atteint, pas de réponse
au bout de 10 min (`claude_timeout_s`), réponse vide ou en erreur, ou index illisible.
Aucune clé API Anthropic n'est nécessaire : Claude Code tourne sur l'abonnement.

Claude tourne **sans fenêtre** (`claude -p`, sortie JSON), dans un dossier temporaire vide,
sans aucun outil ni personnalisation (`--tools ""`, `--safe-mode`, `--strict-mcp-config`) : il
lit le prompt (passé par l'entrée standard) et répond, rien d'autre. Pour l'index, la réponse
est contrainte par le schéma JSON (`--json-schema`).

**Qui a fait quoi** est noté :

- sur la carte de la file, à côté de « ✓ Terminé » (ex. « résumé + index : Claude Opus 5.5 »),
  avec le détail (compte utilisé) dans l'infobulle ;
- dans `resume.md` : en-tête `modele_resume` et bandeau d'avertissement ;
- dans `INDEX.md` : champ `genere_par` et colonne « Indexé par » de la table des cours.

Réglages → Résumé IA : case « Utiliser Claude en priorité », modèles claudepro et claude,
bouton « Tester Claude », qui interroge chaque compte et affiche le modèle qui a répondu.

### Parallélisme

Un résumé démarre dès qu'un transcript est prêt, même si d'autres résumés tournent déjà : il
n'y a pas de limite au nombre d'instances `claude` simultanées. Sur un même cours, tout est
séquentiel : l'index attend la fin du résumé. Seule exception : deux cours **d'une même
matière** ne s'indexent pas en même temps (le second attend), pour que le second voie les
thèmes créés par le premier et ne les duplique pas.

## Clé API Gemini

Créer une clé gratuite sur <https://aistudio.google.com/apikey>, la coller dans
**Réglages → Résumé IA**, puis « Tester ». L'abonnement Google AI Plus ne donne **pas** de
clé API.

## Le résumé (`resume.md`)

Lancé automatiquement après la transcription (`auto_after_transcription`), sauf si le
transcript est vide ou trop court (< 150 caractères). Le prompt par défaut demande, en
français et en Markdown, exactement trois sections :

1. **Plan du cours** — plan hiérarchique fidèle à la progression ;
2. **Synthèse** — prose dense, section par section ;
3. **Définitions, théorèmes et formules clés** — une puce par notion, formules en LaTeX.

Le modèle ne doit rien inventer : un passage mal transcrit est signalé
`[passage incertain : "..."]`, et un point sur lequel le prof insiste est marqué 🔑. Le prompt
est remplaçable dans les Réglages (`prompt_override`).

## Gemini (repli) : modèles et saturation

- Modèle principal : `gemini-flash-latest` (alias maintenu par Google vers le Flash stable).
- Modèles de repli : liste `gemini.fallback_models` de `config.json`, essayés dans l'ordre.
- Pour chaque modèle, jusqu'à 4 essais ; sur saturation (503/429), attente de 5, 10 puis
  20 s. Un modèle introuvable pour la clé ou dont le quota du jour est épuisé est sauté
  aussitôt.
- Chaque requête est coupée au bout de **180 s** (sinon une requête « avalée » par un Gemini
  saturé reste pendante 15–30 min).
- L'étape en cours (modèle, essai, attente) s'affiche dans la file d'attente.
- Si tout échoue : statut « résumé échoué », bouton **Relancer le résumé**. Le transcript, lui,
  est déjà livré.

`thinking_budget` (défaut 4096 ; `-1` = dynamique, `0` = désactivé) règle le raisonnement du
modèle.

## L'index des thèmes (`INDEX.md`)

Deuxième requête, enchaînée après le résumé (`index_themes`, activé par défaut). Il permet à
un agent IA (Claude Code…) de retrouver où chaque notion est traitée sans relire tous les
transcripts.

```
<Matière>\INDEX.md                          thèmes → passages (cours, lignes du transcript, nature, note)
<Matière>\Enregistrements\index_themes.json données source (ne pas éditer)
```

Fonctionnement :

- Le modèle reçoit la **liste des thèmes déjà indexés** et le transcript du nouveau cours, aux
  **lignes numérotées**. Il renvoie, en JSON contraint par un schéma, uniquement l'apport de
  ce cours : thèmes existants ou nouveaux, passages (plage de lignes), nature
  (`définition`, `explication`, `exemple`, `exercice`, `rappel`, `mention`) et une note courte.
- Amphi **fusionne** dans `index_themes.json` ; les références des cours précédents ne
  repassent jamais par le modèle.
- `INDEX.md` est réécrit à chaque mise à jour ; les cours dont le transcript a disparu sont
  retirés.
- Un verrou (`.index.lock`) empêche deux écritures simultanées.

### Indexer les cours déjà transcrits

Réglages → Résumé IA → « Indexer les cours déjà transcrits… », ou :

```powershell
.\.venv\Scripts\python -m amphi.transcribe.themes --all
.\.venv\Scripts\python -m amphi.transcribe.themes --all --matiere "Machine learning"
.\.venv\Scripts\python -m amphi.transcribe.themes --all --force     # réindexe même les cours déjà indexés
.\.venv\Scripts\python -m amphi.transcribe.themes --all --dry-run   # montre la requête sans l'envoyer
```
