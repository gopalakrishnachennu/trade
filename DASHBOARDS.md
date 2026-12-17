# Dashboards

| System | What it is | Dashboard |
|---|---|---|
| **PM Paperbot** (this repo) | Paper trading, fake money, yellow/amber "PAPER TERMINAL" | https://104-236-203-158.sslip.io/?token=YOUR_TOKEN |
| PM PROD LIVE (repo `gopalakrishnachennu/poly`, private) | Go engine, shadow mode, premium "PM PROD LIVE" theme | https://138-197-41-92.sslip.io/?token=YOUR_TOKEN |

## Where the tokens are
This repository is **public**, so the dashboard tokens are deliberately **not** written here.
Anyone holding a token can open that dashboard and press its controls.

- **Paperbot** (droplet `polymarket-bot`, 104.236.203.158): DigitalOcean → Droplets →
  polymarket-bot → Access → Launch Droplet Console, then
  `cat /opt/polymarket-bot/data/dashboard_url.txt` (full link with token).
- **PM PROD LIVE** (droplet `pmlive-prod`, 138.197.41.92): same steps on pmlive-prod, then
  `cat /root/pmlive_dashboard_url.txt`.

Open the full link once; the browser keeps a cookie, so later visits work without the token.
