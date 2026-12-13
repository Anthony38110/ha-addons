# ==============================================================================
# Image Docker de l'add-on local Babyphone iPhone (PiP & Écoute Nuit)
# ==============================================================================
# Version Python/Alpine épinglée volontairement (jamais `:latest`) pour garantir
# la reproductibilité des builds.
# ==============================================================================
FROM python:3.14.1-alpine3.21

# ffmpeg (libmp3lame + aac natif pour Safari/iOS), tini pour le PID 1 et tzdata.
RUN apk add --no-cache \
    ffmpeg \
    tini \
    tzdata

ENV TZ=Europe/Paris

COPY app.py /usr/local/bin/app.py
COPY run.sh /usr/local/bin/run.sh

RUN chmod +x /usr/local/bin/run.sh /usr/local/bin/app.py

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8098/api/health', timeout=2)" || exit 1

ENTRYPOINT ["/sbin/tini", "--", "/usr/local/bin/run.sh"]
