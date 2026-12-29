#!/bin/sh
# ==============================================================================
# Script de démarrage de l'add-on Home Assistant Gramps Web (HA OS)
# ==============================================================================
# - Lit la configuration Supervisor depuis /data/options.json via Python (inclus
#   dans l'image, aucune dépendance supplémentaire).
# - Centralise 100 % des données persistantes sous /data/ pour les sauvegardes HA.
# - Génère une clé secrète Flask persistante au premier lancement (jamais loggée).
# - Démarre Gramps Web derrière le middleware WSGI HA Ingress (`ingress_wsgi:app`)
#   avec un nombre de workers Gunicorn maîtrisé.
# ==============================================================================
set -eu

OPTIONS_FILE="/data/options.json"

# Lecture sûre des options Supervisor (fallback sur valeurs par défaut si absent)
eval "$(python3 - <<'PY'
import json, shlex

defaults = {
    "tree_name": "Famille",
    "base_url": "https://gramps.example.org",
    "gunicorn_workers": 2,
    "gunicorn_timeout": 180,
    "disable_registration": True,
    "proxy_fix_x_for": 2,
}
try:
    with open("/data/options.json", "r", encoding="utf-8") as f:
        data = json.load(f)
except Exception:
    data = {}

merged = {**defaults, **{k: v for k, v in data.items() if v is not None}}
print(f"TREE_NAME={shlex.quote(str(merged['tree_name']))}")
print(f"BASE_URL={shlex.quote(str(merged['base_url']))}")
print(f"GUNICORN_NUM_WORKERS={int(merged['gunicorn_workers'])}")
print(f"GUNICORN_TIMEOUT={int(merged['gunicorn_timeout'])}")
print(f"DISABLE_REG={'true' if merged['disable_registration'] else 'false'}")
print(f"PROXY_FIX_X_FOR={int(merged['proxy_fix_x_for'])}")
PY
)"

# Préparation de l'arborescence persistante dans /data (incluse dans backups HA)
mkdir -p \
  /data/grampsdb \
  /data/media \
  /data/users \
  /data/indexdir \
  /data/thumbnail_cache \
  /data/cache/request_cache \
  /data/cache/persistent_cache \
  /data/cache/reports \
  /data/cache/export \
  /data/backups \
  /data/secret \
  /root/.gramps

# Redirection du répertoire de bases Gramps (/root/.gramps/grampsdb -> /data/grampsdb)
# afin que la CLI `gramps` et l'API Web pointent exactement vers le même stockage.
if [ -d /root/.gramps/grampsdb ] && [ ! -L /root/.gramps/grampsdb ]; then
  if [ -z "$(ls -A /root/.gramps/grampsdb 2>/dev/null)" ]; then
    rmdir /root/.gramps/grampsdb
  else
    cp -a /root/.gramps/grampsdb/. /data/grampsdb/
    rm -rf /root/.gramps/grampsdb
  fi
fi
if [ ! -L /root/.gramps/grampsdb ]; then
  ln -s /data/grampsdb /root/.gramps/grampsdb
fi

# Liaison de /app/secret vers /data/secret pour conserver le secret Flask d'origine
if [ -d /app/secret ] && [ ! -L /app/secret ]; then
  rm -rf /app/secret
fi
if [ ! -L /app/secret ]; then
  ln -s /data/secret /app/secret
fi

# Génération unique d'une clé secrète Flask persistante (sans jamais l'afficher)
if [ ! -s /data/secret/secret ]; then
  python3 -c "import secrets; print(secrets.token_urlsafe(48), end='')" > /data/secret/secret
  chmod 600 /data/secret/secret
fi

# Export des variables attendues par gramps_webapi et /docker-entrypoint.sh
export GRAMPSWEB_SECRET_KEY
GRAMPSWEB_SECRET_KEY="$(cat /data/secret/secret)"
export GRAMPSWEB_TREE="$TREE_NAME"
export GRAMPSWEB_BASE_URL="$BASE_URL"
export GRAMPSWEB_MEDIA_BASE_DIR="/data/media"
export GRAMPSWEB_USER_DB_URI="sqlite:////data/users/users.sqlite"
export GRAMPSWEB_SEARCH_INDEX_DB_URI="sqlite:////data/indexdir/search_index.db"
export GRAMPSWEB_THUMBNAIL_CACHE_CONFIG__CACHE_DIR="/data/thumbnail_cache"
export GRAMPSWEB_REQUEST_CACHE_CONFIG__CACHE_DIR="/data/cache/request_cache"
export GRAMPSWEB_PERSISTENT_CACHE_CONFIG__CACHE_DIR="/data/cache/persistent_cache"
export GRAMPSWEB_REPORT_DIR="/data/cache/reports"
export GRAMPSWEB_EXPORT_DIR="/data/cache/export"
export GRAMPSWEB_BACKUP_DIR="/data/backups"
export GRAMPSWEB_REGISTRATION_DISABLED="$DISABLE_REG"
export GRAMPSWEB_PROXY_FIX_X_FOR="$PROXY_FIX_X_FOR"
export GRAMPSWEB_DISABLE_TELEMETRY="true"
export GUNICORN_NUM_WORKERS
export GUNICORN_TIMEOUT
export TZ="Europe/Paris"

echo "[Gramps Web HA Add-on] Démarrage arbre='${GRAMPSWEB_TREE}' workers=${GUNICORN_NUM_WORKERS} timeout=${GUNICORN_TIMEOUT}s registration_disabled=${GRAMPSWEB_REGISTRATION_DISABLED} ingress=true"

# /docker-entrypoint.sh exécute les migrations DB utilisateurs puis lance la commande passée en argument
exec /docker-entrypoint.sh gunicorn \
  -w "${GUNICORN_NUM_WORKERS}" \
  -b 0.0.0.0:5000 \
  --pythonpath /app \
  ingress_wsgi:app \
  --timeout "${GUNICORN_TIMEOUT}" \
  --limit-request-line 8190 \
  --preload
