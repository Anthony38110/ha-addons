# ==============================================================================
# Image Docker de l'add-on local Cave à Vin (Climadiff)
# ==============================================================================
# Base Python 3.12 Debian slim épinglée (jamais `:latest`) pour disposer du
# wheel Pillow sans compilation C et garantir la reproductibilité des builds.
# ==============================================================================
FROM python:3.15.3-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    tini \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir pillow==11.1.0

ENV TZ=Europe/Paris

WORKDIR /app
COPY app.py /app/app.py
COPY run.sh /app/run.sh
COPY static /app/static

RUN chmod +x /app/run.sh /app/app.py

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8097/api/health', timeout=2)" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/app/run.sh"]
