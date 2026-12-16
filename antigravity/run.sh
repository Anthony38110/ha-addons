#!/usr/bin/env bash
# ==============================================================================
# POINT D'ENTRÉE DE L'ADD-ON LOCAL ANTIGRAVITY IA (HA OS)
# ==============================================================================
# Rôles :
#   1. Lire la configuration Supervisor (`/data/options.json`).
#   2. Préparer l'environnement persistant `/data/home/.gemini` (settings.json
#      initialisé une seule fois avec permissions cadrées sur `/homeassistant`).
#   3. Démarrer le pont HTTP interne Kaizen (`/homeassistant/scripts/kaizen_antigravity_bridge.py`)
#      en boucle supervisée sur le port interne configuré (9125 par défaut).
#   4. Lancer `ttyd` sur le port Ingress 7681 pour la connexion Google OAuth et
#      l'accès admin interactif.
#
# Sécurité : ne jamais activer `set -x` (SUPERVISOR_TOKEN présent dans l'env).
# ==============================================================================
set -euo pipefail

OPTIONS_FILE="/data/options.json"
DEFAULT_MODEL=""
PRINT_TIMEOUT="900"
BRIDGE_PORT="9125"

if [ -f "${OPTIONS_FILE}" ]; then
    DEFAULT_MODEL="$(jq -r '.default_model // ""' "${OPTIONS_FILE}")"
    PRINT_TIMEOUT="$(jq -r '.print_timeout_seconds // 900' "${OPTIONS_FILE}")"
    BRIDGE_PORT="$(jq -r '.bridge_port // 9125' "${OPTIONS_FILE}")"
fi

export HOME="/data/home"
export PATH="/usr/local/bin:/data/home/.local/bin:${PATH}"
export LANG="C.UTF-8"
export LC_ALL="C.UTF-8"
export KAIZEN_AGY_MODEL="${DEFAULT_MODEL}"
export KAIZEN_AGY_TIMEOUT="${PRINT_TIMEOUT}"

# Répertoires persistants (/data survit aux redémarrages et rebuilds de l'add-on)
AGY_CONF_DIR="${HOME}/.gemini/antigravity-cli"
MCP_CONF_DIR="${HOME}/.gemini/config"
STATE_DIR="/data/kaizen_bridge"
WEBUI_DIR="/data/webui"
mkdir -p "${HOME}" "${AGY_CONF_DIR}" "${MCP_CONF_DIR}" "${STATE_DIR}" "${WEBUI_DIR}" \
    /tmp/nginx_body /tmp/nginx_proxy /tmp/nginx_fastcgi /tmp/nginx_uwsgi /tmp/nginx_scgi
chmod 700 "${HOME}" "${HOME}/.gemini" "${AGY_CONF_DIR}" "${MCP_CONF_DIR}" "${STATE_DIR}" "${WEBUI_DIR}"

# Configuration Git non sensible dans /data/home/.gitconfig
git config --global --add safe.directory /homeassistant || true
git config --global --add safe.directory /config || true
git config --global user.name "Home Assistant"
git config --global user.email "ha@local"

# Initialisation unique de settings.json (ne pas écraser les choix ultérieurs
# faits via `/model` ou `/config` dans le TUI).
SETTINGS_FILE="${AGY_CONF_DIR}/settings.json"
if [ ! -f "${SETTINGS_FILE}" ]; then
    cat >"${SETTINGS_FILE}" <<'EOF'
{
  "trustedWorkspaces": [
    "/homeassistant"
  ],
  "permissions": {
    "allow": [
      "read_file(/homeassistant)",
      "write_file(/homeassistant)",
      "command(git)",
      "command(python3)",
      "command(curl)",
      "command(ls)",
      "command(cat)",
      "command(grep)",
      "command(find)",
      "command(head)",
      "command(tail)",
      "command(diff)",
      "command(wc)",
      "command(mkdir)",
      "command(cp)",
      "command(mv)",
      "command(chmod)",
      "mcp(homeassistant/*)"
    ],
    "deny": [
      "command(rm -rf /)",
      "command(git add -f)",
      "command(git push --force)",
      "command(git push -f)"
    ]
  }
}
EOF
    chmod 600 "${SETTINGS_FILE}"
fi

# Synchronisation idempotente au démarrage :
#   1. Garantir `"mcp(homeassistant/*)"` et les outils d'inspection/édition dans
#      `permissions.allow` sans écraser les autres réglages ni les règles `deny`.
#   2. Configurer le serveur MCP Home Assistant (`http://supervisor/core/api/mcp`) dans
#      `/data/home/.gemini/config/mcp_config.json` via SUPERVISOR_TOKEN (en mémoire, chmod 600,
#      jamais affiché ni versionné dans Git).
#   3. Enregistrer le hook PreToolUse `webui-interactive-permissions` dans
#      `/data/home/.gemini/config/hooks.json` (actif uniquement en WebUI).
SETTINGS_FILE="${SETTINGS_FILE}" MCP_CONF_FILE="${MCP_CONF_DIR}/mcp_config.json" HOOKS_FILE="${MCP_CONF_DIR}/hooks.json" python3 - <<'PY'
import json
import os

settings_path = os.environ["SETTINGS_FILE"]
mcp_path = os.environ["MCP_CONF_FILE"]
hooks_path = os.environ["HOOKS_FILE"]

try:
    with open(settings_path, "r", encoding="utf-8") as fp:
        settings = json.load(fp)
    if not isinstance(settings, dict):
        settings = {}
except Exception:
    settings = {}

perms = settings.setdefault("permissions", {})
allow = perms.setdefault("allow", [])
changed = False
if "mcp(homeassistant)" in allow:
    allow.remove("mcp(homeassistant)")
    changed = True

# Règles minimales nécessaires aux sessions TUI/WebUI sans bloquer ni écraser les choix manuels
required_allows = [
    "edit_file(/homeassistant)",
    "mcp(homeassistant/*)",
    # Commandes d'inspection courantes pour éviter les soft-deny en session TUI/WebUI
    "command(echo)",
    "command(sed)",
    "command(awk)",
    "command(jq)",
    "command(stat)",
    "command(sort)",
    "command(uniq)",
    "command(tr)",
    "command(cut)",
    "command(xargs)",
    "command(rg)",
    "command(du)",
    "command(df)",
    "command(ps)",
    "command(ss)",
]
for rule in required_allows:
    if rule not in allow:
        allow.append(rule)
        changed = True
if changed:
    tmp_s = settings_path + ".tmp"
    with open(tmp_s, "w", encoding="utf-8") as fp:
        json.dump(settings, fp, ensure_ascii=False, indent=2)
    os.chmod(tmp_s, 0o600)
    os.replace(tmp_s, settings_path)

sup_tok = os.environ.get("SUPERVISOR_TOKEN", "").strip()
if not sup_tok and os.path.isfile("/run/s6/container_environment/SUPERVISOR_TOKEN"):
    try:
        with open("/run/s6/container_environment/SUPERVISOR_TOKEN", "r", encoding="utf-8") as fp:
            sup_tok = fp.read().strip()
    except OSError:
        sup_tok = ""

if sup_tok:
    try:
        with open(mcp_path, "r", encoding="utf-8") as fp:
            mcp_cfg = json.load(fp)
        if not isinstance(mcp_cfg, dict):
            mcp_cfg = {}
    except Exception:
        mcp_cfg = {}

    servers = mcp_cfg.setdefault("mcpServers", {})
    servers["homeassistant"] = {
        "serverUrl": "http://supervisor/core/api/mcp",
        "headers": {
            "Authorization": f"Bearer {sup_tok}",
        },
        "timeoutSeconds": 120,
    }
    tmp_m = mcp_path + ".tmp"
    with open(tmp_m, "w", encoding="utf-8") as fp:
        json.dump(mcp_cfg, fp, ensure_ascii=False, indent=2)
    os.chmod(tmp_m, 0o600)
    os.replace(tmp_m, mcp_path)

# Enregistrement idempotent du hook PreToolUse WebUI (sans écraser d'autres hooks)
try:
    with open(hooks_path, "r", encoding="utf-8") as fp:
        hooks_cfg = json.load(fp)
    if not isinstance(hooks_cfg, dict):
        hooks_cfg = {}
except Exception:
    hooks_cfg = {}

desired_hook = {
    "enabled": True,
    "PreToolUse": [
        {
            "matcher": "*",
            "hooks": [
                {
                    "type": "command",
                    "command": "python3 /usr/local/bin/webui_perm_hook.py",
                    "timeout": 210,
                }
            ],
        }
    ],
}
if hooks_cfg.get("webui-interactive-permissions") != desired_hook:
    hooks_cfg["webui-interactive-permissions"] = desired_hook
    tmp_h = hooks_path + ".tmp"
    with open(tmp_h, "w", encoding="utf-8") as fp:
        json.dump(hooks_cfg, fp, ensure_ascii=False, indent=2)
    os.chmod(tmp_h, 0o600)
    os.replace(tmp_h, hooks_path)
PY

CONFIG_DIR="/homeassistant"
[ -d "${CONFIG_DIR}" ] || CONFIG_DIR="/config"
BRIDGE_SCRIPT="${CONFIG_DIR}/scripts/kaizen_antigravity_bridge.py"

AGY_VER="$(agy --version 2>/dev/null | head -n 1 || echo 'inconnue')"
echo "[antigravity-addon] Démarrage · agy=${AGY_VER} · pont Kaizen=:${BRIDGE_PORT} · Ingress nginx=:7681 (WebUI=:7683, ttyd=:7682)"

# Lancement en arrière-plan du pont HTTP interne Kaizen avec auto-relance
if [ -f "${BRIDGE_SCRIPT}" ]; then
    (
        while true; do
            python3 -u "${BRIDGE_SCRIPT}" "${BRIDGE_PORT}" >>"${STATE_DIR}/bridge.log" 2>&1 || true
            sleep 3
        done
    ) </dev/null &
    echo "[antigravity-addon] Pont Kaizen démarré sur :${BRIDGE_PORT} (log: ${STATE_DIR}/bridge.log)."
else
    echo "[antigravity-addon] ATTENTION : ${BRIDGE_SCRIPT} introuvable ; pont Kaizen non démarré." >&2
fi

# Lancement en arrière-plan du backend WebUI Frosted Glass (127.0.0.1:7683)
(
    while true; do
        python3 -u /usr/local/bin/webui.py 7683 >>"${WEBUI_DIR}/webui.log" 2>&1 || true
        sleep 2
    done
) </dev/null &

# Lancement en arrière-plan de ttyd (127.0.0.1:7682, proxifié sous /terminal/)
(
    while true; do
        ttyd -i 127.0.0.1 -p 7682 -W \
            -t titleFixed="Antigravity · Terminal" \
            -t fontSize=14 \
            -t 'theme={"background":"#0f172a","foreground":"#e2e8f0","cursor":"#818cf8"}' \
            /usr/local/bin/interactive_shell.sh >/dev/null 2>&1 || true
        sleep 2
    done
) </dev/null &

# Processus principal Ingress : Nginx sur le port 7681 (filtré HA Supervisor Ingress)
exec nginx -c /etc/nginx/antigravity.conf
