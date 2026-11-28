# LocalOrchestra Proxmox LXC Deployment

## 1. Proxmox LXC Prerequisites
- Debian 12 LXC container (`4 vCPUs`, `6–8+ GB RAM`) with **nesting** enabled (`features: nesting=1,keyctl=1`) so Docker runs inside the LXC for the local fallback Worker Node.
- Install `docker`, `git`, `gh` (authenticated via `gh auth login`), and `uv`.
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
```bash
sudo mkdir -p /opt/localorchestra /etc/localorchestra /var/lib/localorchestra/logs/runs
sudo cp -r . /opt/localorchestra
cd /opt/localorchestra && uv sync --frozen --no-dev
sudo cp deploy/lxc/config.example.yaml /etc/localorchestra/config.yaml
sudo cp deploy/lxc/projects.example.yaml /etc/localorchestra/projects.yaml
```
Place Provider API keys or OAuth tokens (e.g., `CLAUDE_CODE_OAUTH_TOKEN`) in `/etc/localorchestra/env` (`chmod 600`).

## 4. Enable systemd Service & Web Dashboard
```bash
sudo cp deploy/lxc/localorchestra.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now localorchestra
```
Open `http://<lxc-ip>:8420` in your browser on the LAN or Tailscale to access the live Web Dashboard.
