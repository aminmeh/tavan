# fund_monitor — web UI + schedulers in one container.
# Base image can come from a registry mirror (e.g. a Nexus docker proxy):
#   PYTHON_IMAGE=192.168.40.140:8082/python:3.12-slim in .env
ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}

# Optional private package index (Nexus PyPI proxy). Build-time only: not kept in the image env.
ARG PIP_INDEX_URL=
ARG PIP_TRUSTED_HOST=
# A proxy fetching a big wheel (pandas, numpy) from the internet for the first time can be
# slow: wait long and retry often instead of failing after pip's default 15 s.
ARG PIP_TIMEOUT=300
ARG PIP_RETRIES=10

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Tehran

WORKDIR /app

# Packages come from the bundled wheelhouse (wheels/, built for Linux x86_64 +
# Python 3.12) with NO network access. Only when wheels/requirements.txt is absent
# does pip fall back to PIP_INDEX_URL (e.g. Nexus) or PyPI.
COPY wheels /wheels

# 1) Third-party dependencies (own layer: rebuilt only when wheels/ changes).
RUN --mount=type=cache,target=/root/.cache/pip set -e; \
    if [ -f /wheels/requirements.txt ]; then \
      echo "installing from bundled wheels (offline)"; \
      pip install --no-index --find-links=/wheels -r /wheels/requirements.txt; \
    else \
      export PIP_DEFAULT_TIMEOUT="$PIP_TIMEOUT" PIP_RETRIES="$PIP_RETRIES"; \
      if [ -n "$PIP_INDEX_URL" ]; then \
        echo "pip index: $PIP_INDEX_URL"; \
        export PIP_INDEX_URL="$PIP_INDEX_URL"; \
        if [ -n "$PIP_TRUSTED_HOST" ]; then export PIP_TRUSTED_HOST="$PIP_TRUSTED_HOST"; fi; \
      fi; \
      pip install "numpy>=1.26" "pandas>=2.0,<3"; \
    fi

# 2) The package itself (its dependencies are already installed above).
COPY pyproject.toml README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/pip set -e; \
    if [ -f /wheels/requirements.txt ]; then \
      pip install --no-index --find-links=/wheels ".[web,indicators]"; \
    else \
      export PIP_DEFAULT_TIMEOUT="$PIP_TIMEOUT" PIP_RETRIES="$PIP_RETRIES"; \
      if [ -n "$PIP_INDEX_URL" ]; then \
        export PIP_INDEX_URL="$PIP_INDEX_URL"; \
        if [ -n "$PIP_TRUSTED_HOST" ]; then export PIP_TRUSTED_HOST="$PIP_TRUSTED_HOST"; fi; \
      fi; \
      pip install ".[web,indicators]"; \
    fi

COPY config.yaml ./config.yaml
COPY skills ./skills
COPY scripts ./scripts
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh && chmod +x /usr/local/bin/entrypoint.sh \
    && mkdir -p /app/data /app/logs

EXPOSE 8000

HEALTHCHECK --interval=20s --timeout=5s --start-period=20s --retries=5 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status == 200 else 1)"

ENTRYPOINT ["entrypoint.sh"]
CMD ["python", "-m", "fund_monitor", "web"]
