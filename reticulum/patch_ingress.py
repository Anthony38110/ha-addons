#!/usr/bin/env python3
"""Adaptation du frontend Reticulum MeshChat v2.4.0 pour Home Assistant Ingress.

HA Ingress sert l'application sous `/api/hassio_ingress/<token>/`.
Ce script rend les URLs d'assets, les appels `axios`, les WebSockets (`/ws` et
appels audio) et les liens statiques compatibles avec n'importe quel sous-chemin
Ingress tout en conservant un fonctionnement normal sur `/` en accès direct.
"""

from pathlib import Path
import sys

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()


def replace_exact(rel_path: str, old: str, new: str) -> None:
    """Remplace une chaîne exacte et échoue explicitement si elle est introuvable."""
    path = ROOT / rel_path
    content = path.read_text(encoding="utf-8")
    if old not in content:
        raise RuntimeError(f"Motif introuvable dans {rel_path}: {old!r}")
    path.write_text(content.replace(old, new, 1), encoding="utf-8")


# 1. Vite : chemins d'assets relatifs (`./assets/...`)
replace_exact(
    "vite.config.js",
    "export default {\n",
    "export default {\n\n    base: './',\n",
)

# 2. Axios (main.js & call.js) : préfixe automatiquement `/api/` avec le chemin Ingress courant
INGRESS_AXIOS_SNIPPET = """// provide axios globally
window.axios = axios;
const __ingressBase = window.location.pathname.replace(/\\/(?:index\\.html|call\\.html)?$/, '');
window.axios.interceptors.request.use((config) => {
    if (config.url && config.url.startsWith('/api/')) {
        config.url = `${__ingressBase}${config.url}`;
    }
    return config;
});"""

replace_exact("src/frontend/main.js", "// provide axios globally\nwindow.axios = axios;", INGRESS_AXIOS_SNIPPET)
replace_exact("src/frontend/call.js", "// provide axios globally\nwindow.axios = axios;", INGRESS_AXIOS_SNIPPET)

# 3. WebSocket principal (`/ws`) et WebSocket d'appel audio
replace_exact(
    "src/frontend/js/WebSocketConnection.js",
    'this.ws = new WebSocket(location.origin.replace(/^http/, \'ws\') + "/ws");',
    "this.ws = new WebSocket(new URL('./ws', window.location.href).href.replace(/^http/, 'ws'));",
)
replace_exact(
    "src/frontend/components/call/CallPage.vue",
    "this.ws = new WebSocket(location.origin.replace(/^http/, 'ws') + `/api/v1/calls/${callHash}/audio`);",
    "this.ws = new WebSocket(new URL(`./api/v1/calls/${callHash}/audio`, window.location.href).href.replace(/^http/, 'ws'));",
)

# 4. Ressources statiques racine dans index.html et composants Vue
replace_exact(
    "src/frontend/index.html",
    '<link rel="manifest" href="/manifest.json">',
    '<link rel="manifest" href="manifest.json">',
)
replace_exact(
    "src/frontend/index.html",
    "    // install service worker\n    if('serviceWorker' in navigator){\n        navigator.serviceWorker.register('/service-worker.js');\n    }",
    "    // Service worker désactivé sous HA Ingress pour éviter les conflits de scope racine",
)
replace_exact(
    "src/frontend/components/App.vue",
    'src="/assets/images/logo-chat-bubble.png"',
    ":src=\"'assets/images/logo-chat-bubble.png'\"",
)
replace_exact(
    "src/frontend/components/tools/ToolsPage.vue",
    'href="/rnode-flasher/index.html"',
    'href="rnode-flasher/index.html"',
)
replace_exact(
    "src/frontend/components/tools/ToolsPage.vue",
    'src="/rnode-flasher/reticulum_logo_512.png"',
    ":src=\"'rnode-flasher/reticulum_logo_512.png'\"",
)

# 5. Compatibilité lxmf >= 1.3.x : propagation_destination vaut None tant que le nœud de propagation local est désactivé
replace_exact(
    "meshchat.py",
    '"lxmf_local_propagation_node_address_hash": self.message_router.propagation_destination.hexhash,',
    '"lxmf_local_propagation_node_address_hash": self.message_router.propagation_destination.hexhash if self.message_router.propagation_destination else None,',
)

print("Patch HA Ingress appliqué avec succès sur", ROOT)
