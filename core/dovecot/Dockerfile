# syntax=docker/dockerfile-upstream:1.29.0

# dovecot image
FROM base

ARG VERSION
LABEL version=$VERSION

RUN set -euxo pipefail \
  ; apk add --no-cache 'dovecot>=2.4.5-r1' dovecot-lua dovecot-lmtpd dovecot-pigeonhole-plugin dovecot-pop3d dovecot-submissiond rspamd-client dovecot-fts-flatcurve lua-json4 \
  ; addgroup -S dovecot-proxy \
  ; mkdir /var/lib/dovecot

COPY conf/ /conf/
COPY start.py /
COPY migrate_mail.py /
COPY provision_mailbox.py /
COPY rebuild_fts.py /
COPY imap_status.py /
COPY fts_settings.py /
COPY supervisor-healthcheck /usr/local/bin/supervisor-healthcheck

RUN echo $VERSION >/version

# EXPOSE 110/tcp 143/tcp 993/tcp 4190/tcp 2525/tcp
HEALTHCHECK CMD /usr/local/bin/supervisor-healthcheck

VOLUME ["/mail"]

CMD ["/start.py"]
