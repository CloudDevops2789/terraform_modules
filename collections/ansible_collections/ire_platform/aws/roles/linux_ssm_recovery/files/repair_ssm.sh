#!/usr/bin/env bash
set -euo pipefail

VOLUME_ID="$1"
SERIAL="${VOLUME_ID//-/}"
WORK=$(mktemp -d /mnt/ire-ssm.XXXXXX)
ROOT="$WORK/root"
PROBE="$WORK/probe"

mkdir -p "$ROOT" "$PROBE"

MOUNTS=()
ACTIVE_LVS=()
LVM_PVS=""
PACKAGE_DIR=""

fail() {
    echo "ERROR: $*" >&2
    exit 1
}

cleanup() {
    local rc=$?
    trap - EXIT

    sync

    if mountpoint -q "$PROBE"; then
        umount "$PROBE" || rc=1
    fi

    for ((i=${#MOUNTS[@]}-1; i>=0; i--)); do
        if mountpoint -q "${MOUNTS[$i]}"; then
            umount "${MOUNTS[$i]}" || rc=1
        fi
    done

    if ! mountpoint -q "$ROOT" &&
       ! mountpoint -q "$PROBE"; then

        for ((i=${#ACTIVE_LVS[@]}-1; i>=0; i--)); do
            lvchange -an --devices "$LVM_PVS" \
              "${ACTIVE_LVS[$i]}" || rc=1
        done
    else
        rc=1
    fi

    if [[ "$rc" -eq 0 ]]; then
        rm -rf -- "$WORK"
        echo "OFFLINE_SSM_REMEDIATION_SUCCESS"
    else
        echo "Remediation failed. Check mounts and LVM state."
        echo "Work directory: $WORK"
    fi

    exit "$rc"
}

trap cleanup EXIT

echo "===== DISCOVER RECOVERY DISK ====="

udevadm settle

mapfile -t DISKS < <(
    lsblk -dn -o PATH,SERIAL,TYPE |
    awk -v serial="$SERIAL" \
      '$2 == serial && $3 == "disk" {print $1}'
)

[[ ${#DISKS[@]} -eq 1 ]] ||
    fail "Recovery disk cannot be identified uniquely"

DISK="${DISKS[0]}"

echo "Recovery disk: $DISK"

if lsblk -nr -o MOUNTPOINT "$DISK" |
    grep -q '[^[:space:]]'; then
    fail "Recovery disk already contains mounted filesystems"
fi

echo "===== DISCOVER FILESYSTEM LAYOUT ====="

mapfile -t PVS < <(
    lsblk -nrpo PATH,FSTYPE "$DISK" |
    awk '$2 == "LVM2_member" {print $1}'
)

if (( ${#PVS[@]} > 0 )); then

    echo "LVM layout detected"

    LVM_PVS=$(IFS=,; echo "${PVS[*]}")

    mapfile -t VGS < <(
        pvs --readonly --devices "$LVM_PVS" \
          --noheadings -o vg_name |
        awk 'NF {print $1}' | sort -u
    )

    [[ ${#VGS[@]} -eq 1 ]] ||
        fail "Expected one recovery volume group"

    VG="${VGS[0]}"

    echo "Recovery volume group: $VG"

    mapfile -t HOST_VGS < <(
        pvs --readonly --noheadings \
          --separator '|' -o pv_name,vg_name |
        sed 's/ //g' |
        awk -F'|' -v vg="$VG" '$2 == vg {print $1}'
    )

    for PV in "${HOST_VGS[@]}"; do
        FOUND=false

        for RECOVERY_PV in "${PVS[@]}"; do
            if [[ "$(readlink -f "$PV")" == "$(readlink -f "$RECOVERY_PV")" ]]; then
                FOUND=true
            fi
        done

        [[ "$FOUND" == true ]] ||
            fail "Recovery VG conflicts with another physical volume"
    done

    mapfile -t LVS < <(
        lvs --readonly --devices "$LVM_PVS" \
          --noheadings -o lv_path "$VG" |
        awk 'NF {print $1}'
    )

    for LV in "${LVS[@]}"; do

        ATTR=$(lvs --devices "$LVM_PVS" \
          --noheadings -o lv_attr "$LV" | xargs)

        [[ "${ATTR:0:1}" == "-" ]] ||
            fail "Unsupported logical volume type: $LV"

        [[ "${ATTR:4:1}" != "a" ]] ||
            fail "Recovery logical volume already active: $LV"

        lvchange -ay --devices "$LVM_PVS" "$LV"

        ACTIVE_LVS+=("$LV")
    done

    udevadm settle

else
    echo "Standard partition layout detected"
fi

echo "===== DISCOVER ROOT FILESYSTEM ====="

ROOT_DEVICES=()

while read -r DEVICE FSTYPE; do

    case "$FSTYPE" in
        xfs)
            mount -t xfs -o ro,norecovery,nouuid \
              "$DEVICE" "$PROBE" || continue
            ;;
        ext4|ext3)
            mount -t "$FSTYPE" -o ro,noload \
              "$DEVICE" "$PROBE" || continue
            ;;
        *)
            continue
            ;;
    esac

    if [[ -f "$PROBE/etc/os-release" &&
          -f "$PROBE/etc/fstab" &&
          -d "$PROBE/usr" ]]; then
        ROOT_DEVICES+=("$DEVICE")
    fi

    umount "$PROBE"

done < <(lsblk -nrpo PATH,FSTYPE "$DISK" | sort -u)

[[ ${#ROOT_DEVICES[@]} -eq 1 ]] ||
    fail "Unable to identify a unique root filesystem"

ROOT_DEVICE="${ROOT_DEVICES[0]}"

echo "Root filesystem: $ROOT_DEVICE"

mount_recovery_fs() {
    local device="$1"
    local destination="$2"
    local fstype

    fstype=$(blkid -s TYPE -o value "$device")

    [[ -d "$destination" ]] ||
        fail "Missing mount directory: $destination"

    [[ "$(realpath "$destination")" == "$destination" ]] ||
        fail "Unexpected symbolic link: $destination"

    case "$fstype" in
        xfs)
            mount -t xfs -o rw,nouuid \
              "$device" "$destination"
            ;;
        ext4|ext3)
            mount -t "$fstype" -o rw \
              "$device" "$destination"
            ;;
        *)
            fail "Unsupported filesystem: $fstype"
            ;;
    esac

    MOUNTS+=("$destination")
}

mount_recovery_fs "$ROOT_DEVICE" "$ROOT"

echo "===== MOUNT REQUIRED SYSTEM FILESYSTEMS ====="

mapfile -t RECOVERY_DEVICES < <(
    lsblk -nrpo PATH "$DISK" |
    while read -r DEVICE; do
        readlink -f "$DEVICE"
    done | sort -u
)

resolve_recovery_device() {
    local source="$1"
    local candidate
    local actual
    local match
    local -a matches=()

    for candidate in "${RECOVERY_DEVICES[@]}"; do

        match=false

        case "$source" in
            UUID=*)
                actual=$(blkid -s UUID -o value \
                  "$candidate" 2>/dev/null || true)
                [[ "$actual" == "${source#UUID=}" ]] &&
                    match=true
                ;;
            LABEL=*)
                actual=$(blkid -s LABEL -o value \
                  "$candidate" 2>/dev/null || true)
                [[ "$actual" == "${source#LABEL=}" ]] &&
                    match=true
                ;;
            /dev/*)
                [[ -b "$source" ]] &&
                [[ "$(readlink -f "$source")" == "$candidate" ]] && match=true
                ;;
        esac

        if [[ "$match" == true ]]; then
            matches+=("$candidate")
        fi
    done

    [[ ${#matches[@]} -eq 1 ]] || return 1

    printf '%s\n' "${matches[0]}"
}

while read -r SOURCE DESTINATION; do

    if ! DEVICE=$(resolve_recovery_device "$SOURCE"); then
        case "$DESTINATION" in
            /var/lib/amazon*|/var/log/amazon*|/usr*|/etc*|/opt|/var|/var/log|/var/lib|/tmp|/var/tmp|/root)
                fail "Required filesystem unavailable: $DESTINATION"
                ;;
            *)
                echo "Skipping unavailable unrelated mount: $DESTINATION"
                continue
                ;;
        esac
    fi

    echo "Mounting $DEVICE at $DESTINATION"

    mount_recovery_fs "$DEVICE" "$ROOT$DESTINATION"

done < <(
    awk '
      $1 !~ /^#/ &&
      $2 ~ /^\/(usr|var|opt|tmp|etc|root)(\/|$)/ &&
      $3 ~ /^(xfs|ext4|ext3)$/ {
          print $1, $2
      }
    ' "$ROOT/etc/fstab" |
    sort -k2,2
)

findmnt -R "$ROOT"

echo "===== TARGET OPERATING SYSTEM ====="

cat "$ROOT/etc/os-release"

[[ -x "$ROOT/usr/bin/rpm" ]] ||
    fail "Recovered OS does not support RPM installation"

TARGET_ARCH=$(chroot "$ROOT" uname -m)

case "$TARGET_ARCH" in
    x86_64)
        PACKAGE_ARCH=linux_amd64
        ;;
    aarch64)
        PACKAGE_ARCH=linux_arm64
        ;;
    *)
        fail "Unsupported architecture: $TARGET_ARCH"
        ;;
esac

echo "===== DOWNLOAD AND VERIFY SSM AGENT ====="

PACKAGE_DIR="$WORK/package"
mkdir -p "$PACKAGE_DIR/gnupg"
chmod 0700 "$PACKAGE_DIR/gnupg"

BASE_URL="https://s3.amazonaws.com/ec2-downloads-windows/SSMAgent/latest/$PACKAGE_ARCH"

curl -fSL --retry 3 \
  "$BASE_URL/amazon-ssm-agent.rpm" \
  -o "$PACKAGE_DIR/amazon-ssm-agent.rpm"

curl -fSL --retry 3 \
  "$BASE_URL/amazon-ssm-agent.rpm.sig" \
  -o "$PACKAGE_DIR/amazon-ssm-agent.rpm.sig"

KEY_FINGERPRINT=1C5B395CBE5E74E2F1CA21592784DBF388D19D46

curl -fSL --retry 3 \
  "https://docs.aws.amazon.com/systems-manager/latest/userguide/verify-agent-signature.html" \
  -o "$PACKAGE_DIR/aws-signing-document.html"

sed -n "/-----BEGIN PGP PUBLIC KEY BLOCK-----/,/-----END PGP PUBLIC KEY BLOCK-----/p" \
  "$PACKAGE_DIR/aws-signing-document.html" | \
  sed "s/<[^>]*>//g" | \
  awk "/-----BEGIN PGP PUBLIC KEY BLOCK-----/{found=1} found{print} /-----END PGP PUBLIC KEY BLOCK-----/{exit}" \
  > "$PACKAGE_DIR/amazon-ssm-agent.gpg"

[[ -s "$PACKAGE_DIR/amazon-ssm-agent.gpg" ]] || fail "AWS signing key extraction failed"

gpg --homedir "$PACKAGE_DIR/gnupg" \
  --batch --import \
  "$PACKAGE_DIR/amazon-ssm-agent.gpg"

ACTUAL_FINGERPRINT=$(
    gpg --homedir "$PACKAGE_DIR/gnupg" \
      --batch --with-colons --fingerprint |
    awk -F: '$1 == "fpr" {print $10; exit}'
)

[[ "$ACTUAL_FINGERPRINT" == "$KEY_FINGERPRINT" ]] ||
    fail "AWS SSM signing key fingerprint mismatch"

gpg --homedir "$PACKAGE_DIR/gnupg" \
  --batch --verify \
  "$PACKAGE_DIR/amazon-ssm-agent.rpm.sig" \
  "$PACKAGE_DIR/amazon-ssm-agent.rpm"

echo "===== INSTALL OR REPAIR SSM AGENT ====="

TARGET_PACKAGE_DIR=$(mktemp -d "$ROOT/var/tmp/ire-ssm.XXXXXX")
TARGET_PACKAGE_PATH="${TARGET_PACKAGE_DIR#"$ROOT"}"

install -m 0600 \
  "$PACKAGE_DIR/amazon-ssm-agent.rpm" \
  "$TARGET_PACKAGE_DIR/amazon-ssm-agent.rpm"

install -m 0600 \
  "$PACKAGE_DIR/amazon-ssm-agent.gpg" \
  "$TARGET_PACKAGE_DIR/amazon-ssm-agent.gpg"

chroot "$ROOT" rpm --import \
  "$TARGET_PACKAGE_PATH/amazon-ssm-agent.gpg"

chroot "$ROOT" rpm -Uvh --replacepkgs \
  "$TARGET_PACKAGE_PATH/amazon-ssm-agent.rpm"

chroot "$ROOT" rpm -q amazon-ssm-agent

rm -f -- "$TARGET_PACKAGE_DIR/amazon-ssm-agent.rpm"
rm -f -- "$TARGET_PACKAGE_DIR/amazon-ssm-agent.gpg"
rmdir "$TARGET_PACKAGE_DIR"

echo "===== ENABLE SSM AGENT ====="

systemctl --root="$ROOT" enable amazon-ssm-agent.service

echo "===== CONFIGURE SSM USER SUDO ====="

SUDOERS="$ROOT/etc/sudoers"

[[ -f "$SUDOERS" ]] || fail "Target sudoers file missing"

if ! grep -Eq "^[[:space:]]*(@includedir|#includedir)[[:space:]]+/etc/sudoers\.d/?([[:space:]]|$)" "$SUDOERS"; then
    echo "Enabling sudoers.d directory inclusion"
    cp -p "$SUDOERS" "$WORK/sudoers.original"
    printf "\n#includedir /etc/sudoers.d\n" >> "$SUDOERS"

    if ! chroot "$ROOT" /usr/sbin/visudo -c; then
        cp -p "$WORK/sudoers.original" "$SUDOERS"
        fail "Sudoers validation failed; original configuration restored"
    fi
else
    echo "Sudoers directory inclusion already enabled"
fi


install -d -m 0750 "$ROOT/etc/sudoers.d"

printf '%s\n' 'ssm-user ALL=(ALL) NOPASSWD:ALL' \
    > "$ROOT/etc/sudoers.d/ssm-agent-users"

chmod 0440 "$ROOT/etc/sudoers.d/ssm-agent-users"
chown 0:0 "$ROOT/etc/sudoers.d/ssm-agent-users"

chroot "$ROOT" /usr/sbin/visudo -c

systemctl --root="$ROOT" is-enabled amazon-ssm-agent.service

echo "===== REMEDIATION COMPLETE: CLEANING UP ====="
