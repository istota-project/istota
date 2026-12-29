# --- Frontend build stage ---
# SvelteKit static build for the web UI. The output (web/build) is copied into
# the runtime image so the web service can mount it without `npm install` at
# container start.
# Every base is pinned by digest (the one-deployment-shape spec, Stage 6):
# each VM builds this image from a signed tag, so the tag has to name the
# bytes it builds from as far as a Dockerfile can. Debian packages still
# resolve at build time. tests/test_docker_base_images.py requires the pins.

# What the `tools` stage below is built on: this file's own `system` stage, or a
# released image, for the Mac app's local layer.
ARG TOOLS_BASE=system

FROM node:24-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS web-builder

WORKDIR /app/web

# Copy lock first for cache-friendly dependency install.
COPY web/package.json web/package-lock.json ./
RUN npm ci

COPY web/ ./
RUN npm run build

# --- System packages ---
FROM python:3.12-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS system

ENV PYTHONUNBUFFERED=1
ENV LANG=C.UTF-8

# APT_MIRROR is host.env's, passed by istota-stack: a Debian mirror in place
# of deb.debian.org, whose CDN stalls some connections. The cache mounts keep
# downloaded packages between builds; zz-build-cache moves them out of the
# directory the base image's docker-clean empties, and is gone again before
# the layer is written. tests/test_apt_mirror.py holds the three Dockerfiles
# that run apt to this.
# `apt-get upgrade` first: the base is pinned, and Debian's fixes since it was
# built come from here.
ARG APT_MIRROR=

# System deps (including weasyprint/tesseract requirements for all extras)
RUN --mount=type=cache,id=istota-apt-archives,target=/var/cache/apt-build,sharing=locked \
    --mount=type=cache,id=istota-apt-lists,target=/var/lib/apt/lists,sharing=locked \
    if [ -n "$APT_MIRROR" ]; then sed -i -E "s#^(URIs: )https?://deb\.debian\.org/debian\$#\1${APT_MIRROR}#" /etc/apt/sources.list.d/debian.sources; fi \
    && mkdir -p /var/cache/apt-build/partial \
    && echo 'Dir::Cache::Archives "/var/cache/apt-build";' > /etc/apt/apt.conf.d/zz-build-cache \
    && apt-get update && apt-get upgrade -y \
    # Every Tesseract language Debian has: a user picks theirs in Settings, and
    # the image is not built again for one. `osd` finds a page's script; the
    # script-* packages and `all`, which pulls them in, are left out.
    && tesseract_packs="$(apt-cache pkgnames tesseract-ocr- | grep -Ev '^tesseract-ocr-(all|script-.*)$')" \
    && apt-get install -y --no-install-recommends \
    curl git sqlite3 \
    # Bubblewrap sandbox (per-invocation filesystem isolation)
    bubblewrap \
    # WeasyPrint (accounting/invoicing)
    libpango-1.0-0 libpangocairo-1.0-0 libgdk-pixbuf-2.0-0 libffi-dev libcairo2 \
    # Tesseract OCR (transcribe skill)
    tesseract-ocr ${tesseract_packs} \
    # pdftotext / pdftoppm (health module: text-native PDF extraction and
    # page rasterising for OCR)
    poppler-utils \
    && rm -f /etc/apt/apt.conf.d/zz-build-cache

# --- Node and Claude Code, each only when asked for ---
# A stage of its own so `istota-stack local-layers` can add either to a released
# image, which carries neither, with these same steps and hashes
# (`--target tools --build-arg TOOLS_BASE=istota:<tag>`).
FROM ${TOOLS_BASE} AS tools

# Node.js, for tasks that run `npm` or `npx` in this container: nothing in the
# image needs it. Off unless INSTALL_NODE=1, which `istota-stack` passes for
# host.env's INSTALL_NODE, or for a developer skill with no devbox to run in.
# From NodeSource's apt repository for one major line. The signing key is
# checked against a pinned SHA-256 before apt trusts it, rather than running
# NodeSource's setup script (ISSUE-1217). The line is
# pinned and the version is not, so a rebuild picks up the line's security
# releases. The apt preference keeps trixie's own older nodejs from winning,
# and the version check fails the build if it did anyway. Same line and key as
# docker/devbox/Dockerfile; tests/test_docker_node.py holds the two equal.
# 24 rather than 26: 24 is supported to April 2028 and is the line the devbox
# was already on. The checksum is of the armored file, which NodeSource has
# re-signed before without changing the key; when it moves, take the new file
# only if `gpg --show-keys` on it shows fingerprint
# 6F71F525282841EEDAF851B42F59B5F99B1BE0B4, and bump both Dockerfiles.
ARG INSTALL_NODE=0
ARG APT_MIRROR=
ARG NODE_MAJOR=24
ARG NODESOURCE_GPG_SHA256=b42e0321dabdc24e892115da705cf061167eac12a317f23d329862d0aa0a271d
RUN --mount=type=cache,id=istota-apt-archives,target=/var/cache/apt-build,sharing=locked \
    --mount=type=cache,id=istota-apt-lists,target=/var/lib/apt/lists,sharing=locked \
    case "${INSTALL_NODE}" in 1) ;; 0|"") exit 0 ;; *) echo "INSTALL_NODE is '${INSTALL_NODE}', not 0 or 1" >&2; exit 1 ;; esac; \
    if [ -n "$APT_MIRROR" ]; then sed -i -E "s#^(URIs: )https?://deb\.debian\.org/debian\$#\1${APT_MIRROR}#" /etc/apt/sources.list.d/debian.sources; fi \
    && mkdir -p /var/cache/apt-build/partial \
    && echo 'Dir::Cache::Archives "/var/cache/apt-build";' > /etc/apt/apt.conf.d/zz-build-cache \
    && install -d -m 0755 /etc/apt/keyrings \
    && curl -fsSL -o /etc/apt/keyrings/nodesource.asc https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
    && echo "${NODESOURCE_GPG_SHA256}  /etc/apt/keyrings/nodesource.asc" | sha256sum -c - \
    && printf 'Types: deb\nURIs: https://deb.nodesource.com/node_%s.x\nSuites: nodistro\nComponents: main\nSigned-By: /etc/apt/keyrings/nodesource.asc\n' "${NODE_MAJOR}" > /etc/apt/sources.list.d/nodesource.sources \
    && printf 'Package: nodejs\nPin: origin deb.nodesource.com\nPin-Priority: 600\n' > /etc/apt/preferences.d/nodesource \
    && apt-get update && apt-get install -y --no-install-recommends nodejs \
    && node --version | grep "^v${NODE_MAJOR}\." >/dev/null \
    && rm -f /etc/apt/apt.conf.d/zz-build-cache
ENV ISTOTA_NODE_INSTALLED=${INSTALL_NODE:-0}

# Claude Code, for the claude_code brain only, at a pinned
# version. Proprietary, so the operator's own build fetches it and no artifact
# this project distributes contains it. `istota-stack` passes
# INSTALL_CLAUDE_CODE=0 when config.toml does not name it, and
# CLAUDE_CODE_VERSION from host.env; the defaults here are what every other
# build (the test tiers, a checkout's `docker compose build`) gets. The
# autoupdater is off so the pinned version stays the one that runs, and doctor
# compares the running `claude --version` with ISTOTA_CLAUDE_CODE_VERSION.
# The version and its two hashes move together: `python3
# docker/istota/install-claude-code.py pins X.Y.Z` prints the three lines, and
# tests/test_install_claude_code.py requires the hashes to be this version's.
# After the Node step, since a version from before 2.1.113 is installed by npm.
ARG INSTALL_CLAUDE_CODE=1
ARG CLAUDE_CODE_VERSION=2.1.354
ARG CLAUDE_CODE_PIN_AMD64="2.1.354 sha512-+e00FMo3DM/JLED7xUdhsT7DGKgzGuCuFQ4TsRxb0OqI2YJUKj2t6T4xUln5WAm3LEb9EMXOGCgA2hiUfhMDzQ=="
ARG CLAUDE_CODE_PIN_ARM64="2.1.354 sha512-7NuhmtpsLy/A4SAg7MU1StPMSjnu20Ax1tB3Y22a1rinZR9bh2xl58eqotU8hltbcrQfrhvHkeUa0tfPl0TL4A=="
RUN --mount=type=bind,source=docker/istota/install-claude-code.py,target=/run/install-claude-code.py \
    if [ "${INSTALL_CLAUDE_CODE}" = "1" ]; then python3 -I /run/install-claude-code.py; fi
ENV DISABLE_AUTOUPDATER=1
ENV ISTOTA_CLAUDE_CODE_VERSION=${CLAUDE_CODE_VERSION}
ENV ISTOTA_CLAUDE_CODE_INSTALLED=${INSTALL_CLAUDE_CODE}

# --- Runtime stage ---
FROM tools

# uv
COPY --from=ghcr.io/astral-sh/uv:0.12.5@sha256:e85be844203885286c60ffad8a858d48afb6c5a5c237ca0e67f12e74b8f174b1 /uv /usr/local/bin/uv

# Forge CLIs (developer skill). The skill's forge verbs — MR/PR creation,
# review, ci/run status, repo view — exec a real `gh`, `glab` or `tea` through
# src/istota/sandbox/forge_cli.py, which the daemon writes per task. Without the
# binaries every one of them exits 6 at exec, while git clone/branch/push keep
# working, so the skill looks configured and dies at the point it would publish.
#
# Not from apt: this is trixie, whose gh is 2.46 and glab 1.53 — roughly 50 and
# 60 releases behind the 2.98 and 1.114 these verbs have actually been
# exercised against. It was bookworm until ISSUE-440, where the gap was wider
# still (gh 2.23, and no glab packaged at all); the base moved, the reason for
# vendoring did not.
# Same versions as docker/devbox/Dockerfile; nothing can share a literal across
# two Docker builds, so tests/test_docker_forge_clis.py holds the two equal
# instead. Bump them together.
#
# This builds on arm64 as well as amd64, so the asset is chosen per
# architecture and each has its own pinned checksum. The devbox image does the
# same, in the same way, and a test holds the two in step — it used to be
# amd64-only because of a hardcoded Go tarball, until ISSUE-280. The arch comes
# from dpkg rather than BuildKit's TARGETARCH: dpkg's names are already the
# ones these two projects use for their assets, and it is correct under the
# legacy builder, where TARGETARCH is simply empty. An architecture with no
# pinned checksum fails the build rather than going unverified.
#
# Under /usr/local/lib rather than /usr/local/bin, and deliberately: the only
# `gh` resolvable *by name* must be the wrapper, which is what applies the deny
# policy and injects the token. Note the limit of that — the sandbox binds /usr
# read-only (`build_bwrap_cmd`), so the real binary is still reachable at its
# absolute path. What this placement buys is that nothing reaches it by
# accident or habit; it is not a containment boundary. The boundary is the
# skill proxy, which keeps the token out of the model's environment entirely,
# so a direct exec gets an unauthenticated `gh`. With the proxy turned off the
# token is ambient and a direct exec is unpoliced — the same exposure a host
# install already has at /usr/local/bin/gh, which is why this matches rather
# than worsens the Ansible shape. The role deliberately does not copy this
# placement: on a host an apt-installed `gh` may still be present and
# name-resolvable, so moving the role's own binary off PATH would buy the
# property for nobody and break `gh` for an operator on the box.
#
# The daemon cannot find an off-PATH binary by name, so it is named twice:
# `istota setup` writes each one's `*_bin_path` into the [developer] block,
# and `_resolve_real_bin` probes this location for a config.toml that predates
# it.
#
# Extracted from the .deb rather than installed with it: dpkg would put a
# second, real `gh` at /usr/bin/gh, which is the same bypass by another route.
# `tea` (Gitea and Forgejo) is released as one static binary, with no archive.
#
# The `dpkg-deb | tar` pipeline has no pipefail under Docker's default /bin/sh
# (dash), so a dpkg-deb that fails partway leaves tar exiting 0 over a
# truncated stream. The `--version` calls at the end are what actually catch
# that — a truncated ELF cannot exec — so do not remove them thinking they are
# decorative.
ARG GH_VERSION=2.98.0
ARG GH_DEB_SHA256_AMD64=f65a3fa2fa0eb2e97c445ee3f5e087a40aae03b64847f45a8f13805e504535d6
ARG GH_DEB_SHA256_ARM64=bbc4ac7964c2a091fd555cd1758d10a7cfcfdc472e405f0b0fb958f05d535cb6
ARG GLAB_VERSION=1.114.0
ARG GLAB_DEB_SHA256_AMD64=6df680f88a2a45700d1dd6a08a44a74838473ef3dcc5cb1ad243f4d1fd704ad0
ARG GLAB_DEB_SHA256_ARM64=c2bcb44cc10d849cccb879e687f3b9e102a3415c3d02f0cecfd9ce1442519350
ARG TEA_VERSION=0.16.0
ARG TEA_SHA256_AMD64=9c142c8a0b31485eea2387031c1c404f12b7141075eb4ffbd7ced49441590636
ARG TEA_SHA256_ARM64=0e14a036322eeb1fc55e266acafeb8490e523ed99f9232034ae74861e2339879
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "${arch}" in \
        amd64) gh_sha="${GH_DEB_SHA256_AMD64}"; glab_sha="${GLAB_DEB_SHA256_AMD64}"; \
               tea_sha="${TEA_SHA256_AMD64}" ;; \
        arm64) gh_sha="${GH_DEB_SHA256_ARM64}"; glab_sha="${GLAB_DEB_SHA256_ARM64}"; \
               tea_sha="${TEA_SHA256_ARM64}" ;; \
        *) echo "no pinned gh/glab/tea checksum for ${arch}" >&2; exit 1 ;; \
    esac; \
    mkdir -p /usr/local/lib/istota_forge; \
    curl -fsSL -o /tmp/gh.deb \
        "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${arch}.deb"; \
    echo "${gh_sha}  /tmp/gh.deb" | sha256sum -c -; \
    dpkg-deb --fsys-tarfile /tmp/gh.deb \
        | tar -xO ./usr/bin/gh > /usr/local/lib/istota_forge/gh; \
    curl -fsSL -o /tmp/glab.deb \
        "https://gitlab.com/api/v4/projects/gitlab-org%2Fcli/packages/generic/glab/${GLAB_VERSION}/glab_${GLAB_VERSION}_linux_${arch}.deb"; \
    echo "${glab_sha}  /tmp/glab.deb" | sha256sum -c -; \
    dpkg-deb --fsys-tarfile /tmp/glab.deb \
        | tar -xO ./usr/bin/glab > /usr/local/lib/istota_forge/glab; \
    curl -fsSL -o /tmp/tea \
        "https://gitea.com/gitea/tea/releases/download/v${TEA_VERSION}/tea-${TEA_VERSION}-linux-${arch}"; \
    echo "${tea_sha}  /tmp/tea" | sha256sum -c -; \
    install -m 0755 /tmp/tea /usr/local/lib/istota_forge/tea; \
    rm -f /tmp/gh.deb /tmp/glab.deb /tmp/tea; \
    chmod 0755 /usr/local/lib/istota_forge/gh /usr/local/lib/istota_forge/glab; \
    /usr/local/lib/istota_forge/gh --version; \
    /usr/local/lib/istota_forge/glab --version; \
    /usr/local/lib/istota_forge/tea --version

# gitleaks and gws, the two binaries the Ansible role installed and this image
# did not (#695). gitleaks is the credential half of .githooks/pre-commit, which
# refuses every unattended commit when it cannot run; gws is what the
# google_workspace skill execs. Both from the upstream release, pinned by
# version and per-arch SHA-256 for the same reason as gh/glab above — and gws
# in particular holds the user's Google OAuth session, so an unpinned
# `releases/latest` fetch at build time (what the role did) is not acceptable.
# gitleaks: same version and digests as the role's
# istota_developer_gitleaks_version / _checksums; >= 8.19 for `gitleaks git`.
# Both on PATH in /usr/local/bin: the hook and the skill find them by name, and
# the sandbox binds /usr read-only. The release tarballs name amd64 "x64"
# (gitleaks) and "x86_64"/"aarch64" (gws).
ARG GITLEAKS_VERSION=8.30.1
ARG GITLEAKS_SHA256_AMD64=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
ARG GITLEAKS_SHA256_ARM64=e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080
ARG GWS_VERSION=0.22.5
ARG GWS_SHA256_AMD64=de78ecdbd2f1a84cca0063a7ecbc440240fc14b6ebccbb17f4646b792a8c5c1f
ARG GWS_SHA256_ARM64=94490295d9580e1e88574e715a0a162991747d12d62f8c7b8dcc8268b6c1cea0
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "${arch}" in \
        amd64) gl_arch=x64; gl_sha="${GITLEAKS_SHA256_AMD64}"; \
               gws_arch=x86_64; gws_sha="${GWS_SHA256_AMD64}" ;; \
        arm64) gl_arch=arm64; gl_sha="${GITLEAKS_SHA256_ARM64}"; \
               gws_arch=aarch64; gws_sha="${GWS_SHA256_ARM64}" ;; \
        *) echo "no pinned gitleaks/gws checksum for ${arch}" >&2; exit 1 ;; \
    esac; \
    tmp="$(mktemp -d)"; \
    curl -fsSL -o "${tmp}/gitleaks.tgz" \
        "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_${gl_arch}.tar.gz"; \
    echo "${gl_sha}  ${tmp}/gitleaks.tgz" | sha256sum -c -; \
    tar -xzf "${tmp}/gitleaks.tgz" -C "${tmp}" gitleaks; \
    install -m 0755 "${tmp}/gitleaks" /usr/local/bin/gitleaks; \
    curl -fsSL -o "${tmp}/gws.tgz" \
        "https://github.com/googleworkspace/cli/releases/download/v${GWS_VERSION}/google-workspace-cli-${gws_arch}-unknown-linux-gnu.tar.gz"; \
    echo "${gws_sha}  ${tmp}/gws.tgz" | sha256sum -c -; \
    tar -xzf "${tmp}/gws.tgz" -C "${tmp}" ./gws; \
    install -m 0755 "${tmp}/gws" /usr/local/bin/gws; \
    rm -rf "${tmp}"; \
    gitleaks version; \
    gitleaks git --help >/dev/null; \
    gws --version

# Project files
WORKDIR /app
# Install all deps (core + all optional extras) from the manifests alone: at
# about 730 MB this layer is a large one, and a source change must reuse it.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra all --no-install-project

COPY schema.sql README.md ./
COPY src/ src/
COPY config/ config/
RUN uv sync --frozen --no-dev --extra all

# The sidecar's manifest alone, where `baileys_bridge.shipped_library_version`
# looks, so doctor can compare the Baileys pin with the configured version and
# with npm (#1010). The sidecar is its own image; nothing here runs it.
COPY docker/whatsapp-baileys/package.json docker/whatsapp-baileys/package.json

# Skill plugins live beside the image, never in it: istota-stack binds the VM's
# plugins/ at /app/plugins. Nothing puts the synced tree on the venv's path;
# only what runs a plugin adds it (lib/skill_module.py), so the web process
# cannot import a plugin by any name (#1257).
RUN mkdir -p /app/plugins

# Put the venv bin dir on the default PATH so the console scripts (istota,
# istota-scheduler, istota-skill, money) resolve from any shell or subprocess
# without relying on `uv run` or a per-process PATH injection.
ENV PATH="/app/.venv/bin:${PATH}"

# SvelteKit static build (from web-builder stage)
COPY --from=web-builder /app/web/build /app/web/build
# The render bundles the daemon sends the browser service as documents
# (web/vite.render.config.ts). Not under web/build, so the web never serves them.
COPY --from=web-builder /app/web/build-render /app/web/build-render
ENV ISTOTA_WEB_RENDER_DIR=/app/web/build-render

# `uv run` syncs the project before it runs anything, which on this read-only
# root means trying to install the dev group into /app/.venv and failing. The
# image starts everything from the venv directly; this keeps an incidental
# `uv run` (a habit, a test harness) from attempting the write.
ENV UV_NO_SYNC=1

# The daemon's user: a fixed uid and gid, 10001, chosen to collide with nothing
# in the base image. No USER line: the root phase starts as root, delegates the
# container's cgroup and fixes ownership, then `istota-drop` becomes 10001 with
# every capability set empty. In group www-data (33) for one reader only: the
# full test tier's Nextcloud fixture (testbed/compose/nextcloud.yml) shares a
# Docker volume with this container, owned by www-data. No shipped stack runs a
# Nextcloud, and www-data owns nothing in this image.
RUN groupadd -g 10001 istota \
    && useradd -u 10001 -g 10001 -G www-data -M -d /data/home -s /usr/sbin/nologin istota

# Data directories (persistent via volume). Owned by the daemon's uid here so a
# fresh named volume is seeded with the right owner. /data/workspace is the
# local storage mode's workspace.
RUN mkdir -p /data/db /data/config /data/tmp /data/home /data/workspace /data/logs \
    && chown -R 10001:10001 /data

# `istota setup` runs only in this image, where it writes the container's
# config (/data/config/config.toml); outside it, it refuses.
ENV ISTOTA_SETUP_SHAPE=container

# The app log when the config names no `[logging] file` (ISSUE-703): on the
# volume the web container mounts too, so the admin Logs pane can read it, and
# outside /data/db, whose logs/ is the session-transcript root.
ENV ISTOTA_DEFAULT_LOG_FILE=/data/logs/istota.log

# Entrypoint, the root phase, and the drop every exec path goes through, which
# reads the compose secrets into the environment (istota-secrets) as uid 10001.
# config-diff.py is a one-time tool for an operator comparing a config the old
# entrypoint rendered against their own; nothing runs it.
COPY docker/istota/entrypoint.sh /entrypoint.sh
COPY docker/istota/config-diff.py /config-diff.py
COPY docker/istota/root-phase.sh /usr/local/sbin/istota-root-phase
COPY docker/istota/istota-drop /usr/local/bin/istota-drop
COPY docker/istota/istota-secrets /usr/local/bin/istota-secrets
RUN chmod 0755 /entrypoint.sh /config-diff.py \
        /usr/local/sbin/istota-root-phase /usr/local/bin/istota-drop \
        /usr/local/bin/istota-secrets

# Last, so a new commit invalidates no earlier layer. Read by build_info's
# version label, and by `docker image inspect` as the OCI labels.
ARG ISTOTA_BUILD_REVISION=
ARG ISTOTA_BUILD_TAG=
ENV ISTOTA_BUILD_REVISION=${ISTOTA_BUILD_REVISION} \
    ISTOTA_BUILD_TAG=${ISTOTA_BUILD_TAG}
LABEL org.opencontainers.image.revision=${ISTOTA_BUILD_REVISION} \
      org.opencontainers.image.version=${ISTOTA_BUILD_TAG}

ENTRYPOINT ["/usr/local/sbin/istota-root-phase", "/entrypoint.sh"]
