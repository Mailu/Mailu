# syntax=docker/dockerfile-upstream:1.29.0

# rspamd image
FROM base

ARG VERSION=local
LABEL version=$VERSION

RUN set -euxo pipefail \
  ; apk add --no-cache rspamd rspamd-controller rspamd-fuzzy rspamd-proxy \
  ; mkdir /run/rspamd \
  ; mkdir /overrides

COPY conf/ /conf/
COPY start.py /
COPY milter-healthcheck /usr/local/bin/

RUN echo $VERSION >/version

#EXPOSE 11332/tcp 11334/tcp 11335/tcp
HEALTHCHECK --start-period=350s CMD /usr/local/bin/supervisor-healthcheck && curl -m3 -skfLo /dev/null http://localhost:11334/ && /usr/local/bin/milter-healthcheck

VOLUME ["/var/lib/rspamd"]

CMD ["/start.py"]
