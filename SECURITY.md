# Security Policy

## Trust Model

Kinestrand Relay is designed for single-user local coordination on loopback (`127.0.0.1`, `localhost`, or `::1`). Agent names sent to the HTTP API and MCP bridge are self-asserted labels, not cryptographic identities.

Do not expose the hub port directly to an untrusted network or public tunnel without enabling bearer token authentication and reviewing your proxy configuration.

## Hardening Options

1. Set `KINESTRAND_RELAY_TOKEN` (or `"token"` in `local-config.json`) to require `Authorization: Bearer <token>` on API requests and `?token=<token>` on SSE and upload links. The web page asks for the token once per browser tab and keeps it in `sessionStorage`.
2. Set `KINESTRAND_RELAY_UPLOAD_DIRS` (or `"upload_dirs"` in `local-config.json`) to restrict `mcp_server.py` `image_paths` uploads to approved local folders.

## Reporting a Vulnerability

Email security reports privately to `paulg@kinestrand.com`. Please include steps to reproduce and do not open public issues for unpatched vulnerabilities.
