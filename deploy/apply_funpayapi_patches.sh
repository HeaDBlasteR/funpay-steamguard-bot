#!/usr/bin/env bash
set -euo pipefail

PATCH_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="${1:-python}"
SITE_PACKAGES="$("${PYTHON}" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"

sed -i 's/\r$//' \
    "${SITE_PACKAGES}/FunPayAPI/account.py" \
    "${SITE_PACKAGES}/FunPayAPI/updater/runner.py"

for patch_file in funpayapi-account.patch funpayapi-runner.patch; do
    if patch --dry-run --reverse --force --silent --fuzz=0 \
        -d "${SITE_PACKAGES}" -p1 < "${PATCH_DIR}/${patch_file}" >/dev/null 2>&1; then
        continue
    fi
    patch --dry-run --forward --batch --fuzz=0 \
        -d "${SITE_PACKAGES}" -p1 < "${PATCH_DIR}/${patch_file}"
    patch --forward --batch --fuzz=0 \
        -d "${SITE_PACKAGES}" -p1 < "${PATCH_DIR}/${patch_file}"
done
