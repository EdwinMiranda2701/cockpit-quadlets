#!/usr/bin/env bash
# Shared GPG + rpmsign setup for sign-rpms.sh and build-repo.sh.
# Expects GPG_PRIVATE_KEY (ASCII-armored) and optional GPG_PASSPHRASE / EXPORT_PUBKEY_PATH.
# Sets: GNUPGHOME, KEY_FPR, GPG_PASS_ARGS, and writes $HOME/.rpmmacros.

GNUPGHOME=""
PASS_FILE=""

gpg_cleanup() {
    if [[ -n "$GNUPGHOME" ]]; then
        rm -rf "$GNUPGHOME"
    fi
    if [[ -n "$PASS_FILE" ]]; then
        rm -f "$PASS_FILE"
    fi
}

gpg_setup_init() {
    trap gpg_cleanup EXIT
    GNUPGHOME="$(mktemp -d)"
    chmod 700 "$GNUPGHOME"
    export GNUPGHOME

    local import_err=""
    if ! import_err="$(printf '%s\n' "$GPG_PRIVATE_KEY" | gpg --batch --import 2>&1)"; then
        echo "Failed to import GPG secret key: $import_err" >&2
        exit 1
    fi
    KEY_FPR="$(gpg --list-secret-keys --with-colons | awk -F: '/^fpr:/ {print $10; exit}')"
    if [[ -z "$KEY_FPR" ]]; then
        echo "Failed to import GPG secret key." >&2
        exit 1
    fi

    local pubkey_tmp="$GNUPGHOME/pubkey.asc"
    gpg --batch --armor --export "$KEY_FPR" > "$pubkey_tmp"
    rpm --import "$pubkey_tmp"

    if [[ -n "${EXPORT_PUBKEY_PATH:-}" ]]; then
        cp "$pubkey_tmp" "$EXPORT_PUBKEY_PATH"
    fi

    GPG_PASS_ARGS=(--pinentry-mode loopback)
    local rpm_pass_opts="--pinentry-mode loopback"
    if [[ -n "${GPG_PASSPHRASE:-}" ]]; then
        PASS_FILE="$(mktemp)"
        chmod 600 "$PASS_FILE"
        printf '%s' "$GPG_PASSPHRASE" > "$PASS_FILE"
        GPG_PASS_ARGS+=(--passphrase-file "$PASS_FILE")
        rpm_pass_opts+=" --passphrase-file $PASS_FILE"
    else
        GPG_PASS_ARGS+=(--passphrase "")
        rpm_pass_opts+=" --passphrase ''"
    fi

    cat > "$HOME/.rpmmacros" <<EOF
%_signature gpg
%_gpg_path $GNUPGHOME
%_gpg_name $KEY_FPR
%_gpg_digest_algo sha256
%__gpg_sign_cmd %{__gpg} gpg --batch --no-verbose --no-armor $rpm_pass_opts --no-secmem-warning -u "%{_gpg_name}" -sbo %{__signature_filename} --digest-algo sha256 %{__plaintext_filename}
EOF
}
