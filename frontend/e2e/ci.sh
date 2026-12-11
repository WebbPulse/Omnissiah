#!/usr/bin/env bash
set -euo pipefail

uv_version="0.12.10"
uv_sha256="173d95a0c32d18c896c46ba6fafbf3cf9c14ab74b033f81b76c883ef492a976b"
uv_archive="uv-x86_64-unknown-linux-gnu.tar.gz"

if [[ "$(uname -sm)" != "Linux x86_64" ]]; then
  echo "e2e/ci.sh installs uv for Linux x86_64 only" >&2
  exit 1
fi

tools="${RUNNER_TEMP:?RUNNER_TEMP is unset}/uv-${uv_version}"
mkdir -p "${tools}"
curl --fail --silent --show-error --location --output "${tools}/${uv_archive}" \
  "https://github.com/astral-sh/uv/releases/download/${uv_version}/${uv_archive}"
echo "${uv_sha256}  ${tools}/${uv_archive}" | sha256sum --check --strict
tar --extract --gzip --file "${tools}/${uv_archive}" --directory "${tools}" --strip-components 1
export PATH="${tools}:${PATH}"

frontend="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
(cd "${frontend}/.." && uv sync --locked)
cd "${frontend}"
pnpm exec playwright test
