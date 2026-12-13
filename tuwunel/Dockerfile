# Kaizen 2026-12-04 : version épinglée pour qu'un rebuild ne tire pas
# silencieusement une `latest` non testée. v2.1.0 = dernière version publiée à la
# date de construction de l'add-on (27/11/2026). Mettre à jour volontairement ici
# après lecture des notes de version.
FROM ghcr.io/matrix-construct/tuwunel:v2.1.0 AS tuwunel_src
FROM alpine:3.25

RUN apk add --no-cache jq ca-certificates

COPY --from=tuwunel_src / /tmp/tuwunel_src
RUN BIN=$(find /tmp/tuwunel_src -type f -name tuwunel | head -n 1) \
    && test -n "$BIN" \
    && cp "$BIN" /usr/local/bin/tuwunel \
    && chmod a+x /usr/local/bin/tuwunel \
    && rm -rf /tmp/tuwunel_src

COPY run.sh /usr/local/bin/run.sh
RUN chmod a+x /usr/local/bin/run.sh

ENTRYPOINT ["/usr/local/bin/run.sh"]
