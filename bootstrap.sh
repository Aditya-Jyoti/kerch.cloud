#!/usr/bin/env bash
# kerch.cloud node bootstrap: takes a fresh Debian 13 box to a hardened Docker host
# on the tailnet, managed by Arcane. Safe to re-run; every step is idempotent.
#
# Run as root from a checkout of this repo on the node:
#   sudo ./bootstrap.sh --role <edge|primary|stateless> --hostname <name> [options]
#
# Roles (see README "Nodes"):
#   edge       public VPS (crowclub). Public 80/443, Arcane agent.
#   primary    home node with all stateful data (slat). Arcane manager, backups.
#   stateless  rebuildable home node (blackveil). Arcane agent, optional kiosk dashboard.
#
# Options:
#   --user NAME            admin user to create (default: aditya)
#   --ssh-key "KEY"        public key for the admin user (default: copy root's
#   --ssh-key-file PATH      authorized_keys, or keep the user's existing ones)
#   --ts-authkey KEY       Tailscale auth key (default: print a login URL and wait)
#   --ts-tags TAGS         Tailscale tags to advertise (default: tag:edge for edge)
#   --manager-url URL      Arcane manager URL for agents (e.g. https://docker.p.kerch.cloud)
#   --agent-token TOKEN    Arcane enrollment token for agents
#   --dashboard            stateless only: kiosk TUI dashboard on the local monitor
#   --gpu                  primary only: NVIDIA driver + Container Toolkit (reboot after)
#   --ntfy-topic TOPIC     ntfy.sh topic for doco-cd deploy notifications
#   --only STEPS           run only these comma-separated steps
#   --skip STEPS           skip these comma-separated steps
#   --yes                  don't ask before closing public SSH
#
# Steps, in order:
#   base user system tailscale ssh firewall updates docker gpu arcane doco
#   nodestat backup dashboard check
set -euo pipefail

REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ASSETS="$REPO_DIR/bootstrap"

ROLE="" HOSTNAME_NEW="" ADMIN=aditya SSH_KEY="" TS_AUTHKEY="" TS_TAGS=""
MANAGER_URL="" AGENT_TOKEN="" NTFY_TOPIC="" DASHBOARD=0 GPU=0 ONLY="" SKIP="" YES=0
TIMEZONE=Asia/Kolkata
DATA_PATH=/data/kerch
NODESTAT_PORT=9123

BASE_PACKAGES=(sudo ca-certificates curl wget gnupg openssl git jq unzip rsync tree htop btop
  tmux fish ncdu mosh smartmontools lm-sensors iw python3 ufw
  unattended-upgrades apt-listchanges)

# ------------------------------------------------------------------ helpers

log()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '\033[1;33m    ! %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31mxx %s\033[0m\n' "$*" >&2; exit 1; }

usage() { sed -n '2,30p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

want() { # run step $1?
  local s=",$1,"
  [ -n "$ONLY" ] && [[ ",$ONLY," != *"$s"* ]] && return 1
  [[ ",$SKIP," == *"$s"* ]] && return 1
  return 0
}

apt_install() { DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@" >/dev/null; }

write_if_changed() { # path mode < content ; returns 0 if file changed
  local path=$1 mode=$2 tmp
  tmp=$(mktemp)
  cat >"$tmp"
  if [ -f "$path" ] && cmp -s "$tmp" "$path"; then rm -f "$tmp"; return 1; fi
  install -D -m "$mode" "$tmp" "$path"
  rm -f "$tmp"
  return 0
}

ts_ip() { tailscale ip -4 2>/dev/null | head -1; }
ts_running() { tailscale status --json 2>/dev/null | jq -e '.BackendState == "Running"' >/dev/null 2>&1; }

# ------------------------------------------------------------------ args

while [ $# -gt 0 ]; do
  case $1 in
    --role) ROLE=$2; shift 2 ;;
    --hostname) HOSTNAME_NEW=$2; shift 2 ;;
    --user) ADMIN=$2; shift 2 ;;
    --ssh-key) SSH_KEY=$2; shift 2 ;;
    --ssh-key-file) SSH_KEY=$(cat "$2"); shift 2 ;;
    --ts-authkey) TS_AUTHKEY=$2; shift 2 ;;
    --ts-tags) TS_TAGS=$2; shift 2 ;;
    --manager-url) MANAGER_URL=$2; shift 2 ;;
    --agent-token) AGENT_TOKEN=$2; shift 2 ;;
    --dashboard) DASHBOARD=1; shift ;;
    --gpu) GPU=1; shift ;;
    --ntfy-topic) NTFY_TOPIC=$2; shift 2 ;;
    --only) ONLY=$2; shift 2 ;;
    --skip) SKIP=$2; shift 2 ;;
    --yes|-y) YES=1; shift ;;
    -h|--help) usage 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "run as root (sudo ./bootstrap.sh ...)"
case $ROLE in edge|primary|stateless) ;; *) die "--role must be edge, primary or stateless" ;; esac
[ -n "$HOSTNAME_NEW" ] || die "--hostname is required"
. /etc/os-release
[ "${ID:-}" = debian ] || warn "written for Debian; this is ${PRETTY_NAME:-unknown}"
[ "$ROLE" = edge ] && [ -z "$TS_TAGS" ] && TS_TAGS=tag:edge
ADMIN_HOME=/home/$ADMIN

# ------------------------------------------------------------------ steps

step_base() {
  log "base: apt upgrade and packages"
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get -o Dpkg::Options::=--force-confold full-upgrade -y -qq >/dev/null
  apt_install "${BASE_PACKAGES[@]}"
  grep -qx /usr/bin/fish /etc/shells || echo /usr/bin/fish >>/etc/shells

  # ctop
  if [ ! -x /usr/local/bin/ctop ]; then
    local tag
    tag=$(curl -fsSL https://api.github.com/repos/bcicen/ctop/releases/latest | jq -r .tag_name)
    curl -fsSL -o /usr/local/bin/ctop \
      "https://github.com/bcicen/ctop/releases/download/$tag/ctop-${tag#v}-linux-$(dpkg --print-architecture)" \
      && chmod 755 /usr/local/bin/ctop || warn "ctop download failed, skipping"
  fi
  info "installed: ${BASE_PACKAGES[*]} ctop"
}

step_user() {
  log "user: $ADMIN with passwordless sudo and SSH key"
  if ! id "$ADMIN" >/dev/null 2>&1; then
    adduser --disabled-password --comment "" "$ADMIN" >/dev/null
    info "created $ADMIN (no password: key login only, sudo without password)"
  fi
  usermod -aG sudo "$ADMIN"
  write_if_changed "/etc/sudoers.d/$ADMIN" 0440 <<<"$ADMIN ALL=(ALL) NOPASSWD:ALL" || true
  visudo -cq || die "sudoers check failed"

  install -d -m 700 -o "$ADMIN" -g "$ADMIN" "$ADMIN_HOME/.ssh"
  local ak="$ADMIN_HOME/.ssh/authorized_keys"
  touch "$ak"
  if [ -n "$SSH_KEY" ]; then
    grep -qxF "$SSH_KEY" "$ak" || echo "$SSH_KEY" >>"$ak"
  elif [ ! -s "$ak" ] && [ -s /root/.ssh/authorized_keys ]; then
    cp /root/.ssh/authorized_keys "$ak"
    info "copied root's authorized_keys"
  fi
  chown "$ADMIN:$ADMIN" "$ak"; chmod 600 "$ak"
  [ -s "$ak" ] || die "$ADMIN has no SSH key; pass --ssh-key or --ssh-key-file"
  info "$(grep -c . "$ak") key(s) authorized"

  # fish as login shell, except on the kiosk node whose tty1 autologin runs bash
  if [ "$DASHBOARD" -eq 0 ]; then chsh -s /usr/bin/fish "$ADMIN"; fi
}

step_system() {
  log "system: hostname, time, logs, console, motd"
  hostnamectl set-hostname "$HOSTNAME_NEW"
  if grep -q '^127\.0\.1\.1' /etc/hosts; then
    sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t$HOSTNAME_NEW/" /etc/hosts
  else
    printf '127.0.1.1\t%s\n' "$HOSTNAME_NEW" >>/etc/hosts
  fi
  # cloud images (Hostinger etc.) reset the hostname on boot otherwise
  [ -d /etc/cloud/cloud.cfg.d ] && echo "preserve_hostname: true" >/etc/cloud/cloud.cfg.d/99-preserve-hostname.cfg
  timedatectl set-timezone "$TIMEZONE"
  timedatectl set-ntp true 2>/dev/null || true

  local journal_max=500M
  [ "$ROLE" = edge ] && journal_max=300M
  if printf '[Journal]\nStorage=persistent\nSystemMaxUse=%s\n' "$journal_max" \
      | write_if_changed /etc/systemd/journald.conf.d/10-size.conf 0644; then
    systemctl restart systemd-journald
  fi

  # Containers publish ports on the Tailscale IP. At boot Docker can start before
  # tailscaled has that IP, and the bind fails ("cannot assign requested address"),
  # leaving those containers stopped. Allow binding to an address not yet up.
  echo 'net.ipv4.ip_nonlocal_bind = 1' | write_if_changed /etc/sysctl.d/30-nonlocal-bind.conf 0644 || true

  # no LLMNR listener on any interface
  if printf '[Resolve]\nLLMNR=no\n' | write_if_changed /etc/systemd/resolved.conf.d/10-no-llmnr.conf 0644; then
    systemctl try-restart systemd-resolved || true
  fi

  if [ "$ROLE" = edge ]; then
    write_if_changed /etc/sysctl.d/20-hardening.conf 0644 <<'EOF' || true
net.ipv4.tcp_syncookies = 1
net.ipv4.conf.all.rp_filter = 1
net.ipv4.conf.all.accept_redirects = 0
net.ipv6.conf.all.accept_redirects = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv4.icmp_echo_ignore_broadcasts = 1
EOF
  else
    # home nodes are laptops/desktops used as servers
    echo 'kernel.printk = 3 4 1 3' | write_if_changed /etc/sysctl.d/10-quiet-console.conf 0644 || true
    systemctl mask -q sleep.target suspend.target hibernate.target hybrid-sleep.target
    sed -i 's/^#\?HandleLidSwitch=.*/HandleLidSwitch=ignore/; s/^#\?HandleLidSwitchExternalPower=.*/HandleLidSwitchExternalPower=ignore/; s/^#\?HandleLidSwitchDocked=.*/HandleLidSwitchDocked=ignore/' /etc/systemd/logind.conf
    for k in HandleLidSwitch HandleLidSwitchExternalPower HandleLidSwitchDocked; do
      grep -q "^$k=" /etc/systemd/logind.conf || echo "$k=ignore" >>/etc/systemd/logind.conf
    done
    systemctl try-restart systemd-logind || true
    if [ -f /etc/default/grub ] && ! grep -q '^GRUB_TIMEOUT=0$' /etc/default/grub; then
      sed -i 's/^GRUB_TIMEOUT=.*/GRUB_TIMEOUT=0/' /etc/default/grub && update-grub >/dev/null 2>&1 || true
    fi
    # Wi-Fi: power saving off and autoconnect on for every saved network
    if command -v nmcli >/dev/null; then
      nmcli -t -f NAME,TYPE connection show | awk -F: '$2=="802-11-wireless"{print $1}' | while read -r ssid; do
        nmcli connection modify "$ssid" 802-11-wireless.powersave 2 connection.autoconnect yes
        info "wifi '$ssid': powersave off, autoconnect on"
      done
      for dev in $(iw dev 2>/dev/null | awk '/Interface/{print $2}'); do iw dev "$dev" set power_save off 2>/dev/null || true; done
    fi
  fi
  sysctl --system >/dev/null

  # quiet logins
  [ -d /etc/update-motd.d ] && chmod -x /etc/update-motd.d/* 2>/dev/null || true
  : >/etc/motd
  info "hostname $HOSTNAME_NEW, timezone $TIMEZONE, journal $journal_max"
}

step_tailscale() {
  log "tailscale"
  command -v tailscale >/dev/null || curl -fsSL https://tailscale.com/install.sh | sh
  systemctl enable --now tailscaled >/dev/null
  if ts_running; then
    tailscale set --hostname="$HOSTNAME_NEW"
    info "already up as $(ts_ip)"
    return
  fi
  local args=(--hostname="$HOSTNAME_NEW")
  [ -n "$TS_TAGS" ] && args+=(--advertise-tags="$TS_TAGS")
  [ -n "$TS_AUTHKEY" ] && args+=(--authkey="$TS_AUTHKEY")
  info "joining the tailnet (open the login URL below if one is printed)"
  [ -n "$TS_TAGS" ] && info "tags $TS_TAGS must be listed under tagOwners in your Tailscale policy"
  tailscale up "${args[@]}"
  ts_running || die "tailscale is not running"
  info "up as $(ts_ip). In the admin console: disable key expiry for $HOSTNAME_NEW."
}

step_ssh() {
  log "ssh: keys only, no root, only $ADMIN"
  [ -s "$ADMIN_HOME/.ssh/authorized_keys" ] || die "$ADMIN has no authorized_keys; run the user step first"
  write_if_changed /etc/ssh/sshd_config.d/10-hardening.conf 0644 <<EOF || true
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
AllowUsers $ADMIN
X11Forwarding no
MaxAuthTries 3
EOF
  sshd -t || die "sshd config test failed"
  systemctl reload ssh
  passwd -l root >/dev/null
  info "sshd reloaded, root locked"
}

step_firewall() {
  log "firewall: deny incoming except the tailnet$([ "$ROLE" = edge ] && echo ', 80, 443')"
  ts_running || die "tailscale must be up before the firewall closes public SSH"
  # Warn if this session would be cut off.
  local client=${SSH_CONNECTION%% *}
  if [ -n "${SSH_CONNECTION:-}" ] && [[ $client != 100.* ]] && [ "$YES" -eq 0 ]; then
    warn "you are connected from $client, not over Tailscale; this session's SSH will stop working."
    warn "test 'ssh $ADMIN@$HOSTNAME_NEW' over Tailscale from another terminal first."
    read -r -p "    continue? [y/N] " ans
    [[ $ans == [yY]* ]] || die "stopped before enabling the firewall"
  fi
  ufw --force reset >/dev/null
  ufw default deny incoming >/dev/null
  ufw default allow outgoing >/dev/null
  ufw allow in on tailscale0 >/dev/null
  if [ "$ROLE" = edge ]; then
    ufw allow 80/tcp >/dev/null
    ufw allow 443/tcp >/dev/null
    ufw allow 41641/udp >/dev/null   # Tailscale direct connections
  fi
  ufw --force enable >/dev/null
  ufw status | sed 's/^/    /'
  [ "$ROLE" = edge ] && info "mirror this in the VPS provider's firewall: inbound 80, 443, 41641/udp only"
  info "Docker-published ports bypass UFW: publish only Traefik, bind the rest to the Tailscale IP"
}

step_updates() {
  log "automatic security updates"
  echo "unattended-upgrades unattended-upgrades/enable_auto_updates boolean true" | debconf-set-selections
  DEBIAN_FRONTEND=noninteractive dpkg-reconfigure -f noninteractive -plow unattended-upgrades
  info "$(tr '\n' ' ' </etc/apt/apt.conf.d/20auto-upgrades)"
}

step_docker() {
  log "docker"
  if ! command -v docker >/dev/null; then
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $VERSION_CODENAME stable" \
      >/etc/apt/sources.list.d/docker.list
    apt-get update -qq
    apt_install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  fi
  if echo '{ "log-driver": "local", "log-opts": { "max-size": "20m", "max-file": "3" } }' \
      | write_if_changed /etc/docker/daemon.json 0644; then
    systemctl restart docker
  fi
  systemctl enable --now docker >/dev/null
  usermod -aG docker "$ADMIN"
  # nodestat may predate Docker (its step only joins the group if it exists).
  if id nodestat >/dev/null 2>&1; then usermod -aG docker nodestat; fi
  docker network inspect proxy >/dev/null 2>&1 || docker network create proxy >/dev/null
  install -d -m 755 -o "$ADMIN" -g "$ADMIN" "$DATA_PATH"
  # Arcane (manager and agent) runs as 1000:1000 and stages Git syncs here.
  install -d -m 755 /opt/arcane/projects
  chown -R 1000:1000 /opt/arcane/projects
  info "docker $(docker version -f '{{.Server.Version}}'), network 'proxy', data at $DATA_PATH"
}

step_gpu() {
  [ "$GPU" -eq 1 ] && [ "$ROLE" = primary ] || return 0
  log "gpu: NVIDIA driver and Container Toolkit"
  # Debian's driver is in contrib/non-free (non-free-firmware is on by default).
  write_if_changed /etc/apt/sources.list.d/debian-nonfree.sources 0644 <<EOF || true
Types: deb
URIs: http://deb.debian.org/debian
Suites: $VERSION_CODENAME $VERSION_CODENAME-updates
Components: contrib non-free
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
EOF
  local key=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
  command -v gpg >/dev/null || apt_install gnupg
  [ -s "$key" ] || curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | gpg --dearmor -o "$key"
  curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
    | sed "s#deb https://#deb [signed-by=$key] https://#" \
    | write_if_changed /etc/apt/sources.list.d/nvidia-container-toolkit.list 0644 || true
  apt-get update -qq
  apt_install linux-headers-amd64 nvidia-driver firmware-misc-nonfree nvidia-container-toolkit
  nvidia-ctk runtime configure --runtime=docker >/dev/null
  systemctl restart docker
  # nodestat-agent reads nvidia-smi for the dashboard; its sandbox hides /dev otherwise.
  if printf '[Service]\nPrivateDevices=no\n' | write_if_changed /etc/systemd/system/nodestat-agent.service.d/gpu.conf 0644; then
    systemctl daemon-reload
    systemctl try-restart nodestat-agent || true
  fi
  if nvidia-smi >/dev/null 2>&1; then info "driver loaded"; else warn "reboot $HOSTNAME_NEW to load the driver, then run nvidia-smi"; fi
}

step_arcane() {
  local ip; ip=$(ts_ip)
  [ -n "$ip" ] || die "no Tailscale IP; run the tailscale step first"
  install -d -m 755 /opt/arcane
  if [ "$ROLE" = primary ]; then
    log "arcane manager"
    install -m 644 "$ASSETS/arcane-manager.compose.yaml" /opt/arcane/compose.yaml
    local key domain
    key=$(sed -n 's/^ARCANE_ENCRYPTION_KEY=//p' /opt/arcane/.env 2>/dev/null || true)
    [ -n "$key" ] || key=$(openssl rand -hex 32)
    domain=$(sed -n 's/^DOMAIN=//p' /opt/arcane/.env 2>/dev/null || true)
    printf 'TAILSCALE_IP=%s\nDOMAIN=%s\nARCANE_ENCRYPTION_KEY=%s\n' "$ip" "${domain:-kerch.cloud}" "$key" \
      | write_if_changed /opt/arcane/.env 0600 || true
    docker compose -f /opt/arcane/compose.yaml --project-directory /opt/arcane up -d --pull always
    info "Arcane: http://$ip:3552 (later https://docker.p.${domain:-kerch.cloud})"
    # The image is distroless (no shell for docker exec), so read the volume.
    local pw=/var/lib/docker/volumes/arcane_arcane-data/_data/initial-admin-password
    timeout 30 sh -c "until [ -f $pw ]; do sleep 1; done" || true
    if [ -f "$pw" ]; then
      info "first login: user 'arcane', password: $(cat "$pw")"
    fi
    info "keep /opt/arcane/.env safe: its encryption key protects Arcane's stored secrets"
  else
    log "arcane agent"
    if [ -f /opt/arcane/.env ] && [ -z "$MANAGER_URL$AGENT_TOKEN" ]; then
      info "already configured, keeping /opt/arcane/.env"
    else
      [ -n "$MANAGER_URL" ] && [ -n "$AGENT_TOKEN" ] || {
        warn "skipping: pass --manager-url and --agent-token (Arcane: Agents -> Add Agent), then re-run with --only arcane"
        return
      }
      printf 'ARCANE_MANAGER_API_URL=%s\nARCANE_AGENT_TOKEN=%s\n' "$MANAGER_URL" "$AGENT_TOKEN" \
        | write_if_changed /opt/arcane/.env 0600 || true
    fi
    install -m 644 "$ASSETS/arcane-agent.compose.yaml" /opt/arcane/compose.yaml
    docker compose -f /opt/arcane/compose.yaml --project-directory /opt/arcane up -d --pull always
    info "agent started; it should show up as online under Agents in Arcane"
  fi
}

step_doco() {
  log "doco-cd agent (deploys nodes/$HOSTNAME_NEW/ from git)"
  local ip; ip=$(ts_ip)
  [ -n "$ip" ] || die "no Tailscale IP; run the tailscale step first"
  apt_install age
  install -d -m 700 /opt/doco-cd
  install -d -m 755 /opt/doco-cd/data
  # The node's own age key decrypts its stacks' .env files. It never leaves
  # the node: add the public key to .sops.yaml and re-encrypt (sops updatekeys).
  if [ ! -f /opt/doco-cd/age.key ]; then
    (umask 077; age-keygen -o /opt/doco-cd/age.key 2>/dev/null)
    warn "new age key; add it to .sops.yaml for nodes/$HOSTNAME_NEW: $(age-keygen -y /opt/doco-cd/age.key)"
  fi
  local apikey topic
  apikey=$(sed -n 's/^DOCO_API_KEY=//p' /opt/doco-cd/.env 2>/dev/null || true)
  [ -n "$apikey" ] || apikey=$(openssl rand -hex 24)
  topic=${NTFY_TOPIC:-$(sed -n 's/^NTFY_TOPIC=//p' /opt/doco-cd/.env 2>/dev/null || true)}
  [ -n "$topic" ] || { warn "skipping: pass --ntfy-topic, then re-run with --only doco"; return; }
  printf 'NODE=%s\nTAILSCALE_IP=%s\nDOCO_API_KEY=%s\nNTFY_TOPIC=%s\n' "$HOSTNAME_NEW" "$ip" "$apikey" "$topic" \
    | write_if_changed /opt/doco-cd/.env 0600 || true
  install -m 644 "$ASSETS/doco-cd/compose.yaml" /opt/doco-cd/compose.yaml
  docker compose -f /opt/doco-cd/compose.yaml --project-directory /opt/doco-cd up -d --pull always
  info "API (read): http://$ip:8770, key in /opt/doco-cd/.env"
}

step_nodestat() {
  log "nodestat agent (stats for the dashboard, on the Tailscale IP only)"
  local ip; ip=$(ts_ip)
  [ -n "$ip" ] || die "no Tailscale IP; run the tailscale step first"
  install -m 755 "$ASSETS/nodestat-agent.py" /usr/local/bin/nodestat-agent
  id nodestat >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin nodestat
  getent group docker >/dev/null && usermod -aG docker nodestat
  printf 'NODESTAT_BIND=%s\nNODESTAT_PORT=%s\n' "$ip" "$NODESTAT_PORT" | write_if_changed /etc/default/nodestat 0644 || true
  write_if_changed /etc/systemd/system/nodestat-agent.service 0644 <<'EOF' || true
[Unit]
Description=nodestat agent (system + container stats over Tailscale)
After=network-online.target tailscaled.service docker.service
Wants=network-online.target

[Service]
EnvironmentFile=/etc/default/nodestat
ExecStart=/usr/bin/python3 /usr/local/bin/nodestat-agent
User=nodestat
Restart=always
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
MemoryMax=64M
CPUQuota=10%

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable nodestat-agent >/dev/null 2>&1
  systemctl restart nodestat-agent
  info "listening on $ip:$NODESTAT_PORT"
}

step_backup() {
  [ "$ROLE" = primary ] || return 0
  log "backup: nightly restic to OneDrive"
  apt_install restic
  command -v rclone >/dev/null || curl -fsSL https://rclone.org/install.sh | bash >/dev/null
  install -d -m 700 /etc/kerch
  install -m 750 "$ASSETS/kerch-backup.sh" /usr/local/sbin/kerch-backup
  if [ ! -s /etc/kerch/restic-password ]; then
    openssl rand -base64 32 >/etc/kerch/restic-password
    chmod 600 /etc/kerch/restic-password
    warn "generated /etc/kerch/restic-password. Store a copy in Vaultwarden: without it the backups cannot be restored."
  fi
  [ -f /etc/kerch/backup.env ] || write_if_changed /etc/kerch/backup.env 0600 <<EOF || true
# Settings for /usr/local/sbin/kerch-backup (written once by bootstrap.sh; edit freely)
RESTIC_REPOSITORY=rclone:onedrive:kerch-backups/restic-$HOSTNAME_NEW
RESTIC_PASSWORD_FILE=/etc/kerch/restic-password
RCLONE_CONFIG=/etc/kerch/rclone.conf
# Space-separated. Compose stacks are in git; this is the data they create.
BACKUP_PATHS="$DATA_PATH /opt/arcane /var/lib/docker/volumes"
BACKUP_EXCLUDES="*.tmp */cache/* */pgdata/*"
KEEP_DAILY=7
KEEP_WEEKLY=4
KEEP_MONTHLY=6
# ntfy topic URL for start/success/failure notifications (empty = off)
NTFY_URL=
EOF
  write_if_changed /etc/systemd/system/kerch-backup.service 0644 <<'EOF' || true
[Unit]
Description=kerch.cloud restic backup to OneDrive
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/kerch-backup
Nice=10
IOSchedulingClass=idle
EOF
  write_if_changed /etc/systemd/system/kerch-backup.timer 0644 <<'EOF' || true
[Unit]
Description=Nightly kerch.cloud backup

[Timer]
OnCalendar=*-*-* 03:00
Persistent=true
RandomizedDelaySec=600

[Install]
WantedBy=timers.target
EOF
  systemctl daemon-reload
  if [ -s /etc/kerch/rclone.conf ]; then
    systemctl enable --now kerch-backup.timer >/dev/null 2>&1
    info "timer enabled: $(systemctl show -p NextElapseUSecRealtime --value kerch-backup.timer 2>/dev/null)"
  else
    warn "timer not enabled yet: no OneDrive remote. On a machine with a browser run"
    warn "  rclone config   (new remote named 'onedrive', type onedrive)"
    warn "copy the resulting rclone.conf to /etc/kerch/rclone.conf here, then re-run with --only backup"
  fi
}

step_dashboard() {
  [ "$DASHBOARD" -eq 1 ] || return 0
  [ "$ROLE" = stateless ] || warn "the kiosk dashboard is meant for the stateless node"
  log "kiosk dashboard on tty1 (cage + foot + nodedash)"
  apt_install cage foot fontconfig python3-rich
  local fontdir="$ADMIN_HOME/.local/share/fonts/FiraCode"
  if ! fc-list | grep "FiraCode Nerd Font Mono" >/dev/null; then
    local tmp; tmp=$(mktemp -d)
    curl -fsSL -o "$tmp/FiraCode.zip" https://github.com/ryanoasis/nerd-fonts/releases/latest/download/FiraCode.zip
    install -d -o "$ADMIN" -g "$ADMIN" "$fontdir"
    unzip -qo "$tmp/FiraCode.zip" 'FiraCodeNerdFontMono-*.ttf' -d "$fontdir"
    chown -R "$ADMIN:$ADMIN" "$ADMIN_HOME/.local"
    rm -rf "$tmp"
    sudo -u "$ADMIN" fc-cache -f >/dev/null
  fi
  install -d -o "$ADMIN" -g "$ADMIN" "$ADMIN_HOME/bin" "$ADMIN_HOME/.config" "$ADMIN_HOME/.config/foot"
  install -m 644 -o "$ADMIN" -g "$ADMIN" "$ASSETS/dashboard/nodedash.py" "$ADMIN_HOME/bin/nodedash.py"
  install -m 755 -o "$ADMIN" -g "$ADMIN" "$ASSETS/dashboard/dashboard.sh" "$ADMIN_HOME/bin/dashboard.sh"
  install -m 644 -o "$ADMIN" -g "$ADMIN" "$ASSETS/dashboard/foot.ini" "$ADMIN_HOME/.config/foot/foot.ini"

  # autologin on tty1, then .profile starts cage -> foot -> dashboard.sh
  write_if_changed /etc/systemd/system/getty@tty1.service.d/override.conf 0644 <<EOF || true
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin $ADMIN --noclear %I \$TERM
EOF
  chsh -s /bin/bash "$ADMIN"
  local line='[ "$(tty)" = /dev/tty1 ] && [ -z "$WAYLAND_DISPLAY" ] && { cage -s -- foot -e ~/bin/dashboard.sh || ~/bin/dashboard.sh; }'
  touch "$ADMIN_HOME/.profile"
  grep -qF 'cage -s -- foot -e ~/bin/dashboard.sh' "$ADMIN_HOME/.profile" || {
    printf '\nexport LANG=C.UTF-8 LC_ALL=C.UTF-8\n%s\n' "$line" >>"$ADMIN_HOME/.profile"
  }
  chown "$ADMIN:$ADMIN" "$ADMIN_HOME/.profile"
  systemctl daemon-reload
  info "restart the display with: sudo systemctl restart getty@tty1"
}

step_check() {
  log "check"
  local ok=1
  chk() { if eval "$2" >/dev/null 2>&1; then info "ok    $1"; else warn "FAIL  $1"; ok=0; fi; }
  chk "sudo works for $ADMIN"            "sudo -u $ADMIN sudo -n true"
  chk "sshd: no root, no passwords"      "sshd -T | grep -x 'permitrootlogin no' && sshd -T | grep -x 'passwordauthentication no'"
  chk "root account locked"              "passwd -S root | grep ' L '"
  chk "tailscale running"                "ts_running"
  chk "ufw active"                       "ufw status | grep 'Status: active'"
  chk "unattended-upgrades on"           "grep -q 'Unattended-Upgrade \"1\"' /etc/apt/apt.conf.d/20auto-upgrades"
  chk "docker running"                   "docker info"
  chk "doco-cd running"                  "docker ps --format '{{.Names}}' | grep -x doco-cd"
  chk "nodestat agent active"            "systemctl is-active nodestat-agent"
  if [ "$ROLE" = primary ]; then chk "arcane manager running" "docker ps --format '{{.Names}}' | grep -x arcane"; fi
  if [ "$ROLE" != primary ] && [ -f /opt/arcane/.env ]; then chk "arcane agent running" "docker ps --format '{{.Names}}' | grep -x arcane-agent"; fi
  if [ "$GPU" -eq 1 ]; then chk "nvidia-smi works" "nvidia-smi"; fi
  info "listening on non-loopback addresses:"
  ss -tulpnH | awk '$5 !~ /^(127\.|\[::1\])/ {print "      " $1, $5, $7}' | sed 's/users:((//; s/,pid=[0-9]*,fd=[0-9]*//g; s/))//'
  [ "$ok" -eq 1 ] && log "done: $HOSTNAME_NEW is set up as $ROLE" || { warn "some checks failed"; return 1; }
}

# ------------------------------------------------------------------ main

log "bootstrapping $HOSTNAME_NEW as $ROLE"
for step in base user system tailscale ssh firewall updates docker gpu arcane doco nodestat backup dashboard check; do
  if want "$step"; then "step_$step"; fi
done
