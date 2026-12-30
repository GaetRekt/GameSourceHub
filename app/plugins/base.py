from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Callable

from app.catalog import CatalogItem

LogFn = Callable[[str], None]

@dataclass
class FieldSpec:
    key: str
    label: str
    kind: str = "text"  # text,password,number,bool,textarea,choices
    secret: bool = False
    default: Any = None
    help: str = ""
    minimum: float | int | None = None
    maximum: float | int | None = None
    step: float | int | None = None
    # 0.1.454: shown under « Réglages avancés » in the console (see field_texts.is_advanced).
    advanced: bool = False


class AccountLoginError(RuntimeError):
    """A sign-in refused by a site, with a stable code for the console."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class SourcePlugin:
    slug = "base"
    name = "Base"
    description = ""
    fields: list[FieldSpec] = []
    domain = "game"
    # Sources whose incremental mode scans only a recent subset must start from a
    # trustworthy full snapshot. Otherwise a first incremental run would publish a
    # truncated source catalog.
    incremental_requires_baseline = False
    incremental_baseline_min_items = 0
    # Optional safety floor for explicit Full scans. A source can use this to
    # refuse an obviously truncated first Full when no historical baseline exists.
    full_snapshot_min_items = 0
    authoritative_snapshot = False
    # 0.1.380: set by the runner for « Scan complet »; read the whole site, no partial cache.
    exhaustive_full = False
    # Refuse a scan whose raw→deduplicated collapse exceeds 65 % (corruption signal).
    dedupe_collapse_guard = True
    incremental_label = "Mettre à jour"
    # 0.1.408: a source on a site with member accounts can sign in once from the console.
    # login() returns the settings to save (session cookies); the password is never kept.
    # 0.1.411: ``account_login = "captcha"`` for a sign-in form that asks a CAPTCHA: the
    # server's browser fills the form (signin_spec), the member answers the CAPTCHA in the
    # console, then signin_settings() turns the browser's cookies into the settings to save.
    account_login: bool | str = False
    account_login_help = ""

    @classmethod
    def validate_config_patch(cls, incoming: Any) -> dict[str, Any]:
        """Validate only submitted fields, preserving legacy stored settings."""
        if not isinstance(incoming, dict):
            raise ValueError("config : objet attendu")
        fields = {field.key: field for field in cls.fields}
        result = {}
        for key, value in incoming.items():
            field = fields.get(key)
            if field is None:
                raise ValueError(f"Réglage inconnu : {key}")
            # 0.1.454: null clears a saved secret; '' and the mask keep it.
            if field.secret and value is None:
                result[key] = ""
                continue
            if field.secret and value in ("••••••••", "********", ""):
                continue
            name = field.label or key
            if field.kind == "bool":
                if not isinstance(value, bool):
                    raise ValueError(f"{name} : booléen attendu")
            elif field.kind == "number":
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"{name} : nombre attendu")
                try:
                    finite = math.isfinite(value)
                except OverflowError:
                    finite = False
                if not finite:
                    raise ValueError(f"{name} : nombre fini attendu")
                if field.minimum is not None and value < field.minimum:
                    raise ValueError(f"{name} : minimum {field.minimum}")
                if field.maximum is not None and value > field.maximum:
                    raise ValueError(f"{name} : maximum {field.maximum}")
                # Step is a UI increment: historical defaults do not always
                # align with it. Integral fields still reject fractional counts.
                if isinstance(field.default, int) and not isinstance(field.default, bool) and field.step == 1:
                    if value != int(value):
                        raise ValueError(f"{name} : entier attendu")
            elif field.kind == "choices":
                # 0.1.421: values ticked in a list the source fills itself (``field_choices``).
                if not isinstance(value, list) or len(value) > 500:
                    raise ValueError(f"{name} : liste de 500 valeurs au plus attendue")
                cleaned = []
                for item in value:
                    if not isinstance(item, str) or not 0 < len(item) <= 200 or any(ord(c) < 32 for c in item):
                        raise ValueError(f"{name} : valeurs texte attendues")
                    if item not in cleaned:
                        cleaned.append(item)
                value = cleaned
            elif not isinstance(value, str):
                raise ValueError(f"{name} : texte attendu")
            result[key] = value
        return result

    def field_choices(self, key: str) -> list[dict[str, Any]]:
        """For a ``choices`` field: the values to offer, read from the site or service.

        0.1.421. Each item is ``{"value", "label"}`` plus an optional ``"detail"`` (one short
        line) and ``"group"``. Raise ``ValueError`` with a message for the console when the
        list cannot be read (address, key, network); never put a secret in that message.
        """
        raise NotImplementedError

    def __init__(self, config: dict[str, Any], log: LogFn):
        self.config = config
        self.log = log
        self.diagnostics = config.get("__diagnostics")
        self._cancel_check = config.get("__cancel_check")

    def solve_cloudflare(self, url: str, *, max_bytes: int | None = 12 * 1024 * 1024) -> dict[str, Any] | None:
        """0.1.452: read ``url`` through the Cloudflare solver when one is available.

        For a page this source reads itself (never a file meant for a client). Returns
        ``{"url", "status", "html", "cookies", "user_agent"}`` or ``None`` when no solver
        is set or found. The cookies and user agent can be reused for the next pages of
        the same site; ask again when a page comes back challenged.
        """
        from app.services import cloudflare_solver
        endpoint = cloudflare_solver.effective_endpoint(self.config.get("cloudflare_solver_url"))
        if not endpoint:
            return None
        self.check_cancelled()
        result = cloudflare_solver.solve(endpoint, url, max_bytes=max_bytes)
        self.log(f"{getattr(self, 'name', 'Source')} : page lue par le solveur Cloudflare")
        return result

    def check_cancelled(self) -> None:
        check = self._cancel_check
        if callable(check):
            check()

    def diag(self, event: str, *, status: str | None = None, reason: str | None = None, **fields: Any) -> None:
        self.check_cancelled()
        collector = self.diagnostics
        if collector is None:
            return
        try:
            collector.emit(event, status=status, reason=reason, **fields)
        except Exception as exc:
            # Diagnostics must never make a scraper fail.
            self.log(f"⚠️ Diagnostic interne ignoré: {exc}")

    def scan(self, mode: str = "incremental", options: dict[str, Any] | None = None) -> list[CatalogItem]:
        raise NotImplementedError

    def login(self, username: str, password: str) -> dict[str, Any]:
        """Sign in with the member's account; return the settings to save (never the password)."""
        raise NotImplementedError

    def signin_spec(self) -> dict[str, Any]:
        """For ``account_login = "captcha"``: the sign-in page and its form.

        ``{"url", "host", "username", "password", "check": [...], "submit", "error",
        "signed_in": callable(html, cookies) -> bool}``; the selectors are CSS selectors.
        ``app.plugins.phpbb.browser_signin_spec`` builds it for a phpBB forum.
        """
        raise NotImplementedError

    def signin_settings(self, cookies: list[dict[str, Any]]) -> dict[str, Any]:
        """For ``account_login = "captcha"``: the settings to save from the browser's cookies."""
        raise NotImplementedError

    @classmethod
    def ui_schema(cls) -> dict[str, Any]:
        from app.plugins import field_texts
        return {
            "slug": cls.slug,
            "name": cls.name,
            "description": cls.description,
            # 0.1.454: common help and the « advanced » flag filled in on copies; the
            # extension's own help always wins and FieldSpec objects are never changed.
            "fields": [{**f.__dict__,
                        "help": f.help or field_texts.help_for(f.key),
                        "advanced": bool(f.advanced or field_texts.is_advanced(f.key))}
                       for f in cls.fields],
            "authoritative_snapshot": bool(getattr(cls, "authoritative_snapshot", False)),
            "incremental_requires_baseline": bool(getattr(cls, "incremental_requires_baseline", False)),
            "full_snapshot_min_items": int(getattr(cls, "full_snapshot_min_items", 0) or 0),
            "incremental_label": str(getattr(cls, "incremental_label", "Mettre à jour")),
            "domain": str(getattr(cls, "domain", "game")),
            "account_login": bool(getattr(cls, "account_login", False)),
            "account_login_mode": ("captcha" if getattr(cls, "account_login", False) == "captcha"
                                   else "form" if getattr(cls, "account_login", False) else None),
            "account_login_help": str(getattr(cls, "account_login_help", "") or ""),
        }
