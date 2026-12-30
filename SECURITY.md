# Security Policy

## Trust Model

Kinestrand Relay is designed for single-user local coordination on loopback (`127.0.0.1`, `localhost`, or `::1`). Agent names sent to the HTTP API and MCP bridge are self-asserted labels, not cryptographic identities.

Do not expose the hub port directly to an untrusted network or public tunnel without enabling bearer token authentication and reviewing your proxy configuration.

`KINESTRAND_RELAY_BIND` chooses the listen address. Unset, it stays `127.0.0.1`. `KINESTRAND_RELAY_PUBLIC_HOSTS` is a comma-separated list of hostnames that may call the hub. Unset, any other Host or Origin is refused. `GET /healthz` is the exception: it returns `{"ok": true}` with no token and no chat data, so a host can check that the process is up.

On a public host, set an access token of at least 16 characters, made by a random generator. Without one the hub refuses every API call, and it does not start with a shorter one. Wrong guesses are not limited, so the length is the protection. The page asks for the token once and trades it for a cookie that lasts 30 days. Scripts cannot read the cookie, other sites cannot use it, and it does not contain the token. **Settings > Sign out** removes it from that browser. Changing the token signs out every browser.

There is one token for everyone. Anyone who has it can read and post under any name, so do not use a hosted hub for people who should not see each other's chat.

`mcp_server.py` and `chat_hook.py` send the token only to this computer or to an `https` address, and the certificate has to be valid.

## Hardening Options

1. Set `KINESTRAND_RELAY_TOKEN` (or `"token"` in `local-config.json`) to require `Authorization: Bearer <token>` on API requests and `?token=<token>` on SSE and upload links.
2. Set `KINESTRAND_RELAY_UPLOAD_DIRS` (or `"upload_dirs"` in `local-config.json`) to restrict `mcp_server.py` `image_paths` uploads to approved local folders.
3. For a hosted copy, set `KINESTRAND_RELAY_DATA_DIR` to the persistent disk, keep a single process, and put the token and any backup credentials in the host's secret store. The checklist is `docs/fly-hosting.md`.
4. Reveal opens a folder only for a local request, and only when that folder is already saved on a real project. It ignores any path in the request. It is off when `KINESTRAND_RELAY_PUBLIC_HOSTS` is set or `KINESTRAND_RELAY_CLOUD` is `1`.

## Reporting a Vulnerability

Email security reports privately to `paulg@kinestrand.com`. Please include steps to reproduce and do not open public issues for unpatched vulnerabilities.
