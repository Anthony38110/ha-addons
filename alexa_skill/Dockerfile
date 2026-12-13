# ==============================================================================
# Image Docker de l'add-on local Music Assistant · Alexa Skill
# ==============================================================================
# Version épinglée volontairement (`0.0.39-beta`, jamais `:latest`) pour garantir
# la reproductibilité des builds lors des redémarrages ou restaurations HA OS.
# Source amont : https://github.com/alams154/music-assistant-alexa-skill-prototype
# Pour mettre à jour : vérifier `VERSION` et le changelog amont, puis incrémenter
# le tag ci-dessous et la version dans `config.yaml`.
# ==============================================================================
FROM ghcr.io/alams154/music-assistant-skill:0.0.39-beta

# Script d'amorçage qui prépare la persistance ASK sous /data/.ask et lance
# l'application Flask en pointant vers /app/src/app.py.
COPY run.sh /usr/local/bin/run.sh
RUN chmod +x /usr/local/bin/run.sh

# Vérification de santé légère sur /status (200 si non protégé, 401 si Basic
# Auth active — dans les deux cas le serveur Flask répond correctement).
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD /app/venv/bin/python -c "import http.client; c = http.client.HTTPConnection('127.0.0.1', 5000, timeout=3); c.request('GET', '/status'); r = c.getresponse(); exit(0 if r.status in (200, 401) else 1)"

ENTRYPOINT ["/usr/local/bin/run.sh"]
