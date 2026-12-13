#!/usr/bin/env bash
# ==============================================================================
# Script de démarrage de l'add-on Slicer 3D · FlashForge AD5X
# ==============================================================================
# Prépare le stockage persistant (/data/jobs) et le dossier de travail
# éphémère (/tmp/slicer_work), puis lance le serveur aiohttp Python avec arrêt
# propre sur SIGINT/SIGTERM (code 0).
# ==============================================================================
set -euo pipefail

mkdir -p /data/jobs /tmp/slicer_work
rm -rf /tmp/slicer_work/* 2>/dev/null || true

APP_PID=""
cleanup() {
  if [[ -n "${APP_PID}" ]] && kill -0 "${APP_PID}" 2>/dev/null; then
    kill -TERM "${APP_PID}" 2>/dev/null || true
    wait "${APP_PID}" 2>/dev/null || true
  fi
  exit 0
}
trap cleanup INT TERM

/opt/venv/bin/python -u /app/app.py &
APP_PID=$!
wait "${APP_PID}"
