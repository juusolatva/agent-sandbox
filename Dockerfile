# syntax=docker/dockerfile:1
ARG PYTHON_IMAGE=python:3.13.18-slim-trixie
# Toolchain images use the same Debian release (trixie) as the base their binaries are copied into.
ARG GO_IMAGE=golang:1.27.3-trixie
ARG RUST_IMAGE=rust:1.99.1-slim-trixie
ARG NODE_IMAGE=node:24.22.1-trixie-slim
FROM ${GO_IMAGE} AS go-source
FROM ${RUST_IMAGE} AS rust-source
FROM ${NODE_IMAGE} AS node-source
FROM ${PYTHON_IMAGE} AS base
# Optional CA secret supports managed build proxies without baking trust into images.
# Legacy Compose runs agent.py in every language image (docker-compose.prepared.yml), so
# its SDK is installed here, from the hashed controller lock, into a separate virtualenv:
# openai and its dependencies stay out of the system Python that project code uses.
RUN --mount=type=secret,id=proxy_ca \
    --mount=type=bind,source=requirements-controller.txt,target=/tmp/requirements-controller.txt \
    apt-get update && apt-get install -y --no-install-recommends \
    bash build-essential ca-certificates cmake curl git jq ninja-build \
    pkg-config procps ripgrep && rm -rf /var/lib/apt/lists/* && \
    if [ -f /run/secrets/proxy_ca ]; then export PIP_CERT=/run/secrets/proxy_ca; fi && \
    python3 -m venv /opt/sandbox/venv && \
    /opt/sandbox/venv/bin/pip install --no-cache-dir --require-hashes --only-binary :all: \
        -r /tmp/requirements-controller.txt && \
    chmod 0755 /opt/sandbox && \
    useradd -m -u 1000 -s /bin/bash agent && \
    mkdir -p /home/agent/workspace && chown -R agent:agent /home/agent
USER agent
WORKDIR /home/agent/workspace
# agent.py, context_budget.py and sandbox_shell.py are not copied here, so editing them
# does not rebuild every language image: Compose bind-mounts them, and the sandbox target
# below copies them.
ENTRYPOINT ["/opt/sandbox/venv/bin/python", "-u", "/opt/sandbox/agent.py"]

FROM base AS cpp
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
    clang-19 clang-tidy-19 g++-12 gcc-12 libclang-rt-19-dev llvm-19 \
    && rm -rf /var/lib/apt/lists/*
USER agent

FROM base AS go
COPY --from=go-source /usr/local/go /usr/local/go
ENV PATH="/usr/local/go/bin:${PATH}" GOTOOLCHAIN=local
USER root
# Analysis tools are installed at image build time; the module cache is not kept.
RUN --mount=type=secret,id=proxy_ca \
    if [ -f /run/secrets/proxy_ca ]; then export SSL_CERT_FILE=/run/secrets/proxy_ca; fi; \
    GOPATH=/tmp/gopath GOBIN=/usr/local/bin GOFLAGS=-trimpath \
    go install honnef.co/go/tools/cmd/staticcheck@v0.8.2 && \
    chmod -R u+w /tmp/gopath && rm -rf /tmp/gopath /root/.cache
USER agent

FROM base AS rust
COPY --from=rust-source /usr/local/cargo /usr/local/cargo
COPY --from=rust-source /usr/local/rustup /usr/local/rustup
ENV PATH="/usr/local/cargo/bin:${PATH}" RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/home/agent/.cargo
USER root
RUN --mount=type=secret,id=proxy_ca \
    if [ -f /run/secrets/proxy_ca ]; then export SSL_CERT_FILE=/run/secrets/proxy_ca; fi; \
    rustup component add clippy rustfmt && chmod -R go-w /usr/local/rustup /usr/local/cargo && \
    mkdir -p /home/agent/.cargo && chown -R agent:agent /home/agent/.cargo
USER agent

FROM base AS node
COPY --from=node-source /usr/local/bin/node /usr/local/bin/node
COPY --from=node-source /usr/local/lib/node_modules /usr/local/lib/node_modules
USER root
RUN --mount=type=secret,id=proxy_ca \
    if [ -f /run/secrets/proxy_ca ]; then export NODE_EXTRA_CA_CERTS=/run/secrets/proxy_ca; fi; \
    ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && \
    ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx && \
    npm install --global --ignore-scripts --no-audit --no-fund eslint@10.13.0 && npm cache clean --force
USER agent

# Build with PYTHON_IMAGE=python:3.14.10-slim-trixie (see docker/images.json) for the 3.14 environment.
FROM base AS python
USER root
RUN --mount=type=secret,id=proxy_ca \
    if [ -f /run/secrets/proxy_ca ]; then export PIP_CERT=/run/secrets/proxy_ca; fi && \
    pip install --no-cache-dir --only-binary :all: hypothesis==6.170.1 ruff==0.17.1
USER agent

# Legacy Compose inference gateway: the base Python image and one stdlib script, no shell
# tools added, run as nobody. The sandbox reaches the inference server only through it.
FROM ${PYTHON_IMAGE} AS gateway
# Into an existing directory: --chmod would also apply to a directory COPY creates.
COPY --chmod=444 docker/gateway.py /opt/gateway.py
USER 65534:65534
ENTRYPOINT ["python3", "-I", "/opt/gateway.py"]

# Preserve docker compose build's default target.
FROM base AS sandbox
COPY --chmod=444 agent.py context_budget.py sandbox_shell.py /opt/sandbox/
