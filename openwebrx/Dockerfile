# ==============================================================================
# Image Docker de l'add-on local OpenWebRX+ (Exploration WebSDR)
# ==============================================================================
# Version amont épinglée volontairement (pas de `:latest`) afin qu'un rebuild
# ne tire jamais une version non testée.
# Référence : https://hub.docker.com/r/slechev/openwebrxplus/tags
# ==============================================================================
FROM slechev/openwebrxplus:1.2.133

ENV TZ=Europe/Paris

COPY run.sh /usr/local/bin/run.sh
RUN chmod +x /usr/local/bin/run.sh

# Réduit l'intervalle du HEALTHCHECK amont (30 s -> 5 s) pour que Supervisor
# et `hassio.app_start` valident le démarrage en ~5 s au lieu d'attendre 30 s.
HEALTHCHECK --interval=5s --timeout=3s --start-period=2s --retries=6 CMD /healthcheck.sh || exit 1

ENTRYPOINT ["/usr/local/bin/run.sh"]
