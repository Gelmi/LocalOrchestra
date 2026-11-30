# LocalOrchestra Proxmox LXC Deployment Guide

End-to-end guide to go from a fresh Proxmox VE host to a running **Orchestrator** with Web Dashboard, ephemeral Docker **Runners**, headless `agy` (`agy-gemini`), and automatic continuous upgrades on every push to `main`.

> **How it works (30-second overview):**
> - The **Orchestrator** runs as a `systemd` service inside a Debian 12 Proxmox LXC container, polling your **Projects** on GitHub for `ready-for-agent` tickets and serving the Web Dashboard on port `8420`.
> - Every **Run** (`implement`, `review`, `rework`) executes inside a disposable, non-root Docker **Runner** container (`localorchestra-runner:latest`) with zero GitHub credentials inside the container.
> - The LXC itself acts as a local fallback **Worker Node**, and you can optionally attach faster external Linux **Worker Nodes** over SSH.

---

## 1. Create the Proxmox LXC Container
Run these commands on the **Proxmox VE host shell** (adjust `CTID`, `STORAGE`, `BRIDGE`, and `TEMPLATE` to match your node):

```bash
CTID=210
HOSTNAME=localorchestra
STORAGE=local-lvm
BRIDGE=vmbr0

# 1. Download the Debian 12 LXC template
pveam update
TEMPLATE=$(pveam available --section system | awk '/debian-12-standard/ {print $2}' | tail -n1)
pveam download local "$TEMPLATE"

# 2. Create an unprivileged container with Docker nesting enabled
pct create "$CTID" "local:vztmpl/${TEMPLATE}" \
  --hostname "$HOSTNAME" \
  --cores 4 \
  --memory 8192 \
  --swap 2048 \
  --rootfs "${STORAGE}:32" \
  --net0 "name=eth0,bridge=${BRIDGE},ip=dhcp" \
  --unprivileged 1 \
  --features nesting=1,keyctl=1 \
  --onboot 1

# 3. Start and enter the container
pct start "$CTID"
pct enter "$CTID"
```

> **Tip:** Find the container's LAN IP inside the LXC with `hostname -I`. For remote access outside your LAN, you can also install Tailscale inside the LXC.

---

## 2. Install Prerequisites Inside the LXC
Run these commands **inside the LXC as `root`**:

### 2.1 Base packages, Docker, GitHub CLI (`gh`), and `uv`
```bash
apt-get update && apt-get install -y --no-install-recommends \
  ca-certificates curl git gnupg lsb-release openssh-client sudo

# Install Docker Engine
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
chmod a+r /etc/apt/keyrings/docker.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/debian $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  > /etc/apt/sources.list.d/docker.list

# Install GitHub CLI (gh)
curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
  -o /etc/apt/keyrings/githubcli-archive-keyring.gpg
chmod a+r /etc/apt/keyrings/githubcli-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
  > /etc/apt/sources.list.d/github-cli.list

apt-get update && apt-get install -y --no-install-recommends \
  docker-ce docker-ce-cli containerd.io docker-buildx-plugin gh

systemctl enable --now docker

# Install uv system-wide at /usr/local/bin/uv (matches localorchestra.service)
curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="/usr/local/bin" sh
```

### 2.2 Create the `orchestrator` User & Authenticate GitHub CLI
```bash
useradd --create-home --shell /bin/bash orchestrator
usermod -aG docker orchestrator

# Authenticate gh as `orchestrator` (used for polling issues, pushing branches, and opening PRs)
sudo -u orchestrator gh auth login
sudo -u orchestrator gh auth setup-git
```
Verify Docker works for `orchestrator`:
```bash
sudo -u orchestrator docker info >/dev/null && echo "Docker OK"
```

*(Optional)* If you plan to dispatch **Runs** to external Linux **Worker Nodes** over SSH:
```bash
sudo -u orchestrator ssh-keygen -t ed25519 -N "" -f /home/orchestrator/.ssh/id_ed25519
sudo -u orchestrator ssh-copy-id <user>@<workstation-ip>
```

---

## 3. Clone & Configure LocalOrchestra
Clone the repository into `/opt/localorchestra` owned by `orchestrator` (using `git clone` is required for continuous upgrades):

```bash
mkdir -p /opt/localorchestra /etc/localorchestra /var/lib/localorchestra/logs/runs
chown -R orchestrator:orchestrator /opt/localorchestra /var/lib/localorchestra

sudo -u orchestrator git clone https://github.com/Gelmi/LocalOrchestra.git /opt/localorchestra
sudo -u orchestrator bash -lc 'cd /opt/localorchestra && uv sync --frozen --no-dev'

cp /opt/localorchestra/deploy/lxc/config.example.yaml /etc/localorchestra/config.yaml
cp /opt/localorchestra/deploy/lxc/projects.example.yaml /etc/localorchestra/projects.yaml
touch /etc/localorchestra/env
chown -R orchestrator:orchestrator /etc/localorchestra
chmod 600 /etc/localorchestra/env
```

### Edit `/etc/localorchestra/config.yaml` and `/etc/localorchestra/projects.yaml`
1. In `/etc/localorchestra/config.yaml`:
   - If you are starting with **only the Proxmox LXC** (no external workstation yet), remove the `workstation` entry under `worker_nodes:` and keep `local-lxc`.
   - Under `providers:`, keep the Providers you intend to use (`claude`, `agy-gemini`, `codex`, `opencode`). Leave `session_dir` unset if you want the Web Dashboard to manage **Provider Auth** automatically (recommended), or set an explicit path if you pre-authenticate manually.
2. In `/etc/localorchestra/projects.yaml`:
   - List the GitHub repositories you want LocalOrchestra to poll (you can also add/edit/pause **Projects** directly from the Web Dashboard's `/projects` page after startup).
3. In `/etc/localorchestra/env` (`chmod 600`):
   - Add any static Provider API keys or OAuth tokens you want injected (for example `CLAUDE_CODE_OAUTH_TOKEN=...`), and optionally `AGY_INSTALL_URL=...` if you use headless `agy` (see Section 4).

---

## 4. Build the Universal Runner Image & Headless `agy` (`agy-gemini`)
`claude`, `codex`, and `opencode` are installed automatically inside `deploy/runner/Dockerfile`.

### 4.1 Build the Base Runner Image
Run as `orchestrator` on the Proxmox LXC (and on any external Worker Node):
```bash
sudo -u orchestrator docker build \
  -t localorchestra-runner:latest \
  -f /opt/localorchestra/deploy/runner/Dockerfile \
  /opt/localorchestra
```

### 4.2 Adding Headless `agy` (`agy-gemini`) to the Runner Image
Because `agy` is distributed as a standalone Linux binary, choose one of the two options below if you use the `agy-gemini` Provider:

#### Option A — Download URL (recommended for automatic continuous upgrades)
1. Add your `agy` Linux binary download URL to `/etc/localorchestra/env`:
   ```bash
   echo 'AGY_INSTALL_URL="https://<your-host-or-release>/agy"' | sudo tee -a /etc/localorchestra/env
   ```
2. Build the image with `--build-arg AGY_INSTALL_URL`:
   ```bash
   AGY_URL=$(grep -E '^AGY_INSTALL_URL=' /etc/localorchestra/env | tail -n1 | cut -d= -f2- | tr -d "\"'")
   sudo -u orchestrator docker build \
     --build-arg "AGY_INSTALL_URL=${AGY_URL}" \
     -t localorchestra-runner:latest \
     -f /opt/localorchestra/deploy/runner/Dockerfile \
     /opt/localorchestra
   ```
   Future automatic upgrades via `upgrade.sh` will automatically read `AGY_INSTALL_URL` from `/etc/localorchestra/env` whenever `deploy/runner/` changes.

#### Option B — Copy an existing Linux `agy` binary from your workstation
If you already have `agy` installed on a Linux machine (usually at `~/.local/bin/agy`):
1. Copy the binary to the LXC:
   ```bash
   # Run on your Linux workstation:
   scp ~/.local/bin/agy root@<lxc-ip>:/tmp/agy
   ```
2. Layer `/tmp/agy` into `localorchestra-runner:latest` inside the LXC:
   ```bash
   # Run inside the LXC:
   mkdir -p /tmp/agy-layer
   mv /tmp/agy /tmp/agy-layer/agy
   chmod +x /tmp/agy-layer/agy
   cat <<'EOF' > /tmp/agy-layer/Dockerfile
   FROM localorchestra-runner:latest
   COPY --chown=runner:runner agy /home/runner/.local/bin/agy
   EOF
   sudo -u orchestrator docker build -t localorchestra-runner:latest /tmp/agy-layer
   rm -rf /tmp/agy-layer
   ```

Verify `agy` is available inside the Runner image:
```bash
sudo -u orchestrator docker run --rm localorchestra-runner:latest agy --version
```

### 4.3 Authenticate Providers (including Headless `agy`)
- **Recommended (via Web Dashboard):** After starting the service in Section 5, open `http://<lxc-ip>:8420`, click **Connect** on any Provider (`claude`, `agy-gemini`, `codex`, `opencode`), and complete the OAuth login in the embedded terminal modal. LocalOrchestra forwards the OAuth callback automatically and syncs **Provider Auth** across all online **Worker Nodes**.
- **Manual CLI fallback for headless `agy`:** Inside Docker/LXC (no D-Bus keyring), `agy` falls back to file-based OAuth storage under `/home/runner/.gemini`. You can bootstrap it manually with:
  ```bash
  sudo -u orchestrator mkdir -p /home/orchestrator/.localorchestra-agy-gemini
  sudo -u orchestrator docker run --rm -it \
    -v /home/orchestrator/.localorchestra-agy-gemini:/home/runner/.gemini \
    localorchestra-runner:latest agy
  ```
  Then set `session_dir: /home/orchestrator/.localorchestra-agy-gemini` under `agy-gemini` in `/etc/localorchestra/config.yaml`.

---

## 5. Enable the `systemd` Service & Verify
Install and start `localorchestra.service` (as `root` inside the LXC):

```bash
install -m 0644 /opt/localorchestra/deploy/lxc/localorchestra.service /etc/systemd/system/localorchestra.service
systemctl daemon-reload
systemctl enable --now localorchestra
```

Verify the **Orchestrator** and Web Dashboard are healthy:
```bash
systemctl status localorchestra --no-pager
curl -fsS http://127.0.0.1:8420/health
```
Expected output: `{"status":"ok"}`.

Open `http://<lxc-ip>:8420` in your browser to:
1. Connect your AI **Providers** (Section 4.3).
2. Add or verify your GitHub **Projects** under `/projects`.
3. Label any GitHub issue with `ready-for-agent` to watch the first **Run** execute.

---

## 6. Continuous Upgrades via GitHub Actions Runner
> **Terminology note:** In LocalOrchestra, **Runner** refers to the ephemeral Docker container where a **Run** executes. The CI/CD deploy agent installed below is the **GitHub Actions Runner**.

Once configured, every push to `main` (or manual `workflow_dispatch`) runs CI checks (`ruff`, `mypy`, `pytest`) on GitHub's `ubuntu-latest` and, if they pass, triggers the `deploy` job on your Proxmox LXC **GitHub Actions Runner**. The job runs `/opt/localorchestra/deploy/lxc/upgrade.sh`, which:
1. Rebuilds `localorchestra-runner:latest` under a temporary tag **before** stopping the service if `deploy/runner/` changed (forwarding `AGY_INSTALL_URL` from `/etc/localorchestra/env` if set).
2. Sends `SIGTERM` via `systemctl stop localorchestra` so active **Runs** drain gracefully (up to `TimeoutStopSec=2100`, 35 minutes).
3. Fast-forwards `/opt/localorchestra` to `origin/main`, runs `uv sync --frozen --no-dev` when dependencies change, and updates the `systemd` unit when changed.
4. Starts the service and verifies `systemctl is-active` + `GET /health` for up to 30 seconds — rolling back automatically to the previous commit on failure.

### 6.1 Configure Minimal `sudoers` Permissions
Grant `orchestrator` passwordless `sudo` **strictly** for managing `localorchestra.service`:
```bash
cat <<'EOF' > /etc/sudoers.d/localorchestra
orchestrator ALL=(root) NOPASSWD: \
  /usr/bin/systemctl stop localorchestra, \
  /usr/bin/systemctl start localorchestra, \
  /usr/bin/systemctl restart localorchestra, \
  /usr/bin/systemctl is-active --quiet localorchestra, \
  /usr/bin/systemctl daemon-reload, \
  /usr/bin/install -m 0644 /opt/localorchestra/deploy/lxc/localorchestra.service /etc/systemd/system/localorchestra.service
EOF
chmod 0440 /etc/sudoers.d/localorchestra
visudo -cf /etc/sudoers.d/localorchestra
```

### 6.2 Install & Register the GitHub Actions Runner Service
1. In GitHub, open **Repository → Settings → Actions → Runners → New self-hosted runner → Linux (x64)** and copy the registration token.
2. Run inside the LXC (replacing `<REGISTRATION_TOKEN>`):
```bash
RUNNER_DIR=/home/orchestrator/actions-runner
mkdir -p "$RUNNER_DIR"
chown orchestrator:orchestrator "$RUNNER_DIR"

# Download the latest Linux x64 GitHub Actions Runner release
RUNNER_VERSION=$(curl -fsSL https://api.github.com/repos/actions/runner/releases/latest \
  | grep -oE '"tag_name":\s*"v[^"]+"' | head -n1 | sed -E 's/.*"v([^"]+)".*/\1/')
sudo -u orchestrator bash -lc "
  cd '$RUNNER_DIR' &&
  curl -fsSLO 'https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-x64-${RUNNER_VERSION}.tar.gz' &&
  tar xzf 'actions-runner-linux-x64-${RUNNER_VERSION}.tar.gz' &&
  rm -f 'actions-runner-linux-x64-${RUNNER_VERSION}.tar.gz'
"

# Register with the `localorchestra-lxc` label expected by .github/workflows/ci.yml
sudo -u orchestrator bash -lc "
  cd '$RUNNER_DIR' &&
  ./config.sh \
    --url https://github.com/Gelmi/LocalOrchestra \
    --token <REGISTRATION_TOKEN> \
    --labels localorchestra-lxc \
    --unattended
"

# Install and start as a systemd service running as `orchestrator`
cd "$RUNNER_DIR"
./svc.sh install orchestrator
./svc.sh start
./svc.sh status
```
The **GitHub Actions Runner** makes outbound HTTPS connections only (no inbound firewall ports required) and the `deploy` job never executes on `pull_request` events.

---

## 7. Useful Operations & Troubleshooting
```bash
# Follow live Orchestrator logs
journalctl -u localorchestra -f

# Manually test the upgrade script (safe no-op if already on origin/main)
sudo -u orchestrator /opt/localorchestra/deploy/lxc/upgrade.sh

# Check the GitHub Actions Runner service status
/home/orchestrator/actions-runner/svc.sh status
```
