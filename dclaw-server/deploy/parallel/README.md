# Alibaba DClaw parallel stack

The old DClaw site remains on `127.0.0.1:18088`. The new stack uses the
`dclaw-next` Compose project and a separate Postgres, Redis, working directory,
secret directory, and sandbox under `/opt/dclaw-next`. Its Console listens only
on `127.0.0.1:19088`. The existing Nginx site and SSL certificate remain the
public entry point. The new Server only enables the Console channel while it
is staged, so it does not consume the old stack's external callbacks.

`compose.alibaba-next.yml` documents the staged Compose configuration. Its
`postgres.env` and `next.env` are private server files and must not be copied
into the repository. The new stack was seeded from a database snapshot. Its
sealed Super Agent releases are independent from the old stack; a successful
platform health check does not prove those releases work on the new platform.

On the Alibaba host, inspect the selected site before switching:

```sh
sudo /opt/dclaw-next/switch-alibaba-site.sh status
curl -fsS http://127.0.0.1:19088/api/version
curl -fsS http://127.0.0.1:19088/api/health/ready
```

When the new stack's account, model, Super Agent, and critical workflow checks
have passed, switch new requests to it with
`sudo /opt/dclaw-next/switch-alibaba-site.sh new`. To direct new requests back to the
old stack, use `sudo /opt/dclaw-next/switch-alibaba-site.sh old`. The script
checks the target, backs up the active Nginx site, validates the changed config,
reloads Nginx, and restores the previous site if validation fails. It changes
only the main `location /` proxy target; other hosted applications and SSL
locations stay in the same site file.

The new Server reads its channel list and public URLs from the private
`next.env`. The `new` switch refuses a localhost public URL or a Console-only
whitelist. Before formal cutover, match the old stack's active channels, set
`QWENPAW_PUBLIC_BASE_URL=https://dclaw.deepmega.cn`, and verify account,
model, Super Agent, local gateway, and critical workflows. The `old` switch
remains available for immediate routing rollback.

The Server image includes AgentScope 2 `Msg`, typed response-block, and final
stream snapshot fixes for direct OpenAPI Agent calls. This stack sets
`QWENPAW_DEEPSEEK_V4_FLASH_ROUTE=original` so imported Agent
profiles using `deepseek/deepseek-v4-flash` keep the provider and model used by
the old Alibaba stack. Other deployments retain the default Volcengine GA
alias. Confirm this route with a real OpenAPI invocation before switching.

Before switching, the local gateway may still be connected to the old domain
route. The switch accepts `degraded` only when the gateway count is the sole
missing readiness condition; Agent, plugin, knowledge worker, and startup
checks must pass. Recheck gateway connectivity after routing changes.

Nginx reloads gracefully, but existing WebSocket connections and in-flight
tasks may finish on the previous stack. The two databases do not synchronize:
conversation, billing, task, and asset changes after a switch require the
separately planned T+1 data reconciliation before they are visible on the
other stack. Keep both stacks running while accepting requests from either.
