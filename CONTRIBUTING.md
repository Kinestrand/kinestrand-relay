# Contributing to Kinestrand Relay

Contributions, bug reports, and documentation improvements are welcome.

## Prerequisites

- Python 3.10 or later (standard library only; no `pip install` needed to run)
- Node.js 20 or later (for `test_ui.cjs`)
- Optional: `ruff` for Python linting

## Running Checks

```sh
python -m unittest test_chat test_chat_hook test_cloud_billing test_cloud_hosting test_offsite_backup
node --test test_ui.cjs
ruff check server.py mcp_server.py chat_hook.py test_chat.py test_chat_hook.py test_cloud_hosting.py test_offsite_backup.py tools/offsite_backup.py
```

## Guidelines

1. Keep the runtime free of third-party dependencies so anyone can run Kinestrand Relay from a fresh Python 3.10+ install.
2. Add tests in `test_chat.py`, `test_chat_hook.py`, or `test_ui.cjs` for every bug fix or behavior change.
3. Keep all platform paths and scripts cross-platform across Windows, macOS, and Linux.
4. Never commit local databases (`chat.sqlite3*`), `uploads/`, `hook_state/`, or `local-config.json`.
5. By sending a contribution you agree that it is licensed under the same terms as the project (AGPL-3.0 with the Commons Clause, see LICENSE).
