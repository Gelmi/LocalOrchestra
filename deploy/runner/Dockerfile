# Universal LocalOrchestra Runner image (ADR-0003 & ADR-0004)
# Runs strictly as non-root with common toolchains and zero GitHub credentials.
FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    gnupg \
    ripgrep \
    && mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
       | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main" \
       > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update && apt-get install -y --no-install-recommends nodejs \
    && npm install -g pnpm @anthropic-ai/claude-code @openai/codex opencode-ai \
    && pip install --no-cache-dir uv \
    && rm -rf /var/lib/apt/lists/*

# Optional: mount or copy the `agy` CLI binary into /home/runner/.local/bin/agy,
# or pass AGY_INSTALL_URL at image build time to install it into the image.
ARG AGY_INSTALL_URL=""
RUN useradd --create-home --uid 1000 --shell /bin/bash runner \
    && mkdir -p /workspace /run /home/runner/.local/bin /home/runner/.cache/uv \
       /home/runner/.local/share/pnpm/store /home/runner/.gemini \
       /home/runner/.codex /home/runner/.local/share/opencode \
    && if [ -n "$AGY_INSTALL_URL" ]; then \
         curl -fsSL "$AGY_INSTALL_URL" -o /home/runner/.local/bin/agy && chmod +x /home/runner/.local/bin/agy; \
       fi \
    && chown -R runner:runner /workspace /run /home/runner

ENV HOME=/home/runner \
    PATH="/home/runner/.local/bin:${PATH}"

USER runner
WORKDIR /workspace

CMD ["sh", "-lc", "echo 'LocalOrchestra runner ready'"]
