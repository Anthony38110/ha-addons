#!/bin/sh
# ==============================================================================
# Script de démarrage de l'add-on local Music Assistant · Alexa Skill (HA OS)
# ==============================================================================
# - Centralise la persistance des identifiants ASK CLI sous `/data/.ask` afin
#   qu'ils survivent aux mises à jour et soient inclus dans les sauvegardes HA.
# - Crée le lien symbolique `/root/.ask -> /data/.ask` et exporte
#   `ASK_CREDENTIALS_DIR=/data/.ask` pour que `app.py` et `ask-cli` utilisent le
#   même répertoire persistant.
# - Gère un mot de passe de secours `/data/app_password.txt` (chmod 600, jamais
#   affiché) si `APP_PASSWORD` n'est pas fourni dans `/data/options.json`.
# - Garantit `PORT=5000` et `HOST=0.0.0.0` sans jamais publier de port LAN.
# ==============================================================================
set -eu

# Préparation de l'arborescence persistante sous /data (sauvegardée par HA)
mkdir -p /data/.ask
chmod 700 /data/.ask

# Redirection de /root/.ask -> /data/.ask pour compatibilité totale avec ask-cli
if [ -d /root/.ask ] && [ ! -L /root/.ask ]; then
  if [ -z "$(ls -A /root/.ask 2>/dev/null)" ]; then
    rmdir /root/.ask
  else
    cp -a /root/.ask/. /data/.ask/
    rm -rf /root/.ask
  fi
fi
if [ ! -L /root/.ask ]; then
  ln -s /data/.ask /root/.ask
fi

# Indique explicitement à app.py (via setup_helpers.ask_home_from_credentials_dir)
# d'utiliser /data comme HOME pour les identifiants ASK.
export ASK_CREDENTIALS_DIR="/data/.ask"
export PORT="5000"
export HOST="0.0.0.0"

# Secours si APP_PASSWORD est absent de /data/options.json (jamais loggué)
if [ ! -s /data/app_password.txt ]; then
  /app/venv/bin/python -c "import secrets; print(secrets.token_urlsafe(18), end='')" > /data/app_password.txt
  chmod 600 /data/app_password.txt
fi
export APP_PASSWORD="${APP_PASSWORD:-/data/app_password.txt}"

echo "[Alexa Skill HA Add-on] Démarrage sur 0.0.0.0:${PORT} (persistance ASK: /data/.ask)"

cd /app
exec /app/venv/bin/python /app/src/app.py
