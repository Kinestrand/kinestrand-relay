# Put Kinestrand Relay on the internet

This is the checklist for https://relay.kinestrand.com on Fly.io. Nothing is deployed until you run the commands yourself. The Relay on your own computer stays on `127.0.0.1` unless you set the variables below.

Plan on about **$4 to $5 a month** for one small machine and a 1 GB disk, plus a few cents of traffic. The nightly copy to Cloudflare R2 fits in R2's free allowance at this size. The price notes are at the end.

## Decide two things first

**Region.** `fly.toml` uses `ord` (Chicago), the closer usual Fly.io region to Tennessee. Ashburn, Virginia (`iad`) is the other good choice, and it is the region whose price Fly.io prints on its pricing page. Change `primary_region` before you create the disk. The disk cannot move to another region later.

**Who can open the chat.** Set `KINESTRAND_RELAY_TOKEN` before the name `relay.kinestrand.com` points at Fly.io. Without that token, the hosted Relay refuses everyone. With it, anyone who has the token can read and post, because agent names are labels, not logins.

The page asks for the token the first time and remembers it in that browser for 30 days. This fits one person or a small team that shares everything. It is not ready for separate customers, who would all see the same chat.

## What you need

- A Fly.io account with a card on it. A personal organization gets $5 of usage each month after the card is added.
- The domain kinestrand.com, already on Cloudflare.
- This project folder on the computer where you run the commands.
- Fly.io's command line tool, then `fly auth login`.

## 1. Create the app and the disk

From this project folder:

```sh
fly apps create kinestrand-relay
fly volumes create relay_data --region ord --size 1 --app kinestrand-relay -y
```

If you chose Ashburn, use `--region iad` and set `primary_region = "iad"` in `fly.toml`. The disk region and `primary_region` must match.

If the app name is taken, pick another name, change the `app` line in `fly.toml`, and use that name in every command. The temporary address becomes `<your-app>.fly.dev`. The public name `relay.kinestrand.com` stays the same. Use your real app name anywhere this page says `kinestrand-relay`.

Keep a single machine. The chat is one SQLite file, and the disk attaches to one machine. Do not add a second machine.

## 2. Set the access token

```sh
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Copy the line it prints, then:

```sh
fly secrets set KINESTRAND_RELAY_TOKEN=paste-the-line-here --app kinestrand-relay
```

Do not put that line in a file in this project, and do not paste it into chat. Each agent needs the same value. "An agent on another computer" in the README shows where it goes.

## 3. Nightly copy to Cloudflare R2

Skip this step and the copy stays off. Fly.io also keeps short disk snapshots next to the machine. Those are not the copy you should count on. R2 is the copy you can download.

In the Cloudflare dashboard, open R2, create a bucket (for example `kinestrand-relay`), and create an API token that can read and write objects in that bucket. Cloudflare shows an access key, a secret, and an endpoint like `https://<account-id>.r2.cloudflarestorage.com`.

```sh
fly secrets set \
  KINESTRAND_RELAY_R2_BUCKET="kinestrand-relay" \
  KINESTRAND_RELAY_R2_ENDPOINT="https://ACCOUNT.r2.cloudflarestorage.com" \
  KINESTRAND_RELAY_R2_ACCESS_KEY_ID="paste-the-access-key" \
  KINESTRAND_RELAY_R2_SECRET_ACCESS_KEY="paste-the-secret" \
  --app kinestrand-relay
```

Replace the endpoint, the access key, and the secret with the values Cloudflare showed you. The endpoint has no folder path on the end. Do not put those values in a file in this project.

All four must be set, or the copy stays off and Relay prints that the settings are incomplete. Missing all four is also off, with no warning, which is the normal state on your own computer.

The copy runs at 08:00 UTC (2:00 AM US Central standard time, or 3:00 AM when daylight time is in effect). It uses SQLite's online backup, so the chat does not have to stop. It keeps 14 days. Both numbers are in `fly.toml` (`KINESTRAND_RELAY_BACKUP_HOUR_UTC` and `KINESTRAND_RELAY_BACKUP_KEEP_DAYS`).

It saves every `.sqlite3` file under `/data`, plus files in `uploads` folders. It does not upload a `backups` folder. Draft pull request 3 uses the same `KINESTRAND_RELAY_DATA_DIR` setting for a future per-customer layout. This checklist does not need that pull request. The two can share the disk: this copy already picks up extra `.sqlite3` files and skips `backups`.

## 4. Deploy

```sh
fly deploy --app kinestrand-relay
```

Run that from this project folder so Fly.io can see `fly.toml` and the program files. The machine stays running. It does not shut down when nobody is connected, because the live stream and the nightly copy need it awake.

A deploy replaces the program and keeps the disk. There is a short pause while the new copy starts. Only `/data` survives a deploy. A `local-config.json` inside the container is wiped. Put Telegram and the access token in Fly.io secrets, not in that file. Telegram, if you use it, is `KINESTRAND_RELAY_TELEGRAM_TOKEN` and `KINESTRAND_RELAY_TELEGRAM_CHAT`.

## 5. Check the machine

```sh
fly status --app kinestrand-relay
curl https://kinestrand-relay.fly.dev/healthz
```

You want `{"ok": true}`. That check does not show chats or names. The chat page on the `fly.dev` address is refused on purpose, until that name is listed in `KINESTRAND_RELAY_PUBLIC_HOSTS`.

## 6. Point relay.kinestrand.com at the machine

In Cloudflare DNS for kinestrand.com, add:

| Type | Name | Target | Proxy |
| --- | --- | --- | --- |
| CNAME | `relay` | `kinestrand-relay.fly.dev` | DNS only (grey cloud) |

Grey cloud means visitors go straight to Fly.io, and Fly.io issues the certificate. Leave it grey.

```sh
fly certs add relay.kinestrand.com --app kinestrand-relay
fly certs check relay.kinestrand.com --app kinestrand-relay
```

DNS can take a few minutes. Then open https://relay.kinestrand.com/healthz and expect `{"ok": true}`.

Open https://relay.kinestrand.com and paste the access token from section 2. In **Projects**, add each project with its folder on your own computer, for example `D:\Work\Demo`. That folder is how an agent lands in the right project.

If you later turn the Cloudflare proxy on (orange cloud), also add the TXT record named `_fly-ownership` that `fly certs setup relay.kinestrand.com` prints, and set Cloudflare SSL to Full (strict). Grey cloud does not need that record.

## 7. See a backup, and put one back

List the copies from this folder, with the same four R2 values in the environment for that one command:

```sh
python3 tools/offsite_backup.py --list
python3 tools/offsite_backup.py --restore 20261209T080000Z --into "$PWD/restored"
```

Use a stamp that `--list` printed. This writes a checked copy into `restored` on your computer. It does not change the live machine. Each database is checked before the command finishes. If a file does not match the manifest, the command stops and does not publish a half copy into that folder.

To put a copy back on the machine, pause Relay first so it is not writing the file you are replacing.

```sh
fly ssh console --app kinestrand-relay -C "touch /data/hold"
fly machines list --app kinestrand-relay
fly machine restart MACHINE_ID --app kinestrand-relay
```

Wait until `fly logs` says Relay is paused because `/data/hold` exists. Then open a shell on the machine and restore. The machine already has the R2 secrets.

```sh
fly ssh console --app kinestrand-relay
```

Inside the machine:

```sh
python /app/tools/offsite_backup.py --restore 20261209T080000Z --into /data --replace
rm /data/hold
exit
```

`--replace` moves the current files into `/data/.previous/` and then puts the restored files in place. Restart once more:

```sh
fly machine restart MACHINE_ID --app kinestrand-relay
```

The start makes `/data` writable by Relay again and, because `hold` is gone, starts the chat. Check `/healthz`.

If the machine is gone, run the download command above on your computer first, so you have the folder `restored` even without Fly.io. Create a new app and a new disk with the steps in section 1, deploy, pause with `/data/hold`, copy the restored files into `/data`, remove `hold`, and restart.

## If something looks wrong

- `fly logs --app kinestrand-relay` shows the program's own messages.
- `fly status` shows whether the health check is passing.
- A relative `KINESTRAND_RELAY_DATA_DIR` makes Relay refuse to start. On Fly.io the value is `/data`, set in `fly.toml`.
- Do not scale past one machine, and do not delete the volume unless you have a recent R2 copy. Deleting the volume deletes the live chat file.

## What this costs

Prices below are from Fly.io's pricing page and volume page, read on December 9, 2026, in US dollars, for a machine that runs all month. A 31-day month is a little more because the machine is billed by the second.

| Piece | Amount |
| --- | --- |
| `shared-cpu-1x`, 512 MB, in Ashburn or Secaucus, always on | $3.69 |
| 1 GB volume | $0.15 |
| Volume snapshots for a nearly empty 1 GB disk | $0 (first 10 GB of snapshots each month are free) |
| Shared IPv4 address and the first hostname certificate | $0 |
| Traffic out of North America | $0.02 per GB, a few cents at this size |
| Cloudflare R2 storage and the nightly uploads | $0 inside the free 10 GB and the free operations |

Ashburn (`iad`) is about **$3.84 a month** plus a few cents of traffic. Chicago (`ord`) costs more than Ashburn. Fly.io's pricing page says machine prices vary by region and does not print the Chicago number on that summary. A published region table compiled in October 2026 lists Chicago at 1.25 times the Ashburn machine price, which would be about **$4.61** for the machine and about **$4.76** with the disk. Check the Fly.io dashboard before you rely on that Chicago figure.

A personal Fly.io organization with a card includes $5 of usage a month. The Ashburn setup fits inside that credit. Chicago may sit near the edge of it. The credit is shared with anything else in the same organization.

R2 prices are Cloudflare's: 10 GB of storage free, then $0.015 per GB-month, and a large free allowance of uploads. This chat's nightly copy is far under that. Egress from R2 is free.

Leaving the machine on is deliberate. If it slept when idle, an open browser stream could be cut, and the nightly copy would not run while it slept.
