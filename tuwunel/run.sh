#!/bin/sh
set -eu

OPTIONS_FILE="/data/options.json"
CONFIG_FILE="/data/tuwunel.toml"
mkdir -p /data/db

SERVER_NAME=$(jq -r '.server_name // "matrix.example.org"' "$OPTIONS_FILE")
WK_CLIENT=$(jq -r '.well_known_client_url // "https://matrix.example.org"' "$OPTIONS_FILE")
ALLOW_REG=$(jq -r 'if .allow_registration == true then "true" else "false" end' "$OPTIONS_FILE")
REG_TOKEN=$(jq -r '.registration_token // ""' "$OPTIONS_FILE")
ALLOW_FED=$(jq -r 'if .allow_federation == true then "true" else "false" end' "$OPTIONS_FILE")
MAX_REQ=$(jq -r '.max_request_size // 20971520' "$OPTIONS_FILE")

cat > "$CONFIG_FILE" <<EOF
[global]
server_name = "${SERVER_NAME}"
database_path = "/data/db"
address = ["0.0.0.0"]
port = 8008
allow_registration = ${ALLOW_REG}
allow_federation = ${ALLOW_FED}
max_request_size = ${MAX_REQ}
trusted_servers = []
EOF

if [ "$ALLOW_REG" = "true" ] && [ -n "$REG_TOKEN" ]; then
  printf 'registration_token = "%s"\n' "$REG_TOKEN" >> "$CONFIG_FILE"
fi

cat >> "$CONFIG_FILE" <<EOF

[global.well_known]
client = "${WK_CLIENT}"
EOF

echo "[Tuwunel HA Add-on] Démarrage pour ${SERVER_NAME} (federation=${ALLOW_FED}, registration=${ALLOW_REG})"
exec /usr/local/bin/tuwunel --config "$CONFIG_FILE"
