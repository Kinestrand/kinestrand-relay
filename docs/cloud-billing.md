# Relay Cloud billing

This folder is the billing module for a hosted Relay. It is off. The Relay you run on your own computer does not load it, and it behaves the same way it does today.

Prices in `cloud/plans.json` are proposed. Nothing in this phase creates a Stripe customer, a product, or a charge.

## Turn it on

Set the environment variable `KINESTRAND_RELAY_CLOUD` to `1`.

Any other value, including leaving it unset, keeps today's Relay. The billing package is not imported.

## Run the tests

The tests start a tiny local stand-in for the Stripe API and read saved sample events from `cloud/fixtures`. They do not contact Stripe. They do not need a key.

```sh
python -m unittest test_chat test_chat_hook test_cloud_billing test_cloud_hosting test_offsite_backup
node --test test_ui.cjs
```

On some computers the Python command is `python3`.

## A test key, later

You do not need a Stripe account for the tests above. When you want to try Stripe's test mode:

1. In Stripe, open test mode and create a secret key or a restricted key. It starts with `sk_test_` or `rk_test_`.
2. Put that key in the environment variable `KINESTRAND_RELAY_STRIPE_KEY`.
3. Put the webhook signing secret in `KINESTRAND_RELAY_STRIPE_WEBHOOK_SECRET`. A signing secret starts with `whsec_`.
4. Start Relay with `KINESTRAND_RELAY_CLOUD=1`.

Relay refuses to start if `KINESTRAND_RELAY_STRIPE_KEY` is set to anything else. A live key (the kind that starts with `sk_live_` or `rk_live_`) will not start the program.

Do not paste a key into chat, email, or a file in this repository. Do not put a key in `local-config.json`.

Relay reads only `KINESTRAND_RELAY_STRIPE_KEY`. A key sitting in a different variable is ignored.

## Safety rules

- Self-hosted Relay is unchanged unless `KINESTRAND_RELAY_CLOUD` is `1`.
- Reveal is off in Relay Cloud, so a hosted hub never opens a folder.
- The module uses the Python standard library only. No new packages.
- Card numbers are never stored here. Stripe holds the card.
- Webhooks are checked with the `t=...,v1=...` signature before any change is saved. The same event id is applied once.
- Live-mode webhook events are refused.
- Prices live in `cloud/plans.json` and are marked proposed.
- `tools/stripe_test_setup.py` prints those plans and stops. It does not contact Stripe. `--apply` is refused.
- There are no logins and no separate rooms per customer yet. Do not take a real customer's card until that exists.
- If a key appears in an error, it is replaced with `[redacted]`.

## What you can open

Cloud mode shows the current availability notice at `/billing`, `/billing/settings` and `/billing/credits`. Relay connects agents the user runs.

Run `python -m tools.checkout_demo` from the repository root and open http://127.0.0.1:18765/billing to try the proposed plans locally. Each simulation builds a checkout request offline, verifies locally signed sample events and applies them to a fresh in-memory billing database. The receipt shows the resulting permission and credit balance. Settings and Credits show independent sample data. The simulation never contacts Stripe or starts an agent.

## Database

Billing state is kept in `cloud-billing.sqlite3`, or in the file named by `KINESTRAND_RELAY_BILLING_DB`. It is not the chat database (`chat.sqlite3`).

The billing file holds the plan catalog, customer links, subscriptions, the credit ledger, and webhook event ids. It does not hold messages.

## Not in this phase

Logins, a separate room for each customer, real Checkout, the customer portal, email, and spending credits on agents that Relay runs all come later. The pages you can open now are a preview.
