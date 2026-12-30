from __future__ import annotations

from pathlib import Path
import os
from typing import Callable, Iterable

from app import db
from app.services.exporter import build_unified
from app.services.rom_exporter import build_rom_unified
from app.services.publisher import publish_file
from app.services.git_publisher import publish_git_batch
from app.services.identity_review import publication_gate
from app.paths import state_root

ROOT = state_root()
EXPORTS_ROOT = (ROOT / "exports").resolve()

DEFAULT_UNIFIED_FILES = [
    "exports/unified/hydra.json",
    "exports/unified/catalog.json",
    "exports/unified/catalog.index.json",
    "exports/romdeck/catalog.json",
    "exports/romdeck/catalog.index.json",
]


def publish_export_files(
    targets: Iterable[str] | None = None,
    *,
    log: Callable[[str], None] | None = None,
    rebuild: bool = True,
    rebuild_domains: Iterable[str] | None = None,
) -> dict:
    """Publish one or more generated JSON exports using the saved publisher config.

    This is shared by the HTTP endpoint and the automation scheduler so both paths
    have exactly the same safety checks and remote path layout.

    ``rebuild_domains`` (0.1.445, automation only): rebuild only ``pc`` and/or ``rom``;
    ``None`` keeps the historical behaviour (every domain among the targets).
    """
    cfg = db.get_app_config("publisher", {}) or {}
    if not cfg.get("token"):
        raise RuntimeError("Token éditeur absent")

    domains = None if rebuild_domains is None else {str(x) for x in rebuild_domains}
    files = list(DEFAULT_UNIFIED_FILES if targets is None else targets)
    if not files:
        raise ValueError("Aucun export sélectionné pour la publication")
    if len(files) > 100:
        raise ValueError("Publication limitée à 100 fichiers par opération")
    if any(not isinstance(item, str) or not item.strip() for item in files):
        raise ValueError("Chaque chemin d'export doit être une chaîne non vide")
    # ``rebuild=False`` is used by scheduled auto-publish: the source job that just
    # succeeded already rebuilt the unified/ROM exports, so a second full identity
    # pass right before upload only doubled the job duration.
    if rebuild and (domains is None or "pc" in domains) and any(str(x).startswith("exports/unified/") for x in files):
        if log:
            log("🔄 Reconstruction/validation du catalogue unified avant publication…")
        unified = build_unified()
        if log:
            log(f"✅ Unified prêt · {int(unified.get('items') or 0)} entrée(s)")
    if rebuild and (domains is None or "rom" in domains) and any(str(x).startswith("exports/romdeck/") for x in files):
        if log:
            log("🔄 Reconstruction/validation des exports ROMDeck…")
        rom = build_rom_unified()
        if log:
            log(f"✅ ROMDeck prêt · {int(rom.get('items') or rom.get('games') or 0)} entrée(s)")

    _bring_exports_current(files, log)

    # Always gate the freshly rebuilt snapshot, not a stale previous index.
    gate = publication_gate()
    if not gate.get("ok"):
        detail = ", ".join(f"{x['status']}={x['count']}" for x in (gate.get("blockers") or []))
        raise RuntimeError(
            f"Publication bloquée par la revue des identités: {detail}. "
            "Corrige/valide les attributions dans l'onglet Identités."
        )

    prefix = str(cfg.get("path_prefix") or "").strip("/")
    published: list[dict] = []
    failed: list[dict] = []
    skipped: list[dict] = []

    upload_candidates: list[tuple[str, Path, str]] = []
    for rel in files:
        rel = str(rel).lstrip("/")
        p = (ROOT / rel).resolve()
        if EXPORTS_ROOT != p and EXPORTS_ROOT not in p.parents:
            failed.append({"file": rel, "error": "Seuls les fichiers sous exports/ peuvent être publiés"})
            continue
        if not p.exists() or not p.is_file():
            skipped.append({"file": rel, "reason": "fichier absent"})
            continue
        if p.suffix.lower() != ".json":
            failed.append({"file": rel, "error": "Seuls les exports JSON sont autorisés"})
            continue

        under_exports = p.relative_to(EXPORTS_ROOT).as_posix()
        remote = f"{prefix}/{under_exports}" if prefix else under_exports
        upload_candidates.append((rel, p, remote))

    # 0.1.411: published files carry the names chosen for sources in the console (the files on
    # disk keep the original names, which the server's rules read; ids are unchanged).
    from app.services import source_names
    renamed_copies: list[Path] = []
    if source_names.names():
        relabeled = []
        for rel, p, remote in upload_candidates:
            copy = source_names.relabeled_copy(p)
            if copy is not None:
                renamed_copies.append(copy)
            relabeled.append((rel, copy or p, remote))
        upload_candidates = relabeled
    try:
        return _publish_candidates(cfg, upload_candidates, published, failed, skipped, log)
    finally:
        for copy in renamed_copies:
            copy.unlink(missing_ok=True)


def _bring_exports_current(files: list[str], log: Callable[[str], None] | None, attempts: int = 3) -> None:
    """0.1.445: a link observed during a long build no longer discards it.

    A client resolution that records a 404 while the catalogue rebuilds left the finished
    build stale, and the automation started another full rebuild five minutes later. The
    exports are now re-filtered from their unfiltered twins (seconds to minutes), a few
    times at most, before the publication gives up as before.
    """
    from app.services import link_health, link_refresh

    def stale() -> list[str]:
        return [path for path in files if not link_health.exports_current(path)]

    remaining = stale()
    for _ in range(attempts):
        if not remaining:
            return
        if log:
            log("🔗 Liens modifiés : exports filtrés de nouveau avant publication")
        pc = any(not path.startswith("exports/romdeck/") for path in remaining)
        rom = any(path.startswith("exports/romdeck/") for path in remaining)
        targets = [t for t in link_refresh.stale_targets() if (rom if t.startswith("exports/romdeck/") else pc)]
        outcome = link_refresh.refresh(wait=True, log=log, stale=targets)
        if "pc" in outcome.get("rebuild", []):
            break
        if "rom" in outcome.get("rebuild", []):
            build_rom_unified()
        remaining = stale()
    if remaining:
        raise RuntimeError('link_quality_export_refresh_required')


def _publish_candidates(cfg, upload_candidates, published, failed, skipped, log):
    # The Contents API base64-encodes the whole file into a JSON request. A
    # 750 MiB catalogue therefore materialises multiple GiB in RAM and can be
    # rejected by Gitea/reverse-proxy. Use native Git for large Gitea
    # publishes, including their small companion files in the SAME commit.
    try:
        threshold_mib = max(8, min(512, int(os.getenv("GSH_PUBLISH_GIT_THRESHOLD_MIB", "64"))))
    except ValueError:
        threshold_mib = 64
    large = any(p.stat().st_size > threshold_mib * 1024 * 1024 for _, p, _ in upload_candidates)
    provider = str(cfg.get("kind") or "").lower()
    if large and provider == "gitea":
        if log:
            log("📦 Export volumineux détecté : publication Git en flux (sans requête JSON géante)")
        try:
            results = publish_git_batch(cfg, [(p, remote) for _, p, remote in upload_candidates], log=log)
            published.extend({"file": rel, **result} for (rel, _, _), result in zip(upload_candidates, results))
        except Exception as exc:
            # Do not fall back to the JSON Contents API on a failed Git push;
            # that is the exact path that risks OOM, 500 and partial commits.
            msg = str(exc)
            if log:
                log(f"❌ Publication Git interrompue : {msg}")
            failed.extend({"file": rel, "remote_path": remote, "error": msg}
                          for rel, _, remote in upload_candidates)
    elif large and provider == "github" and any(p.stat().st_size > 95 * 1024 * 1024 for _, p, _ in upload_candidates):
        msg = ("GitHub refuse les fichiers de plus de 100 MiB dans un dépôt Git classique. "
               "Publie le grand catalogue sur Gitea, une URL de téléchargement GameSourceHub, "
               "ou un stockage adapté ; ne l'envoie pas via l'API Contents.")
        if log:
            log(f"❌ {msg}")
        failed.extend({"file": rel, "remote_path": remote, "error": msg}
                      for rel, _, remote in upload_candidates)
    else:
        for rel, p, remote in upload_candidates:
            try:
                result = publish_file(cfg, p, remote, f"Update {str(rel).removeprefix('exports/')} from GameSourceHub")
                published.append({"file": rel, **result})
                if log:
                    log(f"📤 {remote}: {result.get('action', 'published')}")
            except Exception as exc:
                failed.append({"file": rel, "remote_path": remote, "error": str(exc)})
                if log:
                    log(f"❌ Publication {remote}: {exc}")

    return {
        "ok": not failed and bool(published),
        "provider": cfg.get("kind"),
        "repository": f"{cfg.get('owner', '')}/{cfg.get('repo', '')}",
        "branch": cfg.get("branch") or "main",
        "published": published,
        "skipped": skipped,
        "failed": failed,
    }
