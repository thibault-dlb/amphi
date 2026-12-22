"""Résumé et index via Claude Code en mode non interactif (`claude -p`), sans clé API.

Deux maillons, essayés dans l'ordre avant Gemini :

- claudepro : claude.exe avec CLAUDE_CONFIG_DIR=~/.claude-2 (compte pro), modèle opus.
  Reproduit la fonction `claudepro` du profil PowerShell, que Python ne peut pas appeler ;
  disponible si claude.exe et le dossier ~/.claude-2 existent.
- claude : claude.exe sans CLAUDE_CONFIG_DIR (compte par défaut), modèle sonnet.

Chaque appel tourne sans fenêtre, dans un dossier temporaire vide, sans aucun outil ni
personnalisation (--safe-mode) : Claude ne fait que lire le prompt et répondre. Le prompt
passe par l'entrée standard (la ligne de commande Windows est limitée à 32 k caractères).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from ..config import GeminiConfig

log = logging.getLogger(__name__)

PRO_CONFIG_DIR = Path.home() / ".claude-2"

# Variables posées par une session Claude Code parente : un claude lancé depuis un terminal
# Claude Code se croirait sinon sous-processus de cette session.
_SESSION_VARS = ("CLAUDECODE", "CLAUDE_PID")
_SESSION_PREFIXES = (
    "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION", "CLAUDE_CODE_CHILD",
    "CLAUDE_CODE_MESSAGING", "CLAUDE_CODE_SSE_PORT", "CLAUDE_CODE_STARTER",
)


class ClaudeError(RuntimeError):
    """Échec d'un maillon Claude (introuvable, quota, délai, réponse vide ou en erreur)."""


@dataclass
class Runner:
    name: str                 # « claudepro » ou « claude »
    exe: str
    model: str                # alias demandé (opus, sonnet…)
    env: dict[str, str | None] = field(default_factory=dict)  # None = variable retirée


def find_exe() -> str | None:
    found = shutil.which("claude")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    return str(local) if local.is_file() else None


def runners(gcfg: GeminiConfig) -> list[Runner]:
    """Maillons Claude disponibles sur ce PC, dans l'ordre d'essai."""
    if not gcfg.claude_enabled:
        return []
    exe = find_exe()
    if not exe:
        return []
    out: list[Runner] = []
    if PRO_CONFIG_DIR.is_dir():
        out.append(Runner(
            "claudepro", exe, gcfg.claude_pro_model.strip() or "opus",
            {"CLAUDE_CONFIG_DIR": str(PRO_CONFIG_DIR)},
        ))
    out.append(Runner("claude", exe, gcfg.claude_model.strip() or "sonnet",
                      {"CLAUDE_CONFIG_DIR": None}))
    return out


def describe(gcfg: GeminiConfig) -> str:
    """Ce qui a été détecté, pour les Réglages."""
    if not gcfg.claude_enabled:
        return "Claude désactivé"
    exe = find_exe()
    if not exe:
        return "claude.exe introuvable (Claude Code non installé ?)"
    found = [f"{r.name} ({r.model})" for r in runners(gcfg)]
    return "Détecté : " + ", ".join(found) + f" — {exe}"


def pretty_model(model_id: str, fallback: str) -> str:
    """claude-opus-5-5 → « Opus 5.5 » ; sinon l'alias demandé, capitalisé."""
    parts = model_id.split("-")
    if len(parts) >= 3 and parts[0] == "claude":
        family = parts[1].capitalize()
        version = ".".join(p for p in parts[2:] if p.isdigit() and len(p) <= 2)
        return f"{family} {version}".strip()
    return fallback.capitalize()


def to_json_schema(schema: dict) -> dict:
    """Schéma au format Gemini (types en majuscules, property_ordering) → JSON Schema."""
    out: dict = {}
    for key, value in schema.items():
        if key == "property_ordering":
            continue
        if key == "type" and isinstance(value, str):
            out[key] = value.lower()
        elif key == "properties" and isinstance(value, dict):
            out[key] = {k: to_json_schema(v) for k, v in value.items()}
        elif key == "items" and isinstance(value, dict):
            out[key] = to_json_schema(value)
        else:
            out[key] = value
    return out


def _env(runner: Runner) -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if k not in _SESSION_VARS and not k.startswith(_SESSION_PREFIXES)
    }
    for key, value in runner.env.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def _short(text: str, limit: int = 300) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def is_quota(message: str) -> bool:
    s = message.lower()
    return any(w in s for w in ("usage limit", "rate limit", "hit your limit", "limit reached",
                                "quota", "429", "overloaded", "credit balance"))


def run(
    runner: Runner, system: str, user: str, json_schema: dict | None, timeout_s: int,
) -> tuple[str, str]:
    """Un appel `claude -p`. Renvoie (texte, identifiant du modèle réellement utilisé)."""
    cmd = [
        runner.exe, "-p",
        "--model", runner.model,
        "--output-format", "json",
        "--tools", "",
        "--no-session-persistence",
        "--safe-mode",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--system-prompt", system,
    ]
    if json_schema is not None:
        cmd += ["--json-schema", json.dumps(to_json_schema(json_schema), ensure_ascii=False)]
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    with tempfile.TemporaryDirectory(prefix="amphi-claude-") as cwd:
        try:
            proc = subprocess.Popen(
                cmd, cwd=cwd, env=_env(runner), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags,
            )
        except OSError as exc:
            raise ClaudeError(f"lancement impossible ({exc})") from exc
        try:
            out, err = proc.communicate(user.encode("utf-8"), timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise ClaudeError(f"sans réponse après {timeout_s // 60} min") from None

    stdout = out.decode("utf-8", errors="replace").strip()
    stderr = err.decode("utf-8", errors="replace").strip()
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        raise ClaudeError(
            f"code {proc.returncode} : {_short(stderr or stdout) or 'sortie vide'}"
        )
    result = data.get("result")
    if data.get("is_error") or data.get("subtype") != "success":
        raise ClaudeError(_short(result or stderr or data.get("subtype") or "erreur inconnue"))

    usage = data.get("modelUsage") or {}
    model_id = max(usage, key=lambda m: usage[m].get("outputTokens", 0)) if usage else ""
    structured = data.get("structured_output")
    if json_schema is not None and structured is not None:
        return json.dumps(structured, ensure_ascii=False), model_id
    text = (result or "").strip() if isinstance(result, str) else ""
    if not text:
        raise ClaudeError("réponse vide")
    return text, model_id
