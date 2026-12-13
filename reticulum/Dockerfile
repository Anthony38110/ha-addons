# ==============================================================================
# Image Docker de l'add-on local Home Assistant : Reticulum & MeshChat
# ==============================================================================
# Versions épinglées :
#   - Reticulum MeshChat v2.4.0 (source officielle GitHub, patchée pour HA Ingress)
#   - Python 3.11-slim-bookworm + Node 20-bookworm-slim (multi-stage)
# ==============================================================================

# Étape 1 : compilation du frontend Vue/Vite patché pour HA Ingress
FROM node:26-bookworm-slim AS build-frontend

ARG MESHCHAT_VERSION=v2.4.0

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    python3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src

RUN curl -fsSL "https://github.com/liamcottle/reticulum-meshchat/archive/refs/tags/${MESHCHAT_VERSION}.tar.gz" \
    | tar -xz --strip-components=1

COPY patch_ingress.py /tmp/patch_ingress.py
RUN python3 /tmp/patch_ingress.py /src \
    && npm install --omit=dev \
    && npm run build-frontend

# Étape 2 : runtime Python allégé (rnsd + LXMF + MeshChat + Nginx Ingress)
FROM python:3.11-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    TZ=Europe/Paris \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    tini \
    bash \
    ca-certificates \
    curl \
    jq \
    netcat-openbsd \
    nginx \
    procps \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=build-frontend /src/requirements.txt /tmp/requirements.txt
# cx_freeze sert uniquement au packaging desktop Electron : inutile dans le conteneur
RUN grep -vi '^cx_freeze' /tmp/requirements.txt > /tmp/requirements-docker.txt \
    && pip install --no-cache-dir -r /tmp/requirements-docker.txt pyserial \
    && rm -f /tmp/requirements.txt /tmp/requirements-docker.txt

COPY --from=build-frontend /src/public /app/public
COPY --from=build-frontend /src/*.py /app/
COPY --from=build-frontend /src/*.json /app/
COPY --from=build-frontend /src/src/__init__.py /app/src/__init__.py
COPY --from=build-frontend /src/src/backend /app/src/backend

COPY nginx.conf /etc/nginx/reticulum.conf
COPY run.sh /usr/local/bin/run.sh
RUN chmod +x /usr/local/bin/run.sh

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/run.sh"]
