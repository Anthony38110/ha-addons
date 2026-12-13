#!/usr/bin/env bash
# ==============================================================================
# Script de démarrage de l'add-on Cave à Vin (Climadiff)
# ==============================================================================
# Prépare les répertoires persistants (/data/photos) et éphémères (/media/cave_tmp),
# puis lance le serveur HTTP Python avec arrêt propre sur SIGINT/SIGTERM (code 0).
# ==============================================================================
set -euo pipefail

mkdir -p /data/photos /media/cave_tmp
# Nettoyage préventif d'éventuelles images temporaires orphelines au boot
rm -f /media/cave_tmp/*.jpg 2>/dev/null || true

APP_PID=""
cleanup() {
  if [[ -n "${APP_PID}" ]] && kill -0 "${APP_PID}" 2>/dev/null; then
    kill -TERM "${APP_PID}" 2>/dev/null || true
    wait "${APP_PID}" 2>/dev/null || true
  fi
  exit 0
}
trap cleanup INT TERM

python3 -u /app/app.py &
APP_PID=$!
wait "${APP_PID}"
