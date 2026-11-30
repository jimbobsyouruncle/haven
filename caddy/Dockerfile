# syntax=docker/dockerfile:1.7
# Caddy + the ACME DNS provider modules. The stock caddy:2.11-alpine image has
# no DNS providers, and the Caddyfile refuses to load without them.
ARG CADDY_VERSION=2.11.9
# Docker Official Image index for 2.11.9-builder-alpine.
FROM caddy@sha256:4851e54a46b206517c574821bb5cc67f170d2156041e9fbc4c9193b45e84a75b AS builder

ARG CADDY_VERSION
ARG CLOUDFLARE_DNS_VERSION=v0.2.4
ARG RFC2136_DNS_VERSION=v1.0.0

RUN xcaddy build "v${CADDY_VERSION}" \
      --with github.com/caddy-dns/cloudflare@${CLOUDFLARE_DNS_VERSION} \
      --with github.com/caddy-dns/rfc2136@${RFC2136_DNS_VERSION}

# Docker Official Image index for 2.11.9-alpine.
FROM caddy@sha256:4851e54a46b206517c574821bb5cc67f170d2156041e9fbc4c9193b45e84a75b
ARG CADDY_VERSION
COPY --from=builder /usr/bin/caddy /usr/bin/caddy
RUN version="$(caddy version)" \
 && test "${version%% *}" = "v${CADDY_VERSION}" \
 && modules="$(caddy list-modules)" \
 && printf '%s\n' "$modules" | grep -Fx 'dns.providers.cloudflare' \
 && printf '%s\n' "$modules" | grep -Fx 'dns.providers.rfc2136'
