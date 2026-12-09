# Stalwart mail server, built from upstream source WITHOUT the `enterprise`
# cargo feature, so the binary contains only AGPL-3.0 code.
#
# Adapted from the upstream Dockerfile (stalwartlabs/stalwart, AGPL-3.0-only).
# The only intended differences are:
#   - the cargo feature list is a build argument and excludes `enterprise`;
#   - the build fails if `enterprise` is requested or enterprise code ends up
#     in the binary.
#
# Build context: a checkout of https://github.com/stalwartlabs/stalwart at the
# release tag. See .github/workflows/stalwart-image.yml and the README.
#
#   git clone --depth 1 --branch v0.16.27 https://github.com/stalwartlabs/stalwart.git src
#   docker buildx build -f image/stalwart-agpl/Dockerfile --platform linux/amd64 src

ARG CHEF_IMAGE=docker.io/lukemathwalker/cargo-chef:latest-rust-slim-trixie
ARG RUNTIME_IMAGE=docker.io/debian:trixie-slim

FROM --platform=$BUILDPLATFORM ${CHEF_IMAGE} AS chef
WORKDIR /build

FROM --platform=$BUILDPLATFORM chef AS planner
COPY . .
RUN cargo chef prepare --recipe-path /recipe.json

FROM --platform=$BUILDPLATFORM chef AS builder
ARG TARGETPLATFORM
# Upstream list minus `enterprise`.
ARG STALWART_FEATURES="sqlite postgres mysql rocks s3 redis azure nats"
RUN case " ${STALWART_FEATURES} " in \
    *enterprise*) echo "STALWART_FEATURES must not include enterprise" >&2; exit 1 ;; \
    esac
RUN case "${TARGETPLATFORM}" in \
    "linux/arm64") echo "aarch64-unknown-linux-gnu" > /target.txt && echo "-C linker=aarch64-linux-gnu-gcc" > /flags.txt ;; \
    "linux/amd64") echo "x86_64-unknown-linux-gnu" > /target.txt && echo "-C linker=x86_64-linux-gnu-gcc" > /flags.txt ;; \
    *) exit 1 ;; \
    esac
RUN export DEBIAN_FRONTEND=noninteractive && \
    apt-get update && \
    apt-get install -yq --no-install-recommends build-essential libclang-19-dev \
    g++-aarch64-linux-gnu binutils-aarch64-linux-gnu \
    g++-x86-64-linux-gnu binutils-x86-64-linux-gnu
RUN rustup target add "$(cat /target.txt)"
COPY --from=planner /recipe.json /recipe.json
RUN RUSTFLAGS="$(cat /flags.txt)" cargo chef cook --target "$(cat /target.txt)" --release --no-default-features --features "${STALWART_FEATURES}" --recipe-path /recipe.json
COPY . .
RUN RUSTFLAGS="$(cat /flags.txt)" cargo build --target "$(cat /target.txt)" --release -p stalwart --no-default-features --features "${STALWART_FEATURES}"
RUN mv "/build/target/$(cat /target.txt)/release" "/output"
# Strings that only exist in the enterprise licence code
# (crates/common/src/enterprise/license.rs). Their presence means the
# feature slipped in.
RUN if grep -aqE "license\.stalw\.art/api/license|Failed to renew Enterprise license" /output/stalwart; then \
      echo "enterprise code found in the stalwart binary" >&2; exit 1; \
    fi

FROM ${RUNTIME_IMAGE}
ARG STALWART_VERSION=unknown
LABEL org.opencontainers.image.title="stalwart (AGPL build)" \
      org.opencontainers.image.description="Stalwart mail server built without the enterprise feature" \
      org.opencontainers.image.licenses="AGPL-3.0-only" \
      org.opencontainers.image.version="${STALWART_VERSION}" \
      org.opencontainers.image.source="https://github.com/opencomp-eu/stalwart-easy-deploy"
RUN export DEBIAN_FRONTEND=noninteractive && \
    apt-get update && \
    apt-get install -yq --no-install-recommends ca-certificates curl libcap2-bin && \
    rm -rf /var/lib/apt/lists/* && \
    groupadd -r -g 2000 stalwart && \
    useradd -r -u 2000 -g 2000 -s /usr/sbin/nologin -M stalwart && \
    mkdir -p /etc/stalwart /var/lib/stalwart && \
    chown stalwart:stalwart /etc/stalwart /var/lib/stalwart
COPY --from=builder --chmod=0755 /output/stalwart /usr/local/bin/stalwart
COPY --from=planner /build/LICENSES/AGPL-3.0-only.txt /usr/share/doc/stalwart/LICENSE
RUN setcap 'cap_net_bind_service=+ep' /usr/local/bin/stalwart
USER stalwart
WORKDIR /var/lib/stalwart
VOLUME ["/etc/stalwart", "/var/lib/stalwart"]
EXPOSE	443 25 110 587 465 143 993 995 4190 8080
ENV STALWART_HEALTHCHECK_URL=https://127.0.0.1:443/healthz/live
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsSk -H "X-Forwarded-For: 127.0.0.1" "$STALWART_HEALTHCHECK_URL" || curl -fsS -H "X-Forwarded-For: 127.0.0.1" http://127.0.0.1:8080/healthz/live || exit 1
ENTRYPOINT ["/usr/local/bin/stalwart"]
CMD ["--config", "/etc/stalwart/config.json"]
