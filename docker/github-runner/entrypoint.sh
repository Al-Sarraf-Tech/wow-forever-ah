#!/usr/bin/env bash
# Configure (once) and start the GitHub Actions runner as the non-root "runner" user.
#
# Required environment (first start only):
#   GITHUB_URL    e.g. https://github.com/<owner>/wow-forever-ah
#   RUNNER_TOKEN  short-lived registration token from:
#                 repo Settings -> Actions -> Runners -> New self-hosted runner
# Optional:
#   RUNNER_NAME     default: hostname
#   RUNNER_LABELS   default: wow-forever-ah   (GitHub always adds self-hosted, Linux, X64/ARM64)
#   RUNNER_EPHEMERAL=true   register as a one-job runner
set -euo pipefail

RUNNER_HOME="${RUNNER_HOME:-/home/runner/actions-runner}"
cd "$RUNNER_HOME"

if [[ "$(id -u)" == "0" ]]; then
  # Give the runner user access to the mounted Docker socket, if present.
  if [[ -S /var/run/docker.sock ]]; then
    sock_gid="$(stat -c '%g' /var/run/docker.sock)"
    if ! getent group "$sock_gid" >/dev/null; then
      groupadd -g "$sock_gid" dockerhost
    fi
    sock_group="$(getent group "$sock_gid" | cut -d: -f1)"
    usermod -aG "$sock_group" runner
  fi
  chown -R runner:runner /home/runner "$CARGO_HOME" 2>/dev/null || true
  exec gosu runner "$0" "$@"
fi

if [[ ! -f .runner ]]; then
  : "${GITHUB_URL:?GITHUB_URL is required to register the runner}"
  : "${RUNNER_TOKEN:?RUNNER_TOKEN is required to register the runner}"
  args=(--unattended --replace
        --url "$GITHUB_URL"
        --token "$RUNNER_TOKEN"
        --name "${RUNNER_NAME:-$(hostname)}"
        --labels "${RUNNER_LABELS:-wow-forever-ah}"
        --work _work)
  if [[ "${RUNNER_EPHEMERAL:-false}" == "true" ]]; then
    args+=(--ephemeral)
  fi
  ./config.sh "${args[@]}"
else
  echo "Runner already configured; starting."
fi

cleanup() {
  echo "Stopping runner..."
  if [[ -n "${RUNNER_TOKEN:-}" && -f .runner ]]; then
    ./config.sh remove --token "$RUNNER_TOKEN" || true
  fi
  exit 0
}
trap cleanup INT TERM

./run.sh &
wait $!
