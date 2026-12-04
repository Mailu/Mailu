# syntax=docker/dockerfile-upstream:1.4.3

# postfix image
FROM base

ARG VERSION=local
LABEL version=$VERSION

RUN set -euxo pipefail \
  ; apk add --no-cache cyrus-sasl-login logrotate \
  ; apk add --no-cache --repository=https://dl-cdn.alpinelinux.org/alpine/v3.21/main \
      'postfix>=3.9.12-r0' 'postfix-pcre>=3.9.12-r0'

COPY conf/ /conf/
COPY start.py /

RUN echo $VERSION >/version

#EXPOSE 25/tcp 10025/tcp
HEALTHCHECK --start-period=30s CMD ! /usr/libexec/postfix/master -t

VOLUME ["/queue"]

CMD /start.py
