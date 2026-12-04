# syntax=docker/dockerfile-upstream:1.4.3

# rspamd image
FROM rspamd-apks AS rspamd-package-artifacts

FROM base

ARG VERSION=local
LABEL version=$VERSION

COPY --from=rspamd-package-artifacts /out/ /out/

RUN set -euxo pipefail \
  ; cp /out/keys/*.rsa.pub /etc/apk/keys/ \
  ; apk add --no-cache /out/rspamd/*.apk \
  ; mkdir /run/rspamd \
  ; mkdir /overrides

COPY conf/ /conf/
COPY start.py /

RUN echo $VERSION >/version

#EXPOSE 11332/tcp 11334/tcp 11335/tcp
HEALTHCHECK --start-period=350s CMD curl -m3 -skfLo /dev/null http://localhost:11334/

VOLUME ["/var/lib/rspamd"]

CMD /start.py
