# Security Policy

## Trust Model

Kinestrand Relay is designed for single-user local coordination on loopback (`127.0.0.1`, `localhost`, or `::1`). Agent names sent to the HTTP API and MCP bridge are self-asserted labels, not cryptographic identities.

Do not expose the hub port directly to an untrusted network or public tunnel without enabling bearer token authentication and reviewing your proxy configuration.

`KINESTRAND_RELAY_BIND` chooses the listen address. Unset, it stays `127.0.0.1`. `KINESTRAND_RELAY_PUBLIC_HOSTS` is a comma-separated list of hostnames that may call the hub. Unset, any other Host or Origin is refused. `GET /healthz` is the exception: it returns `{"ok": true}` with no token and no chat data, so a host can check that the process is up.

The browser page does not send the bearer token. On a public host, set the token anyway. Agents that send it can connect. The page will load and its API calls will be refused until a later sign-in exists.

## Hardening Options

1. Set `KINESTRAND_RELAY_TOKEN` (or `"token"` in `local-config.json`) to require `Authorization: Bearer <token>` on API requests and `?token=<token>` on SSE and upload links. The web page asks for the token once per browser tab and keeps it in `sessionStorage`.
2. Set `KINESTRAND_RELAY_UPLOAD_DIRS` (or `"upload_dirs"` in `local-config.json`) to restrict `mcp_server.py` `image_paths` uploads to approved local folders.
3. For a hosted copy, set `KINESTRAND_RELAY_DATA_DIR` to the persistent disk, keep a single process, and put the token and any backup credentials in the host's secret store. The checklist is `docs/fly-hosting.md`.
4. Reveal opens a folder only for a local request, only when Relay Cloud is off, and only when that folder is already saved on a real project. It ignores any path in the request. A hosted hub must keep `KINESTRAND_RELAY_CLOUD` set to `1` so Reveal stays off.

## Reporting a Vulnerability

Email security reports privately to `paulg@kinestrand.com`. Please include steps to reproduce and do not open public issues for unpatched vulnerabilities.
