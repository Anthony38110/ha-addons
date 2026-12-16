# ==============================================================================
# Image Docker de l'add-on local Home Assistant : Antigravity IA
# ==============================================================================
# Base Debian Bookworm (amd64) : Antigravity CLI (`agy`) requiert glibc >= 2.28
# et ne fonctionne pas sur Alpine (musl).
# ==============================================================================
FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    TZ=Europe/Paris \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    HOME=/data/home

# Dépendances système : tini, shell, outils réseau/Git, Python 3 et Nginx (Ingress).
RUN apt-get update && apt-get install -y --no-install-recommends \
    tini \
    bash \
    ca-certificates \
    curl \
    git \
    jq \
    nginx \
    python3 \
    tzdata \
    openssh-client \
    procps \
    && rm -rf /var/lib/apt/lists/*

# Installation de ttyd 1.7.7 (non packagé dans Debian Bookworm) pour le terminal HA Ingress
RUN curl -fsSL https://github.com/tsl0922/ttyd/releases/download/1.7.7/ttyd.x86_64 -o /usr/local/bin/ttyd \
    && chmod +x /usr/local/bin/ttyd \
    && /usr/local/bin/ttyd --version

# Installation officielle d'Antigravity CLI (`agy`) dans /usr/local/bin
RUN curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin \
    && /usr/local/bin/agy --version

COPY run.sh /usr/local/bin/run.sh
COPY interactive_shell.sh /usr/local/bin/interactive_shell.sh
COPY webui.py /usr/local/bin/webui.py
COPY webui_perm_hook.py /usr/local/bin/webui_perm_hook.py
COPY nginx.conf /etc/nginx/antigravity.conf
COPY static/index.html /usr/local/share/antigravity_webui/index.html
RUN chmod +x /usr/local/bin/run.sh /usr/local/bin/interactive_shell.sh /usr/local/bin/webui.py /usr/local/bin/webui_perm_hook.py

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/run.sh"]
