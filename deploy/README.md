# LocalOrchestra Proxmox LXC Deployment

## 1. Proxmox LXC Prerequisites
- Debian 12 LXC container (`4 vCPUs`, `6–8+ GB RAM`) with **nesting** enabled (`features: nesting=1,keyctl=1`) so Docker runs inside the LXC for the local fallback Worker Node.
- Install `docker`, `git`, `gh` (authenticated via `gh auth login`), `curl`, and `uv`.
- Add the LXC user (`orchestrator`) to the `docker` group and set up passwordless SSH keys to any external Linux Worker Nodes.

## 2. Build the Universal Runner Image
Run on the Proxmox LXC and on each external Worker Node:
```bash
docker build -t localorchestra-runner:latest -f deploy/runner/Dockerfile .
```

### Headless `agy` (`agy-gemini`) Setup
`claude`, `codex`, and `opencode` are installed inside `deploy/runner/Dockerfile`. If you also use `agy-gemini`:
1. Bundle the Linux `agy` binary into `/home/runner/.local/bin/agy` (either via `--build-arg AGY_INSTALL_URL=...` or copying `~/.local/bin/agy` into a local layer).
2. On Linux desktops, `agy` stores OAuth tokens in the D-Bus keyring. Inside Docker/LXC (no D-Bus), `agy` falls back to file-based token storage under `/home/runner/.gemini`. Generate a dedicated file-based OAuth directory once:
   ```bash
   mkdir -p ~/.localorchestra-agy-gemini
   docker run --rm -it -v ~/.localorchestra-agy-gemini:/home/runner/.gemini localorchestra-runner:latest agy
   ```
   Then set `session_dir: ~/.localorchestra-agy-gemini` under the `agy-gemini` provider in `config.yaml`.

## 3. Install & Configure the Orchestrator
Clone the repository into `/opt/localorchestra` owned by `orchestrator` (a git clone is required for continuous upgrades):
```bash
sudo mkdir -p /opt/localorchestra /etc/localorchestra /var/lib/localorchestra/logs/runs
sudo chown -R orchestrator:orchestrator /opt/localorchestra /var/lib/localorchestra
sudo -u orchestrator git clone https://github.com/Gelmi/LocalOrchestra.git /opt/localorchestra
sudo -u orchestrator bash -lc 'cd /opt/localorchestra && uv sync --frozen --no-dev'
sudo cp /opt/localorchestra/deploy/lxc/config.example.yaml /etc/localorchestra/config.yaml
sudo cp /opt/localorchestra/deploy/lxc/projects.example.yaml /etc/localorchestra/projects.yaml
```
Place Provider API keys, OAuth tokens (e.g., `CLAUDE_CODE_OAUTH_TOKEN`), or an optional `AGY_INSTALL_URL` (forwarded automatically during Runner image rebuilds) in `/etc/localorchestra/env` (`chmod 600`, owned by `orchestrator:orchestrator`).

## 4. Enable systemd Service & Web Dashboard
```bash
sudo install -m 0644 /opt/localorchestra/deploy/lxc/localorchestra.service /etc/systemd/system/localorchestra.service
sudo systemctl daemon-reload
sudo systemctl enable --now localorchestra
```
Open `http://<lxc-ip>:8420` in your browser on the LAN or Tailscale to access the live Web Dashboard.

## 5. Continuous Upgrades via GitHub Actions Runner
> **Terminology note:** In LocalOrchestra, **Runner** refers to the ephemeral Docker container where a **Run** executes. The CI/CD deploy agent installed below is the **GitHub Actions Runner**.

Every push to `main` (or manual `workflow_dispatch`) runs CI checks on `ubuntu-latest` and, if they pass, triggers the `deploy` job on the Proxmox LXC **GitHub Actions Runner**. The job executes `/opt/localorchestra/deploy/lxc/upgrade.sh`, which:
1. Rebuilds `localorchestra-runner:latest` under a temporary tag **before** stopping the service if `deploy/runner/` changed (forwarding `AGY_INSTALL_URL` from `/etc/localorchestra/env` if set).
2. Sends `SIGTERM` via `systemctl stop localorchestra` so active **Runs** drain gracefully (up to `TimeoutStopSec=2100`, 35 minutes).
3. Fast-forwards `/opt/localorchestra` to `origin/main`, runs `uv sync --frozen --no-dev` when dependencies change, and updates the `systemd` unit when changed.
4. Starts the service and verifies `systemctl is-active` + `GET /health` for up to 30 seconds — rolling back automatically to the previous commit on failure.

### 5.1 Minimal `sudoers` Rule
Grant the `orchestrator` user passwordless `sudo` **strictly** for managing `localorchestra.service`:
```bash
sudo tee /etc/sudoers.d/localorchestra >/dev/null <<'EOF'
orchestrator ALL=(root) NOPASSWD: \
  /usr/bin/systemctl stop localorchestra, \
  /usr/bin/systemctl start localorchestra, \
  /usr/bin/systemctl restart localorchestra, \
  /usr/bin/systemctl is-active --quiet localorchestra, \
  /usr/bin/systemctl daemon-reload, \
  /usr/bin/install -m 0644 /opt/localorchestra/deploy/lxc/localorchestra.service /etc/systemd/system/localorchestra.service
EOF
sudo chmod 0440 /etc/sudoers.d/localorchestra
sudo visudo -cf /etc/sudoers.d/localorchestra
```

### 5.2 Install the GitHub Actions Runner Service
Generate a registration token in GitHub (`Settings -> Actions -> Runners -> New self-hosted runner -> Linux`), then install it under the `orchestrator` user with the `localorchestra-lxc` label:
```bash
sudo -u orchestrator mkdir -p /home/orchestrator/actions-runner
cd /home/orchestrator/actions-runner
# Download and extract the latest GitHub Actions Runner Linux x64 release from GitHub's setup page, then:
sudo -u orchestrator ./config.sh \
  --url https://github.com/Gelmi/LocalOrchestra \
  --token <REGISTRATION_TOKEN> \
  --labels localorchestra-lxc \
  --unattended
sudo ./svc.sh install orchestrator
sudo ./svc.sh start
```
The **GitHub Actions Runner** makes outbound HTTPS connections only (no inbound firewall ports required) and the `deploy` job never runs on `pull_request` events.
