# ==============================================================================
# Image Docker de l'add-on local Radio Aviation LFKP (RTLSDR-Airband)
# ==============================================================================
# Version amont épinglée volontairement (pas de `:latest`) afin qu'un rebuild
# ne tire jamais une version non testée. Mettre à jour après lecture des notes
# de version : https://github.com/rtl-airband/RTLSDR-Airband/releases
# ==============================================================================
FROM ghcr.io/rtl-airband/rtlsdr-airband:v7.0.1

# Icecast pour le flux MP3 continu interne, Python 3 pour le portail Ingress/API,
# jq pour la lecture d'options et tzdata pour l'horodatage Europe/Paris.
RUN apk add --no-cache \
    icecast \
    python3 \
    jq \
    tzdata

ENV TZ=Europe/Paris

RUN mkdir -p /etc/airband /usr/local/bin

COPY icecast.xml.tmpl /etc/airband/icecast.xml.tmpl
COPY app.py /usr/local/bin/app.py
COPY run.sh /usr/local/bin/run.sh

RUN chmod +x /usr/local/bin/run.sh /usr/local/bin/app.py

ENTRYPOINT ["/sbin/tini", "--", "/usr/local/bin/run.sh"]
