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

GNUPGHOME="$(mktemp -d)"
PASS_FILE=""
cleanup() {
    rm -rf "$GNUPGHOME"
    if [[ -n "$PASS_FILE" ]]; then
        rm -f "$PASS_FILE"
    fi
}
trap cleanup EXIT
chmod 700 "$GNUPGHOME"
export GNUPGHOME

printf '%s\n' "$GPG_PRIVATE_KEY" | gpg --batch --import >/dev/null 2>&1
KEY_FPR="$(gpg --list-secret-keys --with-colons | awk -F: '/^fpr:/ {print $10; exit}')"
if [[ -z "$KEY_FPR" ]]; then
    echo "Failed to import GPG secret key." >&2
    exit 1
fi

PUBKEY_FILE="$(mktemp)"
trap 'cleanup; rm -f "$PUBKEY_FILE"' EXIT
gpg --batch --armor --export "$KEY_FPR" > "$PUBKEY_FILE"
rpm --import "$PUBKEY_FILE"

PASS_OPTS=""
if [[ -n "${GPG_PASSPHRASE:-}" ]]; then
    PASS_FILE="$(mktemp)"
    chmod 600 "$PASS_FILE"
    printf '%s' "$GPG_PASSPHRASE" > "$PASS_FILE"
    PASS_OPTS="--pinentry-mode loopback --passphrase-file $PASS_FILE"
else
    PASS_OPTS="--pinentry-mode loopback --passphrase ''"
fi

cat > "$HOME/.rpmmacros" <<EOF
%_signature gpg
%_gpg_path $GNUPGHOME
%_gpg_name $KEY_FPR
%_gpg_digest_algo sha256
%__gpg_sign_cmd %{__gpg} gpg --batch --no-verbose --no-armor $PASS_OPTS --no-secmem-warning -u "%{_gpg_name}" -sbo %{__signature_filename} --digest-algo sha256 %{__plaintext_filename}
EOF

for rpm_file in "$@"; do
    rpmsign --addsign "$rpm_file"
    sig_out="$(rpm --checksig "$rpm_file")"
    echo "$sig_out"
    grep -q 'signatures OK' <<< "$sig_out"
done
