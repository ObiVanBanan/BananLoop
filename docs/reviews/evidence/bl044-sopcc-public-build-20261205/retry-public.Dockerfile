ARG SOURCE_DATE_EPOCH=1700000000
FROM public.ecr.aws/docker/library/python:3.13-slim-bookworm@sha256:01f42367a0a94ad4bc17111776fd66e3500c1d87c15bbd6055b7371d39c124fb
ARG SOURCE_DATE_EPOCH
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONHASHSEED=0 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1

RUN set -eu; \
    printf '%s\n' \
      'deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://snapshot.debian.org/archive/debian/20260801T000000Z bookworm main' \
      'deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://snapshot.debian.org/archive/debian-security/20260801T000000Z bookworm-security main' \
      > /tmp/sopcc-sources.list; \
    apt-get -o Dir::Etc::sourcelist=/tmp/sopcc-sources.list -o Dir::Etc::sourceparts=/dev/null -o Acquire::Check-Valid-Until=false update; \
    apt-get -o Dir::Etc::sourcelist=/tmp/sopcc-sources.list -o Dir::Etc::sourceparts=/dev/null -o Acquire::Check-Valid-Until=false install -y --no-install-recommends tmux=3.3a-3 asciinema=2.2.0-1 git=1:2.39.5-0+deb12u3; \
    rm -f /tmp/sopcc-sources.list; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/* /var/log/apt/* /var/log/dpkg.log*; \
    rm -f /var/cache/ldconfig/aux-cache; \
    find /var/lib/apt /var/lib/dpkg /var/log -type f -exec touch -d "@$SOURCE_DATE_EPOCH" {} +; \
    find /var/lib/apt /var/lib/dpkg /var/log -depth -type d -exec touch -d "@$SOURCE_DATE_EPOCH" {} +

ENTRYPOINT []
RUN useradd --create-home --uid 1001 agent; \
    touch -d "@$SOURCE_DATE_EPOCH" /etc/passwd /etc/group /etc/shadow /etc/gshadow; \
    find /home/agent -exec touch -d "@$SOURCE_DATE_EPOCH" {} +

COPY ./requirements.txt /tmp/requirements.txt
RUN --mount=type=bind,source=wheelhouse,target=/wheelhouse,ro \
    /usr/local/bin/python3 -m pip install --no-index --find-links=/wheelhouse --no-cache-dir --no-compile --require-hashes -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

WORKDIR /app
COPY ./app /app
RUN mkdir -p /app/solution \
    && chown -R agent:agent /app \
    && chown -R root:root /app/harness \
    && find /app -type f -exec touch -d "@$SOURCE_DATE_EPOCH" {} + \
    && find /app -depth -type d -exec touch -d "@$SOURCE_DATE_EPOCH" {} +
ENV HF_HUB_OFFLINE=1
ENV TRANSFORMERS_OFFLINE=1
RUN git config --system user.email "agent@localhost" \
    && git config --system user.name "autoresearch agent" \
    && touch -d "@$SOURCE_DATE_EPOCH" /etc/gitconfig
USER agent
