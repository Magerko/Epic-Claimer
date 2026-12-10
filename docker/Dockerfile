# syntax=docker/dockerfile:1
FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /uvx /bin/

# Camoufox ships its own Firefox build and fonts, so only shared libraries are
# needed here; libatomic1 is for the Node.js driver bundled with Playwright.
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        tini xvfb xauth libatomic1 \
        libgtk-3-0 libdbus-glib-1-2 libasound2 libx11-xcb1 libxtst6 && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_NO_SYNC=1

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project

COPY pyproject.toml uv.lock LICENSE camoufox-browser.txt ./
COPY app ./app

# The tested browser build from camoufox-browser.txt; the logs the command
# writes are dropped so the image carries no runtime data.
RUN uv run app/deploy.py --fetch-browser && rm -rf app/volumes

ENTRYPOINT ["/usr/bin/tini", "-g", "--"]
CMD ["xvfb-run", "--auto-servernum", "--server-args=-screen 0 1920x1080x24", "uv", "run", "app/deploy.py"]
