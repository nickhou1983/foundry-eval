FROM python:3.12-slim-bookworm

ARG OTELCOL_VERSION=0.166.0

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update -qq \
    && apt-get install -y --no-install-recommends ca-certificates curl openssl \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    TMP_OTEL="$(mktemp -d)"; \
    ARCHIVE="otelcol-contrib_${OTELCOL_VERSION}_linux_amd64.tar.gz"; \
    BASE_URL="https://github.com/open-telemetry/opentelemetry-collector-releases/releases/download/v${OTELCOL_VERSION}"; \
    curl -fsSL "${BASE_URL}/${ARCHIVE}" -o "${TMP_OTEL}/${ARCHIVE}"; \
    EXPECTED_SHA="$(curl -fsSL "${BASE_URL}/${ARCHIVE}.sha256" | awk '{print $1}')"; \
    echo "${EXPECTED_SHA}  ${TMP_OTEL}/${ARCHIVE}" | sha256sum -c -; \
    tar -xzf "${TMP_OTEL}/${ARCHIVE}" -C "${TMP_OTEL}" otelcol-contrib; \
    install -d -m 0755 /opt/foundry-eval/bin; \
    install -m 0755 "${TMP_OTEL}/otelcol-contrib" /opt/foundry-eval/bin/otelcol-contrib; \
    rm -rf "${TMP_OTEL}"; \
    /opt/foundry-eval/bin/otelcol-contrib --version

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir \
        "azure-ai-projects>=2.0.0b4,<3" \
        "azure-identity>=1.19.0,<2" \
        "azure-monitor-query>=1.4.0,<2" \
        "azure-storage-blob>=12.20.0,<13" \
        "openai>=1.68.0,<3"

RUN useradd --system --uid 10001 --home-dir /var/lib/foundry-eval --shell /usr/sbin/nologin foundryeval \
    && install -d -o foundryeval -g foundryeval -m 0700 \
        /etc/foundry-eval \
        /var/lib/foundry-eval \
        /var/lib/foundry-eval/state \
        /var/lib/foundry-eval/collector-storage \
    && install -d -o root -g foundryeval -m 0755 /opt/foundry-eval/repo

COPY scripts /opt/foundry-eval/repo/scripts
COPY .github/agents /opt/foundry-eval/repo/.github/agents
COPY .github/hooks /opt/foundry-eval/repo/.github/hooks
COPY deployment/otel /opt/foundry-eval/repo/deployment/otel
COPY deployment/azure-aca/entrypoint.sh /opt/foundry-eval/entrypoint.sh

RUN chown -R root:foundryeval /opt/foundry-eval/repo \
    && chmod -R g+rX /opt/foundry-eval/repo \
    && chmod 0755 /opt/foundry-eval/entrypoint.sh

USER foundryeval
WORKDIR /opt/foundry-eval/repo
EXPOSE 4318

ENTRYPOINT ["/opt/foundry-eval/entrypoint.sh"]
