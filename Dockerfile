FROM node:22-bookworm-slim

ARG CODEX_VERSION=0.160.1

ENV DEBIAN_FRONTEND=noninteractive \
    PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=3000 \
    HOME=/home/overnight

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        build-essential \
        ca-certificates \
        curl \
        gh \
        git \
        jq \
        openssh-client \
        python3 \
        python3-pip \
        python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && npm install --global "@openai/codex@${CODEX_VERSION}" \
    && python3 -m venv /opt/venv

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY . .

RUN useradd --create-home --uid 10001 --shell /bin/bash overnight \
    && mkdir -p /home/overnight/.codex \
    && rm -rf /app/logs /app/state /app/workspace \
    && mkdir -p /runtime/logs /runtime/state /runtime/workspace \
    && ln -s /runtime/logs /app/logs \
    && ln -s /runtime/state /app/state \
    && ln -s /runtime/workspace /app/workspace \
    && chown -R overnight:overnight /app /runtime /home/overnight \
    && chmod +x run.sh schedule.sh scripts/run-loop.sh scripts/container-entrypoint.sh .codex/hooks/kill-switch.sh

COPY --chown=overnight:overnight deploy/aws/codex-config.toml /home/overnight/.codex/config.toml

USER overnight

EXPOSE 3000

ENTRYPOINT ["/app/scripts/container-entrypoint.sh"]
CMD ["python", "-m", "harness.app"]
