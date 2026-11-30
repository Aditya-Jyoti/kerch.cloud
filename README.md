# kerch.cloud

Self-hosted infrastructure across three machines on one Tailscale tailnet, managed with
[Arcane](https://getarcane.app). This repo is the source of truth: every stack is a Compose
file that Arcane pulls from Git and deploys, and `bootstrap.sh` turns a fresh Debian 13 box
into a hardened node ready for Arcane.

```
            Internet                         Your devices (praxis, phone)
               │                                        │
     ┌─────────▼──────────┐                             │
     │ crowclub   (edge)  │  public 80/443              │
     │ Hostinger, Mumbai  │                             │
     └─────────┬──────────┘                             │
               │            Tailscale tailnet           │
               │       (edge reaches home on :443 only) │
     ┌─────────▼────────────────────┐   ┌───────────────▼────────┐
     │ slat   (primary)             │   │ blackveil  (stateless) │
     │ Arcane manager, Traefik,     │   │ rebuildable apps,      │
     │ all stateful data            │   │ monitor dashboard      │
     └─────┬──────────────────────┬─┘   └────────────────────────┘
           │                      │
   OneDrive (restic)       USB HDD (later)
```

## Nodes

| Node | Role | Hardware | What runs there |
| :--- | :--- | :--- | :--- |
| `crowclub` | `edge` | Hostinger VPS | Public entry: Traefik, Uptime Kuma, ntfy. Planned: CrowdSec, Pocket ID, public vlog and Bacchat API routes. |
| `slat` | `primary` | Laptop | Arcane manager, home Traefik, everything with state: Vaultwarden, Radicale, Kavita. Planned: see [Planned stacks](#planned-stacks). |
| `blackveil` | `stateless` | Old PC + monitor | Memos and Paperless (for now, see below), the tty1 dashboard. Planned: see [Planned stacks](#planned-stacks). |

## Repository layout

```
.
├── bootstrap.sh                 # turns a fresh Debian 13 box into a node (run on the node)
├── bootstrap/
│   ├── arcane-manager.compose.yaml   # Arcane manager, started by bootstrap on the primary node
│   ├── arcane-agent.compose.yaml     # Arcane agent, started by bootstrap on the other nodes
│   ├── nodestat-agent.py             # per-node stats service for the dashboard
│   ├── omrin-backup.sh               # nightly restic backup (primary node)
│   └── dashboard/                    # tty1 kiosk TUI: nodedash.py, dashboard.sh, foot.ini
├── stacks/<node>/<stack>/       # one Compose project per folder, synced by Arcane
│   ├── compose.yaml
│   └── .env.example             # variables to set on the project in Arcane (if any)
└── arcane/<node>.json           # Git sync definitions to import into Arcane, per node
```

A stack belongs to exactly one node; its folder says which. Arcane copies the whole folder
("Sync Files"), so a stack can ship config files next to its `compose.yaml` and mount them
with relative paths (Traefik's `dynamic/` does this).

## Bootstrapping a node

`bootstrap.sh` does what the old Ansible `bootstrap` and `main` playbooks did, plus the
hardening and tailnet setup. It is idempotent, so re-running it is safe, and every step can
be run on its own with `--only`.

| Step | What it does |
| :--- | :--- |
| `base` | `apt full-upgrade`, base tools (git, curl, htop, btop, tmux, fish, jq, ncdu, mosh, smartmontools, ...), ctop |
| `user` | admin user with passwordless sudo and your SSH key (copied from root if not given), fish as login shell |
| `system` | hostname (kept across cloud-init reboots), timezone `Asia/Kolkata`, persistent journald with a size cap, LLMNR off, quiet MOTD. Edge: network sysctl hardening. Home: no sleep, lid ignored, Wi-Fi power saving off, quiet boot. |
| `tailscale` | installs Tailscale and joins the tailnet (login URL or `--ts-authkey`), edge tagged `tag:edge` |
| `ssh` | keys only, no root login, only the admin user, root account locked |
| `firewall` | UFW: deny incoming except `tailscale0`. Edge also opens 80, 443 and 41641/udp. Refuses to run until Tailscale is up, and asks first if your SSH session isn't over Tailscale. |
| `updates` | unattended security upgrades |
| `docker` | Docker Engine from Docker's apt repo, capped container logs, the shared `proxy` network, `/data/omrin`, `/opt/arcane/projects` |
| `arcane` | primary: Arcane manager. Others: Arcane agent (needs `--manager-url` and `--agent-token`). |
| `nodestat` | stats service on the Tailscale IP, port 9123, read by the dashboard |
| `backup` | primary only: restic + rclone, nightly timer to OneDrive with ntfy notifications |
| `dashboard` | with `--dashboard`: autologin on tty1 into cage + foot running the node dashboard |
| `check` | verifies the result and lists everything listening on a non-loopback address |

Copy the repo to the node and run it as root:

```sh
# from praxis
scp -r . root@<ip>:/root/omrin          # or git clone on the node
ssh root@<ip>
cd /root/omrin
```

**Primary (slat), first:**

```sh
sudo ./bootstrap.sh --role primary --hostname slat --ssh-key-file ~/.ssh/personal.pub
```

It prints the Arcane URL (`http://<tailscale-ip>:3552`) and the first admin password.

**Edge (crowclub)** and **stateless (blackveil)**, after Arcane is up. In Arcane go to
*Agents → Add Agent*, copy the token, then:

```sh
sudo ./bootstrap.sh --role edge --hostname crowclub \
  --manager-url https://arcane.omrin.in --agent-token arc_etkn_...

sudo ./bootstrap.sh --role stateless --hostname blackveil --dashboard \
  --manager-url https://arcane.omrin.in --agent-token arc_etkn_...
```

Agents reach the manager through the home Traefik on :443, because the edge may only reach
home on that port. Until slat's Traefik stack is deployed, use
`--manager-url http://<slat-tailscale-ip>:3552` for home nodes. Re-run with
`--only arcane` to change it later.

Re-run one part, for example after editing the dashboard:

```sh
sudo ./bootstrap.sh --role stateless --hostname blackveil --dashboard --only dashboard
```

## Arcane

1. **Add the repository**: *Git Syncs → Git Repositories → Add Repository*. Name it `kerch.cloud`
   (the import files refer to it by that name), URL of this repo, a read-only token or deploy
   key.
2. **Global variables**: *Projects → Variables*, scoped to all agents:

   | Variable | Value |
   | :--- | :--- |
   | `DOMAIN` | `omrin.in` |
   | `EMAIL` | Let's Encrypt contact address |
   | `DATA_PATH` | `/data/omrin` |

3. **Import the syncs**: *Git Syncs → Import .JSON*, pick the agent, and import
   `arcane/<node>.json` (the manager itself is the `slat` environment). The files sync branch
   `main` every 5 minutes, so merge this branch into `main` first, or edit `branch`.
4. **Per-stack secrets**: stacks with a `.env.example` need those values set on the project
   in Arcane (*Environment Variables* on the sync). Arcane writes them to the project's `.env`
   on the node; they never go into Git.

Changing a stack is then a commit to `main`: Arcane picks it up within 5 minutes and
redeploys it if it is running.

### Adding a stack

1. Create `stacks/<node>/<name>/compose.yaml`. Use `${DATA_PATH:?}/<name>/...` for state,
   join the external `proxy` network, and add Traefik labels for its hostname.
2. Don't publish ports. Traefik is the only thing with published ports; if something must
   publish, bind it to the Tailscale IP (`${TAILSCALE_IP:?}:8080:8080`), because
   Docker-published ports bypass UFW.
3. Add an entry to `arcane/<node>.json` (or create the sync in the UI) and put any secrets in
   `.env.example` with empty values.

## Network

- **Public services** run on, or are routed through, `crowclub`. Their DNS records point at
  the VPS's public IP. Traefik there gets certificates with the HTTP challenge.
- **Home services** are behind slat's Traefik, which listens only on slat's Tailscale IP.
  Their DNS records point at that Tailscale IP (`100.74.243.115`), so they only resolve to
  something reachable when you're on the tailnet. Certificates come from the DNS challenge
  (set `ACME_DNS_PROVIDER` and the provider's token on slat's `traefik` project).
- **Exposing a home service publicly**: add its hostname to
  `stacks/crowclub/traefik/dynamic/home.yaml`; the edge forwards it over the tailnet to slat:443.
- **blackveil's services** are routed by slat's Traefik through
  `stacks/slat/traefik/dynamic/blackveil.yaml`. Exception: Memos and Paperless still
  publish on `127.0.0.1` and are fronted by Tailscale Serve (`tailscale serve status` on
  blackveil), at `memos.tail44f27b.ts.net` and `paper.tail44f27b.ts.net`, exactly as before
  Arcane. Their data stays in `/var/data/services` on blackveil.

Suggested Tailscale policy (tags must exist under `tagOwners` before `bootstrap.sh` can
advertise them):

```jsonc
{
  "tagOwners": {
    "tag:edge": ["autogroup:admin"],
    "tag:home": ["autogroup:admin"]
  },
  "grants": [
    // your own devices reach everything
    { "src": ["autogroup:member"], "dst": ["*"], "ip": ["*"] },
    // the edge reaches home only on 443 (proxied apps and the Arcane manager)
    { "src": ["tag:edge"], "dst": ["tag:home"], "ip": ["tcp:443"] },
    // home nodes reach the edge's agent-side services, e.g. the dashboard stats
    { "src": ["tag:home"], "dst": ["tag:edge"], "ip": ["tcp:9123"] },
    { "src": ["tag:home"], "dst": ["tag:home"], "ip": ["*"] }
  ]
}
```

Bootstrap home nodes with `--ts-tags tag:home`.

## Backups

On the primary node, `omrin-backup.timer` runs `/usr/local/sbin/omrin-backup` nightly at
03:00. It backs up `/data/omrin`, `/opt/arcane` and Docker volumes with restic to OneDrive
(through rclone), keeps 7 daily, 4 weekly and 6 monthly snapshots, and reports to ntfy.

Settings are in `/etc/omrin/backup.env`. Two things are not created automatically:

- **OneDrive access**: run `rclone config` on a machine with a browser, create a remote
  named `onedrive`, copy the resulting `rclone.conf` to `/etc/omrin/rclone.conf`, then
  re-run `bootstrap.sh ... --only backup` to enable the timer.
- **The restic password** is generated at `/etc/omrin/restic-password`. Keep a copy in
  Vaultwarden: without it the backups can't be restored.

Restore:

```sh
sudo -i
set -a; . /etc/omrin/backup.env; set +a
restic snapshots
restic restore latest --target /restore --include /data/omrin/vaultwarden
```

## Dashboard

`blackveil`'s monitor shows one screen with every node (CPU, cores, RAM, disk, network,
battery, uptime, peak usage) and every container, grouped by Compose project. Nodes are
discovered from the tailnet (every tagged device running the stats service). Over SSH,
`tmux attach -t dash` shows the same screen.

## Planned stacks

Not in the repo yet; these are the targets from the architecture.

| Node | Group | Stacks |
| :--- | :--- | :--- |
| crowclub | Edge | CrowdSec, Pocket ID |
| crowclub | Public | Travel vlog and Bacchat API routes (apps run at home) |
| slat | Personal | Paperless, Memos (running on blackveil for now) |
| slat | Reading | Karakeep, Readeck, Miniflux |
| slat | Photos and media | Immich, Jellyfin, arr stack |
| slat | Projects | Bacchat API, Forgejo, n8n |
| slat | AI and observability | Ollama, Prometheus, Loki, Grafana |
| blackveil | Websites | Travel vlog, Umami |
| blackveil | Dashboards | Glance, Homepage |
| blackveil | Tools | Stirling-PDF, ConvertX |
| blackveil | Network | AdGuard, Speedtest |

Services from the Ansible era that are not part of this architecture (linkding, Syncthing +
Filebrowser, Beszel, Excalidash, Pingvin, Open WebUI, Actual Budget, Firefly, Crafty) were
dropped; they are in the history of the `v2` branch.
