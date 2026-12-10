FROM ghcr.io/astral-sh/uv:0.12.10@sha256:2bb3ebca0a796a155094a27773d290c4b074572e6107f171d88d086682fd2500 AS uv

FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.13 \
    UV_PROJECT_ENVIRONMENT=/opt/omnissiah
WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src/omnissiah /opt/omnissiah/lib/python3.13/site-packages/omnissiah
RUN /opt/omnissiah/bin/python -m compileall -q /opt/omnissiah/lib/python3.13/site-packages/omnissiah

FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG BUBBLEWRAP_VERSION=0.12.0-1~deb13u1
ARG SUDO_VERSION=1.9.16p2-3+deb13u5
RUN apt-get update \
    && apt-get install --yes --no-install-recommends \
        "bubblewrap=${BUBBLEWRAP_VERSION}" "sudo=${SUDO_VERSION}" \
    && rm -rf /var/lib/apt/lists/* \
    && bwrap --version \
    && sudo --version
RUN groupadd --system --gid 10001 omnissiah \
    && useradd --system --uid 10001 --gid 10001 --create-home --home-dir /home/omnissiah omnissiah \
    && chmod 0700 /home/omnissiah \
    && groupadd --system --gid 10002 omnissiah-check \
    && useradd --system --uid 10002 --gid 10002 --groups omnissiah --no-create-home \
        --home-dir /nonexistent --shell /usr/sbin/nologin omnissiah-check \
    && printf '%s\n' \
        'Defaults:omnissiah !use_pty, !secure_path, !lecture, !syslog' \
        'Defaults>omnissiah-check umask=0007, umask_override' \
        'omnissiah ALL=(omnissiah-check) NOPASSWD:SETENV: ALL' \
        > /etc/sudoers.d/omnissiah-check \
    && chmod 0440 /etc/sudoers.d/omnissiah-check \
    && visudo --check --strict
COPY --from=build /opt/omnissiah /opt/omnissiah
ENV PATH=/opt/omnissiah/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 10001:10001
WORKDIR /home/omnissiah
ENTRYPOINT ["python", "-c", "import sys; from omnissiah.cli import main; sys.argv[0] = 'omnissiah'; main()"]
