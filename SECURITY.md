# Security Policy

## Reporting a vulnerability

Please report security issues privately. Do **not** open a public GitHub issue for a vulnerability.

- Use GitHub's private vulnerability reporting: **Security** tab -> **Report a vulnerability** on this repository.
- Include a description, steps to reproduce, the affected component (server, addon, Python companion, Rust companion, installers) and the version or commit.

You should get an acknowledgement within 7 days. Please give us a reasonable time to fix the issue before disclosing it publicly.

## Supported versions

Only the latest release and the `main` branch receive security fixes.

## Scope: auction prices only

Forever AH collects and serves **auction house price data only**: item ids, prices, quantities, faction/market and scan timestamps.

- The companion uploaders read SavedVariables files for price data. `GoonbergTerminal.lua` is treated as private (`PRIVATE_FILES`) and is never read.
- From TradeSkillMaster data only the market price tables are used, never accounting, gold, character or mail data.
- No account credentials, chat, character inventory or personal data are collected.
- Uploaders are opt-in: nothing is sent unless a player installs and runs a companion.

## Data flow and trust boundaries

```
  Player's computer                                   |  Server
                                                      |
  +------------------+   writes on /reload, logout    |
  | WoW client       | ----------------------------+  |
  | + AH addon       |                             v  |
  +------------------+                  +------------------------+
                                        | SavedVariables/*.lua   |
                                        +-----------+------------+
                                                    | read-only
                                                    v
                                        +------------------------+
                                        | Companion              |
                                        | prices-only parser     |
                                        | (Lua is never executed)|
                                        +-----------+------------+
                                                    | HTTPS POST /api/v1/ingest
  ==================================================|==========================  trust boundary
                                                    v
                                        +------------------------+
                                        | API: key check, size   |
                                        | and rate limits        |
                                        +-----------+------------+
                                                    v
                                        +------------------------+
                                        | Database (SQLite /     |
                                        | Postgres)              |
                                        +-----------+------------+
                                                    v
                                        +------------------------+
                                        | Dashboard + read-only  |
                                        | SSE price stream       |
                                        +------------------------+
```

Everything arriving at `POST /api/v1/ingest` is untrusted input. It is size-limited, validated, and stored as data only.

## Audit map

A reviewer can cover the whole attack surface from these files:

| Area | File(s) | What to check |
|---|---|---|
| Python parsers | [`companion/parsers/`](companion/parsers/) | Lua table parser (`lua_parser.py`), file allowlist and `PRIVATE_FILES` (`base.py`), TSM price-only extraction (`tsm.py`) |
| Rust parsers | [`companion-rs/src/parsers.rs`](companion-rs/src/parsers.rs), [`companion-rs/src/lua.rs`](companion-rs/src/lua.rs) | Same rules in Rust, including the `GoonbergTerminal.lua` skip |
| Companion I/O | [`companion/uploader.py`](companion/uploader.py), [`companion-rs/src/uploader.rs`](companion-rs/src/uploader.rs) | Which files are opened, where uploads go, config file permissions |
| Authentication | [`server/auth.py`](server/auth.py) | Constant-time key comparison |
| Alerts | [`server/alerts.py`](server/alerts.py) | Discord webhook allowlist, redirect handling, token masking |
| HTTP API | [`server/app.py`](server/app.py) | Route auth, body limits, rate limits, SSE |
| Container | [`server/Dockerfile`](server/Dockerfile) | Non-root user, copied files |
| CI/CD | [`.github/workflows/`](.github/workflows/) | Triggers, permissions, security scans |

## What this project never does

- **No process memory access.** Nothing reads WoW process memory.
- **No DLL injection or hooking.** The game is never modified or instrumented.
- **No code execution of SavedVariables.** No `eval`, `exec`, `loadstring` or embedded Lua interpreter. Both companions parse Lua table literals with a safe recursive-descent parser and reject function calls.
- **No reading of `GoonbergTerminal.lua`.** It is explicitly ignored as private in both companions.
- **No timing-leaky key checks.** API keys are compared with `hmac.compare_digest`.
- **No arbitrary outbound requests from alerts.** Webhooks must match a strict Discord-only HTTPS allowlist; webhook posts do not follow redirects; tokens are masked in responses.
- **No root in production.** The container runs as `uid 10001` (`ah`).
- **No broad workflow tokens.** Workflows use `contents: read`; only the release publishing job gets `contents: write`.
- **No untrusted fork code on the self-hosted runner.** CI and Security do not trigger on `pull_request`.
- **No unscanned releases.** `gitleaks`, `bandit`, `pip-audit` and `cargo-audit` run on every push to `main` and weekly; Dependabot proposes dependency updates; every release ships `SHA256SUMS.txt`.

## Threat model

| Asset | Threat | Mitigation |
| --- | --- | --- |
| Price database integrity | Anyone posting fake prices | Ingest endpoints accept an API key (`INGEST_API_KEY` / `INGEST_API_KEYS`) and are rate limited |
| API keys | Timing attacks on key comparison | Keys are compared with `hmac.compare_digest` (constant time) |
| Server host / internal network | Server-side request forgery through alert webhooks | Discord webhook allowlist (below) |
| Server availability | Oversized uploads, request floods | `MAX_INGEST_BYTES` body limit (25 MiB default), per-client rate limits, 512 MiB container memory limit |
| Host | Container escape impact | Production image runs as non-root user `ah` (uid 10001) |
| Secrets | Leaked tokens in the repository | `.env`, `companion.json` and local databases are git-ignored; gitleaks scans every push to `main` and weekly |

### Webhook SSRF allowlist

Price alert rules send Discord notifications. A webhook URL is accepted **only** if it is an HTTPS Discord webhook URL matching:

```
^https://(?:ptb\.|canary\.)?(?:discord\.com|discordapp\.com)/api/webhooks/\d+/[A-Za-z0-9._-]+$
```

Other hosts, plain `http://`, IP literals, embedded credentials, custom ports, query strings and fragments are rejected. Outbound webhook posts never follow redirects. Webhook URLs are secrets and are masked in API responses (`.../webhooks/<id>/***`). Alert management endpoints require write authentication.

### Authentication

- `POST /api/v1/ingest`, watchlist writes and alert management require an API key when one is configured (sent as `Authorization: Bearer <key>` or `X-API-Key`).
- Key comparison uses `hmac.compare_digest`.
- If no ingest key is configured, ingest is open. Set `INGEST_API_KEY` on any server reachable from other machines.
- Behind a reverse proxy or Cloudflare Tunnel, enable `TRUST_PROXY_HEADERS` only when the proxy is trusted, so rate limiting uses the real client address.

### Container

The production image (`server/Dockerfile`) runs as the unprivileged user `ah`. The self-hosted CI runner image runs jobs as the non-root `runner` user.

## Automated security checks

The [Security workflow](.github/workflows/security.yml) runs on every push to `main`, weekly, and on demand:

| Check | Tool | Fails the job when |
| --- | --- | --- |
| Secret scanning | gitleaks (working tree + git history) | any leak is found |
| Python static analysis | `bandit -r server/ companion/` | a HIGH severity issue is found |
| Python dependency CVEs | `pip-audit` | a known vulnerability is found |
| Rust dependency CVEs | `cargo audit` | a known vulnerability or unsound advisory is found |

[Dependabot](.github/dependabot.yml) opens weekly update pull requests for pip, Cargo, Docker and GitHub Actions dependencies.

### Known bandit findings (reviewed)

Bandit reports some MEDIUM/LOW pattern warnings that were reviewed and are not exploitable as written:

- `B310` (urllib `urlopen` scheme check) in the companion uploader and server feed fetchers: URLs come from the user's configured server or from fixed feed base URLs, not from uploaded data.
- `B608` (SQL string construction) in `server/storage.py`: table and column names come from internal constants; values use bound parameters.
- `B110` (`try/except/pass`) in `server/app.py`.

## Self-hosted runner safety

CI and Security workflows run on a self-hosted runner and trigger only on `push` to `main`, schedules and manual runs. They do **not** run on `pull_request`, so code from untrusted forks is never executed on the runner host. Release builds use GitHub-hosted runners.

## Release integrity: checksums, SBOM and provenance

Every GitHub Release (built by [`.github/workflows/release.yml`](.github/workflows/release.yml) on GitHub-hosted runners) includes:

- `SHA256SUMS.txt`: SHA-256 checksums of every release file.
- `sbom.spdx.json`: an SPDX software bill of materials of the repository, generated with `anchore/sbom-action`.
- GitHub build provenance attestations for every release archive, `SHA256SUMS.txt` and `sbom.spdx.json`, created with `actions/attest-build-provenance`. They tie each file to the workflow, commit and repository that built it.

Verify a download:

```
sha256sum -c SHA256SUMS.txt --ignore-missing
gh attestation verify forever-ah-companion-linux-x64.tar.gz --repo jalsarraf0/wow-forever-ah
```

Use `--repo Al-Sarraf-Tech/wow-forever-ah` for files downloaded from the organization repository.
