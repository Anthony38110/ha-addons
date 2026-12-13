#!/bin/sh
# ==============================================================================
# Script de démarrage de l'add-on Babyphone iPhone (PiP & Écoute Nuit)
# ==============================================================================
set -eu

mkdir -p /tmp/hls
echo "[Babyphone] Démarrage du portail Ingress sur 0.0.0.0:8098..."
exec python3 -u /usr/local/bin/app.py
