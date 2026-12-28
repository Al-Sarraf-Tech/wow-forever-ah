# Self-hosted GitHub Actions runner for wow-forever-ah (runs on Amarillo in Docker).
#
# Based on python:3.12-slim-bookworm and includes the official GitHub Actions runner plus
# every tool the CI and Security workflows use:
#   Python 3.12 (pytest, httpx, bandit, pip-audit), Rust stable (rustfmt, clippy, cargo-audit),
#   Node.js 22, gitleaks, shellcheck, Docker CLI + Buildx, git, curl, zip, unzip, jq.
# Runs as the non-root "runner" user.
#
#   docker compose -f docker-compose.runner.yml up -d --build
FROM python:3.15-slim-bookworm

ARG NODE_MAJOR=22
ARG RUNNER_VERSION=2.339.1
ARG GITLEAKS_VERSION=8.30.1
ARG DOCKER_CLI_VERSION=27.5.1
ARG BUILDX_VERSION=0.20.1
ARG TARGETARCH

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH=/usr/local/cargo/bin:$PATH \
    RUNNER_HOME=/home/runner/actions-runner

# System tools. libicu72 and libssl3 are required by the .NET-based GitHub Actions runner.
RUN apt-get update && apt-get install -y --no-install-recommends \
        git curl ca-certificates zip unzip jq shellcheck \
        build-essential pkg-config libssl-dev libicu72 \
        sudo gosu \
    && rm -rf /var/lib/apt/lists/*

# Node.js 22 (NodeSource)
RUN curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" -o /tmp/nodesource_setup.sh \
    && bash /tmp/nodesource_setup.sh \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -f /tmp/nodesource_setup.sh \
    && rm -rf /var/lib/apt/lists/*

# Rust stable with rustfmt and clippy, plus cargo-audit
RUN curl --proto '=https' --tlsv1.2 -fsSL https://sh.rustup.rs \
        | sh -s -- -y --profile minimal --default-toolchain stable --component rustfmt,clippy --no-modify-path \
    && cargo install cargo-audit --locked \
    && chmod -R a+rX "$RUSTUP_HOME" "$CARGO_HOME"

# Python tooling for tests and security scans
COPY server/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt pytest httpx bandit pip-audit ruff==0.15.5 \
    && rm -f /tmp/requirements.txt

# gitleaks (secret scanning) and the Docker CLI + Buildx plugin (for the docker-build job)
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) GL_ARCH=x64; DK_ARCH=x86_64; RUNNER_ARCH=x64 ;; \
      arm64) GL_ARCH=arm64; DK_ARCH=aarch64; RUNNER_ARCH=arm64 ;; \
      *) echo "unsupported arch ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/gitleaks.tgz "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_${GL_ARCH}.tar.gz"; \
    tar -xzf /tmp/gitleaks.tgz -C /usr/local/bin gitleaks; \
    rm -f /tmp/gitleaks.tgz; \
    curl -fsSL -o /tmp/docker.tgz "https://download.docker.com/linux/static/stable/${DK_ARCH}/docker-${DOCKER_CLI_VERSION}.tgz"; \
    tar -xzf /tmp/docker.tgz -C /tmp; \
    mv /tmp/docker/docker /usr/local/bin/docker; \
    rm -rf /tmp/docker /tmp/docker.tgz; \
    mkdir -p /usr/local/lib/docker/cli-plugins; \
    curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-buildx "https://github.com/docker/buildx/releases/download/v${BUILDX_VERSION}/buildx-v${BUILDX_VERSION}.linux-${TARGETARCH}"; \
    chmod +x /usr/local/lib/docker/cli-plugins/docker-buildx; \
    useradd -m -u 1001 -s /bin/bash runner; \
    mkdir -p "${RUNNER_HOME}"; \
    curl -fsSL -o /tmp/runner.tgz "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-${RUNNER_ARCH}-${RUNNER_VERSION}.tar.gz"; \
    tar -xzf /tmp/runner.tgz -C "${RUNNER_HOME}"; \
    rm -f /tmp/runner.tgz; \
    "${RUNNER_HOME}/bin/installdependencies.sh" || true; \
    chown -R runner:runner /home/runner; \
    gitleaks version; docker --version; docker buildx version

COPY docker/github-runner/entrypoint.sh /usr/local/bin/runner-entrypoint.sh
RUN chmod +x /usr/local/bin/runner-entrypoint.sh

# The entrypoint starts as root only to fix docker.sock group access and file ownership,
# then drops to the non-root "runner" user with gosu before configuring or starting the runner.
ENTRYPOINT ["/usr/local/bin/runner-entrypoint.sh"]
