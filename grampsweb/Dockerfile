# ==============================================================================
# Image Docker de l'add-on Home Assistant Gramps Web (Généalogie)
# ==============================================================================
# Version épinglée volontairement (`26.11.3`, jamais `:latest`) pour garantir
# la reproductibilité des builds lors des redémarrages ou restaurations HA OS.
# Pour mettre à jour : vérifier les notes de version sur gramps-project/gramps-web
# puis incrémenter le tag ci-dessous et la version dans `config.yaml`.
# ==============================================================================
FROM ghcr.io/gramps-project/grampsweb:26.12.1

# Adaptation minimale du bundle SPA et middleware WSGI pour HA Ingress
# (100 % transparent en accès direct sur `/` sans en-tête `X-Ingress-Path`).
COPY patch_ingress.py /usr/local/bin/patch_ingress.py
COPY ingress_wsgi.py /app/ingress_wsgi.py
RUN python3 /usr/local/bin/patch_ingress.py /app/static \
    && rm -f /usr/local/bin/patch_ingress.py

# Script d'amorçage qui lit /data/options.json et redirige toute la persistance
# (base Gramps, médias, users, index, caches, secret) vers /data/.
COPY run.sh /usr/local/bin/run.sh
RUN chmod +x /usr/local/bin/run.sh

# Vérification de santé légère sur une route publique de l'API (aucun secret exposé)
HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/api/register/config/', timeout=3)" || exit 1

ENTRYPOINT ["/usr/local/bin/run.sh"]
