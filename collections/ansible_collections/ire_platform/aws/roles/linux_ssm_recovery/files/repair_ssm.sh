#!/usr/bin/env bash
set -euo pipefail

VOLUME_ID="$1"
# Comma-separated, explicitly approved EBS IDs; root is always first.
IFS=, read -ra VOLUME_IDS <<< "$VOLUME_ID"
[[ ${#VOLUME_IDS[@]} -gt 0 ]] || exit 1
WORK=$(mktemp -d /mnt/ire-ssm.XXXXXX)
ROOT="$WORK/root"
PROBE="$WORK/probe"

mkdir -p "$ROOT" "$PROBE"

MOUNTS=()
ACTIVE_LVS=()
LVM_PVS=""
PACKAGE_DIR=""
TARGET_PACKAGE_DIR=""

fail() {
    echo "ERROR: $*" >&2
    exit 1
}

cleanup() {
    local rc=$?
    trap - EXIT

    if [[ -n "$TARGET_PACKAGE_DIR" && -d "$TARGET_PACKAGE_DIR" ]]; then
        rm -f -- "$TARGET_PACKAGE_DIR/amazon-ssm-agent.rpm" "$TARGET_PACKAGE_DIR/amazon-ssm-agent.gpg" || rc=1
        rmdir -- "$TARGET_PACKAGE_DIR" || rc=1
    fi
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

DISKS=()
for ID in "${VOLUME_IDS[@]}"; do
    [[ "$ID" =~ ^vol-[0-9a-f]+$ ]] || fail "Invalid EBS ID: $ID"
    SERIAL="${ID//-/}"
    mapfile -t FOUND < <(lsblk -dn -o PATH,SERIAL,TYPE | awk -v serial="$SERIAL" '$2 == serial && $3 == "disk" {print $1}')
    [[ ${#FOUND[@]} -eq 1 ]] || fail "Cannot uniquely identify EBS $ID"
    DISKS+=("${FOUND[0]}")
    echo "Recovery disk: $ID ${FOUND[0]}"
    if lsblk -nr -o MOUNTPOINTS "${FOUND[0]}" | grep -q '[^[:space:]]'; then
        fail "Recovery disk has mounts or swap: $ID"
    fi
done
[[ $(printf '%s\n' "${DISKS[@]}" | sort -u | wc -l) -eq ${#DISKS[@]} ]] || fail "Duplicate recovery disks"

recovery_lsblk() {
    local disk
    for disk in "${DISKS[@]}"; do lsblk "$@" "$disk"; done | sort -u
}

echo "===== DISCOVER FILESYSTEM LAYOUT ====="
mapfile -t PVS < <(recovery_lsblk -nrpo PATH,FSTYPE | awk '$2 == "LVM2_member" {print $1}')
if (( ${#PVS[@]} > 0 )); then
    LVM_PVS=$(IFS=,; echo "${PVS[*]}")
    # Explicitly scan every visible PV to detect collisions even with a devices file.
    mapfile -t ALL_PVS < <(lsblk -nrpo PATH,FSTYPE | awk '$2 == "LVM2_member" {print $1}' | sort -u)
    ALL_PV_LIST=$(IFS=,; echo "${ALL_PVS[*]}")
    INVENTORY=$(pvs --readonly --devices "$ALL_PV_LIST" --noheadings --separator '|' -o pv_name,pv_uuid,vg_name,vg_uuid | sed 's/ //g')
    SCOPED=$(pvs --readonly --devices "$LVM_PVS" --noheadings --separator '|' -o pv_name,pv_uuid,vg_name,vg_uuid | sed 's/ //g')
    [[ -n "$SCOPED" ]] || fail "No readable recovery PV metadata"
    mapfile -t VGS < <(printf '%s\n' "$SCOPED" | awk -F'|' 'NF==4 && $3!="" {print $3 "|" $4}' | sort -u)
    [[ ${#VGS[@]} -gt 0 ]] || fail "No recovery VG found"
    # Reject missing PVs and colliding names/identities before changing activation.
    for ENTRY in "${VGS[@]}"; do
        IFS='|' read -r VG VG_UUID <<< "$ENTRY"
        echo "Recovery volume group: $VG ($VG_UUID)"
        while IFS='|' read -r PV PV_UUID NAME UUID; do
            if [[ "$NAME" == "$VG" || "$UUID" == "$VG_UUID" ]]; then
                [[ "$NAME" == "$VG" && "$UUID" == "$VG_UUID" ]] || fail "Duplicate VG identity: $VG"
                FOUND=false
                for RECOVERY_PV in "${PVS[@]}"; do
                    [[ "$(readlink -f "$PV")" != "$(readlink -f "$RECOVERY_PV")" ]] || FOUND=true
                done
                [[ "$FOUND" == true ]] || fail "VG $VG spans an unapproved PV: $PV"
            fi
        done <<< "$INVENTORY"
        EXPECTED=$(vgs --readonly --devices "$LVM_PVS" --noheadings -o pv_count "$VG" | xargs)
        PRESENT=$(printf '%s\n' "$SCOPED" | awk -F'|' -v id="$VG_UUID" '$4==id {n++} END {print n+0}')
        [[ "$EXPECTED" =~ ^[0-9]+$ && "$EXPECTED" == "$PRESENT" ]] || fail "Incomplete VG $VG: expected $EXPECTED PVs, found $PRESENT"
        LV_REPORT=$(lvs --devices "$LVM_PVS" --noheadings --separator '|' -o lv_path,lv_attr,segtype "$VG" | sed 's/ //g' | sort -u)
        [[ -n "$LV_REPORT" ]] || fail "No readable LVs in $VG"
        while IFS='|' read -r LV ATTR SEGTYPE; do
            [[ "${ATTR:0:1}" == '-' && ( "$SEGTYPE" == linear || "$SEGTYPE" == striped ) ]] || fail "Unsupported LV: $LV ($SEGTYPE)"
            if [[ "${ATTR:4:1}" == a ]]; then
                [[ -b "$LV" && "${ATTR:5:1}" != o ]] || fail "Active LV is in use: $LV"
                OPEN=$(dmsetup info -c --noheadings -o open "$LV" | xargs)
                [[ "$OPEN" == 0 ]] || fail "Active LV has open references: $LV ($OPEN)"
            fi
        done <<< "$LV_REPORT"
    done
    for ENTRY in "${VGS[@]}"; do
        VG=${ENTRY%%|*}
        LV_REPORT=$(lvs --devices "$LVM_PVS" --noheadings --separator '|' -o lv_path,lv_attr "$VG" | sed 's/ //g')
        while IFS='|' read -r LV ATTR; do
            if [[ "${ATTR:4:1}" == a ]]; then
                echo "Using already-active, unused recovery LV: $LV"
            else
                lvchange -ay --devices "$LVM_PVS" "$LV"
            fi
            ACTIVE_LVS+=("$LV")
        done <<< "$LV_REPORT"
    done
    udevadm settle
else
    echo "Standard partition layout detected"
fi

# Never assemble unsupported device stacks automatically.
if recovery_lsblk -nrpo TYPE,FSTYPE | grep -Eq '(^|[[:space:]])(crypto_LUKS|linux_raid_member|btrfs|zfs_member|mpath|crypt|raid[0-9]+)([[:space:]]|$)'; then
    fail "Unsupported storage stack on approved recovery EBS"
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

    if [[ -f "$PROBE/etc/passwd" &&
          -f "$PROBE/etc/fstab" &&
          -d "$PROBE/usr" && -d "$PROBE/var" ]]; then
        ROOT_DEVICES+=("$DEVICE")
    fi

    umount "$PROBE"

done < <(lsblk -nrpo PATH,FSTYPE "${DISKS[0]}" | sort -u)

[[ ${#ROOT_DEVICES[@]} -eq 1 ]] ||
    fail "Unable to identify a unique root filesystem"

ROOT_DEVICE="${ROOT_DEVICES[0]}"

echo "Root filesystem: $ROOT_DEVICE"

mount_recovery_fs() {
    local device="$1"
    local destination="$2"
    local fstype

    fstype=$(blkid -s TYPE -o value "$device")
    [[ "$destination" == "$ROOT" || "$destination" == "$ROOT/"* ]] || fail "Mount outside recovery root"
    if mountpoint -q "$destination"; then
        fail "Duplicate or occupied mount point: $destination"
    fi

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
    recovery_lsblk -nrpo PATH |
    while read -r DEVICE; do
        readlink -f "$DEVICE"
    done | sort -u
)

resolve_recovery_device() {
    local source="$1"
    local candidate
    local actual
    local match field
    local -a matches=()

    for candidate in "${RECOVERY_DEVICES[@]}"; do

        match=false

        case "$source" in
            UUID=*|LABEL=*|PARTUUID=*|PARTLABEL=*)
                actual=$(blkid -s "${source%%=*}" -o value "$candidate" 2>/dev/null || true)
                [[ -n "$actual" && "$actual" == "${source#*=}" ]] && match=true
                ;;
            /dev/disk/by-uuid/*|/dev/disk/by-label/*|/dev/disk/by-partuuid/*|/dev/disk/by-partlabel/*)
                case "$source" in
                    */by-uuid/*) field=UUID ;;
                    */by-label/*) field=LABEL ;;
                    */by-partuuid/*) field=PARTUUID ;;
                    *) field=PARTLABEL ;;
                esac
                actual=$(blkid -s "$field" -o value "$candidate" 2>/dev/null || true)
                [[ -n "$actual" && "$actual" == "${source##*/}" ]] && match=true
                ;;
            /dev/mapper/*|/dev/*/*)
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

# Resolve every selected mount before mounting children. Unknown local system
# filesystems are errors, not silent skips. Application mounts outside these
# trees, network mounts and swap are deliberately not mounted.
while read -r SOURCE DESTINATION FSTYPE; do
    [[ "$DESTINATION" != *\\* && "$DESTINATION" != *'/../'* && "$DESTINATION" != */.. ]] || fail "Unsupported escaped or traversal mount: $DESTINATION"
    case "$FSTYPE" in
        xfs|ext4|ext3) ;;
        tmpfs|devtmpfs|proc|sysfs|devpts|swap) echo "Skipping pseudo filesystem: $DESTINATION ($FSTYPE)"; continue ;;
        nfs|nfs4|cifs|smb3) fail "Network-backed system filesystem requires explicit qualification: $DESTINATION" ;;
        *) fail "Unsupported required filesystem: $DESTINATION ($FSTYPE)" ;;
    esac
    if ! DEVICE=$(resolve_recovery_device "$SOURCE"); then
        fail "Required filesystem unavailable or ambiguous: $DESTINATION source=$SOURCE; approved EBS=$VOLUME_ID"
    fi
    [[ "$(readlink -f "$DEVICE")" != "$(readlink -f "$ROOT_DEVICE")" ]] || fail "Root device reused by $DESTINATION"
    echo "Mounting $DEVICE at $DESTINATION"
    mount_recovery_fs "$DEVICE" "$ROOT$DESTINATION"
done < <(
    awk '$1 !~ /^#/ && $2 ~ /^\/(usr|var|opt|tmp|etc|root)(\/|$)/ && NF>=3 {print $1, $2, $3}' "$ROOT/etc/fstab" | sort -k2,2
)

findmnt -R "$ROOT"

echo "===== TARGET OPERATING SYSTEM ====="

cat "$ROOT/etc/os-release"

[[ -x "$ROOT/usr/bin/rpm" ]] ||
    fail "Recovered OS does not support RPM installation"

TARGET_ELF=$(file -b "$ROOT/usr/bin/rpm")
case "$TARGET_ELF" in
    *x86-64*) TARGET_ARCH=x86_64 ;;
    *aarch64*|*ARM\ aarch64*) TARGET_ARCH=aarch64 ;;
    *) fail "Cannot determine target RPM architecture: $TARGET_ELF" ;;
esac
[[ "$TARGET_ARCH" == "$(uname -m)" ]] || fail "Helper/target architecture mismatch"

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

printf "%s" "$2" | base64 -d > "$PACKAGE_DIR/amazon-ssm-agent.gpg"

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

gpg --homedir "$PACKAGE_DIR/gnupg" --batch --status-fd 1 --verify \
  "$PACKAGE_DIR/amazon-ssm-agent.rpm.sig" \
  "$PACKAGE_DIR/amazon-ssm-agent.rpm" > "$PACKAGE_DIR/verify.status"
# Require the pinned primary key and SHA-256/384/512 detached signature.
awk -v fp="$KEY_FINGERPRINT" '$2=="VALIDSIG" && ($3==fp || $NF==fp) && ($10==8 || $10==9 || $10==10) {ok=1} END {exit !ok}' "$PACKAGE_DIR/verify.status" || fail "Detached signature not from approved key with strong digest"

echo "===== INSTALL OR REPAIR SSM AGENT ====="

[[ "$(realpath -e "$ROOT/var/tmp")" == "$ROOT/var/tmp" ]] || fail "Unsafe package staging directory"
TARGET_PACKAGE_DIR=$(mktemp -d "$ROOT/var/tmp/ire-ssm.XXXXXX")
TARGET_PACKAGE_PATH="${TARGET_PACKAGE_DIR#"$ROOT"}"

install -m 0600 \
  "$PACKAGE_DIR/amazon-ssm-agent.rpm" \
  "$TARGET_PACKAGE_DIR/amazon-ssm-agent.rpm"

install -m 0600 \
  "$PACKAGE_DIR/amazon-ssm-agent.gpg" \
  "$TARGET_PACKAGE_DIR/amazon-ssm-agent.gpg"

if chroot "$ROOT" rpm --import "$TARGET_PACKAGE_PATH/amazon-ssm-agent.gpg" > "$PACKAGE_DIR/import.log" 2>&1; then
    chroot "$ROOT" rpm -Uvh --replacepkgs "$TARGET_PACKAGE_PATH/amazon-ssm-agent.rpm"
else
    cat "$PACKAGE_DIR/import.log" >&2
    # Explicitly authorized, transaction-local exception for the known SHA-1
    # certificate rejection only. Detached signature already verified above.
    [[ "${3:-false}" == true ]] || fail "RPM key import rejected; approved detached-signature exception required"
    grep -Eiq 'SHA.?1.*not considered secure|SHA.?1.*not supported|SHA.?1.*disabled' "$PACKAGE_DIR/import.log" || fail "Unexpected RPM import failure"
    echo "Using approved detached-signature verification exception for this RPM transaction"
    cmp "$PACKAGE_DIR/amazon-ssm-agent.rpm" "$TARGET_PACKAGE_DIR/amazon-ssm-agent.rpm" || fail "Package changed during staging"
    chroot "$ROOT" rpm -Uvh --replacepkgs --nosignature "$TARGET_PACKAGE_PATH/amazon-ssm-agent.rpm"
fi

chroot "$ROOT" rpm -q amazon-ssm-agent

rm -f -- "$TARGET_PACKAGE_DIR/amazon-ssm-agent.rpm"
rm -f -- "$TARGET_PACKAGE_DIR/amazon-ssm-agent.gpg"
rmdir "$TARGET_PACKAGE_DIR"
TARGET_PACKAGE_DIR=""

echo "===== ENABLE SSM AGENT ====="

systemctl --root="$ROOT" enable amazon-ssm-agent.service

echo "===== CONFIGURE SSM USER SUDO ====="

SUDOERS="$ROOT/etc/sudoers"

[[ -f "$SUDOERS" && "$(realpath -e "$SUDOERS")" == "$SUDOERS" ]] || fail "Target sudoers missing or unsafe"
[[ "$(realpath -m "$ROOT/etc/sudoers.d/ssm-agent-users")" == "$ROOT/etc/sudoers.d/ssm-agent-users" ]] || fail "Unsafe sudoers drop-in path"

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
