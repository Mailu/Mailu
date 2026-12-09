Using an external reverse proxy
===============================

One of Mailu's use cases is as part of a larger services platform, where maybe
other Web services are available on other FQDNs served from the same IP address.

In such a configuration, one would usually run a front-end reverse proxy to serve all
Web contents based on criteria like the requested hostname (virtual hosts).

The Mailu team recommends to use Traefik as reverse proxy. This program is solely designed
to act as reverse proxy. It is easy to configure and offers a streamlined experienced when
used with other docker containers on the same host.

When using a reverse proxy, Mailu should still be used for requesting certificates.
This prevents duplicate certificates.
Other reasons are:

- Mailu controls the ciphers and keys used for certificates (Mailu has both RSA and ECDSA certs)
- Mailu cerbot client is configured to prevent hitting ratelimits of the CA
- Due to usage of proxy protocol it is less likely that Mailu becomes an open relay due to misconfiguration of special headers.
- No special scripting is required to copy over certs from the proxy to Mailu

For Mailu traffic, configure the proxy to route TLS connections by SNI and pass them through to
Mailu over TCP. Do not terminate TLS at the proxy and forward decrypted HTTP to Mailu. TLS
passthrough lets Mailu manage HTTPS and use the PROXY protocol to receive the original client
address. The examples below use this approach.

When using Mailu with Traefik as reverse proxy. Traefik is configured to use proxy protocol for all ports, but port 80.
Port 80 is configured to let through the letsencrypt HTTP challenges for Mailu.
This means that if Traefik must request certificates for other services than Mailu, Traefik should use the TLS (TLS-ALPN-01)
challenge method. The HTTP challenge (HTTP-01) cannot be used since this is already used by Mailu.

.. _traefik_proxy:

Traefik as reverse proxy (same host)
------------------------------------

This example is for when Traefik (reverse proxy) runs on the same host as Mailu.
It makes use of the docker configuration method for Traefik.

In your docker-compose.yml, remove the `ports` section of the `front` container
and add a section like follows:

.. code-block:: yaml

  reverse-proxy:
    # The official v2 Traefik docker image
    image: traefik:v2.11
    # Enables the web UI and tells Traefik to listen to docker
    command:
      - "--providers.docker=true"
      - "--providers.docker.exposedbydefault=false"
      - "--providers.docker.allowEmptyServices=true"
      - "--entrypoints.web.address=:http"
      - "--entrypoints.websecure.address=:https"
      - "--entrypoints.smtp.address=:smtp"
      - "--entrypoints.submissions.address=:submissions"
      - "--entrypoints.imaps.address=:imaps"
      - "--entrypoints.pop3s.address=:pop3s"
      - "--entrypoints.sieve.address=:sieve"
      # - "--api.insecure=true"
      # - "--log.level=DEBUG"
    ports:
      - "25:25"
      - "80:80"
      - "443:443"
      - "465:465"
      - "993:993"
      - "995:995"
      - "4190:4190"
      # The Web UI (enabled by --api.insecure=true)
      # - "8080:8080"
    volumes:
      # So that Traefik can listen to the Docker events
      - /var/run/docker.sock:/var/run/docker.sock

and then add the following to the front section:

.. code-block:: yaml

  labels:
      - "traefik.enable=true"

      # the second part is important to ensure Mailu can get certificates from letsencrypt for all hostnames
      - "traefik.http.routers.web.rule=Host(`mail.example.com`) || PathPrefix(`/.well-known/acme-challenge/`)"
      - "traefik.http.routers.web.entrypoints=web"
      - "traefik.http.services.web.loadbalancer.server.port=80"

      # other FQDNS can be added here:
      - "traefik.tcp.routers.websecure.rule=HostSNI(`mail.example.com`) || HostSNI(`autoconfig.example.com`) || HostSNI(`mta-sts.example.com`)"
      - "traefik.tcp.routers.websecure.entrypoints=websecure"
      - "traefik.tcp.routers.websecure.tls.passthrough=true"
      - "traefik.tcp.routers.websecure.service=websecure"
      - "traefik.tcp.services.websecure.loadbalancer.server.port=443"
      - "traefik.tcp.services.websecure.loadbalancer.proxyProtocol.version=2"

      - "traefik.tcp.routers.smtp.rule=HostSNI(`*`)"
      - "traefik.tcp.routers.smtp.entrypoints=smtp"
      - "traefik.tcp.routers.smtp.service=smtp"
      - "traefik.tcp.services.smtp.loadbalancer.server.port=25"
      - "traefik.tcp.services.smtp.loadbalancer.proxyProtocol.version=2"

      - "traefik.tcp.routers.submissions.rule=HostSNI(`*`)"
      - "traefik.tcp.routers.submissions.entrypoints=submissions"
      - "traefik.tcp.routers.submissions.service=submissions"
      - "traefik.tcp.services.submissions.loadbalancer.server.port=465"
      - "traefik.tcp.services.submissions.loadbalancer.proxyProtocol.version=2"

      - "traefik.tcp.routers.imaps.rule=HostSNI(`*`)"
      - "traefik.tcp.routers.imaps.entrypoints=imaps"
      - "traefik.tcp.routers.imaps.service=imaps"
      - "traefik.tcp.services.imaps.loadbalancer.server.port=993"
      - "traefik.tcp.services.imaps.loadbalancer.proxyProtocol.version=2"

      - "traefik.tcp.routers.pop3s.rule=HostSNI(`*`)"
      - "traefik.tcp.routers.pop3s.entrypoints=pop3s"
      - "traefik.tcp.routers.pop3s.service=pop3s"
      - "traefik.tcp.services.pop3s.loadbalancer.server.port=995"
      - "traefik.tcp.services.pop3s.loadbalancer.proxyProtocol.version=2"

      - "traefik.tcp.routers.sieve.rule=HostSNI(`*`)"
      - "traefik.tcp.routers.sieve.entrypoints=sieve"
      - "traefik.tcp.routers.sieve.service=sieve"
      - "traefik.tcp.services.sieve.loadbalancer.server.port=4190"
      - "traefik.tcp.services.sieve.loadbalancer.proxyProtocol.version=2"
    healthcheck:
      test: ['NONE']

in mailu.env:

.. code-block:: bash

  REAL_IP_FROM=192.168.203.0/24
  PROXY_PROTOCOL=25,443,465,993,995,4190
  TRAEFIK_VERSION=v2
  TLS_FLAVOR=letsencrypt
  WEBROOT_REDIRECT=/sso/login

Using the above configuration, Traefik will proxy all the traffic related to Mailu's FQDNs without requiring duplicate certificates.

If you want to have separate subdomains for e.g. small web apps, and want to use letsencrypt to provide certificates
for both, you can add the following to the commands section of `reverse-proxy`

.. code-block:: yaml

      - "--certificatesresolvers.letsencrypt.acme.email=<contact email>"
      - "--certificatesresolvers.letsencrypt.acme.storage=/letsencrypt/acme.json"
      - "--certificatesresolvers.letsencrypt.acme.httpchallenge=false"
      - "--certificatesresolvers.letsencrypt.acme.tlschallenge=true"

It is important to use the TLS challenge here and disable HTTP challenge so that internal letsencrypt handling and traefik
don't interfere.

You should also add a dedicated network for traefik to be used by the 'external' subdomains.

.. code-block:: yaml

    networks:
      - default
      - webmail
      - traefik-proxy

The external `docker-compose.yaml` could look like this:

.. code-block:: yaml

    services:
      subdomain:
        image: nginx:alpine
        restart: unless-stopped
        volumes:
          - ./resources/frontend:/usr/share/nginx/html:ro
        labels:
          - "traefik.enable=true"
          - "traefik.http.routers.subdomain.rule=Host(`subdomain.domain.com`)"
          - "traefik.http.routers.subdomain.entrypoints=websecure"
          - "traefik.http.routers.subdomain.tls=true"
          - "traefik.http.routers.subdomain.tls.certresolver=letsencrypt"
          - "traefik.http.services.subdomain.loadbalancer.server.port=80"
          # HTTP → HTTPS redirect
          - "traefik.http.routers.subdomain-http.rule=Host(`subdomain.domain.com`)"
          - "traefik.http.routers.subdomain-http.entrypoints=web"
          - "traefik.http.routers.subdomain-http.middlewares=redirect-https"
          - "traefik.http.middlewares.redirect-https.redirectscheme.scheme=https"
    
        networks:
          - traefik-proxy
    
    networks:
      traefik-proxy:
        external: true


Traefik as reverse proxy (different host)
-----------------------------------------

This example is for when Traefik (reverse proxy) runs on a different server than the Mailu server.
This example makes use of the File configuration method (File Provider) of Traefik.
It makes use of a single static configuration file and one or more dynamic configuration files.

This example uses V3 of Traefik. V2 and V3 of Traefik have some differences in the configuration method.

The contents for the static configuration file. The static configuration file must be provided as argument to Traefik.

.. code-block:: yaml

  #STATIC CONFIGURATION FILE
  #Below value for 'directory' is the location where the dynamic configuration files reside:
  #When a change is made in this folder, Traefik automatically loads or reloads it.
  providers:
    file:
      directory: "/etc/traefik/conf"

  entryPoints:
    web:
      address: :80
    websecure:
      address: :443
    mailu-smtp:
      address: :25
    mailu-imaps:
      address: :993
    mailu-pop3s:
      address: :995
    mailu-submissions:
      address: :465
    mailu-sieve:
      address: :4190

  #Optional, enables access logging at:
  accessLog:
    filePath: "/var/log/traefik_access.log"

  #Optional, enables normal logging at:
  log:
    level: INFO
    filePath: "/var/log/traefik.log"


This is the contents for the dynamic configuration. You can use any filename you want.
The extension must end with .yml and the file must be placed in the configured directory for
dynamic configuration files.


.. code-block:: yaml

  http:
    routers:
      mailu-web:
        entryPoints:
          - web
        rule: "Host(`mail.example.com) || PathPrefix(`/.well-known/acme-challenge/`))"
        service: "mailu-web"
    services:
      mailu-web:
        loadBalancer:
          servers:
            - url: "http://mailu-server"

  tcp:
    routers:
      mailu-websecure:
        entryPoints:
          - websecure
        # Add other FQDN's here
        rule: "HostSNI(`mail.example.com`) || HostSNI(`autoconfig.example.com`) || HostSNI(`mta-sts.example.com`)"
        service: "mailu-websecure"
        tls:
          passthrough: true
      mailu-submissions:
        entryPoints:
          - mailu-submissions
        rule: "HostSNI(`*`)"
        service: "mailu-submissions"
      mailu-imaps:
        entryPoints:
          - mailu-imaps
        rule: "HostSNI(`*`)"
        service: "mailu-imaps"
        tls:
          passthrough: true
      mailu-pop3s:
        entryPoints:
          - mailu-pop3s
        rule: "HostSNI(`*`)"
        service: "mailu-pop3s"
        tls:
          passthrough: true
      mailu-submissions:
        entryPoints:
          - mailu-submissions
        rule: "HostSNI(`*`)"
        service: "mailu-submissions"
        tls:
          passthrough: true
      mailu-sieve:
        entryPoints:
          - mailu-sieve
        rule: "HostSNI(`*`)"
        service: "mailu-sieve"
    services:
      mailu-websecure:
        loadBalancer:
          proxyProtocol:
            version: 2
          servers:
            - address: "mailu-server:443"
      mailu-smtp:
        loadBalancer:
          proxyProtocol:
            version: 2
          servers:
            - address: "mailu-server:25"
      mailu-submissions:
        loadBalancer:
          proxyProtocol:
            version: 2
          servers:
            - address: "mailu-server:465"
      mailu-imaps:
        loadBalancer:
          proxyProtocol:
            version: 2
          servers:
            - address: "mailu-server:993"
      mailu-pop3s:
        loadBalancer:
          proxyProtocol:
            version: 2
          servers:
            - address: "mailu-server:995"
      mailu-sieve:
        loadBalancer:
          proxyProtocol:
            version: 2
          servers:
            - address: "mailu-server:4190"


In the mailu.env file add the following:


.. code-block:: bash

  #Add the IP address of the Traefik server as value for REAL_IP_FROM
  REAL_IP_FROM=192.168.2.300/32
  PROXY_PROTOCOL=25,443,465,993,995,4190
  TLS_FLAVOR=letsencrypt
  WEBROOT_REDIRECT=/sso/login


Using the above configuration, Traefik will proxy all the traffic related to Mailu's FQDNs without requiring duplicate certificates.


.. _caddy_proxy:

Caddy as reverse proxy (TLS termination)
----------------------------------------

This example is for when Caddy uses the host's network, either installed directly on the host or
in a container with ``network_mode: host``, and Mailu runs in Docker on the same machine. A Caddy
container on a bridge network reaches Mailu from a different address, so the ``REAL_IP_FROM`` value
below would not apply. Unlike the Traefik examples, Caddy terminates HTTPS with its own
certificate and opens a new HTTPS connection to Mailu, which verifies Mailu's certificate. Only web
traffic goes through Caddy. The mail ports (25, 465, 587, 993, 995, 4190) stay published by Mailu
directly.

Caddy passes the client address to Mailu with the PROXY protocol, as in the Traefik examples, but
this is not TLS passthrough: Caddy decrypts the traffic, and Caddy and Mailu each obtain a
certificate for the same hostname. Stock Caddy cannot route encrypted connections by SNI without
decrypting them, which would need the ``caddy-l4`` plugin. Use this setup when Caddy already serves
other sites on ports 80 and 443.

In ``docker-compose.yml``, publish front's HTTP and HTTPS ports on the loopback interface only, so
that they are reachable by Caddy but not from the network. Replace the ``80`` and ``443`` entries
(including ``443/udp``) of the ``front`` service with:

.. code-block:: yaml

  ports:
    - "127.0.0.1:8080:80"
    - "127.0.0.1:8443:443"
    # keep the existing entries for 25, 465, 587, 993, 995 and 4190

In ``mailu.env``:

.. code-block:: bash

  TLS_FLAVOR=mail-letsencrypt
  PROXY_PROTOCOL=443
  # The gateway address of Mailu's Docker network, see below
  REAL_IP_FROM=192.168.203.1/32
  # REAL_IP_HEADER must not be set together with PROXY_PROTOCOL

``mail-letsencrypt`` lets Mailu obtain its own Let's Encrypt certificate, which it uses for the
mail ports and for the HTTPS connection from Caddy. It also turns off Mailu's own HTTP-to-HTTPS
redirect, since Caddy handles that.

``PROXY_PROTOCOL=443`` makes front expect a PROXY protocol header on every connection to port 443,
so plain HTTPS requests sent straight to ``127.0.0.1:8443``, for example with ``curl``, fail. Port 80
does not use the PROXY protocol here; it only receives ACME challenges from Caddy.

Caddy connects to ``127.0.0.1:8443``, and Docker forwards that connection into the front container.
Inside the container it comes from the gateway address of Mailu's Docker network, not from
``127.0.0.1``. Set ``REAL_IP_FROM`` to that gateway address, which you can look up with the
command below (replace ``mailu`` with your Compose project name if it differs):

.. code-block:: bash

  docker network inspect mailu_default --format '{{(index .IPAM.Config 0).Gateway}}'

Do not set ``REAL_IP_FROM`` to the whole ``SUBNET``. That makes Mailu trust PROXY protocol headers
from every container on the network, so any of them could spoof a client address, for example to
get around rate limiting. To check the result, sign in through the web interface and look for the
``Login attempt for: ... from: <address>`` line in ``docker compose logs admin``. It should show the
client's public address, not the gateway's.

The Caddyfile:

.. code-block:: none

  mail.example.com {
      reverse_proxy https://127.0.0.1:8443 {
          # Caddy 2.11.1+ otherwise sends the upstream address as Host
          header_up Host {host}
          transport http {
              # Pass the client address, matching PROXY_PROTOCOL=443 in mailu.env
              proxy_protocol v2
              # Verify Mailu's certificate against its public name
              tls_server_name mail.example.com
          }
      }
  }

  # Forwards only ACME challenges to Mailu, redirects everything else to HTTPS
  http://mail.example.com {
      handle /.well-known/acme-challenge/* {
          reverse_proxy 127.0.0.1:8080
      }
      handle {
          redir https://{host}{uri} 308
      }
  }

If Mailu serves more than one hostname, list all of the ``HOSTNAMES`` in both site addresses (for
example ``mail.example.com, autoconfig.example.com {``). Mailu's certificate covers all of them, so a
single ``tls_server_name`` is enough.

The ``http://`` block does two jobs:

- It lets Mailu obtain and renew its certificate. Until Mailu has a valid certificate, its front
  container does not serve HTTPS, so Caddy cannot reach it on port 8443. The challenge requests
  therefore have to reach Mailu over plain HTTP on port 8080. Caddy still answers its own ACME
  challenges on the same path.
- It redirects every other request to HTTPS. ``mail-letsencrypt`` turns off Mailu's own redirect,
  so do not forward all plain HTTP traffic to port 8080: Mailu would then serve the sign-in page
  over HTTP, and passwords would be sent unencrypted.
