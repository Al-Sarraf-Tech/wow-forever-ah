#!/usr/bin/env bash
# Configure (once) and start the GitHub Actions runner as the non-root "runner" user.
#
# Registration (first start, or every start when RUNNER_EPHEMERAL=true):
#   GITHUB_URL    e.g. https://github.com/<owner>/wow-forever-ah
#   RUNNER_TOKEN  short-lived registration token (expires after 1 hour), OR
#   GH_TOKEN / GITHUB_TOKEN / GH_TOKEN_FILE
#                 a PAT with repo admin rights; the entrypoint mints a fresh
#                 registration token from it on every start (needed for ephemeral
#                 runners, which unregister themselves after each job and exit).
# Optional:
#   RUNNER_NAME     default: hostname
#   RUNNER_LABELS   default: wow-forever-ah   (GitHub always adds self-hosted, Linux, X64/ARM64)
#   RUNNER_EPHEMERAL=true   one-job runner: wipe old state, register fresh on every boot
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

  # Ephemeral runners re-register on every boot, so a fresh registration token is
  # minted here from the PAT while still root (the PAT file may be root-only).
  # The PAT itself is never passed on to the runner user or to jobs.
  if [[ "${RUNNER_EPHEMERAL:-false}" == "true" && -z "${RUNNER_TOKEN:-}" ]]; then
    pat="${GH_TOKEN:-${GITHUB_TOKEN:-}}"
    if [[ -z "$pat" && -n "${GH_TOKEN_FILE:-}" && -r "${GH_TOKEN_FILE}" ]]; then
      pat="$(tr -d '\r\n' < "${GH_TOKEN_FILE}")"
    fi
    if [[ -n "$pat" ]]; then
      : "${GITHUB_URL:?GITHUB_URL is required to register the runner}"
      repo_path="${GITHUB_URL#https://github.com/}"
      repo_path="${repo_path%/}"
      for attempt in 1 2 3 4 5; do
        RUNNER_TOKEN="$(curl -fsSL -X POST \
            -H "Authorization: Bearer ${pat}" \
            -H "Accept: application/vnd.github+json" \
            -H "X-GitHub-Api-Version: 2022-11-28" \
            "https://api.github.com/repos/${repo_path}/actions/runners/registration-token" \
          | jq -r '.token // empty')" || RUNNER_TOKEN=""
        [[ -n "$RUNNER_TOKEN" ]] && break
        echo "Could not mint a registration token (attempt ${attempt}); retrying..." >&2
        sleep $((attempt * 5))
      done
      if [[ -z "$RUNNER_TOKEN" ]]; then
        echo "Failed to mint a registration token for ${repo_path}" >&2
        exit 1
      fi
      export RUNNER_TOKEN
    fi
    unset pat GH_TOKEN GITHUB_TOKEN
  fi
  exec gosu runner "$0" "$@"
fi

unset GH_TOKEN GITHUB_TOKEN

if [[ "${RUNNER_EPHEMERAL:-false}" == "true" ]]; then
  # The previous job's ephemeral registration is gone; start from a clean slate.
  rm -rf .runner .credentials .credentials_rsaparams .credentials_migrated _work _diag/pages 2>/dev/null || true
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

remove_token="${RUNNER_TOKEN:-}"
# Do not expose registration credentials to workflow jobs.
unset RUNNER_TOKEN

cleanup() {
  echo "Stopping runner..."
  if [[ -n "$remove_token" && -f .runner && "${RUNNER_EPHEMERAL:-false}" != "true" ]]; then
    ./config.sh remove --token "$remove_token" || true
  fi
  exit 0
}
trap cleanup INT TERM

./run.sh &
wait $!
