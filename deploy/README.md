# Deploying Smartex to the Oracle Cloud VM

Target: **Oracle Always Free A1** (or `VM.Standard.E2.1.Micro`) on Ubuntu 24.04,
nginx + Let's Encrypt in front, PostgreSQL on the same box, scrapers on cron.

## 0. Prerequisites

- Compartment `smartex-land-audit`, a subnet with 22/80/443 open, and a
  **running instance** with a public IP.
- An SSH key whose **public** half was passed at launch
  (`--ssh-authorized-keys-file ~/.ssh/smartex_rsa.pub`).
- Optional but recommended: a hostname whose **A record points at the public IP**
  (needed for the Meta webhook, which requires HTTPS).

## 1. Copy the code up

On your Windows machine, from the repo root:

```powershell
scp -i $HOME\.ssh\smartex_rsa -r .\* ubuntu@<PUBLIC_IP>:/home/ubuntu/smartex/
```

(Or `git clone` from GitHub on the box if the repo is pushed.)

## 2. Bootstrap

```bash
ssh -i ~/.ssh/smartex_rsa ubuntu@<PUBLIC_IP>

cd ~/smartex
sudo chmod +x deploy/ubuntu-setup.sh

# without a domain yet (plain HTTP on the IP):
sudo ./deploy/ubuntu-setup.sh

# with DNS already pointing here:
sudo DOMAIN=landbot.example.com CERT_EMAIL=you@example.com ./deploy/ubuntu-setup.sh
```

The script is **idempotent** — re-running it does not rotate the DB password
and does not overwrite an existing `.env`.

It installs: packages → 4 GB swap → code at `/srv/smartex` → venv + deps →
Chromium → PostgreSQL + `schema.sql` → `.env` → `systemd` → nginx (+ certbot)
→ `/etc/cron.d/smartex`.

## 3. Verify

```bash
curl -s http://127.0.0.1:8000/health
curl -s http://127.0.0.1:8000/          # OpenAPI docs
systemctl status smartex
journalctl -u smartex -f
ls -l /var/log/smartex/                 # scraper logs
```

## 4. Go live

Edit `/srv/smartex/.env` and fill in:

| Key | Source |
|---|---|
| `BASE_URL` | `https://<domain>` — **must** be this exact key; it drives certificate QR codes and `/verify` links |
| `WHATSAPP_VERIFY_TOKEN` | any string; you paste it into the Meta App Dashboard |
| `WHATSAPP_APP_SECRET` | Meta App → WhatsApp → Configuration |
| `WHATSAPP_ACCESS_TOKEN` | Meta App → System User (permanent token) |
| `WHATSAPP_PHONE_NUMBER_ID` | Meta App → WhatsApp → API Setup |
| `MPESA_*` | Safaricom Daraja (or Pay Hero) credentials |

```bash
sudo systemctl restart smartex
```

Then in the Meta App Dashboard: **Webhooks → WhatsApp → callback URL**
`https://<domain>/webhook`, verify token = `WHATSAPP_VERIFY_TOKEN`, subscribe
to `messages` and `message_template_status_update`.

## 5. Day-to-day

```bash
# logs
journalctl -u smartex -f
tail -f /var/log/smartex/*.log

# manual scraper runs
cd /srv/smartex
sudo -u smartex PLAYWRIGHT_BROWSERS_PATH=/srv/smartex/.cache/ms-playwright \
  .venv/bin/python -m app.scrapers.gazette_worker --dry-run

# schema changes
PGPASSWORD=... psql -h 127.0.0.1 -U smartex -d smartex_land_audit -f schema.sql
```

## Notes

* **Never** run Playwright or PDF parsing inside the webhook — it is a cron
  worker only (AGENT.md §2).
* Money is `NUMERIC` / `Decimal`; there is no `FLOAT` anywhere.
* `.env` and `*.pdf` are git-ignored.
* On the 1 GB micro shape the swapfile is what makes PostgreSQL + Chromium
  coexist; the cause-list scraper is the only RAM-hungry job.
