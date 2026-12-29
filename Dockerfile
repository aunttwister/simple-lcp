# ── Runtime image ───────────────────────────────────────────────────────────
FROM python:3.11-slim

WORKDIR /app

# ── Which commit is this? ───────────────────────────────────────────────────
# Inert by default. `cut_prod.py` passes GIT_SHA=<target sha> to the build so a
# deployed image can answer "what am I?" without asking git — which it cannot
# do, because the image has no git executable. Without this, a cut can only
# identify its base by image id, and image ids are not comparable across hosts.
ARG GIT_SHA=""
LABEL org.opencontainers.image.revision=$GIT_SHA

# ── curl — required by Google's Antigravity CLI installer, which only runs
# when the operator switches the Gemini plugin on (src/api/tools/agy_cli.py).
# The binary itself is NOT baked in: it lands under /app/data/tools/bin.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# ── Dependencies (layer-cached: only reinstalls when pyproject.toml changes) ──
COPY pyproject.toml .
COPY src/__init__.py ./src/__init__.py
RUN pip install --no-cache-dir .

# ── Pre-download tiktoken BPE vocabulary so it never hits the CDN at runtime ──
ENV TIKTOKEN_CACHE_DIR=/app/data/tiktoken_cache
RUN mkdir -p /app/data/tiktoken_cache && \
    python3 -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"

# ── Optional memory backend (OFF by default — keeps base image lean) ────────
ARG WITH_MEMORY=0
RUN if [ "$WITH_MEMORY" = "1" ]; then \
        pip install --no-cache-dir fastembed "tokenizers==0.22.2" lancedb ; \
    fi

# ── Application code ──
COPY src/ ./src/
# Vendored from the private aunttwister/harness-messages repo at its release
# pin. Keeping it in the build context makes the image reproducible without
# GitHub auth; the standalone repo remains the source of truth.
COPY harness_messages/ ./harness_messages/
COPY config/ ./config/
# Public marketing landing page (served at /welcome — see handler._serve_landing).
COPY landing/ ./landing/
COPY alembic.ini .
COPY alembic/ ./alembic/
# Dev/ops helper scripts (judge_routing, probe_intent, seed_data, ...) so they
# can be run inside the container: docker compose exec lcp python3 scripts/...
COPY scripts/ ./scripts/

# Minified CSS is generated, never hand-edited: base.html links dashboard.min.css
# and theme.min.css, so a stale or missing min file would silently restyle the
# admin UI. Regenerating on every build makes the committed copies advisory.
RUN python3 scripts/minify_css.py \
    src/ui/templates/jinja/static/dashboard.css \
    src/ui/templates/jinja/static/theme.css
# Pre-compress the compressible assets (css, js, vendored libs) so a cold
# process serves the same gzipped bytes without paying gzip CPU on first hit;
# fonts are already compressed (woff2) and are skipped. ``-n`` keeps the output
# deterministic (no timestamp), ``-k`` keeps the original next to the sidecar.
RUN cd src/ui/templates/jinja/static \
    && for f in *.css js/*.js vendor/*.js; do gzip -9nkc "$f" > "$f.gz"; done

RUN mkdir -p /app/data

EXPOSE 8734

CMD ["sh", "-c", "cd /app && python3 -m alembic upgrade head && python3 -m src.main"]
