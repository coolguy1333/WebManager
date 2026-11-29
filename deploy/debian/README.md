# Debian deployment files

The complete installation and operations guide is in the project root:

```text
README.md
```

Quick installation from the project root:

```bash
bash setup.sh
```

Interactive setup immediately collects the Google sign-in and optional HTTPS
settings. For a non-interactive installation, run:

```bash
bash configure-google.sh
```

This directory contains:

| File | Purpose |
| --- | --- |
| `../../setup.sh` | Simple one-command installer |
| `../../uninstall.sh` | Simple one-command uninstaller |
| `../../configure-google.sh` | HTTPS and Google OIDC configuration helper |
| `install.sh` | Installs or upgrades WebManager |
| `uninstall.sh` | Removes WebManager with optional data purge |
| `webmanager.service` | Hardened systemd unit |
| `webmanager-update.service` | Root-only checker and approved-update installer |
| `webmanager-update.timer` | Periodic check-only GitHub polling |
| `webmanager-update.path` | Starts installation after super-admin approval |
| `update.sh` | Check, verify approval, back up data, test, install, and roll back |
| `webmanager-logrotate` | Rotates managed Nginx analytics logs |
| `webmanager.env` | Default production environment |
| `nginx-dashboard.conf` | Dashboard reverse-proxy configuration |

Setup also generates `/etc/nginx/sites-available/webmanager-sites`, which sends
every site address to the gateway (it serves only the exact hostnames
WebManager stores). Each site address needs its own DNS record and HTTPS
coverage; no wildcard is needed.

For Cloudflare Tunnel, set up **System > Settings > Cloudflare** in WebManager:
it gives the dashboard and every site, alias, domain root and replica address
its own exact route to `http://localhost:8080` and its own proxied DNS record,
as soon as the address appears. WebManager routes the shared tunnel traffic by
hostname.

After installation, super administrators can add more deployment domains from
**Domains** (under Administration). The page shows the Cloudflare Tunnel hostnames, origin,
DNS records and verification command for each domain (made automatically with
Cloudflare routing set up). No
additional root-owned Nginx edit is needed. Super administrators can also keep
an exact-and-subdomain blocklist there to prevent selected domains from being
used for new assignments.

Sites may use either a subdomain or the domain root. Each address, the zone apex
included, has its own Cloudflare Tunnel route and proxied DNS record.

Interactive `setup.sh` asks for the initial deployment domain and stores it as
the default. Reinstalls preserve the configured value.

App hosting (running apps in containers) is optional and off by default.
Turn it on with `sudo bash deploy/debian/enable-apps.sh` (off again with
`--disable`). Read `docs/APP_HOSTING.md` first: it gives WebManager
root-equivalent access to Docker.

Read the root `README.md` before exposing the service to the Internet. It includes firewall, HTTPS, private repository, backup, upgrade, and troubleshooting instructions.
