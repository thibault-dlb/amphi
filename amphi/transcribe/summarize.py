"""Résumé de cours : Claude Code d'abord (claudepro → claude), Gemini en repli.

Chaîne commune au résumé et à l'index des thèmes : generate_any(). Claude passe par la
ligne de commande `claude -p` (abonnement, cf. claude_cli) ; Gemini par google-genai.

Rappel : l'abonnement Google AI Plus ne fournit PAS de clé. En créer une, gratuite,
sur https://aistudio.google.com/apikey (palier gratuit → modèles Flash).
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable

from ..config import GeminiConfig
from ..models import RecordingMeta
from . import claude_cli

log = logging.getLogger(__name__)

# Rapporte l'étape en cours à l'UI (modèle, essai, attente…). Par convention, un texte
# qui finit par « … » est une attente ouverte : la file d'attente y ajoute le temps écoulé.
StatusFn = Callable[[str], None]

DEFAULT_SYSTEM_PROMPT = """\
Tu es un assistant qui produit la fiche de révision d'un cours d'ingénierie à partir de \
sa transcription automatique (donc imparfaite).

Consignes :
- Réponds en français, en Markdown.
- Structure EXACTEMENT en trois sections, dans cet ordre :
  ## Plan du cours
  ## Synthèse
  ## Définitions, théorèmes et formules clés
- « Plan du cours » : plan hiérarchique (titres, sous-titres) reflétant la progression réelle.
- « Synthèse » : prose dense, section par section, qui explique les idées et leur enchaînement.
  Vise l'essentiel utile en révision, pas un résumé télégraphique.
- « Définitions, théorèmes et formules clés » : liste à puces. Formules en LaTeX ($...$ inline,
  $$...$$ en bloc). Une puce par notion. Seulement ce qui est à retenir tel quel (définitions,
  formules, chiffres, règles) : ne reformule pas la synthèse. Si le cours n'en contient pas,
  écris « Aucune définition ni formule dans ce cours. »
- Longueur proportionnée au contenu réel : un cours court ou pauvre donne une fiche courte. Ne
  délaye pas, ne répète pas une idée d'une section à l'autre.
- Pas de titre de niveau 1 : commence directement par « ## Plan du cours ».
- N'invente rien. Ne comble aucun trou : aucun chiffre, date, nom, justification ou exemple qui
  ne soit pas dans la transcription. Ce qui est incertain dans le cours reste présenté comme
  incertain, dans toutes les sections. Si un passage est manifestement mal transcrit ou
  incompréhensible, signale-le : [passage incertain : "..."].
- Si le prof insiste sur un point (« retenez », « ça tombe à l'exam », « important »), marque-le
  d'un 🔑 en début de puce ou de phrase.
- Reste collé au contenu du cours ; pas de généralités de culture générale.
"""


REQUEST_TIMEOUT_S = 180


class SummaryError(RuntimeError):
    pass


class SummarySkipped(RuntimeError):
    """Aucun moteur utilisable (ni Claude ni clé Gemini), ou rien à traiter."""


def strip_front_matter(md: str) -> str:
    if md.startswith("---"):
        end = md.find("\n---", 3)
        if end != -1:
            nl = md.find("\n", end + 1)
            return md[nl + 1 :].lstrip() if nl != -1 else ""
    return md


def has_speech(transcript_md: str, min_letters: int = 100) -> bool:
    """Le transcript contient du texte réel : pas seulement « (aucune parole détectée) », ni
    des horodatages suivis de « ... » (hallucinations de Whisper filtrées sur un amphi inaudible)."""
    body = strip_front_matter(transcript_md)
    if "aucune parole détectée" in body:
        return False
    text = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))
    text = re.sub(r"\*\*\[[0-9:]+\]\*\*", " ", text)  # **[hh:mm:ss]**
    return sum(c.isalpha() for c in text) >= min_letters


def _client(api_key: str):
    try:
        from google import genai  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover
        raise SummarySkipped(str(exc)) from exc
    return genai


def list_models(api_key: str) -> list[str]:
    """Modèles de génération de texte visibles par cette clé (pour les réglages)."""
    genai = _client(api_key)
    client = genai.Client(api_key=api_key)
    names: list[str] = []
    try:
        for m in client.models.list():
            actions = getattr(m, "supported_actions", None) or getattr(
                m, "supported_generation_methods", []
            )
            if actions and "generateContent" not in actions:
                continue
            name = (getattr(m, "name", "") or "").split("/")[-1]
            if name.startswith("gemini"):
                names.append(name)
    except Exception as exc:  # noqa: BLE001
        log.warning("Liste des modèles Gemini indisponible : %s", exc)
    return sorted(set(names), reverse=True)


def verify_key(gcfg: GeminiConfig) -> tuple[bool, str]:
    try:
        genai = _client(gcfg.api_key)
        client = genai.Client(api_key=gcfg.api_key)
    except SummarySkipped:
        return (False, "Paquet google-genai absent")
    except Exception as exc:  # noqa: BLE001
        return (False, str(exc)[:300])

    tried = []
    for model in [gcfg.model, *gcfg.fallback_models]:
        try:
            resp = client.models.generate_content(model=model, contents="Réponds OK.")
            text, reason = _extract_text(resp)
            if text:
                extra = f" (via {model})" if model != gcfg.model else ""
                return (True, "Clé valide" + extra)
            tried.append(f"{model}: vide/{reason}")
        except Exception as exc:  # noqa: BLE001
            s = str(exc)
            if _is_overloaded(exc):
                tried.append(f"{model}: saturé (503)")
                continue
            if "403" in s and "SERVICE_DISABLED" in s:
                return (False, "API Gemini désactivée sur ce projet Google Cloud "
                               "— active-la ou recrée une clé sur aistudio.google.com/apikey")
            if "API_KEY_INVALID" in s or "API key not valid" in s:
                return (False, "Clé API invalide")
            return (False, s[:250])
    return (False, "Tous les modèles saturés ou indisponibles — " + " ; ".join(tried))


def _is_bad_kwarg(exc: Exception) -> bool:
    s = str(exc).lower()
    return "unexpected keyword" in s or "got an unexpected" in s or "thinking" in s


def _is_timeout(exc: Exception) -> bool:
    """Requête sans réponse (délai dépassé) ou connexion coupée par le serveur."""
    name = type(exc).__name__
    return "Timeout" in name or name in ("RemoteProtocolError", "ReadError", "ConnectError")


def _is_overloaded(exc: Exception) -> bool:
    s = str(exc)
    return (
        "503" in s or "UNAVAILABLE" in s or "overloaded" in s.lower() or "429" in s
        or "504" in s or "DEADLINE_EXCEEDED" in s or _is_timeout(exc)
    )


def _is_daily_quota(exc: Exception) -> bool:
    """429 sur le quota journalier (palier gratuit) : inutile de relancer avant des heures."""
    s = str(exc)
    return "429" in s and ("PerDay" in s or re.search(r"retry in \d+h", s) is not None)


def _overload_code(exc: Exception) -> str:
    if _is_timeout(exc) or "504" in str(exc):
        return "sans réponse"
    return "429 quota" if "429" in str(exc) else "503"


def _is_missing_model(exc: Exception) -> bool:
    s = str(exc)
    return "404" in s or "NOT_FOUND" in s or "not found" in s.lower()


def _extract_text(resp) -> tuple[str, str]:
    """Renvoie (texte, raison). Gère les modèles à raisonnement dont .text peut être vide."""
    text = (getattr(resp, "text", None) or "").strip()
    if text:
        return text, ""
    reason = ""
    for cand in getattr(resp, "candidates", None) or []:
        reason = str(getattr(cand, "finish_reason", "") or reason)
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", None) or []:
            if getattr(part, "thought", False):
                continue
            piece = getattr(part, "text", None)
            if piece:
                text += piece
    fb = getattr(resp, "prompt_feedback", None)
    if fb and not reason:
        reason = str(fb)
    return text.strip(), reason


def _is_bad_schema(exc: Exception) -> bool:
    """Le modèle (de repli) refuse le schéma de réponse JSON."""
    s = str(exc).lower()
    return ("400" in s or "invalid_argument" in s) and any(w in s for w in ("schema", "json", "mime"))


def _one_call(
    client, types, model: str, system: str, user: str, thinking: int,
    json_schema: dict | None = None, status: StatusFn | None = None, retry_note: str = "",
) -> str:
    def say(note: str) -> None:
        if status:
            status(" · ".join(p for p in (note, "en attente de la réponse…") if p))

    cfg_kwargs: dict = dict(
        system_instruction=system, temperature=0.3, max_output_tokens=32000
    )
    if json_schema is not None:
        cfg_kwargs["response_mime_type"] = "application/json"
        cfg_kwargs["response_schema"] = json_schema
    if thinking != 0:
        try:
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=thinking)
        except Exception:  # noqa: BLE001
            pass
    while True:
        say(retry_note)
        try:
            resp = client.models.generate_content(
                model=model, contents=user,
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            break
        except Exception as exc:  # noqa: BLE001
            # option refusée par ce modèle : on la retire et on retente (une de moins par tour)
            if "thinking_config" in cfg_kwargs and _is_bad_kwarg(exc):
                log.info("%s refuse l'option de raisonnement — nouvel essai sans", model)
                retry_note = "raisonnement refusé par le modèle, relancé sans"
                cfg_kwargs.pop("thinking_config")
            elif "response_schema" in cfg_kwargs and _is_bad_schema(exc):
                log.info("%s refuse le schéma JSON — nouvel essai sans schéma", model)
                retry_note = "schéma JSON refusé par le modèle, relancé en JSON libre"
                cfg_kwargs.pop("response_schema")  # JSON libre : le prompt décrit le format
            else:
                raise
    text, reason = _extract_text(resp)
    if text:
        return text
    if reason == "MAX_TOKENS" and thinking != 0:
        # le raisonnement a mangé tout le budget : on réessaie sans raisonnement
        log.info("%s : budget épuisé par le raisonnement — nouvel essai sans", model)
        return _one_call(
            client, types, model, system, user, 0, json_schema, status,
            "réponse vide (raisonnement trop long), relancé sans raisonnement",
        )
    raise SummaryError(f"réponse vide de {model} (finish_reason={reason or 'inconnu'})")


def _duration(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds} s" if seconds < 60 else f"{seconds // 60} min {seconds % 60:02d} s"


def generate(
    gcfg: GeminiConfig, system: str, user: str, json_schema: dict | None = None,
    status: StatusFn | None = None,
) -> tuple[str, str]:
    """Appel Gemini avec relances sur saturation et modèles de repli.

    Renvoie (texte, modèle réellement utilisé). Avec `json_schema`, la réponse est du JSON
    contraint par ce schéma (index des thèmes). `status` reçoit le détail de chaque étape
    (modèle, essai, saturation, repli) pour l'affichage.
    """
    genai = _client(gcfg.api_key)
    from google.genai import types  # noqa: PLC0415

    # Sans délai, une requête « avalée » par un Gemini saturé reste pendante 15-30 min avant
    # de finir en 503 ; on coupe au bout de REQUEST_TIMEOUT_S et on relance / passe au repli.
    client = genai.Client(
        api_key=gcfg.api_key,
        http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_S * 1000),
    )
    models = [gcfg.model, *[m for m in gcfg.fallback_models if m != gcfg.model]]

    size = f"{(len(system) + len(user) + 999) // 1000} k caractères"
    last_exc: Exception | None = None
    real_exc: Exception | None = None  # dernière erreur hors « modèle introuvable »
    note = ""  # pourquoi on est passé au modèle courant, affiché jusqu'à la réponse
    for mi, model in enumerate(models):
        label = model if mi == 0 else f"{model} (repli {mi}/{len(models) - 1})"
        for attempt in range(4):
            prefix = " · ".join(p for p in (note, label, f"essai {attempt + 1}/4", size) if p)

            def say(text: str, prefix: str = prefix) -> None:
                if status:
                    status(f"{prefix} · {text}")

            try:
                out = _one_call(
                    client, types, model, system, user, gcfg.thinking_budget, json_schema,
                    say,
                )
                if mi > 0:
                    log.info("Réponse via le modèle de repli %s", model)
                return out, model
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if _is_missing_model(exc):
                    log.info("%s indisponible pour cette clé — modèle suivant", model)
                    note = f"{model} indisponible"
                    break
                real_exc = exc
                if _is_daily_quota(exc):
                    log.warning("%s : quota journalier épuisé — modèle suivant", model)
                    note = f"{model} quota du jour épuisé"
                    break
                if _is_overloaded(exc) and attempt < 3:
                    wait = 5 * (2**attempt)
                    log.warning("%s saturé (tentative %d/4) — attente %ds", model, attempt + 1, wait)
                    for left in range(wait, 0, -1):
                        if status:
                            status(
                                f"{label} saturé ({_overload_code(exc)}) · essai {attempt + 1}/4 "
                                f"échoué · essai {attempt + 2}/4 dans {_duration(left)}"
                            )
                        time.sleep(1)
                    continue
                if _is_overloaded(exc):
                    log.warning("%s toujours saturé — modèle suivant", model)
                    note = f"{model} saturé après 4 essais"
                    break
                raise SummaryError(f"{type(exc).__name__}: {exc}") from exc
    # un repli introuvable (404) ne doit pas masquer la vraie cause (saturation, quota)
    exc = real_exc or last_exc
    raise SummaryError(str(exc) if exc else "échec inconnu")


def ai_ready(gcfg: GeminiConfig) -> bool:
    """Résumé possible : activé, et Claude détecté sur ce PC ou clé Gemini renseignée."""
    return gcfg.enabled and (gcfg.is_active() or bool(claude_cli.runners(gcfg)))


def engine_label(gcfg: GeminiConfig) -> str:
    """Moteur essayé en premier, pour le libellé d'attente (« Résumé Claude Opus… »)."""
    first = claude_cli.runners(gcfg)
    return f"Claude {first[0].model.capitalize()}" if first else "Gemini"


def gemini_label(model: str) -> str:
    """gemini-3.5-flash → « Gemini 3.5 Flash »."""
    name = model.removeprefix("gemini-").replace("-", " ").strip()
    return "Gemini " + " ".join(w if w[:1].isdigit() else w.capitalize() for w in name.split())


def generate_any(
    gcfg: GeminiConfig, system: str, user: str, json_schema: dict | None = None,
    status: StatusFn | None = None, check: Callable[[str, str], object] | None = None,
) -> tuple[str, str]:
    """claudepro (Opus) → claude (Sonnet) → Gemini : le premier qui répond l'emporte.

    Renvoie (texte, auteur lisible, ex. « Claude Opus 5.5 (claudepro) » ou « Gemini 3.5
    Flash »). `check(texte, auteur)` valide la réponse (lève SummaryError si inexploitable) :
    une réponse rejetée fait passer au maillon suivant, comme une panne ou un quota.
    Lève SummarySkipped si aucun moteur n'est utilisable, SummaryError si tous ont échoué.
    """
    chain = claude_cli.runners(gcfg)
    failures: list[str] = []
    note = ""
    size = f"{(len(system) + len(user) + 999) // 1000} k caractères"
    for i, runner in enumerate(chain):
        if status:
            status(" · ".join(p for p in (
                note, f"{runner.name} ({runner.model})", size, "en attente de la réponse…"
            ) if p))
        try:
            text, model_id = claude_cli.run(
                runner, system, user, json_schema, gcfg.claude_timeout_s
            )
            author = f"Claude {claude_cli.pretty_model(model_id, runner.model)} ({runner.name})"
            if check:
                check(text, author)
            if i or note:
                log.info("Réponse via %s", author)
            return text, author
        except (claude_cli.ClaudeError, SummaryError) as exc:
            why = "quota atteint" if claude_cli.is_quota(str(exc)) else "échec"
            log.warning("%s (%s) : %s — maillon suivant", runner.name, runner.model, exc)
            failures.append(f"{runner.name} : {exc}")
            note = f"{runner.name} {why}"

    if not gcfg.is_active():
        if not chain:
            raise SummarySkipped("ni Claude ni clé Gemini")
        raise SummaryError(" ; ".join(failures))

    def say(text: str) -> None:
        if status:
            status(f"{note} → Gemini · {text}" if note else text)

    try:
        text, model = generate(gcfg, system, user, json_schema, say)
        author = gemini_label(model)
        if check:
            check(text, author)
    except SummaryError as exc:
        raise SummaryError(" ; ".join([*failures, f"Gemini : {exc}"])) from exc
    return text, author


def _q(value: str) -> str:
    """Valeur YAML entre guillemets, échappée."""
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"') + '"'


def _assemble(meta: RecordingMeta, body: str, author: str) -> str:
    warn = "Résumé généré par IA à partir d'une transcription automatique — à vérifier."
    fm = [
        "---",
        "titre: " + _q(meta.titre),
        "matiere: " + _q(meta.matiere),
        "niveau: " + _q(meta.niveau),
        "date: " + meta.date,
        "duree: " + RecordingMeta.hhmmss(meta.duree_s),
        "modele_resume: " + _q(author),
        "avertissement: " + _q(warn),
        "---",
        "",
        f"# {meta.matiere} — {meta.titre} · Résumé",
        "",
        f"> ⚠️ Généré automatiquement par {author} à partir du transcript. "
        "Vérifie les formules et les définitions avant de réviser dessus.",
        "",
        body.strip(),
        "",
    ]
    return "\n".join(fm)


def author_of(resume_md: str) -> str:
    """Auteur noté dans l'en-tête d'un resume.md (vide si absent)."""
    m = re.search(r"^modele_resume:\s*(.+?)\s*$", resume_md[:2000], re.MULTILINE)
    if not m:
        return ""
    value = m.group(1).strip().strip('"')
    return gemini_label(value) if value.startswith("gemini-") else value  # anciens résumés


def summarize(
    transcript_md: str, meta: RecordingMeta, gcfg: GeminiConfig, status: StatusFn | None = None
) -> tuple[str, str]:
    """Renvoie (contenu de resume.md, auteur). Lève SummaryError / SummarySkipped."""
    if not ai_ready(gcfg):
        raise SummarySkipped("ni Claude ni clé Gemini")

    body_in = strip_front_matter(transcript_md)
    system = (gcfg.prompt_override or "").strip() or DEFAULT_SYSTEM_PROMPT
    user = (
        f"Cours : {meta.matiere} — {meta.titre}\n"
        f"Niveau : {meta.niveau}\nDate : {meta.date}\n"
        f"Durée : {RecordingMeta.hhmmss(meta.duree_s)}\nLangue : {meta.langue}\n\n"
        f"Transcription automatique à synthétiser :\n\n{body_in}"
    )
    log.info("Résumé : ~%d caractères en entrée", len(user))
    text, author = generate_any(gcfg, system, user, status=status)
    return _assemble(meta, text, author), author
