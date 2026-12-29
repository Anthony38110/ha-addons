#!/usr/bin/env python3
"""Adaptation minimale du bundle SPA Gramps Web pour Home Assistant Ingress.

Exécuté lors du build Docker sur `/app/static`.
Les remplacements effectués sont 100 % neutres lorsque `window.__HA_INGRESS_PREFIX__`
est absent ou vide (accès direct sur `/` via un reverse proxy externe).

Sous HA Ingress (`/api/hassio_ingress/<token>/`), le shim injecté par
`ingress_wsgi.py` fournit `window.__HA_INGRESS_PREFIX__`, `window.__haStrip` et
`window.__haPrefix`, ce qui permet :
  - au routeur SPA d'interpréter `location.pathname` sans le préfixe Ingress ;
  - aux redirections login / first-run / OIDC de revenir à la racine Ingress ;
  - à MapLibre `transformRequest` de préfixer et d'authentifier les tuiles `/api/media/`.
"""

from pathlib import Path
import sys

STATIC_DIR = Path(sys.argv[1] if len(sys.argv) > 1 else "/app/static").resolve()

ROUTER_OLD = "this._loadPage(decodeURIComponent(e.pathname))"
ROUTER_NEW = (
    "this._loadPage((window.__haStrip||((p)=>p))(decodeURIComponent(e.pathname)))"
)

DOC_LOC_OLD = 'document.location.href="/"'
DOC_LOC_NEW = 'document.location.href=(window.__HA_INGRESS_PREFIX__||"")+"/"'

WIN_LOC_OLD = 'window.location.href="/"'
WIN_LOC_NEW = 'window.location.href=(window.__HA_INGRESS_PREFIX__||"")+"/"'

MAPLIBRE_OLD = (
    'if(("Image"===t||"Tile"===t)&&i.pathname.startsWith("/api/media/"))'
    '{const e=localStorage.getItem("access_token")||i.searchParams.get("jwt");'
    'i.searchParams.delete("jwt");'
    'const t=e?{Authorization:`Bearer ${e}`}:{};'
    'return{url:i.toString(),headers:t}}'
)
MAPLIBRE_NEW = (
    'if(("Image"===t||"Tile"===t)&&'
    '((window.__haStrip||((p)=>p))(i.pathname)).startsWith("/api/media/"))'
    '{const e=localStorage.getItem("access_token")||i.searchParams.get("jwt");'
    'i.searchParams.delete("jwt");'
    'if(window.__haPrefix){i.pathname=window.__haPrefix(i.pathname)}'
    'const t=e?{Authorization:`Bearer ${e}`}:{};'
    'return{url:i.toString(),headers:t}}'
)


def find_main_bundle(static_dir: Path) -> Path:
    """Repère dynamiquement le bundle principal (sans coder son hash en dur)."""
    candidates = [
        js_file
        for js_file in sorted(static_dir.glob("*.js"))
        if ROUTER_OLD in js_file.read_text(encoding="utf-8", errors="ignore")
    ]
    if len(candidates) != 1:
        raise RuntimeError(
            f"Impossible d'identifier un bundle SPA unique dans {static_dir} "
            f"(trouvés: {[p.name for p in candidates]})"
        )
    return candidates[0]


def replace_required(content: str, old: str, new: str, label: str) -> tuple[str, int]:
    """Remplace toutes les occurrences d'un motif exact et échoue s'il est absent."""
    count = content.count(old)
    if count == 0:
        raise RuntimeError(f"Motif introuvable pour le patch Ingress ({label}): {old!r}")
    return content.replace(old, new), count


def main() -> None:
    bundle = find_main_bundle(STATIC_DIR)
    content = bundle.read_text(encoding="utf-8")

    stats: list[str] = []
    for label, old, new in (
        ("router_loadPage", ROUTER_OLD, ROUTER_NEW),
        ("document_location_root", DOC_LOC_OLD, DOC_LOC_NEW),
        ("window_location_root", WIN_LOC_OLD, WIN_LOC_NEW),
        ("maplibre_transformRequest", MAPLIBRE_OLD, MAPLIBRE_NEW),
    ):
        content, count = replace_required(content, old, new, label)
        stats.append(f"{label}={count}")

    bundle.write_text(content, encoding="utf-8")
    print(f"[patch_ingress] {bundle.name} patché avec succès ({', '.join(stats)})")


if __name__ == "__main__":
    main()
