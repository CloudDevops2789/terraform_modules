#!/usr/bin/env bash
set -euo pipefail

echo "===== PREPARE RECOVERY HELPER ====="

declare -A REQUIRED_TOOLS=(
    [dmsetup]=device-mapper
    [vgs]=lvm2
    [lvs]=lvm2
    [pvs]=lvm2
    [lvchange]=lvm2
    [xfs_repair]=xfsprogs
    [e2fsck]=e2fsprogs
    [lsblk]=util-linux
    [findmnt]=util-linux
    [blkid]=util-linux
    [nvme]=nvme-cli
    [curl]=curl
    [rpm]=rpm
    [gpg]=gnupg2
    [file]=file
    [chroot]=coreutils
)

PACKAGES=()

for TOOL in "${!REQUIRED_TOOLS[@]}"; do
    if ! command -v "$TOOL" >/dev/null 2>&1; then
        PACKAGES+=("${REQUIRED_TOOLS[$TOOL]}")
    fi
done

if (( ${#PACKAGES[@]} > 0 )); then
    mapfile -t PACKAGES < <(
        printf '%s\n' "${PACKAGES[@]}" | sort -u
    )

    echo "Installing: ${PACKAGES[*]}"

    if command -v dnf >/dev/null 2>&1; then
        dnf install -y "${PACKAGES[@]}"
    elif command -v yum >/dev/null 2>&1; then
        yum install -y "${PACKAGES[@]}"
    else
        echo "Unsupported recovery helper package manager"
        exit 1
    fi
fi

for TOOL in "${!REQUIRED_TOOLS[@]}"; do
    command -v "$TOOL" >/dev/null 2>&1 || {
        echo "Missing required tool: $TOOL"
        exit 1
    }
done

if ! command -v gpg-agent >/dev/null 2>&1; then
    echo "Installing full GnuPG functionality"
    if rpm -q gnupg2-minimal >/dev/null 2>&1; then
        dnf swap -y gnupg2-minimal gnupg2-full
    else
        dnf install -y gnupg2
    fi
fi

command -v gpg-agent >/dev/null 2>&1 || {
    echo "ERROR: gpg-agent unavailable"
    exit 1
}

echo "HELPER_DEPENDENCIES_READY"
