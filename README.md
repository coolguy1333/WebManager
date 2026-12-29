# WebManager for Debian Linux

WebManager is a self-hosted control panel for deploying static websites from Git repositories. Optionally, it can also run server apps (Node, Python, …) in hardened containers; see [App hosting](docs/APP_HOSTING.md).

![WebManager logo](webmanager/static/logo.svg)

## Simple setup

Before starting, point the dashboard domain at the Debian server:

```text
webmanager.example.com
```

Every other address WebManager answers on (each site's, each replica's) needs
its own DNS record too. Behind a Cloudflare Tunnel, set up **System > Settings
> Cloudflare** and WebManager makes each one (an exact tunnel route and a DNS
record) by itself as soon as the address appears; otherwise add an A record
(or a CNAME to the dashboard's address) for each address you use. No wildcard
record or route is needed.

Then open a terminal in this project folder and run:

```bash
bash setup.sh
```

The script:

1. Installs Python, Git, Nginx, and WebManager.
2. Starts the required Google sign-in configuration.
3. Can configure HTTPS automatically with Let's Encrypt.
4. Shows the exact callback URL to enter in Google Cloud.
5. Asks for the Google client ID and client secret.

No Google client ID, client secret, callback URL, domain, or email allowlist is
preset in the project. Setup collects these values interactively and stores
them in the protected `/etc/webmanager/webmanager.env` file. Existing complete
Google settings are preserved when setup is run again.

When prompted by the Google setup:

1. Open the displayed Google Cloud link.
2. Configure the OAuth consent screen if Google asks.
3. Create an OAuth client with type **Web application**.
4. Paste the exact **Authorized redirect URI** shown in the terminal.
5. Paste the resulting client ID and secret back into the terminal.

Deployments get addresses such as `docs.webmanager.example.com`, each with its
own DNS record. HTTPS for those addresses needs a certificate that covers
them, for example from an upstream proxy/CDN such as Cloudflare (its free
certificate covers names directly under the zone).

When setup finishes, open:

```text
https://webmanager.example.com
```

Then:

1. Sign in with Google.
2. Paste a Git repository URL.
3. Select one or more folders containing an index page.
4. Click **Deploy N sites** (or **Deploy as an app** for an app repository).

WebManager starts automatically now and after every reboot.

For a non-interactive installation, finish Google setup afterward:

```bash
bash configure-google.sh
```

### Getting the project onto the server

If the project is already on the Debian server, skip this section.

Otherwise, install Git and clone the project:

```bash
sudo apt update
sudo apt install -y git
git clone "https://github.com/coolguy1333/WebManager.git" webmanager
cd webmanager
bash setup.sh
```

### Remove WebManager

Keep all accounts and repository data:

```bash
bash uninstall.sh
```

Delete WebManager and all of its stored data:

```bash
bash uninstall.sh --purge
```

Everything below is optional reference material for custom networking, private repositories, HTTPS, backups, and troubleshooting.

## Releases

Versions (`vMAJOR.MINOR.PATCH`) and GitHub releases are made automatically by
[release-please](https://github.com/googleapis/release-please):

- Start commit messages and PR titles with `fix:` (a bug fix, raises PATCH) or
  `feat:` (a new feature, raises MINOR); use `feat!:` or a `BREAKING CHANGE:`
  footer for breaking changes (raises MAJOR). Other types (`docs:`, `chore:`,
  `refactor:`, `test:`, `ci:`, `perf:`, `build:`) don't make a release.
- PRs are merged with a merge commit, so every commit message on the branch
  must start with `fix:`, `feat:` (or `feat!:` for breaking) or another listed
  type; a check enforces it. Commits without `fix:` or `feat:` don't show up in
  a release.
- After each merge to main, release-please opens or updates one release PR with
  the next version and its changelog. Merge that PR when you want to ship: it
  updates `webmanager/version.py` and `CHANGELOG.md`, tags `vX.Y.Z` and
  publishes the release. Servers then update from main as usual.

## Reference

- [Features](#features)
- [Requirements](#requirements)
- [Network ports](#network-ports)
- [Quick installation](#quick-installation)
- [Verify the installation](#verify-the-installation)
- [First-time setup](#first-time-setup)
- [Deploy a website](#deploy-a-website)
- [App hosting (optional)](#app-hosting-optional)
- [Repository requirements](#repository-requirements)
- [Private Git repositories](#private-git-repositories)
- [Firewall setup](#firewall-setup)
- [Domain name and HTTPS](#domain-name-and-https)
- [Configuration](#configuration)
- [Service management](#service-management)
- [Logs and troubleshooting](#logs-and-troubleshooting)
- [Backup and restore](#backup-and-restore)
- [Upgrade](#upgrade)
- [Uninstall](#uninstall)
- [Development](#development)
- [Security checklist](#security-checklist)

## Features

- Separate user accounts
- Per-user repository and site ownership
- First-account super administrator
- User activation, teams, simple access profiles, and delegated administration
- Read-only and full-control access across users' deployments
- Public HTTP(S) Git repository support
- SSH Git repository support
- Automatic `index.html` and `index.htm` discovery
- Selectable document root within a repository
- Automatic collision-free internal site ports
- Per-site public subdomains on one or more domains
- Generated Nginx server configurations
- Browser-based Nginx configuration editor
- Static single-page application fallback
- Multi-site deployment from one repository inspection
- Editable site name, hostname slug, source folder, port, and fallback settings
- Per-site traffic analytics from structured Nginx logs
- Site pools with team access and optional individual exceptions
- Plans (Starter, Basic, Advanced or your own) with limits on sites, Git sources and apps, the most memory and CPUs per app, and own domains; custom limits per person (0 = unlimited; super admins unlimited)
- Own domains per account, proved with a DNS TXT record and usable only by their owner and super admins
- Sign up and sign in with an email and password (address confirmed by email, password reset by email), with a sign-in link sent by email (no password), or with GitHub, besides Google; off until a super admin turns them on
- Teams and sharing for everyone: anyone can make personal teams and share their own sites and apps with a person or a team ("Can view" or "Can manage", which can't delete)
- Connect GitHub: people link their GitHub account and deploy any repository they can read, private ones included, with no deploy keys
- Sources page: paste any repository or web page address, **Test connection** with plain-language errors, the server's deploy key with steps for GitHub, GitLab and Gitea/Forgejo, and which sites use each source
- Source updates are always checked; install automatically every N minutes, hours, or days, or approve each one
- Analytics page with traffic charts for every site you can see (admins see all sites); only hostnames of real sites are indexed, so floods of made-up subdomains can't use up memory
- System page with live CPU, memory, and disk usage plus WebManager and site update status
- Custom 404 pages: add a `404.html` to a site's folder, or visitors see a clean built-in page
- Friendly built-in pages for unknown hostnames ("No site here") and stopped sites ("Site temporarily unavailable")
- Optional app hosting: run a repository with a `Dockerfile` and `webmanager.json` as a hardened container with dashboard-edited, encrypted variables ([details](docs/APP_HOSTING.md))
- Root-domain hosting, per-site domain aliases, and a deployment-domain blocklist
- Multiple dashboard hostnames (one primary plus aliases)
- Repository URL guard for non-admins (blocks this server's own, link-local/metadata and private-network addresses unless a super admin lists the LAN Git server in `WEBMANAGER_LAN_GIT_HOSTS`; Git is pinned to the checked address and doesn't follow redirects) and a repository size cap
- Immediate start, stop, restart, update, and delete controls
- Validated site updates with owner approval or automatic application
- GitHub update checks with super-admin-approved installation
- Automatic daily backups with one-click download and a `webmanager-restore` command
- Watchdog that restarts a dead site web server, brings back an app that stops answering, and tracks each site's uptime
- A short getting-started guide (`/welcome`) people see once after their first sign-in, and can open again from Your account or the Docs
- Notifications to Discord, Slack, ntfy, any webhook or by email, with the details in the message (site down or back, failed or waiting updates, failover, failed backup, full disk); each person chooses which kinds come by webhook and which by email
- Activity log of every change (who, with their account's email next to their display name, what, the outcome) and of what WebManager did by itself
- Deploy hooks: a secret per-source address that deploys the moment you push
- Health checks on the System page and a `webmanager-doctor` command that say what is wrong and how to fix it
- Debian systemd service
- Waitress application server
- Nginx reverse proxy for the dashboard
- Unprivileged Nginx process for deployed sites
- Persistent SQLite database and repository storage
- Health endpoint for monitoring
- Google OpenID Connect sign-in
- Optional Google Workspace domain and email allowlists
- A built-in mail server (sends straight to recipients' mail servers, DKIM-signed, queued and retried, with the SPF/DKIM/DMARC records shown, checked and added in Cloudflare), or any SMTP server
- A footer on every page with Feedback, Docs, a contact address (System > Settings > Email; the Send from address by default), the version (it links to the project on GitHub) and the copyright notice; the full license is at `/license`
- A feedback form for everyone, with a copy emailed to the sender, an inbox where super admins (and teams with "Answer feedback") reply and set the status, and an email to the sender for every reply and status change

## Requirements

### Supported operating system

- Debian 12 or newer
- A normal Debian installation using systemd
- `root` access or a user with `sudo`
- A domain name for production Google sign-in

The automatic installer is intended for a Debian host or virtual machine. It is not designed for shared hosting without root access. Google permits insecure HTTP callbacks only for localhost development, so a production server should use a domain and HTTPS.

### Network access

The server needs outbound access to:

- Debian package repositories
- Python package indexes
- Any Git hosts used by deployments

### Hardware

WebManager itself is small. A basic server is normally enough:

- 1 CPU core
- 512 MB RAM minimum
- 1 GB RAM recommended
- Disk space for cloned repositories and backups

Large repositories may require more memory, storage, and clone time.

## Network ports

The default installation uses:

| Port | Bind address | Purpose |
| --- | --- | --- |
| `5000/tcp` | `127.0.0.1` | Internal Waitress dashboard server |
| `8080/tcp` | All interfaces | Public Nginx dashboard endpoint |
| `8090/tcp` | `127.0.0.1` | Internal hostname-routing gateway |
| `8100-8999/tcp` | `127.0.0.1` (sites without a public domain: all interfaces) | Per-site internal endpoints and app containers |

Port `5000` should not be exposed publicly. Debian's system Nginx forwards dashboard traffic from port `8080` to `127.0.0.1:5000`.

Requests to port `8080` that are addressed to a bare IP (for example
`http://192.168.1.20:8080`, which is how other WebManager servers reach this
one on a private network, and how you can open the dashboard before setting up
a hostname) go to WebManager itself; requests for a hostname go to the site
gateway as described below.

Each deployed site receives one internal port from `8100` through `8999`.
System Nginx accepts HTTP traffic for any hostname on port `80` and forwards it
to the loopback-only gateway on port `8090`, which serves only the exact
hostnames WebManager stores. HTTPS can terminate at an upstream proxy/CDN, or
at system Nginx with a certificate covering the site names. Dashboard HTTPS
does not automatically cover deployed site names. The setup helper asks
separately whether site addresses have HTTPS; until they do, generated Open
links use HTTP.

Cloudflare Tunnel can carry the dashboard and every hosted site through one
local service, with one exact route (and one DNS record) per address:

```text
webmanager.example.com   -> http://localhost:8080
shop.example.com         -> http://localhost:8080
docs.example.com         -> http://localhost:8080
```

You don't add these by hand: with **System > Settings > Cloudflare** set up,
WebManager makes the route and a proxied DNS record for every address it
answers on (the dashboard's, each site's and alias's, domain roots, and each
replica's) as soon as it appears, and removes the ones it made when an address
goes away. Nginx routes requests on port `8080` by their original hostname.

Cloudflare's free certificate covers the zone apex and names directly under
it. Keeping site names directly under the zone, such as `demo.example.com`,
means that normal certificate covers them; a deeper name such as
`a.b.example.com` needs an Advanced Certificate (the routes report says so).

The dashboard Nginx server has the exact `server_name` of the dashboard
(setup derives it from the Google callback URL), so the dashboard always
answers on its own address.

Super admins can add more interface hostnames under **Domains >
Dashboard domains**. One is Primary and the others are aliases. For each
hostname, add an exact Cloudflare Tunnel route to
`http://localhost:8080` and add this URI to the existing Google OAuth web
client:

```text
https://HOSTNAME/auth/google/callback
```

Google sign-in returns to the same approved dashboard hostname that initiated
the login. Dashboard hostnames are reserved and cannot also host deployed
sites.

The internal site ports should not be opened in UFW or a cloud firewall when
sites use a deployment domain. Only sites deployed without any domain are
reached directly on their port; the installer opens `8100-8999` in UFW only
when no deployment domain is configured.

Before installation, check for port conflicts:

```bash
sudo ss -ltnp
```

If another service already uses port `8080`, either stop that service or edit `deploy/debian/nginx-dashboard.conf` before installation.

## Quick installation

From the downloaded project folder:

```bash
bash setup.sh
```

The script performs the entire installation and prints the dashboard URL. Run the same command again to upgrade.

When the project was cloned from GitHub, setup automatically uses its HTTPS
`origin` and current branch for program updates. A downloaded archive uses the
official WebManager repository and `main` branch automatically.

For unattended setup or to configure the source explicitly:

```bash
bash setup.sh \
  --update-repository https://github.com/coolguy1333/WebManager.git \
  --update-branch main
```

The source folder must not be `/opt/webmanager`; that path is managed by the installer.

## Verify the installation

Check the WebManager service:

```bash
sudo systemctl status webmanager --no-pager
```

Check the system Nginx service:

```bash
sudo systemctl status nginx --no-pager
```

Test the local application health endpoint:

```bash
curl http://127.0.0.1:5000/healthz
```

Expected response:

```json
{"status":"ok"}
```

Before HTTPS configuration, test the dashboard through Nginx:

```bash
curl -I http://127.0.0.1:8080/
```

After Google and HTTPS configuration, test the public address:

```bash
curl -I https://webmanager.example.com/
```

Open:

```text
https://webmanager.example.com
```

If the page does not open, review [Firewall setup](#firewall-setup) and [Logs and troubleshooting](#logs-and-troubleshooting).

## First-time setup

### 1. Configure Google sign-in

If setup did not already configure Google:

```bash
bash configure-google.sh
```

For production, the helper can configure HTTPS with Let's Encrypt. It then pauses while you create a Google OAuth client and shows the exact callback URL to use.

If the Google OAuth consent screen is in **Testing** mode, add each permitted Google account as a test user in Google Cloud. Otherwise, Google may reject the sign-in before returning to WebManager.

### 2. Sign in

Open the HTTPS address configured during setup and select **Continue with Google**.

The first successful sign-in automatically creates the WebManager account. WebManager stores Google's stable account identifier, verified email, display name, and optional profile picture. It never receives or stores the Google password.

Each Google account gets separate repositories and deployments.

### Administration, teams, and permissions

The first Google account that signs in becomes the initial **super
administrator**. On an upgraded installation, the oldest existing account is
promoted automatically if no administrator exists.

Administrators see an **Administration** group in the sidebar:

- **People & access**, with tabs **People**, **Teams**, **Site pools**, and
  **Site exceptions**, plus **Plans** for super admins.
- **System** (super admins), with tabs in order of importance: **Health**
  (checks and resource usage), **Updates**, **Servers**, **Domains**
  (deployment domains, dashboard domains and the blocklist), **Backups**,
  **Site updates**, **App hosting**, **Settings**, **Logs** (every change and
  who made it) and **Notifications**. Server warnings (failover, for example)
  are shown to super admins only.

Account, team, pool, and site editors stay collapsed until opened. The
administration pages can:

- Enable or disable user accounts
- Edit a person's name, username and email, or delete their account (super
  admins; an account that still owns sites or Git sources can't be deleted,
  and a Google-linked account keeps the email Google gives it)
- Promote additional super administrators
- Create and delete teams
- Assign people to one or more teams
- Choose a simple platform access profile for each team
- Create pools for sites that share the same access
- Grant View only or Can manage access to a pool or an individual site
- Add multiple deployment domains and choose the default for new sites
- Put each person on a plan (Starter, Basic, Advanced or your own), or give
  them custom limits

Available permissions:

| Permission | Access |
| --- | --- |
| `View all resources` | Read-only access to every user's sites and repositories |
| `Manage all resources` | Start, stop, edit, refresh, schedule, deploy, and delete across users |
| `Manage users` | Activate accounts and assign team memberships |
| `Manage groups` | Create and edit teams |
| `Manage pools and access` | Create pools and assign site access to people or teams |
| `Host apps` | Deploy apps that run in containers (only when app hosting is on) |

Teams can use a ready-made profile (Team only, All-site viewer, All-site
manager, App hosts, Access administrator, Account administrator, Delegated
administrator) or **Custom permissions**.

### Plans and limits

Every person except super admins is on a **plan**: how many sites, apps and
Git sources they may have (apps also count as sites; 0 means unlimited),
whether they may host apps, the most memory (MB) and CPUs they may give one
app, and whether they may add their own domains and how many. WebManager
starts with **Starter** (1 site, 1 source, no apps), **Basic** (the old
default limits: 3 sites, 2 sources) and **Advanced** (20 sites, 10 sources,
5 apps, can host apps, 3 own domains), with Basic the default for new people.
Super admins add, edit and delete plans and choose the default under
**People & access > Plans**, and pick each person's plan on their row
(**Custom limits** there override the plan for one person; blank = the plan's).
Lowering a limit never removes existing sites; it only blocks adding more.

Memory and CPUs per app left blank on a plan follow the server's
`WEBMANAGER_APP_MAX_MEMORY_MB` / `WEBMANAGER_APP_MAX_CPUS`, and nothing can go
above what the machine has. Upgrading from 2.0 copies today's server values
into the existing plans, so no app's limits change. An app already set higher
than its owner's new cap keeps running; its Resources page says so and only
lets the value go down.

Everyone sees their plan, what they've used of it and their effective
per-app memory and CPU limits on **Your account** (their name at the bottom of
the sidebar), where they can also change their name (not to "WebManager") and
manage their own domains.

#### Own domains

A plan (or a person's custom limits) can let people add domains to their own
account under **Your account > Your domains**. A domain only becomes usable
once a DNS TXT record proves it (`_webmanager-verify.<domain>` with the value
shown), and only its owner and super admins see or use it. **Check now** finds
the domain's own nameservers (an NS lookup, walking up to the zone) and asks
them directly, falling back to this server's resolvers, so a resolver that
cached "not found" (a Pi-hole, a router) doesn't hold verification up; the
domain shows exactly what the last check got (a timeout, SERVFAIL, NXDOMAIN or
the wrong value). WebManager refuses a domain someone already added, a blocked
one, the dashboard's own address, and anything under or above a shared domain.
The page shows how to point the domain at the server (a CNAME to the
dashboard's hostname for each address they use, or with Cloudflare routing on,
see below); behind Cloudflare Tunnel without it a super admin also adds an
exact route to `http://localhost:8080` for each address. Removing the domain, or deleting the account,
first warns which sites use it, then moves them to the default shared domain
under their own name, or stops them when that address is taken. Super admins
see every own domain, with its owner, under **System > Domains**; one can't be
made the default.

**Routing domains through Cloudflare automatically.** Behind a Cloudflare
Tunnel, a super admin can fill in **System > Settings > Cloudflare** (off by
default): an API token (Account → Cloudflare Tunnel → Edit; Zone → Zone →
Read, Zone → DNS → Edit and Zone → SSL and Certificates → Edit on the zones in
the account; stored encrypted and never shown again), the account ID, the
tunnel ID (the tunnel must be managed from the dashboard), the zone ID of the
dashboard's zone and the **Service**: WebManager's address as seen from the
machine running cloudflared (default
`http://localhost:8080`, where the gateway answers the dashboard and every
site; use the value your working tunnel routes use, for example
`http://localhost:8081` when the connectors reach WebManager there). Then
WebManager routes every hostname it answers on by itself: the dashboard's
addresses (System > Domains > Dashboard domains) and every hostname a site or
alias uses on a verified own domain or a shared domain, domain roots included.

- If the hostname's zone is in the same Cloudflare account (one the token can
  see): an exact tunnel route and a proxied CNAME to
  `<tunnel>.cfargotunnel.com` (at a domain root too; Cloudflare flattens it).
  An exact route that's already there for the hostname is taken over, and so
  is a proxied CNAME to the tunnel (any case, trailing dot or not). A record
  that points at WebManager another way (a CNAME to the dashboard's address or
  to the fallback origin) is changed to the tunnel CNAME. Anything else (an A
  record, a CNAME elsewhere) is left alone and the route shows an error naming
  it; the tunnel route is still added, so only that record is missing. Own
  domains like this need nothing at the owner's DNS: Your account says so.
- Otherwise (Cloudflare refuses a CNAME into another account, error 1014): a
  Cloudflare for SaaS custom hostname on the dashboard's zone with HTTP
  certificate validation, plus a tunnel route. The person adds a CNAME to the
  zone's **fallback origin** (read from Cloudflare; Your account names it, or
  says it isn't set up yet). Custom hostnames can't be wildcards outside
  Enterprise and cost money after the first 100, so there's one per hostname
  in use and **Most custom hostnames** (default 100) caps them; past the cap the
  address waits ("can't go live yet") and the System page warns.

Every sync (each minute, soon after a change, and **Sync now**) reads the
zones once, the tunnel's configuration once, each zone's DNS records once and
the custom hostnames once, then puts back whatever is missing: a deleted rule
or record is re-added, WebManager's rules follow the Service setting, and its
exact rules sit above every wildcard and other rule that would catch the same
hostname (a more specific path rule for the same hostname stays above). Every
other rule keeps its order and the catch-all stays last; the configuration is
written at most once per sync, and only when it changed. A route is Live only
when its rule and its DNS record (or custom hostname) really exist. Rules and
records WebManager made or took over are recorded in the database and only
those are removed, when a site or alias stops using a hostname or the domain
goes; a dashboard route only when WebManager made it. If your own routes for
WebManager's addresses use a different service than the Service setting (say
`http://localhost:8081` while Service is still `http://localhost:80`),
WebManager changes nothing that's routed today (no taking over, re-ordering
or service changes) and says so in the routes report and the health check
until they agree, so a wrong setting can't take working addresses down.
Addresses nothing routes yet still get their route and DNS record, and a
replica address routed straight to its replica doesn't count as a
disagreement. A background worker on the primary does
all of this with retries and backoff; saving a site never waits for Cloudflare,
and replicas never call it (Sync now on a replica is forwarded to the primary).
Your account and System > Domains show each hostname's state: Live, Waiting
for Cloudflare, Needs your DNS change (with the exact record), or the error
(Cloudflare's messages are scrubbed).

**No wildcards needed.** Every address gets its own exact route and DNS
record, straight away: a sync starts whenever a site, app, alias, domain,
dashboard address or replica changes (and soon after WebManager starts), not
only on the minute. Replica addresses (`replica1.<dashboard domain>`…) are
routed to the primary's tunnel like the dashboard, and removed when the
replica goes. Two kinds of route you made yourself are left exactly as they
are: an exact route for a replica address that sends it straight to that
replica (another service than **Service**), and any address whose DNS record
is a proxied CNAME to **another of your tunnels** that routes it (or is
managed locally): that address counts as live ("through tunnel <name>"),
and a route WebManager had made for it in its own tunnel is removed, since
it's never used. A DNS record WebManager won't replace (say an A record) is
reported as "its DNS record doesn't point at the tunnel", not as missing.
WebManager also reads the routes of **every tunnel** the token
can see: an exact route with no DNS record of its own can't be reached
without a wildcard, so for WebManager's own tunnel it adds the proxied CNAME
itself (and removes it again if that route goes), and for other tunnels the
report and **Test** name it with the record to add, and the report has an
**Add this record** button (it re-reads that tunnel first and only adds a
proxied CNAME to it for a name with no record).

The **routes report** under the settings (written by each sync and by
**Test**) has three lists: what WebManager made (each address with its status,
service, whether its DNS record exists, and whether it's a site, the
dashboard or a replica; a name two levels below its zone is flagged, since
Cloudflare's free certificate doesn't cover it); the tunnel's other routes,
each marked **Not needed**, **Keep** (with the names that rely on it) or
**Can't tell** (for example a zone the token can't read), plus each wildcard
DNS record the same way. A wildcard route is **Not needed** only when every
WebManager address, replica address and exact tunnel route under it has its
own route and every DNS name pointing at the tunnel has an exact route; a
wildcard DNS record only when every one of those names has its own record.
Otherwise it lists the names that still rely on it. The third list is routes
you must add yourself (zones the token can't see, records WebManager won't
replace, exact routes in other tunnels with no DNS record), with the exact
hostname, service and DNS record. It also lists site addresses that aren't
routed and why. **Test**
changes nothing: it checks the token can read the tunnel and zone, that the
tunnel isn't managed locally and that Cloudflare for SaaS has an active
fallback origin, compares the Service setting with the service your other
routes for WebManager's domains use, and lists which domains count as your
account (and their zone), which as other people's, and which the token can't
see.

**Who can use each shared domain.** Every shared domain under **System >
Domains** has an access setting: **Everyone** (the default, and what every
existing domain has), **Super admins only**, or **Chosen teams and people**
(administrators' teams and individual accounts picked by email; personal
teams can't be chosen, since anyone can make one). Super admins can always use
every domain. People without access don't see the domain in any list and
can't put new sites or aliases on it, or move a site onto it; sites and
aliases already on it keep their address and can still be edited. The
default domain always stays open to everyone (it's what sites fall back to),
so it can't be restricted and a restricted domain can't become the default.
Changes are recorded in the activity log.
App hosting given by a plan can't be handed on to others through a team.

#### Teams and sharing for everyone

Besides the administrators' tools below, anyone signed in can share their own
sites and apps. On a site's page, **Sharing** shares it with a person (by the
email of an account here) or with one of their **teams**, as **Can view** or
**Can manage**. Under **Teams** in the sidebar people make personal teams
(up to 20, 100 people each), add people by email, leave teams, and see what's
shared with them. Anyone in a team can share their own sites with it.

Personal teams are separate from the administrators' teams: they never carry
permissions, only access to what was shared with them. "Can manage" from a
share lets people start, stop, restart and change a site's settings, but only
the owner (or an administrator's grant) can delete it, change its source or
share it on. Deleting a person or a team removes the shares that came with it.

Each site can belong to one pool. Pool access and direct site access use two
roles:

| Site role | Access |
| --- | --- |
| `View only` | See the site, inspect its details, and open it |
| `Can manage` | View access plus start, stop, restart, edit Nginx configuration, and delete |

Use **People & access > Site pools** to assign normal site access. Use
**Site exceptions** only for exceptions. A direct site
grant is useful for an exception without exposing the whole pool. When several
grants apply, the strongest role wins. Site ACLs do not grant repository
control, so source updates and deployment settings remain with the repository
owner or a user with `Manage all resources`.

Super administrators bypass all permission checks. Delegated administrators
cannot grant permissions they do not already possess. WebManager also prevents
an administrator from disabling their own account or removing the final active
super administrator.

Disabled users are signed out on their next request and cannot complete Google
sign-in until an administrator reactivates them.

The main navigation separates **Sites** from **Sources** (and, once an
administrator turns app hosting on, **Apps**). Sites is the live static-site
inventory; Apps is the equivalent list for containers, with live CPU/memory
usage per app. Sources contains repository setup, folder deployment, manual
update checks, approval, and automatic update policy. Super admins also see
an **App hosting** page under Administration listing every app across every
user (their own Apps page only shows apps they can see). A **Docs** link is
always available with the app contract, `webmanager.json` reference, and a
troubleshooting table.

### Admin-managed deployment domains

Super administrators can open **Domains** to add more base domains.
Existing sites keep their assigned domain. New deployments use the default
domain unless the owner selects another configured domain, and a site's domain
can be changed later from its settings page.

A dashboard hostname may also be registered as a deployment domain. WebManager
reserves only the exact dashboard hostname: subdomain deployments remain
available, while root hosting at that exact address is blocked.

A site may also use additional domain aliases. Choose one primary domain during
deployment, then open **Settings > Additional domains** on the site to
configure each additional domain independently:

- **Alternate address** uses the site slug on another domain, such as
  `docs.example.net`.
- **Custom subdomain** uses a different label, such as
  `help.example.net`.
- **Domain root** serves the site directly at `example.net`.

WebManager prevents two sites from claiming the same resulting hostname. Site
cards group root domains, subdomains, and aliases without hiding any connected
address. Analytics combine traffic from every address assigned to the site.

A primary address or additional alias can be assigned to the domain root, such as `https://example.com`,
instead of `https://site.example.com`. Only one site can claim each domain root,
and the WebManager dashboard hostname cannot be assigned to a site. Root mode
can use multiple domains, such as both `example.com` and `example.net`, provided
no other site owns either root.

The deployment screen presents **Subdomain per site** and **Domain root** as
separate address choices and previews the resulting URL. Root mode
automatically limits the deployment to one selected folder and reports when
another site already owns that domain root.

Interactive `setup.sh` requires the first deployment domain and creates it as
the default. Reinstalling or updating preserves that domain. Setup never
guesses the deployment domain from the dashboard hostname.

The same page includes a deployment-domain blocklist. Entries may be separated
by commas or new lines. Blocking `example.com` also blocks every subdomain,
including `school.example.com`. Blocked domains cannot be added, selected for
new deployments, assigned to another site, or made the default. Existing sites
using a newly blocked domain remain online and are marked so an administrator
can move them without an unexpected outage.

With **System > Settings > Cloudflare** set up, WebManager makes every route
and DNS record itself. Without it, the **System → Domains** tab and each site's
detail page show what to add by hand, one exact entry per address:

1. Add each published hostname (`example.com` for a site at the domain root,
   `shop.example.com` for one on a subdomain) as its own exact route, with no
   path.
2. Send each to `http://localhost:8080`, or to `http://WEBMANAGER-LAN-IP:8080`
   when `cloudflared` runs elsewhere. Keep `:8080`. Omitting it uses port 80,
   where Debian's default Nginx site may intercept the request.
3. Confirm each hostname has its own proxied Tunnel/CNAME DNS record.
4. Verify routing with
   `curl -I -H 'Host: shop.example.com' http://127.0.0.1:8080/`.
5. Verify DNS with `nslookup shop.example.com 1.1.1.1`.

System Nginx accepts candidate hostnames on port `8080`, but the internal
loopback gateway serves only exact site hostnames stored by WebManager.
Unconfigured hostnames return `404` with a built-in "No site here" page. A
stopped site keeps its hostname and returns `503` with a "Site temporarily
unavailable" page.

### Email/password, email-link and GitHub sign-in (optional)

Google stays the default. Under **System > Settings** a super admin can also
turn on:

- **Email and password.** People sign up with their email, confirm it through
  an emailed link before they can sign in, and reset a forgotten password the
  same way. This needs **Email** set up in the same tab (see "Email" below;
  **Send me a test email** checks it). Passwords are hashed with
  scrypt; reset links work once and expire after an hour; attempts are rate
  limited, and no message says whether an address has an account.
- **Email sign-in links.** People type their address on the sign-in page and
  get an email with a link that signs them in, no password needed. It also
  needs **Email** set up. The link works once and for 15 minutes; opening it
  only shows a **Sign in** button, so a mail scanner that follows links signs
  nobody in. An address allowed to sign up (see below) gets a new account the
  same way, with its address already confirmed. Requests are rate limited and
  the answer never says whether an address has an account.
- **GitHub.** Uses the GitHub sign-in client (System > Settings > GitHub; no new
  callback to register: it uses the same exact `/github/callback`. If GitHub
  says "redirect_uri is not associated", paste the app's callback URL into
  **Callback URL** in the GitHub card). It asks only for the profile and email addresses, and only
  GitHub-verified addresses count. An existing account with the same verified
  address is linked to it.
- **Anyone may sign up.** Off by default: then only addresses and domains on
  the allowed lists (`WEBMANAGER_GOOGLE_ALLOWED_EMAILS` / `_DOMAINS`) can
  create an account, whichever way they sign up (Google included; the
  **Create an account** page offers Google, GitHub and email). New accounts
  start on the default plan and are never administrators.

The settings, like the email server (its password encrypted), are stored in
the database, so replicas get them. A replica is a backup server for super
admins: only they can sign in there (Google, GitHub once their account is
linked on the primary, or a password), it has no **Create an account**, and
everyone else is told to use the main server. Once promoted, it works like
any primary.

### Email

**System > Settings > Email** chooses how WebManager sends email (sign-in
and confirmation links, password resets, feedback, and alerts people choose
to get by email):

- **Built-in mail server.** WebManager sends each email itself, straight to
  the recipient's mail server: it looks up the recipient domain's MX records,
  connects on port 25, uses STARTTLS whenever it's offered, and signs every
  message with DKIM (a 2048-bit key it makes when you choose this, kept
  encrypted in the database so replicas sign with the same key). No email
  provider or account is needed; only the **Send from** address, on a domain
  whose DNS you control. Messages wait in a queue on this machine
  (`mail-queue.sqlite3` in the data folder) and are delivered in the
  background: a temporary refusal or an unreachable server is tried again
  (after 5 and 15 minutes, then less often) for up to 2 days, a permanent
  refusal stops at once. The **Outbox** lists the latest messages and what
  happened to each.

  For mail to arrive rather than land in spam, the sender domain needs three
  DNS records, which the card shows with copy buttons: **SPF** (`v=spf1 ip4:<this
  server's public address> ~all`, the address found automatically), **DKIM**
  (`webmanager._domainkey.<domain>`, the public key) and **DMARC**
  (`_dmarc.<domain>`, `v=DMARC1; p=none`). **Check DNS records** looks them up
  at the domain's own nameservers; when the domain's zone is in WebManager's
  Cloudflare account, **Add them in Cloudflare** adds the missing ones (an
  existing SPF record is never changed: the card says what to add to it). It
  also shows the server's reverse DNS name; ask the internet provider for one
  if it has none.

  Many home and cloud networks block outgoing port 25. **Send me a test
  email** delivers at once and says so when it can't get through; then ask the
  provider to open it, or use another mail server. The built-in server only
  sends: it doesn't receive mail (a Cloudflare Tunnel can't carry incoming
  SMTP anyway).
- **Another mail server.** An SMTP server you already have (an email provider
  such as Fastmail, Amazon SES or Gmail, or one on your network): host, port,
  STARTTLS/SSL, optional username and password. Installs that set one up
  before keep it as is.
- **Off.** No email: sign-in links, password resets and email alerts aren't
  offered.

### 3. Restrict who may sign in

`configure-google.sh` asks who may sign in. Enter one or both of:

- Individual Google account emails (`WEBMANAGER_GOOGLE_ALLOWED_EMAILS`); list your own first
- Google Workspace domains, such as `example.com` (`WEBMANAGER_GOOGLE_ALLOWED_DOMAINS`)

An account is accepted when its verified email is listed or Google's `hd` claim
matches an allowed Workspace domain. Everyone else, existing accounts included,
is refused.

If both lists are left blank (the script asks you to confirm that), **no new
accounts are created**: only people who already have an account here can sign
in (matched by their Google identity or email), plus the very first account on
a new install, which becomes the super admin. Anyone else sees *"This Google
account isn't allowed. Ask the admin to add it to
WEBMANAGER_GOOGLE_ALLOWED_EMAILS."* WebManager logs a warning at startup and
**People & access** shows one while both lists are empty.

To let someone new in, add their email and restart:

```bash
bash configure-google.sh
# or edit /etc/webmanager/webmanager.env, then: sudo systemctl restart webmanager
```

On a mesh, the primary decides: replicas send every sign-in to it.

### Link an account from an older WebManager version

If this installation already has username/password users, link each old username to its Google email before that user signs in:

```bash
sudo -u webmanager env \
  WEBMANAGER_DATA_DIR=/var/lib/webmanager \
  /opt/webmanager/.venv/bin/flask \
  --app /opt/webmanager/run.py \
  link-google-user \
  --username OLD_USERNAME \
  --email PERSON@example.com
```

At the next matching Google sign-in, the old user record is upgraded in place. Its repositories, deployments, ports, and configurations remain attached to the same user ID.

If this server is part of a [mesh](#multi-server-mesh-optional), run this command on the **primary** only — a replica's database is overwritten by the next sync, so a row created directly on a replica would simply disappear.

### Feedback

Everyone signed in has **Feedback** at the bottom of every page: what kind it is
(something's broken, an idea, a question, something else), a subject, the
message, optionally which of their sites it's about and how easy WebManager is
to use (1 to 5). With email set up (**System > Settings > Email**) the sender
gets a copy of everything they sent, with a link to the conversation.

Super admins, and anyone in an administrators' team with the **Answer
feedback** permission, see everyone's feedback under **Feedback → Inbox**
(Waiting for a reply, Answered, Closed, All). Replying marks it Answered and
emails the sender the reply; changing the status emails them too. The sender
can reply back (it's then waiting for a reply again) or mark it solved. The
people who answer feedback get an email about new feedback and replies; each
can turn that off in the inbox. Nobody else can see someone's feedback, at
most 10 can be sent per hour, emails go out in the background (a mail problem
never loses feedback), and deleting an account deletes its feedback.

## Deploy a website

### 1. Prepare the repository

The repository must contain a ready-to-serve static website with one of:

```text
index.html
index.htm
```

The index file may be in the repository root or in a subfolder such as:

```text
public/
dist/
build/
docs/
site/
```

### 2. Paste the repository

Press **New site** and enter the Git repository URL (a branch is optional,
under **Branch**). Repositories you connected before are listed below it.

Supported URL examples:

```text
https://github.com/example/project.git
ssh://git@github.com/example/project.git
git@github.com:example/project.git
```

Local paths and `file://` URLs are rejected.

### 3. Check what WebManager found

WebManager looks through the repository and lists everything it can deploy,
with the best match already picked:

- an **app**: a folder with a `Dockerfile` and `webmanager.json` (first);
- a **website**: a folder with `index.html` or `index.htm`, a build output
  folder (`dist/`, `build/`…) before its sources.

A choice that can't be deployed here says why (app hosting off, no *Host
apps* permission, no domain, or a `Dockerfile` without `webmanager.json`).
Dependency and metadata directories such as `.git`, `node_modules`, `.venv`,
and `__pycache__` are ignored.

### 4. Name and address

Enter a name and the subdomain and domain (the full address is previewed).
**More options** has the bare domain, single-page app fallback (on by
default for websites) and extra domains. To deploy another folder of the same
repository later, use **Deploy from it** on the source under **Sources**.

WebManager assigns the first free internal port in the configured range. It
can be changed later under **Settings > Advanced**.

With SPA fallback enabled, routes such as `/account/settings` load the selected index page when no matching file exists.

### 5. Open the site

After deployment:

```text
https://SITE-SLUG.webmanager.example.com
```

All public domain addresses and the internal assigned port are shown on the
site detail page.

### Site source updates

Every source is checked for new commits automatically. Open the source under
**Sources** and choose under **Updates**:

- **Ask me to approve** (default): WebManager checks every 15 minutes and
  stages a validated revision without changing live files. The site is flagged
  under **Needs attention** until the owner selects **Approve update** or
  **Discard**.
- **Install automatically**: WebManager checks, validates, and installs new
  commits every N minutes, hours, or days (5 minutes to 30 days).

**Check now** runs a check immediately. The schedule is stored in SQLite and
resumes after WebManager or Debian restarts. Sources shows the update state
(**Approve updates**, **Auto every …**, **Checking**, **Updating**, or
**Failed**) plus the last check and last applied update. An update interrupted
by a WebManager restart is marked failed instead of remaining stuck. Setting
`WEBMANAGER_AUTO_REFRESH_ENABLED=0` turns off all scheduled checks.

Every check uses a fresh shallow clone in a separate pending directory. A
failed clone or an update waiting for approval leaves the currently hosted
files unchanged. WebManager rejects an update if it would remove a folder or
index file used by an existing deployment. Approved and automatic updates use
an atomic directory swap, so every site sharing that repository moves to the
same validated revision together.

Stopping a site swaps its route for the "Site temporarily unavailable" page
and gracefully reloads the internal Nginx gateway. It never stops the gateway,
so the dashboard request that asked for the stop (often proxied through the
same Nginx) is not cut off.

All browser actions use POST/Redirect/GET with a `303 See Other` response.
Refreshing a result page or navigating back does not repeat start, stop,
restart, update, settings, or deletion requests.

### When a repository moves: change a source's address

If a repository is renamed or moved to another account or organisation, don't
delete its source (that deletes every site, domain and setting that uses it).
Change its address instead. Open the source under **Sources**, then
**Change address**, enter the new address (and branch, if it changes), and
select **Test and change**. Everything else stays: the source's id, its sites,
domains and addresses, settings, deploy hook, history and app data.

- The new address is tested first, the way **Test connection** does, with the
  owner's access. For a private GitHub repository WebManager first asks GitHub
  again which repositories the owner's GitHub App installations reach (their
  own account's and every organisation's), so a repository that moved to an
  organisation where the App is installed is found. If this server can't read
  the new address, nothing changes.
- Nothing is cloned right away, so the sites keep running. The source is
  checked straight after (when it has a schedule): the new address is cloned
  into a separate folder and swapped in only after a good clone, like every
  update. An update that was waiting from the old address is dropped.
- Tokens WebManager kept in memory for the old address are forgotten.
- It is recorded in the activity log. A replica gets the new address with its
  next copy of the database.

On the server (over SSH, no sign-in needed), on the primary:

```bash
sudo webmanager-source-address                 # list the sources with their ids
sudo webmanager-source-address 12 https://github.com/new-owner/site.git
sudo webmanager-source-address 12 https://github.com/new-owner/site.git --branch main
```

`--default-branch` switches to the repository's default branch; without
`--branch`, the branch stays. Claude can do the same with the connector's
`change_source_address` tool.

### Needs attention

The Sites summary counts only conditions WebManager can verify:

- hosting process failures
- a site marked running without a hosting backend
- a missing deployed folder or index page
- a failed manual or automatic source update check
- a source update waiting for approval
- for apps: a failed start or update (including a rolled-back update) or a
  missing `Dockerfile`

Stopped sites are treated as intentionally stopped and are not counted. Every
counted site shows its reason. DNS and certificate health are not guessed; the
site page instead provides exact Cloudflare routing instructions and local
verification commands.

## Repository requirements

WebManager hosts static files. It does not run build commands for static
sites. Repositories that need a server process can be hosted as
[apps](#app-hosting-optional) when an administrator has turned app hosting on.

### Supported directly

- Plain HTML, CSS, and JavaScript
- Prebuilt React, Vue, Svelte, Angular, or other frontend output
- Static documentation
- Static assets and single-page applications

### Not built automatically

WebManager does not automatically run:

```text
npm install
npm run build
yarn build
pnpm build
vite build
gatsby build
hugo
jekyll
```

For a frontend framework, commit or publish its generated output folder to the Git repository, then select that folder during deployment.

For example, a Vite project normally needs a committed or generated `dist/index.html`. WebManager should deploy `dist`, not the unbuilt source directory.

### Server apps

Node.js, Python, Go, and other server apps (including server-side rendered
apps) are not run as static sites. They can be hosted as containers with
[app hosting](#app-hosting-optional). Separate database servers and Docker
Compose projects are not supported; apps store data in files (for example
SQLite) in their `/data` volume.

## App hosting (optional)

App hosting is off by default. When a super admin turns it on
(**System → App hosting → Turn app hosting on**, or
`sudo webmanager-enable-apps` on the server), people with the **Host apps**
permission can deploy a folder that contains a `Dockerfile` and a
`webmanager.json`. Each app runs in its own hardened Docker container behind
WebManager's Nginx, keeps data in a `/data` volume that is backed up before
every restart, and has a **Variables** page for its settings (secrets are
encrypted). Failed updates roll back automatically. Containers can reach the
internet but not your LAN or the cloud metadata address (blocked by default).

Every app's page and the **Apps** / **App hosting** nav pages show live CPU,
memory, and network usage (from `docker stats`), refreshed every 2 seconds.

Enabling it gives WebManager root-equivalent access to Docker. Read
[docs/APP_HOSTING.md](docs/APP_HOSTING.md) or the in-app **Docs** page for the
security model, the exact requirements an app repository must meet, and
operations (backups, logs, troubleshooting).

## Multi-server mesh (optional)

Run WebManager on more than one server and have them keep track of each
other, using the same leaderless peer-federation pattern as
[Uptime-Monitor](https://github.com/coolguy1333/Uptime-Monitor)'s
multi-server mode: no leader, no shared database, no distributed deployment.
Each server keeps hosting and updating its own sites and apps exactly as it
would standalone; the mesh only adds visibility, via a **Servers** panel on
the System page showing which of its siblings are up and how busy they are.

Set these on **each** server in `/etc/webmanager/webmanager.env` (list the
other servers' *dashboard* addresses, not a hosted site's address), then
`sudo systemctl restart webmanager`:

```bash
WEBMANAGER_PEERS=https://server-b.example.com,https://server-c.example.com  # the *other* servers
WEBMANAGER_PEER_TOKEN=some-long-shared-secret                               # same value everywhere, 16+ chars (openssl rand -hex 24)
```

Every server independently polls every URL in `WEBMANAGER_PEERS` every 20
seconds at `/mesh/status`, authenticated with `WEBMANAGER_PEER_TOKEN` as a
bearer token (tokens under 16 characters never unlock the replication endpoints, and peer URLs should be `https://`). That endpoint exposes only aggregate counts (sites/apps
running, CPU/memory/disk percent) — never site names, hostnames, or
repository details. See the in-app **Docs** page for the full reference.

### Adding a server from the System page (easiest)

1. Open **System → Servers → Turn on server sharing**. This creates the shared
   token for you (kept in the data folder); nothing to edit, nothing to restart.
2. Copy the command it shows onto the new server and run it. The address in it
   is the one you are browsing with; edit the box if the new server should use
   another (for a private network, `http://SERVER-IP:8080`).
3. The new server announces itself (`--announce`), so it appears in the Servers
   list on its own. Any server can also be added by hand with **Add by
   address**, and removed again (servers named in `WEBMANAGER_PEERS` are
   changed in that file instead).

The command asks no questions: the new server takes its site domain from the
primary and needs no Google setup of its own. To use its dashboard, open its
address and choose **Sign in through the primary** — you sign in on the primary
as usual and are sent straight back, signed in. Only super admins can sign in
on a replica; everyone else is sent to the main server.

The manual steps below do the same thing without the page.

### Setting up a new peer server with one command

Peers reach each other at the dashboard address. On a private network that
can simply be the server's IP and port `8080` (for example
`http://192.168.1.20:8080`); otherwise use its public `https://` address. A
hosted site's address, or port 80, does **not** work (it returns the site
gateway's 404 page).

1. **On the primary**, update it and set a shared token, then restart it:

   ```bash
   cd webmanager && git pull && sudo bash setup.sh   # teaches Nginx to route IP-addressed peer requests
   openssl rand -hex 24                              # copy the output
   sudo nano /etc/webmanager/webmanager.env          # set WEBMANAGER_PEER_TOKEN=<that token>
   sudo systemctl restart webmanager
   ```

2. **On the new server**:

   ```bash
   git clone https://github.com/coolguy1333/WebManager.git webmanager && cd webmanager
   bash setup.sh \
     --replica-of http://PRIMARY-IP:8080 \
     --peer-token <the same token>
   ```

Add `--announce` (or `--announce-url http://THIS-SERVER:8080`) to have the new
server register itself with the one it joined.

`--replica-of` makes it a mirror of that primary (use `--peers
https://other.example.com,...` instead, or as well, to only list servers to
monitor). Before changing anything, setup checks that the primary answers with
that token and tells you exactly what is wrong if it doesn't (wrong address,
wrong token, primary not updated, firewall); `--skip-primary-check` installs
anyway. A replica needs no Google setup: its sign-in page has **Sign in
through the primary**. (Only if you also want Google sign-in directly on it, run
`bash configure-google.sh` there and add
`https://<its dashboard address>/auth/google/callback` to your Google OAuth
client.)

### Replication: turning peers into real replicas

The mesh above is visibility only. Setting `WEBMANAGER_REPLICA_OF` on a
server turns it into an actual **replica** of the named primary — not just
aware of it, but mirroring it:

```bash
WEBMANAGER_REPLICA_OF=https://primary.example.com   # this server's primary; blank = this server IS a primary
```

- It mirrors the primary's **database** (users, teams, permissions, domains,
  site/app definitions) every 15 seconds, and its **site/app data** (Git
  checkouts, each app's own data volume) every 60 seconds — both a full
  re-sync each round, not incremental. A site started, stopped or changed
  on the primary is served the same way on the replica within those 15
  seconds, and a change made *through* the replica shows there at once.
- It fetches the primary's `SECRET_KEY` once at startup, so a session
  works on every server in the group (and saved app secrets decrypt).
- Every minute it also copies what lives outside the database: the
  dashboard settings that are the same for the whole group, the Google
  sign-in client ID and secret, and the SSH deploy key with its
  `known_hosts`, so a promoted replica can pull private repositories and
  sign people in with no manual steps. They travel only over the
  token-protected peer channel, are checked again on the replica, and are
  written the same way as on the primary: settings through the root helper
  (so `WEBMANAGER_DASHBOARD_SETTINGS=0` on the replica still keeps its file a
  shell-only matter), the key with `0700`/`0600`/`0644`. Its own address,
  role, peer token, secure-cookie and proxy settings, paths and ports stay
  its own, and app memory/CPU values are capped to its machine.
  **System > Servers > Sync status** lists what synced, when, and any errors.
- It never writes its own database: any write it receives (from someone
  using its own address) is transparently forwarded to the primary and the
  response relayed back, so every function works identically no matter
  which server you're using.
- Once its data is synced it starts serving its **static** sites itself
  (safe — stateless files). **Apps stay stopped** on a replica: running
  the same app against a volume that gets wiped and restored every sync
  round would corrupt it.
- App data (each app's `/data` volume) is only copied when **app hosting
  is on** on the replica too (press **Turn on** for it under the primary's
  **System → Servers → Manage**);
  without it the replica has the apps' definitions but not their data, and
  `webmanager-doctor` says so. A server that starts as a replica (for
  example an old primary joined to a new one) stops any app containers it
  still has running.
- If the primary goes down, the replica keeps serving its static sites.
  Make it the new primary with **Promote to primary** on its System page,
  or on the server itself (works even when you can't sign in):

  ```bash
  sudo webmanager-promote
  ```

  It then serves its sites and apps from its last-synced data, accepts
  changes itself, and stays the primary after restarts.
- The old primary can't know it has been replaced. When it comes back, join
  it to the new primary as a replica (run the join command from the new
  primary's **System → Servers** on it) or take it offline, so only one
  server accepts changes. Joining a server again as a replica also undoes
  an earlier promotion on it.

- **Replica addresses.** Each replica gets a name under the dashboard
  domain, `replica1.<dashboard domain>`, `replica2…` (in the order the primary
  first sees them), and the Servers list opens it there. The primary passes
  that name through to the replica over the local network, so it works from
  anywhere the dashboard does. With Cloudflare routing set up, WebManager gives
  each replica address its own route to the primary's tunnel and its own DNS
  record as soon as the replica is numbered (and removes them when it goes);
  otherwise add a DNS record (and tunnel route) for it pointing at the
  primary. **Sign in through the primary** then goes via the primary's
  public address. A site already named `replica1` keeps that name.
  **System → Servers** shows each name next to its server, with when it last
  reported as a replica. A number belongs to a replica only while it is one:
  the primary releases it (and stops answering, passing on, routing and
  health-checking the name, and removes the Cloudflare route and DNS record
  WebManager made for it) once its address is the primary itself (a replica
  that was promoted keeps the number its old primary gave it), reports as a
  primary, or hasn't reported as a replica for **7 days** (its address
  changed, or the server is gone). A server that becomes a replica again gets
  the next free number. **Remove** in the Servers list releases it at once.
- **Managing another server.** Each row in **System → Servers** has a
  **Manage** panel: turn app hosting on or off there (it installs Docker if
  needed and restarts WebManager on that server), switch its automatic
  WebManager updates, make a replica sync now, or open its own System page.
- **Failover warning.** While a server has taken over as the primary, every
  page on it shows super admins (only them) a large warning with what to check (keep the old primary
  off, DNS, apps, changes made after the last copy, a backup) until a super
  admin confirms they have checked. A replica whose primary stops answering,
  and two servers that both act as the primary, get the same kind of
  warning. With notifications set up, each of these also sends a message.
- Each server installs WebManager updates itself. Update the primary
  first (System → **Approve and install**), then press **Update** next to
  each replica in its **System → Servers** list: that replica tests, backs
  up and installs the version the primary now runs, and the list shows
  **Updating…** until it is done. All servers must follow the same update
  branch; if a replica's branch is at another version it says so instead.

Every server in the group is fully trusted: a replica holds the primary's
secret key (so it can sign sessions and decrypt saved app variables) and a
complete copy of its database. Only add servers you would give admin access.
App data volumes are copied while the app runs, so a database that is mid-write
at that instant is captured mid-write; SQLite and Postgres recover from that on
start, but a replica is not a point-in-time backup.

### Load balancers and automatic failover

`/healthz?role=any` reports which role a server has (plain `/healthz` stays
`{"status": "ok"}`, which the built-in updater relies on):

```json
{"status": "ok", "role": "primary", "promoted_at": null}
```

`promoted_at` is when a replica was promoted (Unix time), or `null` for a
server that was never promoted. With `?role=primary` the endpoint answers
**503** unless this server is the primary, so a load balancer (HAProxy,
Nginx, a Cloudflare Tunnel origin behind a local proxy) can health-check
every server with `/healthz?role=primary` and send traffic only to the
primary. If two servers both say primary (an old primary came back after
its replica was promoted), the one with the later `promoted_at` is the
current one; join the other to it as a replica. `/mesh/status` reports
the same `role` and `promoted_at`.

Health checks must send a **Host header with an IP address** (for example
`Host: 127.0.0.1`): a request without one, or with a hostname, is routed to
the hosted-site gateway instead of WebManager and gets its 404 page.

```text
# HAProxy
option httpchk
http-check send meth GET uri /healthz?role=primary ver HTTP/1.1 hdr Host 127.0.0.1
http-check expect status 200
```

WebManager does not promote a replica by itself. To fail over without
anyone acting, run a small check on the replica that calls
`sudo webmanager-promote --yes` once the primary's `/healthz` has failed
for a few minutes, and only while the replica can still reach the rest of
the network (otherwise a replica that is the one cut off would promote
itself while the primary is fine).

See the in-app **Docs** page for the full setup, security model, and
troubleshooting.

## Private Git repositories

**On GitHub, the easiest way is to connect GitHub accounts, read-only.** A
super admin creates a **GitHub App** once and fills it in under **System >
Settings > GitHub** (the card lists every step, with the callback URL to copy):

1. GitHub → Settings → Developer settings → **GitHub Apps** → New GitHub App.
2. Callback URL: `https://<dashboard host>/github/callback` (the same single
   callback sign-in with GitHub uses). Keep *Expire user authorization tokens*
   on; untick the webhook.
3. Permissions → Repository: **Contents: Read-only** and **Metadata:
   Read-only**, nothing else (add Account → Email addresses: Read-only only if
   this app is also the sign-in client).
4. Installable on **Any account**. Generate a client secret and a private key.
5. Paste the App ID, client ID, client secret, the private key (.pem) and the
   app's public link (`https://github.com/apps/<name>`).

They're stored in the database (secret and key encrypted), so replicas get
them too and nothing restarts. If the sign-in client ID already starts with
`Iv` it is a GitHub App, and its client ID and secret are reused.

Then anyone presses **Connect GitHub** on **Your account**, **Sources** or
**New site**, signs in to GitHub, installs the app on the accounts or
organisations whose repositories they want (choosing which repositories), and
picks one from **Your GitHub repositories** (or pastes its https address).

- Repositories are listed from the person's own installations, with their own
  user token (renewed with its refresh token, encrypted at rest). Git gets a
  short-lived **installation token** for that one repository and only to read
  it, kept in memory and renewed before it expires.
- Tokens are only ever sent to `https://github.com/`, to Git as an HTTP header
  for their own sources on github.com, never on a command line or in a saved
  remote URL. Scheduled updates use them too.
- **Disconnect** deletes the connection and asks GitHub to revoke it; the
  person's private GitHub sources then stop updating until they connect again.
- **Before 2.5**, Connect GitHub used an OAuth App with GitHub's `repo` scope
  (full read and write access). Those connections and the OAuth settings keep
  working; people see **Reconnect for read-only access** until they do.
  Without a GitHub App set up, Connect GitHub still uses the sign-in client.

For other Git hosts, or without connecting an account, use SSH deploy keys.
The easy way: a super admin presses **Make the server's deploy key** on
**Sources > Private repositories**; the page then shows the key with a Copy
button and the steps for GitHub, GitLab and Gitea/Forgejo, and **Test
connection** checks access before adding the source. Replicas copy the key.
The manual steps below do the same from a shell.

WebManager runs Git as the restricted `webmanager` Linux account with:

```text
HOME=/var/lib/webmanager
```

Interactive password prompts are disabled.

### Create an SSH key

Create the SSH directory:

```bash
sudo install -d \
  -o webmanager \
  -g webmanager \
  -m 0700 \
  /var/lib/webmanager/.ssh
```

Generate an Ed25519 key:

```bash
sudo -u webmanager \
  ssh-keygen \
  -t ed25519 \
  -f /var/lib/webmanager/.ssh/id_ed25519 \
  -N ""
```

Display the public key:

```bash
sudo cat /var/lib/webmanager/.ssh/id_ed25519.pub
```

Add that public key to the Git provider as a read-only deploy key.

### Add the Git host key

For GitHub:

```bash
sudo -u webmanager \
  ssh-keyscan github.com \
  | sudo tee /var/lib/webmanager/.ssh/known_hosts >/dev/null
```

For GitLab:

```bash
sudo -u webmanager \
  ssh-keyscan gitlab.com \
  | sudo tee /var/lib/webmanager/.ssh/known_hosts >/dev/null
```

Set ownership and permissions:

```bash
sudo chown webmanager:webmanager /var/lib/webmanager/.ssh/known_hosts
sudo chmod 0600 /var/lib/webmanager/.ssh/known_hosts
```

Verify the host fingerprint through a trusted source before accepting it on an Internet-facing production server.

### Test repository access

Test without cloning:

```bash
sudo -u webmanager \
  env HOME=/var/lib/webmanager GIT_TERMINAL_PROMPT=0 \
  git ls-remote git@github.com:OWNER/REPOSITORY.git
```

Replace the sample URL with the private repository URL.

If refs are returned, WebManager should be able to clone the repository.

## Status feed for monitors

A read-only JSON feed an external monitor (for example a homelab status page)
can poll: server role, version and update state, CPU/memory/disk, replication
and failover state, the server group, health checks, and every site's status,
uptime, source commit and (for apps) container state, plus backups. It can't
change anything, and it never includes owner names or emails, app variables,
repository addresses, local paths or tokens (error texts are scrubbed).

Off by default. To turn it on, set a long token in
`/etc/webmanager/webmanager.env` and restart:

```bash
WEBMANAGER_STATUS_TOKEN=<32+ characters, e.g. from: openssl rand -hex 32>
# Optional: only these exact IP addresses may read it (others get 403).
WEBMANAGER_STATUS_ALLOW=192.168.1.20
```

```bash
curl -H "Authorization: Bearer $WEBMANAGER_STATUS_TOKEN" https://<dashboard host>/status/v1
```

- With no token (or one shorter than 32 characters, which is logged at
  startup) `/status/v1` answers 404 like any unknown address.
- Only that token works: not the peer token, not a signed-in session. A wrong
  or missing token gets 401; 10 failures in a minute from one address get 429.
- Answers are built at most every 15 seconds (`Cache-Control: no-store`);
  health checks refresh every 5 minutes and container details every minute
  in the background, never per request. `"schema": 1` marks the format.

## Claude connector

Claude can work with WebManager through a built-in MCP server at
`https://<dashboard host>/mcp`. Everyone connects their own Claude and it sees
what they see on the dashboard: their sites and apps and the ones shared with
them (status, addresses, uptime, source, last error), their sources, domains,
teams and their own activity. A super admin's connection can also read the
server itself: version and updates, CPU, memory and disk, replication and
failover, the server group, health checks, backups and everyone's activity.

When you approve a connection you choose whether it may **make changes too**
(ticked by default) or only read. With changes allowed, Claude can do what
you can do yourself:

| For everyone | For a super admin as well |
| --- | --- |
| Start, stop, restart and delete sites and apps | Make a backup |
| Add a source and deploy a site or app from it | Check for, approve and automate WebManager updates |
| Check a source for updates; approve, discard or force one; set its schedule; change its address; delete it | Check every source for updates |
| Rename a site or change its address | Add, remove and choose the default shared domain |
| Set an app's variables and its memory, CPU and process limits | Turn app hosting on or off |
| Share a site with a person or team, and stop sharing | Update another server of the group or change its settings; sync a replica |
| Add, verify and remove your own domains | |
| Make, rename and delete teams and their people | |

Every change runs the dashboard's own action as you, so the same permissions,
plan limits and checks apply, the answer is the message the dashboard would
show, and it is recorded in the activity log with "(through Claude: …)".
Out of reach on purpose: people's accounts and permissions, sign-in settings,
credentials (GitHub, Cloudflare, email), WebManager's settings, raw Nginx
configuration, plans and pools, and adding, removing or promoting servers.

To connect, open **Your account → Claude** and copy the connector address:

- claude.ai or the Claude apps: Settings → Connectors → Add custom connector,
  paste the address.
- Claude Code: `claude mcp add --transport http webmanager https://<dashboard host>/mcp`,
  then `/mcp` to sign in.

Claude sends you to WebManager, where you sign in as usual and approve it.
Each connection is listed on the same page with **Can make changes** or
**Read-only**; disconnect it there any time. To change what a connection may
do, disconnect it and connect again.

- A read-only connection is not even offered the tools that change things,
  and what the client asks for never decides: only the tick on the approval
  page does.
- It never returns secret app variables (only whether each is set), local
  paths, settings, passwords or tokens (error texts are scrubbed).
- Only tokens from that approval open `/mcp`: not a signed-in session, the
  status token or the peer token. Access tokens last an hour, refresh tokens
  30 days and are replaced on every use; only their hashes are stored.
- A connection stops working the moment its account is disabled or removed.
- Clients may only send people back to Claude's own sites or to a program on
  the person's own computer (Claude Code). Allow another address with
  `WEBMANAGER_MCP_REDIRECT_ALLOWLIST=https://example.com/callback` (comma-separated).
- `WEBMANAGER_MCP_ENABLED=0` in `/etc/webmanager/webmanager.env` turns the
  connector off (`/mcp` and `/oauth/*` then answer 404).
- Behind a proxy that asks for its own sign-in (for example Cloudflare
  Access), let `/mcp`, `/oauth/token`, `/oauth/register` and `/.well-known/`
  through: Claude's servers call those and can't sign in there.

## Firewall setup

The required public ports are:

```text
80/tcp
443/tcp
```

Port `8080` serves the HTTP dashboard (and, with Cloudflare Tunnel, every
hosted hostname). Do not expose ports `5000` or `8090`. Ports `8100-8999` only
need to be open if you deploy sites **without** a deployment domain; with a
domain they are loopback-only, and app containers always are.

### UFW

The installer adds rules automatically only when UFW is installed and already active.

Check UFW:

```bash
sudo ufw status verbose
```

Add the rules manually when needed:

```bash
sudo ufw allow 8080/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
# Only if sites are deployed without a deployment domain:
sudo ufw allow 8100:8999/tcp
sudo ufw reload
```

To restrict the dashboard to one administrator IP:

```bash
sudo ufw delete allow 8080/tcp
sudo ufw allow from ADMIN_IP to any port 8080 proto tcp
```

Replace `ADMIN_IP` with the public IP that should manage WebManager.

### Cloud firewall or security group

Virtual servers from cloud providers may have a firewall outside Debian. Allow:

- TCP `8080` for the dashboard
- TCP `80` and `443` for the HTTPS dashboard
- TCP `8100-8999` only for sites deployed without a deployment domain

Restrict dashboard port `8080` to trusted IP addresses when possible.

### Verify listening ports

```bash
sudo ss -ltnp | grep -E ':(5000|8080|81[0-9][0-9]|8[2-9][0-9][0-9])\b'
```

## Domain name and HTTPS

The default setup uses HTTP on port `8080`. HTTPS is strongly recommended before exposing the dashboard to the Internet.

The instructions below secure the dashboard. They do not automatically add domains or TLS certificates to sites deployed on ports `8100-8999`.

The easiest option is:

```bash
bash configure-google.sh
```

Answer `Y` when it offers to configure HTTPS with Let's Encrypt. The manual steps below are for custom setups.

### 1. Configure DNS

Create an `A` record:

```text
webmanager.example.com -> SERVER_IPV4_ADDRESS
```

Create an `AAAA` record too if the server uses public IPv6. Each deployed
site's address (for example `docs.webmanager.example.com`) needs its own record
the same way; **System > Health** lists any that don't resolve.

Wait for DNS to resolve:

```bash
getent hosts webmanager.example.com
getent hosts docs.webmanager.example.com
```

### 2. Update the dashboard Nginx server

Edit:

```bash
sudo nano /etc/nginx/sites-available/webmanager
```

Change the listening and server-name lines to:

```nginx
listen 80;
listen [::]:80;
server_name webmanager.example.com;
```

Leave the existing `location /` proxy block in place.

Validate and reload:

```bash
sudo nginx -t
sudo systemctl reload nginx
```

Allow HTTP and HTTPS through the firewall:

```bash
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
```

### 3. Install Certbot

```bash
sudo apt update
sudo apt install -y certbot python3-certbot-nginx
```

Request the certificate:

```bash
sudo certbot --nginx -d webmanager.example.com
```

Follow Certbot's prompts and choose HTTP-to-HTTPS redirection.

Test certificate renewal:

```bash
sudo certbot renew --dry-run
```

### 4. Enable secure session cookies

Edit:

```bash
sudo nano /etc/webmanager/webmanager.env
```

Set:

```text
WEBMANAGER_SESSION_COOKIE_SECURE=1
```

Restart:

```bash
sudo systemctl restart webmanager
```

Open:

```text
https://webmanager.example.com
```

### Protect the HTTPS configuration

The Debian installer preserves an existing dashboard Nginx file at:

```text
/etc/nginx/sites-available/webmanager
```

It is still a good idea to back up domain and Certbot changes before an upgrade:

```bash
sudo cp \
  /etc/nginx/sites-available/webmanager \
  /root/webmanager-nginx-backup.conf
```

After an upgrade, validate the configuration:

```bash
sudo nginx -t
sudo systemctl reload nginx
```

## Configuration

The production environment file is:

```text
/etc/webmanager/webmanager.env
```

Super admins can change the common settings from the browser: **System >
Settings** (allowed Google emails and domains, Secure cookies, proxy trust,
the sites' http/https scheme, scheduled update checks, the largest Git source,
backups, the watchdog and, with app hosting on, the app limits). Saving
writes this file through the root helper `webmanager-control`, restarts
WebManager and, if it doesn't come back, puts the previous file back and
shows why. Each server has its own file, so on a replica it changes that
replica only. On a primary, tick **Also the other servers** to send the same
change to every replica, one at a time: each saves and restarts before the
next is asked, and nothing is sent if saving failed on the primary. A
replica checks the change again, and its own `WEBMANAGER_DASHBOARD_SETTINGS=0`
still refuses it. Only plain values are ever written (letters, digits and
`@ . _ + - ,`), and `sudo webmanager-doctor` reads the file as data, never
as shell code. Secrets, addresses, the Google client and the server group
can only be changed on the server. Set `WEBMANAGER_DASHBOARD_SETTINGS=0`
to turn the browser editing off.

Default contents:

```text
WEBMANAGER_DATA_DIR=/var/lib/webmanager
WEBMANAGER_HOST=127.0.0.1
WEBMANAGER_PORT=5000
WEBMANAGER_SITE_PORT_MIN=8100
WEBMANAGER_SITE_PORT_MAX=8999
WEBMANAGER_SITE_GATEWAY_PORT=8090
WEBMANAGER_SITE_BASE_DOMAIN=
WEBMANAGER_SITE_PUBLIC_SCHEME=http
WEBMANAGER_NGINX_BINARY=/usr/sbin/nginx
WEBMANAGER_TRUST_PROXY=1
WEBMANAGER_SESSION_COOKIE_SECURE=0
WEBMANAGER_GOOGLE_CLIENT_ID=
WEBMANAGER_GOOGLE_CLIENT_SECRET=
WEBMANAGER_GOOGLE_REDIRECT_URI=
WEBMANAGER_GOOGLE_ALLOWED_DOMAINS=
WEBMANAGER_GOOGLE_ALLOWED_EMAILS=
WEBMANAGER_AUTO_REFRESH_ENABLED=1
WEBMANAGER_AUTO_REFRESH_POLL_SECONDS=30
WEBMANAGER_MAX_REPOSITORY_MB=1024
WEBMANAGER_APPS_ENABLED=0
WEBMANAGER_CONTAINER_RUNTIME=
WEBMANAGER_APP_DEFAULT_MEMORY_MB=256
WEBMANAGER_APP_CPUS=0.5
WEBMANAGER_APP_MAX_MEMORY_MB=4096
WEBMANAGER_APP_MAX_CPUS=2
WEBMANAGER_APP_START_TIMEOUT=60
WEBMANAGER_APP_BUILD_MEMORY_MB=
WEBMANAGER_APP_BUILD_CPUS=
WEBMANAGER_DEBUG=0
PYTHONUNBUFFERED=1
PYTHONDONTWRITEBYTECODE=1
GIT_TERMINAL_PROMPT=0
```

### Application settings

Defaults below are the values in the installed file.

| Variable | Default | Purpose |
| --- | --- | --- |
| `WEBMANAGER_DATA_DIR` | `/var/lib/webmanager` | Database, repositories, logs, secret, and managed Nginx state; keep this default in production |
| `WEBMANAGER_HOST` | `127.0.0.1` | Internal dashboard bind address; keep loopback-only behind Nginx |
| `WEBMANAGER_PORT` | `5000` | Internal Waitress dashboard port |
| `WEBMANAGER_SITE_PORT_MIN` | `8100` | First assignable site port |
| `WEBMANAGER_SITE_PORT_MAX` | `8999` | Last assignable site port |
| `WEBMANAGER_SITE_GATEWAY_PORT` | `8090` | Loopback gateway behind system Nginx (serves the exact site hostnames) |
| `WEBMANAGER_SITE_BASE_DOMAIN` | empty | Base domain appended to each globally unique site slug |
| `WEBMANAGER_SITE_PUBLIC_SCHEME` | `http` | Scheme of the public site and app addresses, including each app's `PUBLIC_URL`. Set it to `https` whenever the sites are served through Cloudflare (Tunnel or proxy) or another TLS proxy, or apps give out `http://` links and sign-in (OAuth) addresses. The System page warns when it is `http` but the dashboard is reached over https. Restart WebManager after changing it, then restart running apps: they keep the `PUBLIC_URL` they were started with (each app's page shows it, with a restart button when it is out of date) |
| `WEBMANAGER_NGINX_BINARY` | `/usr/sbin/nginx` | Nginx executable used for deployed sites |
| `WEBMANAGER_TRUST_PROXY` | `1` | Trust one local reverse-proxy hop |
| `WEBMANAGER_SESSION_COOKIE_SECURE` | `0` | Send session cookies only over HTTPS when set to `1`. Left at `0` while the Google callback address or `WEBMANAGER_SITE_PUBLIC_SCHEME` is https (or the dashboard is opened over https), WebManager logs a warning and the System page shows one |
| `WEBMANAGER_GOOGLE_CLIENT_ID` | empty | Google OAuth web client ID |
| `WEBMANAGER_GOOGLE_CLIENT_SECRET` | empty | Google OAuth client secret |
| `WEBMANAGER_GOOGLE_REDIRECT_URI` | empty | Exact authorized callback URL |
| `WEBMANAGER_GOOGLE_ALLOWED_DOMAINS` | empty | Comma-separated Workspace `hd` claims allowed to sign in |
| `WEBMANAGER_GOOGLE_ALLOWED_EMAILS` | empty | Comma-separated verified Google emails allowed to sign in. With both lists empty, only existing accounts (and the first account on a new install) can sign in; no new accounts are created |
| `WEBMANAGER_AUTO_REFRESH_ENABLED` | `1` | Enables the background repository scheduler |
| `WEBMANAGER_AUTO_REFRESH_POLL_SECONDS` | `30` | How often the scheduler checks for due repositories |
| `WEBMANAGER_LAN_GIT_HOSTS` | empty | Comma-separated host names or IPv4 addresses of LAN Git servers (for example `gitea.lan,192.168.1.20`) that people who aren't super admins may use as sources. Other private-network addresses (10.x, 172.16-31.x, 192.168.x, 100.64.x, fd00::/8…) are refused for them; super admins can use any. Also on **System > Settings** |
| `WEBMANAGER_MAX_REPOSITORY_MB` | `1024` | Largest repository checkout accepted; bigger clones are rejected |
| `WEBMANAGER_APPS_ENABLED` | `0` | Turns on [app hosting](docs/APP_HOSTING.md); use **System → App hosting** or `sudo webmanager-enable-apps` rather than editing by hand |
| `WEBMANAGER_DASHBOARD_SETTINGS` | `1` | `0` turns off **System > Settings**, keeping this file a shell-only matter |
| `WEBMANAGER_DASHBOARD_APP_CONTROL` | `1` | `0` removes the dashboard's app-hosting switch (on this server and from other servers), keeping it a shell-only decision |
| `WEBMANAGER_CONTAINER_RUNTIME` | empty | Container CLI for apps; empty auto-detects `docker`, then `podman` |
| `WEBMANAGER_APP_DEFAULT_MEMORY_MB` | `256` | Memory limit for apps that don't set `memory_mb` |
| `WEBMANAGER_APP_CPUS` | `0.5` | Default CPU limit per app (each app can be changed on its **Resources** page) |
| `WEBMANAGER_APP_MAX_MEMORY_MB` | `4096` | The most memory an app's owner may give one app on its Resources page (super admins can go up to the machine's memory) |
| `WEBMANAGER_APP_MAX_CPUS` | `2` | The most CPU cores an app's owner may give one app (super admins can go up to the machine's cores) |
| `WEBMANAGER_APP_START_TIMEOUT` | `60` | Seconds an app has to pass its health check |
| `WEBMANAGER_APP_BUILD_MEMORY_MB` | empty | Memory all app image builds together may use, so a heavy build can't starve the running apps. Empty: 60% of the machine's memory (at least 1024 MB). `0`: no limit. Docker only: builds then run in a limited builder container (`webmanager-build-…`); if it can't be started, builds run without limits and the log says so |
| `WEBMANAGER_APP_BUILD_CPUS` | empty | CPU cores all app image builds together may use. Empty: all but half a core. `0`: no limit |
| `WEBMANAGER_BACKUPS_ENABLED` | `1` | Make a backup every day (System → Backups) |
| `WEBMANAGER_BACKUP_KEEP` | `14` | How many backups to keep |
| `WEBMANAGER_WATCHDOG_ENABLED` | `1` | Check the hosting every minute, restart what died, track uptime |
| `WEBMANAGER_DEBUG` | `0` | Flask debugging; keep disabled in production |

The updater's handoff files can be moved with
`WEBMANAGER_PROGRAM_UPDATE_STATUS_FILE`,
`WEBMANAGER_PROGRAM_UPDATE_REQUEST_FILE`, and
`WEBMANAGER_PROGRAM_UPDATE_CHECK_REQUEST_FILE` (defaults under
`/var/lib/webmanager-updater/`). Leave them alone unless you also change the
updater units.

After editing the file:

```bash
sudo systemctl restart webmanager
```

The hardened systemd unit grants write access to `/var/lib/webmanager`. Changing `WEBMANAGER_DATA_DIR` also requires a matching systemd `ReadWritePaths` override. Keeping the Debian default is recommended.

### Changing the dashboard internal port

If `WEBMANAGER_PORT` changes, update `proxy_pass` in:

```text
/etc/nginx/sites-available/webmanager
```

For example:

```nginx
proxy_pass http://127.0.0.1:NEW_PORT;
```

Then run:

```bash
sudo nginx -t
sudo systemctl reload nginx
sudo systemctl restart webmanager
```

Keeping the default internal port is recommended.

### Changing the deployed-site port range

Change both:

```text
WEBMANAGER_SITE_PORT_MIN
WEBMANAGER_SITE_PORT_MAX
```

These ports remain loopback-only and should not be opened in UFW, the cloud
firewall, or network security groups. Existing deployments keep their assigned
database ports. Choose a new range that still includes existing ports or
recreate those deployments.

## Service management

Start WebManager:

```bash
sudo systemctl start webmanager
```

Stop WebManager and its child site processes:

```bash
sudo systemctl stop webmanager
```

Restart:

```bash
sudo systemctl restart webmanager
```

Enable startup at boot:

```bash
sudo systemctl enable webmanager
```

Disable startup at boot:

```bash
sudo systemctl disable webmanager
```

Display status:

```bash
sudo systemctl status webmanager --no-pager
```

Reload Debian's system Nginx:

```bash
sudo nginx -t
sudo systemctl reload nginx
```

## Installed files and directories

```text
/opt/webmanager/
  run.py
  requirements.txt
  README.md
  webmanager/
  .venv/

/var/lib/webmanager/
  webmanager.sqlite3
  secret.key
  repositories/
  nginx/
    nginx.conf
    nginx.pid
    conf.d/
    temp/
    access.log
    error.log
  logs/
  .ssh/
  app-backups/      (app hosting: /data backups per app)
  app-work/         (app hosting: short-lived files)

/etc/webmanager/
  webmanager.env
  updater.env

/etc/systemd/system/
  webmanager.service
  webmanager-update.service
  webmanager-update.timer
  webmanager-update.path
  webmanager-control.service            (app hosting switch on the System page)
  webmanager-control.path
  webmanager.service.d/apps.conf        (app hosting only)
  webmanager-app-firewall.service       (app hosting only)

/usr/local/sbin/
  webmanager-update
  webmanager-uninstall
  webmanager-doctor
  webmanager-source-address
  webmanager-restore
  webmanager-promote
  webmanager-enable-apps
  webmanager-control

/etc/logrotate.d/
  webmanager

/var/lib/webmanager-updater/
  status.json
  requests/
  backups/
  Temporary check directories

/etc/nginx/sites-available/
  webmanager
  webmanager-sites

/etc/nginx/sites-enabled/
  webmanager
  webmanager-sites
```

Ownership:

- Application code: `root:root`
- Runtime data: `webmanager:webmanager`
- Environment file: `root:webmanager`

Do not manually run WebManager as root.

## Logs and troubleshooting

### First: let WebManager check itself

When something isn't working, start here. On the server run:

```bash
sudo webmanager-doctor
```

It checks the web server in front of your sites, that each running site
answers, the traffic log Analytics reads, free disk space, Google sign-in and
cookie settings, that every address has its own DNS record (and tunnel route, with
Cloudflare set up), Git, the updater, app hosting and other servers,
and prints what is wrong with **what to do about it**. It works even when the
dashboard or sign-in is broken. The same checks are on **System → Health
checks** (press *Check again* after fixing something).

### Dashboard does not load

Check the service:

```bash
sudo systemctl status webmanager --no-pager
sudo journalctl -u webmanager -n 100 --no-pager
```

Check the health endpoint:

```bash
curl -v http://127.0.0.1:5000/healthz
```

If the health endpoint works but port `8080` does not, inspect system Nginx:

```bash
sudo nginx -t
sudo systemctl status nginx --no-pager
sudo tail -n 100 /var/log/nginx/error.log
```

### Nginx returns `502 Bad Gateway`

This normally means system Nginx cannot reach Waitress.

Run:

```bash
sudo systemctl restart webmanager
sudo journalctl -u webmanager -n 100 --no-pager
sudo ss -ltnp | grep ':5000'
```

Confirm `proxy_pass` uses the same host and port as `/etc/webmanager/webmanager.env`.

### "Could not write the managed Nginx configuration: Permission denied"

Something that ran as root wrote one of WebManager's own Nginx files (in
`/var/lib/webmanager/nginx`), so the service (user `webmanager`) couldn't change it.
WebManager now replaces those files instead of rewriting them, so the next change
(or `sudo systemctl restart webmanager`) puts them right, and every update hands
anything in that folder back to `webmanager`. To fix it by hand:

```bash
sudo chown -R webmanager:webmanager /var/lib/webmanager/nginx
sudo systemctl restart webmanager
```

To run your own Python against an installed WebManager, run it as the service user
(`sudo runuser -u webmanager -- /opt/webmanager/.venv/bin/python ...`). Building the
app with `create_app()` in a script doesn't start, stop or re-route any site; only
the server (`run.py`) does that, and `run.py` started as root switches to the user
that owns the data folder first.

### Repository clone fails

View service logs:

```bash
sudo journalctl -u webmanager -n 100 --no-pager
```

Test repository access as the service account:

```bash
sudo -u webmanager \
  env HOME=/var/lib/webmanager GIT_TERMINAL_PROMPT=0 \
  git ls-remote REPOSITORY_URL
```

Common causes:

- Incorrect repository URL
- Missing deploy key
- Deploy key not added to the repository
- Missing SSH host key
- Branch does not exist
- Server has no outbound Internet access

### No index page is found

Confirm the repository contains:

```text
index.html
```

Or:

```text
index.htm
```

If the project requires a build, generate and commit the output directory first.

### A deployed site does not open

Check its assigned port in the dashboard, then run:

```bash
sudo ss -ltnp | grep ':ASSIGNED_PORT'
```

Check the managed Nginx error log:

```bash
sudo tail -n 100 /var/lib/webmanager/nginx/error.log
```

Validate the managed Nginx configuration:

```bash
sudo -u webmanager \
  /usr/sbin/nginx \
  -t \
  -p /var/lib/webmanager/nginx/ \
  -c nginx.conf
```

Check firewall rules:

```bash
sudo ufw status verbose
```

Also check the cloud provider's firewall or security group.

### Port already in use

Identify the process:

```bash
sudo ss -ltnp | grep ':PORT'
```

Choose another site port or change the configured range.

### Permission denied

Inspect path permissions:

```bash
sudo namei -l /var/lib/webmanager
sudo find /var/lib/webmanager -maxdepth 2 -printf '%M %u:%g %p\n'
```

Restore expected ownership:

```bash
sudo chown -R webmanager:webmanager /var/lib/webmanager
sudo chmod 0750 /var/lib/webmanager
sudo systemctl restart webmanager
```

### View logs continuously

Dashboard and service:

```bash
sudo journalctl -u webmanager -f
```

System Nginx:

```bash
sudo tail -f /var/log/nginx/access.log /var/log/nginx/error.log
```

Managed site Nginx:

```bash
sudo tail -f \
  /var/lib/webmanager/nginx/access.log \
  /var/lib/webmanager/nginx/error.log
```

Fallback static-server logs, if Nginx is unavailable:

```text
/var/lib/webmanager/logs/site-SITE_ID.log
```

## Backup and restore

### Automatic backups (recommended)

WebManager makes a backup every day and keeps the newest 14
(`WEBMANAGER_BACKUP_KEEP`), in `/var/lib/webmanager/backups`. **System →
Backups** lists them, makes one on demand (**Back up now**) and lets a super
admin **download** one. Each is a small `.tar.gz` holding:

- the database (people, teams, sites, sources, domains, encrypted app variables),
- the keys that protect it (`secret.key`, the server-sharing token),
- this server's settings file (`/etc/webmanager/webmanager.env`).

It contains secrets, so treat a downloaded backup like a password. Backups
stay on the server unless you download them: copy one somewhere else now and
then, or the disk that fails takes them with it.

Not included, on purpose: Git checkouts (they are cloned again from their
repositories) and app container data (Docker volumes
`webmanager-app-<id>-data`; see
[APP_HOSTING.md § Operations](docs/APP_HOSTING.md#7-operations)).

### Restore

On the server (install WebManager first with `bash setup.sh` if it is a new
machine), copy the backup over and run:

```bash
sudo webmanager-restore webmanager-20260101-020000-daily.tar.gz
```

It stops WebManager, checks the backup, puts the database and keys back,
keeps the database it replaced as `webmanager.sqlite3.before-restore`, and
starts WebManager again. Sources whose checkouts are missing are cloned again
automatically and their sites come back by themselves. A backup from another
machine works: paths are adjusted to this server.

Add `--with-settings` to also replace `/etc/webmanager/webmanager.env` with
the one in the backup (use it when rebuilding a server from nothing; the old
file is kept as `webmanager.env.before-restore`).

Turn automatic backups off with `WEBMANAGER_BACKUPS_ENABLED=0`.

### Full copy of the data folder

For a byte-for-byte copy including checkouts and logs, stop WebManager and
archive the folder:

```bash
sudo systemctl stop webmanager
sudo tar -C /var/lib -czf /root/webmanager-full-$(date +%F).tar.gz webmanager
sudo systemctl start webmanager
```

To restore it: stop WebManager, move `/var/lib/webmanager` aside, extract the
archive into `/var/lib`, run `sudo chown -R webmanager:webmanager
/var/lib/webmanager`, and start WebManager.

## Keeping it running

**Watchdog.** Once a minute WebManager checks that the web server in front of
your sites is up (and starts it again if it has died), asks every running site
for its home page, and after two misses in a row marks it down and, for an
app, starts its container again. Each site's page shows its uptime from those
checks. Turn it off with `WEBMANAGER_WATCHDOG_ENABLED=0`.

**Notifications.** Under **System → Notifications**, paste a webhook address
and press **Send a test** (it sends a made-up "site down" message marked
TEST). You are told when a site goes down or comes back (several sites down in
the same check come as one message), the site web server had to be restarted,
a source update failed or is waiting for approval, WebManager was updated or an
update failed, the group failed over, a backup failed, or the disk is nearly
full. Each message carries the facts, so you don't need to open WebManager:
for a site that went down, its address, kind, the problem (no answer or the
HTTP code), since when, failed checks, the deployed commit and, for an app,
the container's state, exit code, whether it ran out of memory, restarts,
memory limit, last error and whether a restart was started.

- **Discord**: an embed (colour by level, the details as fields, a footer with
  the server, its role and WebManager's version, a link).
- **Slack**: blocks with the details as fields, plus a plain-text fallback.
- **ntfy** (an address whose host contains `ntfy`): a plain-text body with
  `Title`, `Priority` (high for errors), `Tags` and `Click` headers.
- **Anything else**: JSON. The original keys (`title`, `text`, `level`,
  `server`, `content`) are unchanged; `event`, `time`, `role`, `version`,
  `details` and `link` were added:

  ```json
  {
    "title": "shop is down",
    "text": "shop.example.com is not answering (HTTP 502).",
    "level": "error",
    "server": "web1",
    "content": "🔴 **shop is down** (web1)\nshop.example.com is not answering (HTTP 502).",
    "event": "site_down",
    "time": "2026-11-28T21:04:00Z",
    "role": "primary",
    "version": "2.7.0",
    "details": {"Site": "shop", "Address": "shop.example.com", "Kind": "app",
                "Problem": "HTTP 502", "Down since": "2026-11-28 21:03:00 UTC",
                "Container": "exited", "Exit code": "137", "Out of memory": "yes"},
    "link": "https://webmanager.example.com/sites/7"
  }
  ```

  Events: `site_down`, `site_down_many`, `site_back`, `gateway_restarted`,
  `gateway_down`, `source_update_failed`, `source_update_waiting`,
  `program_update_failed`, `program_updated`, `failover_promoted`,
  `primary_down`, `primary_back`, `two_primaries`, `disk_low`,
  `backup_failed`.

**Your own notifications.** Everyone chooses under **Your account →
Notifications** how they hear about their own sites, apps and sources: for
each kind of message (sites and apps going down or coming back; source
updates that failed or are waiting) a **Webhook** box and an **Email** box.
The webhook takes the same formats as above; email goes to the account's
address through the SMTP server under **System > Settings > Email** (the Email
boxes are greyed out until it's set up) as a plain-text message with the same
details and link. Someone who set a webhook before keeps getting everything
there. Super admins also get a third row, **Everything this server reports**
(what the server's webhook gets: backups, disk, failover, program updates and
every site), by webhook, email or both. **Send a test** sends a made-up
message each way chosen. When several of their sites go down at once they get
one message listing just theirs, and nobody gets the same message twice at the
same address. A mail server that's down is logged, never stops the other
messages. For
people who aren't super admins the address must be public: names that resolve
to this server or a private network (10.x, 192.168.x, 127.x, link-local, …)
are refused when saved and checked again before each message.

Set **WebManager's address** next to the webhook to get `link`s straight to the
site, Sources or System section; without it, messages have no link. Values
never include app variables, tokens or repository addresses; credentials,
`token=`/`key=`/`password=`/`secret=` values and terminal colour codes are
removed, and long errors are cut to 500 characters.

**Logs.** **System → Logs** lists every change made through
the dashboard (who, what, and the message they were shown) and what WebManager
did by itself, newest first, with search. The last 5000 entries are kept.

**Deploy hooks.** Sources are checked on a schedule. To deploy the moment you
push, open the source under **Sources → Deploy hook → Create deploy hook** and
add the address it shows as a webhook on GitHub/GitLab (or `curl -X POST` it
from CI). The address is a secret; **New address** replaces it. A call only
means "check now": the source's own setting still decides whether the update
installs automatically or waits for approval.

## Upgrade

### Super-admin-approved application updates

The Debian installer creates a systemd timer that checks the configured GitHub
branch every 15 minutes. Checks never install code. When a newer commit is
available, a super administrator must open **System**, review the exact commit,
and select **Approve and install**.

Setup runs the first check immediately. A super administrator can also select
**Check now** on the System page; this asks the hardened systemd updater service
to run without granting the web process root access.

With several servers, update one (normally the primary) and then press
**Update** next to each of the others in its **System → Servers** list. The
other server goes through exactly the same steps (tests, backup, rollback on
failure); it only installs the newest version of its own update branch, so
the button can't install arbitrary code there.

When application requirements are unchanged, update validation reuses the
installed virtual environment first. If that test run fails, the updater
automatically retries in a clean virtual environment before rejecting the
update. Failures are reported separately for environment creation, dependency
installation, and application tests, with the final test output shown in the
admin update status.

If installation fails after WebManager is stopped, rollback restores the
application, configuration, and persistent data, restarts the service, and
waits for `/healthz` before completing. A failed recovery is recorded in the
update status and updater journal.

Rollback restores the contents of systemd-protected writable directories in
place. It never attempts to remove `/opt/webmanager`, `/var/lib/webmanager`, or
`/etc/webmanager` themselves because systemd may expose those paths as service
mount points.

The updater also performs a second independent `/healthz` check after the
installer returns. Its exit handler attempts an emergency service restart if
the updater is interrupted or exits unexpectedly while WebManager is offline.

Running `bash setup.sh` over an existing installation also reuses a healthy
virtual environment when requirements are unchanged. The database, repository
clones, site logs, and Google configuration remain under `/var/lib/webmanager`
and `/etc/webmanager` and are not replaced. If the installed virtual
environment is missing or unhealthy, setup builds and validates a replacement
beside it, then atomically swaps only `/opt/webmanager/.venv`. A failed package
installation leaves the active environment untouched. The previous environment
is retained until the restarted service passes `/healthz` and is restored
automatically if any later installation step fails.

Replacement virtual environments are installed with traverse permissions for
the unprivileged `webmanager` service account while remaining owned by root.

Manual setup enables and starts the updater timer/path whenever updates are
configured (`WEBMANAGER_UPDATE_ENABLED=1` in `/etc/webmanager/updater.env`),
including on older installations where they were never enabled, and clears
stale update request files after the application passes its health check. The
System page also checks GitHub itself (`git ls-remote`, no privileges needed),
so "Check now" reports the real result even when the updater is off; installing
still needs the updater (`sudo systemctl enable --now webmanager-update.path
webmanager-update.timer`). A successful manual setup also replaces any
stale testing or installing status with the exact commit it installed.

An updater-driven self-update never enables, disables, or starts its own timer
and path units while the updater service is active. This prevents the approval
file from recursively retriggering installation.

This updates WebManager itself and is separate from owner-approved or automatic
site source updates in the dashboard.

**Installing automatically.** On the System page, *Turn on automatic
installation* (or run `setup.sh --auto-update`; `--no-auto-update` turns it
off) makes the updater treat each new commit as approved, so the server keeps
itself current. It runs exactly the same tests, backup and rollback as a manual
approval. A version that fails is reported on the System page with the failing
tests, is **not** retried every 15 minutes (it is tried again after a few
hours, or immediately with *Try again*), and a newer commit replaces it.

The updater refuses to start an update when the disk is too full for the
backup, keeps the last three backups, and leaves large rebuildable data
(`repositories`, `logs`, `app-backups`, `app-work`) out of them, so a rollback
puts back the database, keys and settings without touching the checkouts.
If Nginx rejects a new configuration during an update, the previous Nginx
files are put back and the update still installs, with a note on the System
page. Servers without IPv6 get IPv6 listeners left out of the Nginx files
WebManager writes. Firewall rules are never changed by an update.

Before installing a new commit, the updater:

1. Clones the configured branch into an isolated temporary directory.
2. Verifies that the URL is an HTTPS `github.com` repository.
3. Rejects force-pushed or rewritten history.
4. Requires approval for that exact 40-character commit from a super admin (unless automatic installation is on).
   In a replica group, automatic installs never run on two servers at once:
   the primary goes first, each replica waits until the primary runs the new
   version (and can be reached) and no other replica is updating, and the
   primary waits while a replica is updating. Replicas take turns by their
   `replicaN` number, 90 seconds apart, so two never start in the same check. The System page says what a server is waiting for. Installing
   by hand (approving the update) doesn't wait.
5. Runs the full test suite, reusing the installed virtual environment when
   requirements are unchanged and retrying in a clean one if that fails.
6. Stops WebManager and backs up the database and settings in
   `/var/lib/webmanager`, `/etc/webmanager`, the installed application, and
   service definitions.
7. Installs the candidate and waits for the health endpoint.
8. Automatically restores both the previous application and all persistent
   data if installation or health verification fails.

The database, repositories, secrets, Google configuration, Nginx dashboard
configuration, and deployed-site data remain in `/var/lib/webmanager` and
`/etc/webmanager`. Successful updates preserve them. The three most recent
pre-update backups are retained under `/var/lib/webmanager-updater/backups`.

Check update status:

```bash
sudo systemctl status webmanager-update.timer --no-pager
sudo systemctl list-timers webmanager-update.timer
```

Run a check immediately:

```bash
sudo systemctl start webmanager-update.service
sudo journalctl -u webmanager-update.service -n 100 --no-pager
```

Configuration is stored in:

```text
/etc/webmanager/updater.env
```

Example:

```text
WEBMANAGER_UPDATE_ENABLED=1
WEBMANAGER_UPDATE_REPOSITORY=https://github.com/coolguy1333/WebManager.git
WEBMANAGER_UPDATE_BRANCH=main
```

Only use a repository controlled by trusted maintainers. An approved update
runs the repository's installer as root after its tests pass, so super admins
should verify the commit before approving it.

Disable GitHub update checks:

```bash
sudo sed -i 's/^WEBMANAGER_UPDATE_ENABLED=.*/WEBMANAGER_UPDATE_ENABLED=0/' \
  /etc/webmanager/updater.env
sudo systemctl disable --now webmanager-update.timer
sudo systemctl disable --now webmanager-update.path
```

Re-enable them:

```bash
sudo sed -i 's/^WEBMANAGER_UPDATE_ENABLED=.*/WEBMANAGER_UPDATE_ENABLED=1/' \
  /etc/webmanager/updater.env
sudo systemctl enable --now webmanager-update.timer
sudo systemctl enable --now webmanager-update.path
```

### 1. Back up data

Use the backup procedure above before upgrading.

### 2. Update the source checkout

From the original source directory:

```bash
git pull
```

Or replace the source directory with the new release.

### 3. Back up custom dashboard Nginx configuration

If a domain, HTTPS, or custom proxy settings were added:

```bash
sudo cp \
  /etc/nginx/sites-available/webmanager \
  /root/webmanager-nginx-before-upgrade.conf
```

### 4. Run the installer again

```bash
bash setup.sh
```

The installer:

- Replaces application code in `/opt/webmanager`
- Recreates or updates the virtual environment
- Preserves `/var/lib/webmanager`
- Preserves an existing `/etc/webmanager/webmanager.env`
- Preserves an existing `/etc/nginx/sites-available/webmanager`
- Restarts the service

### 5. Verify custom Nginx settings

The installer preserves an existing `/etc/nginx/sites-available/webmanager`. Confirm the active configuration:

```bash
sudo nginx -T | less
```

Compare with the backup if needed, then run:

```bash
sudo nginx -t
sudo systemctl reload nginx
sudo systemctl restart webmanager
```

## Uninstall

Run the installed command from anywhere:

### Remove the application but keep data

```bash
sudo webmanager-uninstall
```

This removes:

- `/opt/webmanager`
- The WebManager and updater systemd units, the updater script, and logrotate config
- The dashboard and hosted-site Nginx configurations
- The app hosting systemd drop-in and firewall unit, if present

It preserves:

```text
/var/lib/webmanager
/etc/webmanager
```

### Remove everything

Warning: this permanently removes users, repositories, configurations, logs,
and the database, plus any app containers, images, and data volumes created by
WebManager.

```bash
sudo webmanager-uninstall --purge
```

Create and verify a backup first.

The uninstaller does not remove shared Debian packages such as Python, Git,
Nginx, or Docker.

## Development

### Create a development environment

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

### Run tests

```bash
python -m unittest discover -s tests -v
```

### Run locally

```bash
python run.py
```

Open:

```text
http://127.0.0.1:5000
```

Without `WEBMANAGER_DATA_DIR`, development data is stored in the source directory's `instance/` folder.

### Look at the pages with made-up data (demo)

`python run.py` starts an empty WebManager that needs Google sign-in. To see
every page filled in, without setting anything up, run the demo:

```bash
python scripts/demo.py            # then open http://127.0.0.1:5055/demo/
python scripts/demo.py --port 0   # any free port (it prints the address)
```

It starts the real app on `127.0.0.1` with a temporary data folder (deleted
when it stops) and made-up people, plans, teams, sites and apps in different
states (running, stopped, failed), own domains (proved and waiting), feedback
with replies, activity, notifications, backups, a month of traffic and two
other servers. `/demo/` has a sign-in link for each made-up person: a super
admin, a regular person on a plan near its limits, a new person with no sites,
and a team member. Those `/demo/` routes exist only in `scripts/demo.py`, never
in WebManager itself.

The demo is for development only, and is built so it can't touch anything real:

- It **refuses to start** where it finds a real WebManager: `/etc/webmanager`
  or `/var/lib/webmanager`, `WEBMANAGER_SESSION_COOKIE_SECURE=1`, Google
  credentials, a Cloudflare token, an `https://` public address, or a shell set
  up for a real server (`WEBMANAGER_DATA_DIR`, `WEBMANAGER_REPLICA_OF`, a peer
  or status token).
- It **never reaches outside the machine**: every connection or name lookup
  that isn't for `127.0.0.1` is refused, so nothing goes to Cloudflare, GitHub,
  Google or a mail server. Emails are collected at `/demo/outbox.json` instead
  of being sent.
- It **starts no programs** except local, read-only Git: Nginx and
  Docker/Podman are stood in for (sites and apps "start" and "stop" in the
  database only), and no background workers run.

Never point it at a real server; there is no option to.

### Spacing in the stylesheet

Every padding, margin and gap in `webmanager/static/app.css` uses a step of
one scale, defined at the top of the file: `--space-1` is 4px, `--space-2`
8px, `--space-3` 12px, `--space-4` 16px, `--space-5` 20px, `--space-6` 24px,
`--space-8` 32px (an `h` is a half step: `--space-1h` is 6px). A few names say
what a step is for: `--gutter` (page edge), `--card-pad` (inside a card:
header, body, footer and rows together, tighter on a phone), `--stack-gap`
and `--section-gap`. Use these instead of a px length; `tests/test_layout_rules.py`
fails on a raw one. Fix spacing in the shared rule, not with a one-off.

### Screenshots and the browser check

`tests/ui_shots.py` opens every page of the demo in a real browser
(Chromium, through Playwright), signed in as each made-up person. It isn't
part of the unit tests and its tools aren't in `requirements.txt`:

```bash
python -m pip install playwright axe-playwright-python
python -m playwright install chromium

python tests/ui_shots.py            # a full-page screenshot of every page -> ui-shots/
python tests/ui_shots.py --check    # what CI runs: exit 1 if a page has a problem
python tests/ui_shots.py --only riley:dashboard,avery --widths 390 --themes dark
```

Screenshots are taken in dark (the default) at 390 (phone), 768 (tablet), 861
(just above the 860 px breakpoint) and 1280 px (desktop), and in light at 390
and 1280, as `ui-shots/<theme>-<width>/<person>--<page>.png`. `--check` opens
every page at 390, 768 and 1280 px in dark and light and fails on a page wider
than the screen, an error in the browser console, a failed request, or a
serious accessibility problem found by axe; `ui-shots/report.json` lists what
it found, with a screenshot of each page that failed. Use `--out` for another
folder (for example one for before and one for after a change).

### Development environment variables

Example:

```bash
export WEBMANAGER_DATA_DIR="$PWD/instance"
export WEBMANAGER_HOST=127.0.0.1
export WEBMANAGER_PORT=5000
export WEBMANAGER_SITE_PORT_MIN=8100
export WEBMANAGER_SITE_PORT_MAX=8999
export WEBMANAGER_SITE_GATEWAY_PORT=8090
export WEBMANAGER_SITE_BASE_DOMAIN=webmanager.localhost
export WEBMANAGER_SITE_PUBLIC_SCHEME=http
export WEBMANAGER_NGINX_BINARY=nginx
export WEBMANAGER_GOOGLE_CLIENT_ID="CLIENT_ID.apps.googleusercontent.com"
export WEBMANAGER_GOOGLE_CLIENT_SECRET="CLIENT_SECRET"
export WEBMANAGER_GOOGLE_REDIRECT_URI="http://localhost:5000/auth/google/callback"
export WEBMANAGER_DEBUG=1
python run.py
```

Do not enable debug mode on an Internet-facing server.

## Security checklist

Before exposing WebManager publicly:

1. Enable HTTPS for the dashboard.
2. Set `WEBMANAGER_SESSION_COOKIE_SECURE=1`.
3. List who may sign in in `WEBMANAGER_GOOGLE_ALLOWED_EMAILS` (or `_DOMAINS`).
4. Restrict dashboard access by firewall or VPN when possible.
5. Do not expose internal ports `5000` or `8090`; expose `8100-8999` only if
   you deploy sites without a deployment domain.
6. Use read-only SSH deploy keys for private repositories.
7. Keep Debian, Nginx, Python packages, and WebManager updated.
8. Back up `/var/lib/webmanager`.
9. Store backups away from the server.
10. Review Google OAuth consent-screen and test-user settings before production use.
11. Leave app hosting off unless you need it. If you turn it on, grant **Host
    apps** only to trusted people, and consider a dedicated VM and a LAN
    firewall rule (see [APP_HOSTING.md](docs/APP_HOSTING.md#2-security-model-read-this-first)).

The Nginx editor enforces each site's hostname, internal ports, document root,
and symlink protection. Only an allow list of static-site directives can be
saved (`location`, `try_files`, `return`, `rewrite`, `error_page`, `add_header`,
`expires`, `gzip*`, `types`, `autoindex*` and similar); proxy, include, SSI,
write, module and anything else is refused. Configs saved before the allow list
keep running under the older deny-list check until they are next edited. It
also rejects parent-directory (`..`) paths, and any variable that
carries raw client input (for example `$arg_*`, `$http_*`, `$cookie_*`, or
`$request_uri`). Only normalised variables such as `$uri`, `$host`, `$scheme`,
and regex captures are allowed, so a site config cannot be used to read files
such as the WebManager secret key or database. Users can still publish files from repositories they
control, so account access should remain limited to trusted people.
