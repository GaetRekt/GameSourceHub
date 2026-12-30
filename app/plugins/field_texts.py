"""Help texts and the « advanced » flag shared by source settings (0.1.454).

Many extensions declare the same settings (test limit, pages read by an update, pause
between requests…) without a help text. ``SourcePlugin.ui_schema`` fills the missing help
from here and marks the settings the console folds under « Réglages avancés ». An
extension's own help always wins; nothing here changes a saved value or a FieldSpec.
"""
from __future__ import annotations

import re

_INTERVAL_HELP = "Pause minimale entre deux requêtes vers le site. Plus haut : plus poli, scan plus long."
_PARALLEL_HELP = "Pages lues en même temps ; le rythme par site reste respecté."

COMMON_HELP: dict[str, str] = {
    "max_items": "Pour essayer une source : s’arrête après ce nombre de jeux. Laisse 0 en usage normal.",
    "recent_pages": "Pages relues par une mise à jour, depuis les plus récentes.",
    "full_max_pages": "Plafond d’une relecture étendue planifiée. Le bouton « Scan complet » de la source l’ignore.",
    "delay_seconds": _INTERVAL_HELP,
    "request_interval": _INTERVAL_HELP,
    "concurrency": _PARALLEL_HELP,
    "parallel_workers": _PARALLEL_HELP,
    "full_checkpoint_enabled": "Permet de reprendre un scan complet interrompu.",
    "base_url": "Adresse du site lue par les scans.",
}

_SUFFIX_HELP = (
    ("_browser_timeout", "Attente maximale d’une page ouverte dans Chromium."),
)

_ADVANCED = re.compile(
    r"^(?:full_checkpoint_.*|full_cache_.*|cache_max_age_days|.*_browser_timeout|.*_browser_clicks"
    r"|full_early_abort_.*|overlap_pages|max_depth|user_agent|timeout|max_source_mb|cloudflare_solver_url)$"
)


def help_for(key: str) -> str:
    """The shared help of a setting key, or '' when none applies."""
    key = str(key or "")
    text = COMMON_HELP.get(key)
    if text:
        return text
    for suffix, help_text in _SUFFIX_HELP:
        if key.endswith(suffix):
            return help_text
    return ""


def is_advanced(key: str) -> bool:
    """True for settings the console folds under « Réglages avancés »."""
    return bool(_ADVANCED.match(str(key or "")))
