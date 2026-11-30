# PR Sentinel on EC2 (Ubuntu 24.04 amd64, no inbound ports)

```
GitHub --> https://harpist-parachute-ream.ngrok-free.dev --(ngrok, outbound)--> nginx 127.0.0.1:8080
                                                                  |  only POST /api/webhook/github and GET /api/health
                                                                  v
                                                       uvicorn 127.0.0.1:8000 (1 worker)  -->  SQLite /var/lib/pr-sentinel/sentinel.db
```

Files here: `bootstrap-sentinel.sh` (first install), `update-sentinel.sh` (code updates), `render-sentinel-env.sh`, `pr-sentinel.service`, `pr-sentinel-tunnel.service`
(the ngrok unit; `.gitignore` ignores `ngrok*`, hence the name), `nginx-sentinel.conf`, `verify-sentinel.sh`,
`put-sentinel-secrets.ps1` (laptop).

## SSM parameters (all under `/treefleet/`)

| Parameter | Becomes | Needed | Already there? |
|---|---|---|---|
| `GH_TOKEN` | `GITHUB_TOKEN` (must start with `ghp_`, `github_pat_` or `gho_`) | yes | existing |
| `CURSOR_API_KEY` | `CURSOR_API_KEY` | yes | existing |
| `DEEPSEEK_API_KEY` | `DEEPSEEK_API_KEY` | yes | existing |
| `GITHUB_WEBHOOK_SECRET` | `GITHUB_WEBHOOK_SECRET` (not the dev default) | yes | **new** |
| `DISCORD_BOT_TOKEN` | `DISCORD_BOT_TOKEN` | yes | **new** |
| `DISCORD_CHANNEL_ID` | `DISCORD_CHANNEL_ID` | yes | **new** |
| `DISCORD_OWNER_ID` | `DISCORD_OWNER_ID` (only this user may press buttons) | yes | **new** |
| `DISCORD_GUILD_ID` | `DISCORD_GUILD_ID` (slash-command sync) | no | **new** |
| `TYPESAFE_API_KEY` | `TYPESAFE_API_KEY` (Jev) | yes | **new** |
| `NGROK_AUTHTOKEN` | `NGROK_AUTHTOKEN` (written only to `/etc/pr-sentinel/ngrok.env`) | yes | **new** |

Fixed by the renderer: `AUTOPILOT_ANALYZE=true`, `AUTOPILOT_APPROVE_FIX=false`, `MAX_CONCURRENT_REVIEWS=2`,
`SENTINEL_PUBLIC_URL=https://harpist-parachute-ream.ngrok-free.dev`, `DATABASE_PATH=/var/lib/pr-sentinel/sentinel.db`,
`LOG_LEVEL=info`, `PR_SENTINEL_BACKEND=cursor`. `ALLOW_INSECURE_DEV` is never written.

## Steps, in order

1. **Laptop: stop the old setup first.** Stop local Sentinel and the local ngrok. The ngrok domain can serve one agent,
   and two processes with the same Discord bot token will fight over the gateway.
2. **Laptop: new parameters.** Generate a webhook secret (for example `openssl rand -hex 32`, or any 32+ random bytes)
   and run `.\deploy\aws\put-sentinel-secrets.ps1 [-Region <r>] [-Profile <p>]`. Input is hidden; blank skips a name.
   It prints names only.
3. **Box, as root (SSM Session Manager or `aws ssm send-command`):**
   `SENTINEL_REPO_REF=feat/treefleet-autopilot bash -c "$(curl -fsSL https://raw.githubusercontent.com/AmartyaKumar11/PR-Sentinel/feat/treefleet-autopilot/deploy/aws/bootstrap-sentinel.sh)"`
   It installs and enables everything and starts nothing. It prints `previous=<sha> new=<sha>`.
4. **Box: start, in this order.**
   ```
   systemctl start pr-sentinel          # renders /etc/pr-sentinel/env from SSM first; fails naming any missing parameter
   systemctl start nginx
   systemctl start pr-sentinel-tunnel
   ```
5. **Box: verify.** `/opt/pr-sentinel/deploy/aws/verify-sentinel.sh` (prints PASS/FAIL names, exit 1 on any failure).
   `discord_ready` can take 10-20 s after start; rerun if only that line fails.
6. **GitHub (owner, by hand):** set the active webhook's secret to the same value as `/treefleet/GITHUB_WEBHOOK_SECRET`.
   Leave its URL as `https://harpist-parachute-ream.ngrok-free.dev/api/webhook/github`, events `pull_request`.
7. **Smoke test** from the laptop with `scripts/smoke/smoke_autopilot.py` (no `--with-fix`), or open a test PR and
   watch `journalctl -u pr-sentinel -f`.

## Update the code (not a first install)

Use `update-sentinel.sh`, not `bootstrap-sentinel.sh`. Bootstrap is for a first install: it also stops nginx, which
takes the public URL down. The update script restarts `pr-sentinel` and nothing else (nginx, the ngrok tunnel and
`treefleet-ui` keep running). On the box, as root (SSM Session Manager or `aws ssm send-command`):

```
/opt/pr-sentinel/deploy/aws/update-sentinel.sh [--force] [<ref>]     # ref defaults to feat/treefleet-autopilot
```

It does, in order: refuses to go on if a task is `accepted` or `in_progress`, or agent or webhook traffic was logged in
the last 90 seconds (`--force` overrides; exit 4); fetches and checks out the ref; records `/var/lib/pr-sentinel/previous-commit`;
sets the scripts executable (git records them as 100755, and the script sets them anyway); reinstalls requirements and runs
the import check; restarts `pr-sentinel`; runs `verify-sentinel.sh` (one retry after 20 s for the Discord gateway).
It prints `previous=<sha> new=<sha>` and exits non-zero on any failed step.

If a unit file or the nginx config changed in the new commit it refuses (exit 3): use `bootstrap-sentinel.sh`, then start
the services as in step 4. A task stays `accepted` after Approve Fix until its PR is resolved, so an old accepted task
can block an update; read the names it prints, then use `--force` if it is not a live fix.

Logs: `journalctl -u pr-sentinel`, `journalctl -u pr-sentinel-tunnel`, `journalctl -u nginx`.
Rotate a secret: `put-sentinel-secrets.ps1` for that name, then `systemctl restart pr-sentinel` (restart re-renders).

## Roll back

- **Code:** the previous commit is in `/var/lib/pr-sentinel/previous-commit` (and in the bootstrap output). On the box:
  `/opt/pr-sentinel/deploy/aws/update-sentinel.sh --force <sha>` (add `--force` only if the busy check is a false alarm).
  The database is untouched by a code rollback.
- **Back to the laptop:** stop everything on the box (below), then start local Sentinel and ngrok as before. The webhook
  secret on GitHub must match whichever side is running.

## Stop everything

```
systemctl stop pr-sentinel-tunnel nginx pr-sentinel
systemctl disable pr-sentinel-tunnel nginx pr-sentinel      # optional: keep them from starting at boot
```
With the tunnel stopped, `https://harpist-parachute-ream.ngrok-free.dev` returns 404 and GitHub deliveries fail.
The data stays in `/var/lib/pr-sentinel`.
