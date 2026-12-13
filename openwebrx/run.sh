#!/bin/sh
# ==============================================================================
# Script de démarrage de l'add-on local OpenWebRX+ (Exploration WebSDR)
# ==============================================================================
# Rôle :
#   1. Préparer /data/openwebrx et /etc/openwebrx/openwebrx.conf (port 8073).
#   2. Initialiser settings.json (profils FM Test, Aviation LFKP/Régionale, 2m,
#      PMR446) et bookmarks.json au premier démarrage (ou si reset_default_config).
#   3. Démarrer OpenWebRX+ en avant-plan.
# ==============================================================================
set -eu

DATA_DIR="/data/openwebrx"
CONF_DIR="/etc/openwebrx"
mkdir -p "$DATA_DIR" "$CONF_DIR"

cat > "${CONF_DIR}/openwebrx.conf" <<'EOF'
[core]
data_directory = /data/openwebrx
temporary_directory = /tmp
log_level = INFO

[web]
port = 8073
ipv6 = false
EOF

python3 - <<'PY'
import json
import os

options_path = "/data/options.json"
data_dir = "/data/openwebrx"
settings_path = os.path.join(data_dir, "settings.json")
bookmarks_path = os.path.join(data_dir, "bookmarks.json")

opts = {}
if os.path.exists(options_path):
    with open(options_path, "r", encoding="utf-8") as f:
        opts = json.load(f)

sdr_serial = str(opts.get("sdr_serial") or "").strip()
reset_cfg = bool(opts.get("reset_default_config", False))
max_clients = int(opts.get("max_clients", 10))

if reset_cfg or not os.path.exists(settings_path):
    sdr_cfg = {
        "name": "Nooelec NESDR SMArt v5",
        "type": "rtl_sdr",
        "ppm": 0,
        "rf_gain": 38.6,
        "direct_sampling": 0,
        "profiles": {
            "fm_bas": {
                "name": "FM Radio (Test · 98–100,4 MHz)",
                "center_freq": 99200000,
                "samp_rate": 2400000,
                "start_freq": 99800000,
                "start_mod": "wfm",
                "rf_gain": 25.0,
                "tuning_step": 50000,
            },
            "fm_haut": {
                "name": "FM Radio Haut (101,5–103,9 MHz)",
                "center_freq": 102700000,
                "samp_rate": 2400000,
                "start_freq": 103400000,
                "start_mod": "wfm",
                "rf_gain": 25.0,
                "tuning_step": 50000,
            },
            "air_lfkp": {
                "name": "Aviation LFKP (118,6–121,0 MHz)",
                "center_freq": 119800000,
                "samp_rate": 2400000,
                "start_freq": 119616667,
                "start_mod": "am",
                "rf_gain": 38.6,
                "tuning_step": 8333,
            },
            "air_reg": {
                "name": "Aviation Régionale (121,0–123,4 MHz)",
                "center_freq": 122200000,
                "samp_rate": 2400000,
                "start_freq": 121500000,
                "start_mod": "am",
                "rf_gain": 38.6,
                "tuning_step": 8333,
            },
            "air_autoinfo": {
                "name": "Aviation Auto-Info (122,5–124,9 MHz)",
                "center_freq": 123700000,
                "samp_rate": 2400000,
                "start_freq": 123500000,
                "start_mod": "am",
                "rf_gain": 38.6,
                "tuning_step": 8333,
            },
            "vhf_2m": {
                "name": "VHF 2m (144–146 MHz)",
                "center_freq": 145000000,
                "samp_rate": 2048000,
                "start_freq": 145500000,
                "start_mod": "nfm",
                "rf_gain": 38.6,
                "tuning_step": 12500,
            },
            "pmr446": {
                "name": "PMR446 Talkies (446 MHz)",
                "center_freq": 446100000,
                "samp_rate": 1024000,
                "start_freq": 446006250,
                "start_mod": "nfm",
                "rf_gain": 38.6,
                "tuning_step": 6250,
            },
        },
    }
    if sdr_serial:
        sdr_cfg["device"] = sdr_serial

    settings = {
        "version": 8,
        "max_clients": max_clients,
        "max_clients_per_ip": max_clients,
        "receiver_name": "Maison (SDR)",
        "receiver_location": "France",
        "receiver_asl": 410,
        "receiver_admin": "admin@local",
        "receiver_gps": {"lat": 45.5706, "lon": 5.4262},
        "receiver_country": "FR",
        "fft_fps": 12,
        "fft_size": 4096,
        "fft_voverlap_factor": 0.3,
        "wfm_deemphasis_tau": 5e-5,
        "wfm_rds_rbds": False,
        "waterfall_auto_level_default_mode": True,
        "sdrs": {"nooelec_v5": sdr_cfg},
    }
    with open(settings_path, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
    print(f"[OpenWebRX+] settings.json généré (device={sdr_serial or 'auto'}, 7 profils).")
else:
    # Met à jour max_clients et device si besoin sans écraser les profils personnalisés
    with open(settings_path, "r", encoding="utf-8") as f:
        settings = json.load(f)
    settings["max_clients"] = max_clients
    settings["max_clients_per_ip"] = max_clients
    with open(settings_path, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
    print("[OpenWebRX+] settings.json existant conservé.")

if reset_cfg or not os.path.exists(bookmarks_path):
    bookmarks = [
        {"name": "France Inter (Mont Pilat)", "frequency": 99800000, "modulation": "wfm", "scannable": False},
        {"name": "France Bleu Isère", "frequency": 101800000, "modulation": "wfm", "scannable": False},
        {"name": "France Info (Mont Pilat)", "frequency": 103400000, "modulation": "wfm", "scannable": False},
        {"name": "LFKP Tour-du-Pin Cessieu (119.615)", "frequency": 119616667, "modulation": "am", "scannable": True},
        {"name": "Urgence Aviation (121.500)", "frequency": 121500000, "modulation": "am", "scannable": True},
        {"name": "Auto-Information A/A (123.500)", "frequency": 123500000, "modulation": "am", "scannable": True},
        {"name": "PMR446 Canal 1", "frequency": 446006250, "modulation": "nfm", "scannable": True},
        {"name": "PMR446 Canal 8", "frequency": 446093750, "modulation": "nfm", "scannable": True},
    ]
    with open(bookmarks_path, "w", encoding="utf-8") as f:
        json.dump(bookmarks, f, indent=2, ensure_ascii=False)
    print(f"[OpenWebRX+] bookmarks.json généré ({len(bookmarks)} favoris).")
PY

echo "[OpenWebRX+] Démarrage du serveur WebSDR sur 0.0.0.0:8073..."
if command -v openwebrx >/dev/null 2>&1; then
  exec openwebrx
elif [ -f /opt/openwebrx/openwebrx.py ]; then
  exec python3 /opt/openwebrx/openwebrx.py
else
  echo "[OpenWebRX+] ERREUR : binaire openwebrx introuvable." >&2
  exit 1
fi
