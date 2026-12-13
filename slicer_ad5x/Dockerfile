# ==============================================================================
# Image Docker de l'add-on local Slicer 3D · FlashForge AD5X
# ==============================================================================
# Base Ubuntu 24.04 épinglée, alignée sur l'AppImage officielle OrcaSlicer
# v2.5.3 Ubuntu 24.04 x86_64 (extraite sans FUSE pour fonctionner en conteneur).
# ==============================================================================
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    TZ=Europe/Paris \
    ORCA_VERSION=2.5.3

# Dépendances système requises par OrcaSlicer CLI + Xvfb + Python venv
RUN apt-get update && apt-get install -y --no-install-recommends \
    tini \
    tzdata \
    ca-certificates \
    curl \
    python3 \
    python3-venv \
    xvfb \
    libglib2.0-0t64 \
    libgtk-3-0t64 \
    libglu1-mesa \
    libegl1 \
    libgl1 \
    libwebkit2gtk-4.1-0 \
    libxkbcommon0 \
    libfontconfig1 \
    libdbus-1-3 \
    libnss3 \
    libasound2t64 \
    libcurl4t64 \
    libgomp1 \
    libsm6 \
    libxext6 \
    libxrender1 \
    libxi6 \
    libxrandr2 \
    libxcursor1 \
    libxinerama1 \
    libatk1.0-0t64 \
    libatk-bridge2.0-0t64 \
    libcairo2 \
    libpango-1.0-0 \
    libgdk-pixbuf-2.0-0 \
    libsecret-1-0 \
    libgstreamer1.0-0 \
    libgstreamer-plugins-base1.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Environnement Python isolé pour le serveur HTTP/WebSocket aiohttp
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir aiohttp==3.11.16

# Téléchargement et extraction de l'AppImage OrcaSlicer v2.5.3 (sans FUSE)
RUN mkdir -p /opt/orcaslicer \
    && curl -fsSL "https://github.com/OrcaSlicer/OrcaSlicer/releases/download/v${ORCA_VERSION}/OrcaSlicer_Linux_AppImage_Ubuntu2404_V${ORCA_VERSION}.AppImage" -o /tmp/OrcaSlicer.AppImage \
    && chmod +x /tmp/OrcaSlicer.AppImage \
    && cd /opt/orcaslicer \
    && /tmp/OrcaSlicer.AppImage --appimage-extract \
    && rm -f /tmp/OrcaSlicer.AppImage \
    && ORCA_BIN="$(find /opt/orcaslicer/squashfs-root -maxdepth 3 -type f -name 'orca-slicer' | head -n 1)" \
    && test -n "${ORCA_BIN}" \
    && echo "OrcaSlicer binary found at: ${ORCA_BIN}" \
    && if [ -x /opt/orcaslicer/squashfs-root/AppRun ]; then \
         ln -sf /opt/orcaslicer/squashfs-root/AppRun /usr/local/bin/orca-slicer; \
       else \
         ln -sf "${ORCA_BIN}" /usr/local/bin/orca-slicer; \
       fi

WORKDIR /app
COPY app.py /app/app.py
COPY slicer_engine.py /app/slicer_engine.py
COPY run.sh /app/run.sh
COPY static /app/static
COPY profiles /app/profiles

RUN chmod +x /app/run.sh /app/app.py /app/slicer_engine.py

HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD /opt/venv/bin/python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8098/api/health', timeout=2)" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/app/run.sh"]
