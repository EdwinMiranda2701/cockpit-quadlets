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

shopt -s nullglob
RPMS=("$REPO_DIR"/*.rpm)
shopt -u nullglob

if [[ ${#RPMS[@]} -eq 0 ]]; then
    if [[ "${ALLOW_EMPTY:-0}" == "1" ]]; then
        echo "No RPMs found in $REPO_DIR; creating empty repository (ALLOW_EMPTY=1)." >&2
    else
        echo "No RPMs found in $REPO_DIR; refusing to build an empty repository (set ALLOW_EMPTY=1 to override)." >&2
        exit 1
    fi
fi

PKGS=(createrepo_c)
if [[ -n "${GPG_PRIVATE_KEY:-}" ]]; then
    PKGS+=(rpm-sign gnupg2)
fi
dnf -y -q install "${PKGS[@]}" >/dev/null

if [[ -n "${GPG_PRIVATE_KEY:-}" ]]; then
    # shellcheck source=gpg-setup.sh
    source "$(dirname "${BASH_SOURCE[0]}")/gpg-setup.sh"
    gpg_setup_init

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
