#!/usr/bin/env bash
# Sign one or more RPM files with GPG inside an EL9/EL10 container.
# Expects GPG_PRIVATE_KEY (ASCII-armored) and optional GPG_PASSPHRASE in the environment.
set -euo pipefail

if [[ $# -lt 1 ]]; then
    echo "Usage: $0 <rpm-file>..." >&2
    exit 1
fi

if [[ -z "${GPG_PRIVATE_KEY:-}" ]]; then
    echo "GPG_PRIVATE_KEY is not set; skipping RPM signing." >&2
    exit 0
fi

if ! command -v rpmsign >/dev/null 2>&1 || ! command -v gpg >/dev/null 2>&1; then
    dnf -y -q install rpm-sign gnupg2 >/dev/null
fi

# shellcheck source=gpg-setup.sh
source "$(dirname "${BASH_SOURCE[0]}")/gpg-setup.sh"
gpg_setup_init

for rpm_file in "$@"; do
    rpmsign --addsign "$rpm_file"
    sig_out="$(rpm --checksig "$rpm_file")"
    echo "$sig_out"
    grep -q 'signatures OK' <<< "$sig_out"
done
