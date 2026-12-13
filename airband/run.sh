#!/bin/sh
# ==============================================================================
# Script de démarrage de l'add-on Radio Aviation LFKP (RTL-Airband + Icecast)
# ==============================================================================
# Rôle :
#   1. Lire /data/options.json et générer des mots de passe Icecast éphémères.
#   2. Produire /tmp/icecast.xml (loopback 127.0.0.1:8000) et /tmp/rtl_airband.conf.
#   3. Démarrer Icecast, attendre l'ouverture du port 8000, puis lancer rtl_airband.
#   4. Démarrer le serveur Web/API Ingress Python (/usr/local/bin/app.py) sur 8099.
# ==============================================================================
set -eu

OPTIONS_FILE="/data/options.json"
ICECAST_CONF="/tmp/icecast.xml"
AIRBAND_CONF="/tmp/rtl_airband.conf"
STATS_FILE="/tmp/rtl_airband_stats.prom"
RECORDINGS_DIR="/data/recordings"

mkdir -p "$RECORDINGS_DIR" /tmp/icecast
rm -f "$STATS_FILE"

# Détection de l'utilisateur système créé par le paquet Alpine `icecast`
if id icecast >/dev/null 2>&1; then
  ICECAST_USER="icecast"
  ICECAST_GROUP="$(id -gn icecast)"
else
  ICECAST_USER="nobody"
  ICECAST_GROUP="$(id -gn nobody)"
fi
chown -R "${ICECAST_USER}:${ICECAST_GROUP}" /tmp/icecast

# Génération des configurations et mots de passe éphémères en Python (typage strict libconfig)
python3 - <<'PY'
import json
import secrets
from xml.sax.saxutils import escape

with open("/data/options.json", "r", encoding="utf-8") as f:
    opts = json.load(f)

sdr_serial = str(opts.get("sdr_serial") or "").strip()
gain = float(opts.get("gain", 38.6))
correction_ppm = int(opts.get("correction_ppm", 0))
center_freq_mhz = float(opts.get("center_freq_mhz", 119.8))
channel_freq_mhz = float(opts.get("channel_freq_mhz", 119.616667))
channel_label = str(opts.get("channel_label") or "LFKP 119.615 (A/A)").strip()
squelch_snr_db = float(opts.get("squelch_snr_db", 0.0))
record_tx = bool(opts.get("record_transmissions", True))

source_pw = secrets.token_hex(16)
relay_pw = secrets.token_hex(16)
admin_pw = secrets.token_hex(16)

with open("/etc/airband/icecast.xml.tmpl", "r", encoding="utf-8") as f:
    ice_tmpl = f.read()

import os
ice_user = os.popen("id -un icecast 2>/dev/null || echo nobody").read().strip()
ice_group = os.popen(f"id -gn {ice_user}").read().strip()

ice_xml = (
    ice_tmpl
    .replace("__SOURCE_PASSWORD__", escape(source_pw))
    .replace("__RELAY_PASSWORD__", escape(relay_pw))
    .replace("__ADMIN_PASSWORD__", escape(admin_pw))
    .replace("__ICECAST_USER__", escape(ice_user))
    .replace("__ICECAST_GROUP__", escape(ice_group))
)
with open("/tmp/icecast.xml", "w", encoding="utf-8") as f:
    f.write(ice_xml)
os.chmod("/tmp/icecast.xml", 0o600)

def lcfg_str(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')

device_selector = (
    f'  serial = "{lcfg_str(sdr_serial)}";'
    if sdr_serial
    else "  index = 0;"
)

squelch_line = (
    f"\n      squelch_snr_threshold = {squelch_snr_db:.2f};"
    if squelch_snr_db > 0.0
    else ""
)

file_output = ""
if record_tx:
    file_output = """,
        {
          type = "file";
          directory = "/data/recordings";
          filename_template = "LFKP";
          split_on_transmission = true;
          dated_subdirectories = false;
        }"""

airband_conf = f"""# Configuration générée automatiquement par run.sh — ne pas éditer ici
use_localtime = true;
stats_filepath = "/tmp/rtl_airband_stats.prom";
stats_update_interval = 2.0;

# Découpage propre des transmissions VHF (anti-clics squelch < 0.5 s, fin après 2 s de silence)
split_tx_drop_shorter_than = 0.5;
split_max_idle_time = 2.0;
split_max_file_time = 120.0;

devices:
({{
  type = "rtlsdr";
{device_selector}
  gain = {gain:.2f};
  centerfreq = {center_freq_mhz:.6f};
  correction = {correction_ppm};
  channels:
  (
    {{
      freq = {channel_freq_mhz:.6f};
      modulation = "am";{squelch_line}
      outputs: (
        {{
          type = "icecast";
          server = "127.0.0.1";
          port = 8000;
          mountpoint = "lfkp.mp3";
          name = "{lcfg_str(channel_label)}";
          genre = "ATC";
          description = "VHF Airband AM local (Home Assistant)";
          username = "source";
          password = "{source_pw}";
        }}{file_output}
      );
    }}
  );
}});
"""

with open("/tmp/rtl_airband.conf", "w", encoding="utf-8") as f:
    f.write(airband_conf)
os.chmod("/tmp/rtl_airband.conf", 0o600)

print(
    f"[Radio LFKP] Config prête : serial={sdr_serial or 'index:0'}, "
    f"center={center_freq_mhz:.6f} MHz, channel={channel_freq_mhz:.6f} MHz, "
    f"gain={gain:.1f} dB, squelch={'auto' if squelch_snr_db <= 0 else f'{squelch_snr_db:.1f} dB'}, "
    f"record={record_tx}"
)
PY

# Lancement d'Icecast en loopback 127.0.0.1:8000
echo "[Radio LFKP] Démarrage d'Icecast (127.0.0.1:8000)..."
icecast -c "$ICECAST_CONF" &
ICECAST_PID=$!

# Attente active de l'ouverture du port 8000 (max 10 s)
i=0
while [ "$i" -lt 20 ]; do
  if python3 -c "import socket; s=socket.create_connection(('127.0.0.1', 8000), 0.5); s.close()" 2>/dev/null; then
    break
  fi
  i=$((i + 1))
  sleep 0.5
done

# Lancement de rtl_airband en avant-plan sur stdout/stderr
echo "[Radio LFKP] Démarrage de rtl_airband..."
/app/rtl_airband -F -e -c "$AIRBAND_CONF" &
AIRBAND_PID=$!

APP_PID=""
STOPPING=0

cleanup() {
  STOPPING=1
  echo "[Radio LFKP] Arrêt propre des services..."
  kill ${APP_PID:-} "$AIRBAND_PID" "$ICECAST_PID" 2>/dev/null || true
  wait ${APP_PID:-} "$AIRBAND_PID" "$ICECAST_PID" 2>/dev/null || true
  exit 0
}
trap cleanup INT TERM

# Serveur Web Ingress + API REST + proxy MP3 (pid principal via python3)
echo "[Radio LFKP] Démarrage du portail Ingress sur 0.0.0.0:8099..."
python3 /usr/local/bin/app.py \
  --airband-pid "$AIRBAND_PID" \
  --icecast-pid "$ICECAST_PID" &
APP_PID=$!

# Si l'un des processus critiques s'arrête hors arrêt demandé, on quitte en erreur
while kill -0 "$APP_PID" 2>/dev/null; do
  if [ "$STOPPING" -eq 1 ]; then
    break
  fi
  if ! kill -0 "$ICECAST_PID" 2>/dev/null; then
    [ "$STOPPING" -eq 1 ] && exit 0
    echo "[Radio LFKP] ERREUR : Icecast s'est arrêté de façon inattendue."
    STOPPING=1
    kill "$APP_PID" "$AIRBAND_PID" 2>/dev/null || true
    exit 1
  fi
  if ! kill -0 "$AIRBAND_PID" 2>/dev/null; then
    [ "$STOPPING" -eq 1 ] && exit 0
    echo "[Radio LFKP] ERREUR : rtl_airband s'est arrêté de façon inattendue."
    STOPPING=1
    kill "$APP_PID" "$ICECAST_PID" 2>/dev/null || true
    exit 1
  fi
  sleep 2
done

[ "$STOPPING" -eq 1 ] && exit 0
wait "$APP_PID"
