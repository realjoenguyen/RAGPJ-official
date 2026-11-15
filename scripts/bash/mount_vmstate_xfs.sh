#!/bin/bash
# Mount a reflink XFS (on a sparse loop image in /dev/shm) for QMP vmstate files,
# so GT-rollout's per-candidate vmstate copies share the master's blocks instead
# of each costing a full copy of guest RAM on tmpfs. Needs passwordless sudo.
#
#   scripts/bash/mount_vmstate_xfs.sh SIZE          # e.g. 120G; idempotent
#   scripts/bash/mount_vmstate_xfs.sh --umount      # only with no VM using it
#
# Then run with OSWORLD_QMP_VMSTATE_ROOT=/dev/shm/osworld-qmp-vmstate-xfs
# The image is sparse: tmpfs only
# holds the blocks in use, and rm frees them (loop --direct-io + mount -o discard).
# Size it below the /dev/shm share the preflight budgets for vmstate: a tmpfs
# ENOSPC under the image shuts the XFS down and fails every VM on it at once.
set -euo pipefail

MNT="${OSWORLD_QMP_VMSTATE_XFS_MNT:-/dev/shm/osworld-qmp-vmstate-xfs}"
IMG="$MNT.img"

if [[ "${1:-}" == "--umount" ]]; then
    if pgrep -f "filename=$MNT/" >/dev/null; then
        echo "VMs still use $MNT; refusing to unmount" >&2; exit 1
    fi
    loop=$(losetup -j "$IMG" | cut -d: -f1)
    sudo -n umount "$MNT"
    [[ -n "$loop" ]] && sudo -n losetup -d "$loop"
    sudo -n rm -rf "$MNT" "$IMG"
    echo "unmounted $MNT"; exit 0
fi

# Reflink must work here, or the copies silently fall back to full copies.
probe() {
    echo x >"$MNT/.probe"
    cp --reflink=always "$MNT/.probe" "$MNT/.probe2"
    rm -f "$MNT/.probe" "$MNT/.probe2"
}

size="${1:?usage: $0 SIZE|--umount}"
if mountpoint -q "$MNT"; then
    [[ "$(findmnt -n -o FSTYPE,OPTIONS "$MNT")" == xfs*discard* ]] || { echo "$MNT mounted but not XFS with discard" >&2; exit 1; }
    probe
    echo "$MNT already mounted ($(df -h "$MNT" | awk 'NR==2{print $2" total, "$4" free"}'))"; exit 0
fi
command -v mkfs.xfs >/dev/null || sudo -n apt-get install -y xfsprogs
truncate -s "$size" "$IMG"
sudo -n mkfs.xfs -q -m reflink=1 "$IMG"
sudo -n mkdir -p "$MNT"
loop=$(sudo -n losetup --find --show --direct-io=on "$IMG")
sudo -n mount -o discard "$loop" "$MNT"
sudo -n chown "$(id -u):$(id -g)" "$MNT"
probe
echo "mounted $MNT ($size, reflink) on $loop; image $IMG"
