#!/usr/bin/env bash
# Build DNF repository metadata (repodata/) for a directory of RPMs inside an EL9/EL10 container.
# If GPG_PRIVATE_KEY is set, ensures all RPMs are signed, signs repodata/repomd.xml,
# and exports the public key if EXPORT_PUBKEY_PATH is provided.
set -euo pipefail

if [[ $# -ne 1 ]]; then
    echo "Usage: $0 <repo-dir>" >&2
    exit 1
fi

REPO_DIR="$1"
if [[ ! -d "$REPO_DIR" ]]; then
    echo "Repository directory does not exist: $REPO_DIR" >&2
    exit 1
fi

PKGS=(createrepo_c)
if [[ -n "${GPG_PRIVATE_KEY:-}" ]]; then
    PKGS+=(rpm-sign gnupg2)
fi
dnf -y -q install "${PKGS[@]}" >/dev/null

shopt -s nullglob
RPMS=("$REPO_DIR"/*.rpm)
shopt -u nullglob

if [[ ${#RPMS[@]} -eq 0 ]]; then
    echo "No RPMs found in $REPO_DIR; creating empty repository." >&2
fi

GNUPGHOME=""
PASS_FILE=""
cleanup() {
    if [[ -n "$GNUPGHOME" ]]; then
        rm -rf "$GNUPGHOME"
    fi
    if [[ -n "$PASS_FILE" ]]; then
        rm -f "$PASS_FILE"
    fi
}
trap cleanup EXIT

if [[ -n "${GPG_PRIVATE_KEY:-}" ]]; then
    GNUPGHOME="$(mktemp -d)"
    chmod 700 "$GNUPGHOME"
    export GNUPGHOME

    printf '%s\n' "$GPG_PRIVATE_KEY" | gpg --batch --import >/dev/null 2>&1
    KEY_FPR="$(gpg --list-secret-keys --with-colons | awk -F: '/^fpr:/ {print $10; exit}')"
    if [[ -z "$KEY_FPR" ]]; then
        echo "Failed to import GPG secret key." >&2
        exit 1
    fi

    PUBKEY_TMP="$GNUPGHOME/pubkey.asc"
    gpg --batch --armor --export "$KEY_FPR" > "$PUBKEY_TMP"
    rpm --import "$PUBKEY_TMP"

    if [[ -n "${EXPORT_PUBKEY_PATH:-}" ]]; then
        cp "$PUBKEY_TMP" "$EXPORT_PUBKEY_PATH"
    fi

    GPG_PASS_ARGS=(--pinentry-mode loopback)
    RPM_PASS_OPTS="--pinentry-mode loopback"
    if [[ -n "${GPG_PASSPHRASE:-}" ]]; then
        PASS_FILE="$(mktemp)"
        chmod 600 "$PASS_FILE"
        printf '%s' "$GPG_PASSPHRASE" > "$PASS_FILE"
        GPG_PASS_ARGS+=(--passphrase-file "$PASS_FILE")
        RPM_PASS_OPTS+=" --passphrase-file $PASS_FILE"
    else
        GPG_PASS_ARGS+=(--passphrase "")
        RPM_PASS_OPTS+=" --passphrase ''"
    fi

    cat > "$HOME/.rpmmacros" <<EOF
%_signature gpg
%_gpg_path $GNUPGHOME
%_gpg_name $KEY_FPR
%_gpg_digest_algo sha256
%__gpg_sign_cmd %{__gpg} gpg --batch --no-verbose --no-armor $RPM_PASS_OPTS --no-secmem-warning -u "%{_gpg_name}" -sbo %{__signature_filename} --digest-algo sha256 %{__plaintext_filename}
EOF

    for rpm_file in "${RPMS[@]}"; do
        if ! rpm --checksig "$rpm_file" 2>/dev/null | grep -q 'signatures OK'; then
            rpmsign --addsign "$rpm_file"
        fi
        sig_out="$(rpm --checksig "$rpm_file")"
        echo "$sig_out"
        grep -q 'signatures OK' <<< "$sig_out"
    done
fi

rm -rf "$REPO_DIR/repodata"
createrepo_c --general-compress-type=gz "$REPO_DIR"

if [[ -n "${GPG_PRIVATE_KEY:-}" ]]; then
    gpg --batch --yes --armor --detach-sign --digest-algo sha256 \
        "${GPG_PASS_ARGS[@]}" \
        -u "$KEY_FPR" \
        "$REPO_DIR/repodata/repomd.xml"
    gpg --batch --verify "$REPO_DIR/repodata/repomd.xml.asc" "$REPO_DIR/repodata/repomd.xml"
fi
