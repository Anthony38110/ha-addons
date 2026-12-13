#!/usr/bin/env bash
# ==============================================================================
# Point d'entrée de l'add-on local Home Assistant : Reticulum & MeshChat
# ==============================================================================
# Chaîne de démarrage :
#   1. Lecture des options `/data/options.json` via `jq`.
#   2. Génération dynamique de `/data/reticulum/config` (`rnsd` Transport Node,
#      interface RNode TCP/Serial vers LilyGO T3-S3 868 MHz, serveur TCP 4242).
#   3. Démarrage de `rnsd` puis attente de l'instance partagée (port 37428).
#   4. Démarrage de Reticulum MeshChat sur `127.0.0.1:8000` (headless).
#   5. Démarrage de Nginx Ingress en avant-plan sur le port 8099.
# ==============================================================================

set -euo pipefail

OPTIONS_FILE="/data/options.json"
RNS_DIR="/data/reticulum"
MESHCHAT_DIR="/data/meshchat"
IDENTITY_FILE="${MESHCHAT_DIR}/identity"

mkdir -p "${RNS_DIR}" "${MESHCHAT_DIR}" /tmp/nginx_body /tmp/nginx_proxy /tmp/nginx_fastcgi /tmp/nginx_uwsgi /tmp/nginx_scgi

# Lecture sécurisée des options de l'add-on
RNODE_MODE="$(jq -r '.rnode_mode // "tcp"' "${OPTIONS_FILE}")"
RNODE_TARGET_RAW="$(jq -r '.rnode_target // "192.168.1.100"' "${OPTIONS_FILE}")"
LORA_FREQ="$(jq -r '.lora_frequency_hz // 869525000' "${OPTIONS_FILE}")"
LORA_BW="$(jq -r '.lora_bandwidth_hz // 125000' "${OPTIONS_FILE}")"
LORA_TXP="$(jq -r '.lora_txpower_dbm // 14' "${OPTIONS_FILE}")"
LORA_SF="$(jq -r '.lora_spreading_factor // 8' "${OPTIONS_FILE}")"
LORA_CR="$(jq -r '.lora_coding_rate // 5' "${OPTIONS_FILE}")"
ENABLE_TRANSPORT="$(jq -r 'if .enable_transport == false then "No" else "Yes" end' "${OPTIONS_FILE}")"
ENABLE_TCP_SERVER="$(jq -r 'if .enable_tcp_server == false then "no" else "yes" end' "${OPTIONS_FILE}")"
DISPLAY_NAME="$(jq -r '.display_name // "Home Assistant"' "${OPTIONS_FILE}")"
AUTO_ANNOUNCE_INTERVAL="$(jq -r '.auto_announce_interval_seconds // 3600' "${OPTIONS_FILE}")"

# RNodeInterface.TCPConnection ajoute lui-même le port 7633 (`TARGET_PORT = 7633`) :
# on normalise donc `rnode_target` en retirant un éventuel `tcp://` ou `:7633`.
RNODE_TCP_HOST="${RNODE_TARGET_RAW#tcp://}"
RNODE_TCP_HOST="${RNODE_TCP_HOST%:7633}"

# Génération de la configuration Reticulum (`rnsd`)
{
    cat <<EOF
# Généré automatiquement au démarrage de l'add-on local Reticulum (ne pas éditer ici ;
# modifier plutôt les options de l'add-on dans Home Assistant).

[reticulum]
  enable_transport = ${ENABLE_TRANSPORT}
  share_instance = Yes
  shared_instance_port = 37428
  instance_control_port = 37429
  panic_on_interface_error = No

[logging]
  loglevel = 4

[interfaces]
  # Serveur TCP LAN / Tailscale pour clients externes (Sideband, NomadNet, MeshChat)
  [[Serveur TCP LAN Reticulum]]
    type = TCPServerInterface
    interface_enabled = ${ENABLE_TCP_SERVER}
    listen_ip = 0.0.0.0
    listen_port = 4242
EOF

    if [[ "${RNODE_MODE}" == "tcp" ]]; then
        cat <<EOF

  # Passerelle LoRa LilyGO T3-S3 (SX1262 868 MHz) via Wi-Fi TCP KISS (port 7633)
  [[RNode LilyGO T3S3 LoRa 868]]
    type = RNodeInterface
    interface_enabled = yes
    port = tcp://${RNODE_TCP_HOST}
    frequency = ${LORA_FREQ}
    bandwidth = ${LORA_BW}
    txpower = ${LORA_TXP}
    spreadingfactor = ${LORA_SF}
    codingrate = ${LORA_CR}
EOF
    elif [[ "${RNODE_MODE}" == "serial" ]]; then
        cat <<EOF

  # Passerelle LoRa LilyGO T3-S3 (SX1262 868 MHz) via USB série
  [[RNode LilyGO T3S3 LoRa 868]]
    type = RNodeInterface
    interface_enabled = yes
    port = ${RNODE_TARGET_RAW}
    frequency = ${LORA_FREQ}
    bandwidth = ${LORA_BW}
    txpower = ${LORA_TXP}
    spreadingfactor = ${LORA_SF}
    codingrate = ${LORA_CR}
EOF
    fi
} > "${RNS_DIR}/config"

echo "[reticulum_addon] Configuration générée (mode RNode=${RNODE_MODE}, cible=${RNODE_TARGET_RAW}, freq=${LORA_FREQ} Hz, bw=${LORA_BW} Hz, SF=${LORA_SF}, CR=4/${LORA_CR}, TX=${LORA_TXP} dBm)"

# Identité persistante dédiée à MeshChat pour conserver la même adresse LXMF entre redémarrages
if [[ ! -f "${IDENTITY_FILE}" ]]; then
    echo "[reticulum_addon] Génération d'une identité LXMF persistante dans ${IDENTITY_FILE}..."
    python3 /app/meshchat.py --generate-identity-file "${IDENTITY_FILE}"
fi

RNSD_PID=""
MESHCHAT_PID=""
NGINX_PID=""

cleanup() {
    echo "[reticulum_addon] Arrêt propre des services..."
    [[ -n "${NGINX_PID}" ]] && kill "${NGINX_PID}" 2>/dev/null || true
    [[ -n "${MESHCHAT_PID}" ]] && kill "${MESHCHAT_PID}" 2>/dev/null || true
    [[ -n "${RNSD_PID}" ]] && kill "${RNSD_PID}" 2>/dev/null || true
    wait 2>/dev/null || true
}
trap cleanup SIGTERM SIGINT

# 1. Lancement du démon Transport `rnsd`
echo "[reticulum_addon] Démarrage de rnsd..."
rnsd --config "${RNS_DIR}" &
RNSD_PID=$!

# Attente de la disponibilité de l'instance partagée `rnsd` avant de lancer MeshChat
for _i in $(seq 1 30); do
    if rnstatus --config "${RNS_DIR}" >/dev/null 2>&1; then
        echo "[reticulum_addon] Instance rnsd prête."
        break
    fi
    sleep 1
done

# 2. Lancement de Reticulum MeshChat sur loopback uniquement (protégé par Nginx Ingress)
echo "[reticulum_addon] Démarrage de Reticulum MeshChat (127.0.0.1:8000, nom=${DISPLAY_NAME})..."
python3 /app/meshchat.py \
    --headless \
    --host 127.0.0.1 \
    --port 8000 \
    --identity-file "${IDENTITY_FILE}" \
    --reticulum-config-dir "${RNS_DIR}" \
    --storage-dir "${MESHCHAT_DIR}" &
MESHCHAT_PID=$!

# Attente courte que MeshChat écoute sur 127.0.0.1:8000
for _i in $(seq 1 30); do
    if nc -z 127.0.0.1 8000 2>/dev/null; then
        echo "[reticulum_addon] MeshChat prêt sur 127.0.0.1:8000."
        break
    fi
    sleep 1
done

# Synchronisation du display_name (si encore par défaut) et de l'intervalle d'auto-annonce
python3 - "${DISPLAY_NAME}" "${AUTO_ANNOUNCE_INTERVAL}" <<'PY' || true
import json, sys, urllib.request
display_name = sys.argv[1]
announce_interval = int(sys.argv[2])
with urllib.request.urlopen("http://127.0.0.1:8000/api/v1/config", timeout=5) as resp:
    cfg = json.loads(resp.read().decode("utf-8")).get("config", {})
payload = {}
current = (cfg.get("display_name") or "").strip()
if not current or current in ("Anonymous", "Anonymous Peer"):
    payload["display_name"] = display_name
if int(cfg.get("auto_announce_interval_seconds") or 0) != announce_interval or (announce_interval > 0 and not cfg.get("auto_announce_enabled")):
    payload["auto_announce_interval_seconds"] = announce_interval
if payload:
    req = urllib.request.Request(
        "http://127.0.0.1:8000/api/v1/config",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="PATCH",
    )
    with urllib.request.urlopen(req, timeout=5) as resp2:
        if resp2.status == 200:
            print(f"[reticulum_addon] Configuration MeshChat synchronisée : {payload}")
PY

# 3. Lancement de Nginx HA Ingress (sans `exec` pour préserver `trap cleanup`)
echo "[reticulum_addon] Démarrage de Nginx Ingress sur :8099..."
nginx -c /etc/nginx/reticulum.conf &
NGINX_PID=$!
wait "${NGINX_PID}"
