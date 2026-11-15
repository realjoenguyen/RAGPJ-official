#!/usr/bin/env bash
set -Eeuo pipefail

# Patched config.sh for Singularity provider.
# Uses environment variables to make QEMU monitor port configurable so
# multiple Singularity VMs on the same host don't collide.
#
# Environment (set by SingularityProvider.start_emulator):
#   HOST_MONITOR_PORT  - host TCP port for QEMU monitor (default 7100)
#   HOST_QMP_PORT      - host TCP port for QEMU QMP monitor (default 7200)
#   HOST_QGA_PORT      - host TCP port for QEMU Guest Agent (default 7300)

: "${SERIAL:="mon:stdio"}"
: "${USB:="qemu-xhci,id=xhci"}"
: "${HOST_MONITOR_PORT:="7100"}"
: "${HOST_QMP_PORT:="7200"}"
: "${HOST_QGA_PORT:="7300"}"
: "${OSWORLD_GT_ROLLOUT_ACTIVE:="${GT_ROLLOUT:-0}"}"
: "${OSWORLD_ENABLE_QGA:="${ENABLE_QGA:-0}"}"
: "${MONITOR:="telnet:localhost:${HOST_MONITOR_PORT},server,nowait,nodelay"}"
: "${QMP:="tcp:localhost:${HOST_QMP_PORT},server=on,wait=off,nodelay=on"}"
: "${QGA:="socket,host=127.0.0.1,port=${HOST_QGA_PORT},server=on,wait=off,nodelay=on"}"
: "${SMP:="$CPU_CORES,sockets=1,dies=1,cores=$CPU_CORES,threads=1"}"

_osworld_truthy() {
  case "${1,,}" in
    1 | y | yes | true | on) return 0 ;;
    *) return 1 ;;
  esac
}

DEF_OPTS=""
SERIAL_OPTS="-serial $SERIAL"
# When ENABLE_SNAPSHOTS=1, make CPU state migratable so QEMU savevm/loadvm work.
# The invtsc flag and migratable=no prevent VM state serialization.
if [[ "${ENABLE_SNAPSHOTS:-}" == [Yy1]* ]]; then
  CPU_FLAGS=$(echo "$CPU_FLAGS" | sed 's/migratable=no/migratable=on/g; s/,+invtsc//g; s/+invtsc,//g; s/+invtsc//g')
fi
CPU_OPTS="-cpu $CPU_FLAGS -smp $SMP"
USB_OPTS="-device $USB -device usb-tablet"
RAM_OPTS=$(echo "-m ${RAM_SIZE^^}" | sed 's/MB/M/g;s/GB/G/g;s/TB/T/g')
MON_OPTS="-monitor $MONITOR -qmp $QMP -name $PROCESS,process=$PROCESS,debug-threads=on"
MAC_OPTS="-machine type=${MACHINE},smm=${SECURE},graphics=off,vmport=off,dump-guest-core=off,hpet=off${KVM_OPTS}"

if [[ "${MACHINE,,}" == "pc-i440fx-2"* ]]; then
  DEV_OPTS=""
else
  DEV_OPTS="-object rng-random,id=objrng0,filename=/dev/urandom"
  DEV_OPTS+=" -device virtio-rng-pci,rng=objrng0,id=rng0,bus=pcie.0,addr=0x1c"
  [[ "${BOOT_MODE,,}" != "windows"* ]] && DEV_OPTS+=" -device virtio-balloon-pci,id=balloon0,bus=pcie.0,addr=0x4"
  if _osworld_truthy "${OSWORLD_GT_ROLLOUT_ACTIVE}" && _osworld_truthy "${OSWORLD_ENABLE_QGA}"; then
    DEV_OPTS+=" -chardev ${QGA},id=qga0"
    DEV_OPTS+=" -device virtio-serial-pci,id=qga-serial0,bus=pcie.0,addr=0x1d"
    DEV_OPTS+=" -device virtserialport,bus=qga-serial0.0,chardev=qga0,name=org.qemu.guest_agent.0"
  fi
fi

_osworld_size_to_mib() {
  local raw="${1:-}"
  local val="${raw^^}"
  local bytes
  val="${val// /}"
  val="${val%B}"
  bytes=$(numfmt --from=iec "$val")
  awk -v bytes="$bytes" 'BEGIN { printf "%d\n", int((bytes + 1048575) / 1048576) }'
}

_osworld_normalize_disk_cache_mode() {
  local mode="${OSWORLD_QEMU_DISK_CACHE:-}"
  mode="${mode,,}"
  mode="${mode// /}"
  case "$mode" in
    "" | "default" | "off" | "disable" | "disabled" | "0" )
      return 0
      ;;
    "auto" )
      # cache=none (O_DIRECT) makes every VM re-read the shared base qcow2 from
      # disk, which saturates it at ~100 VMs. On hosts with >=512 GiB RAM the
      # base image is cached once in page cache and shared by all VMs instead.
      local mem_kb
      mem_kb="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null)"
      if (( ${mem_kb:-0} >= 512 * 1024 * 1024 )); then
        printf "writeback"
      else
        printf "none"
      fi
      return 0
      ;;
    "none" | "writeback" | "writethrough" | "directsync" | "unsafe" )
      printf "%s" "$mode"
      return 0
      ;;
    * )
      warn "Ignoring unsupported OSWORLD_QEMU_DISK_CACHE=${OSWORLD_QEMU_DISK_CACHE}; using image default disk cache."
      return 0
      ;;
  esac
}

_osworld_apply_disk_cache_mode() {
  local mode
  mode="$(_osworld_normalize_disk_cache_mode)"
  [[ -z "$mode" ]] && return 0
  [[ "${DISK_OPTS:-}" == *"cache="* ]] && return 0

  local first second rest idx fmt
  read -r first second rest <<< "${DISK_OPTS:-}"
  case "$first" in
    "-hda" ) idx=0 ;;
    "-hdb" ) idx=1 ;;
    "-hdc" ) idx=2 ;;
    "-hdd" ) idx=3 ;;
    "-drive" )
      DISK_OPTS="${DISK_OPTS},cache=${mode}"
      return 0
      ;;
    * )
      return 0
      ;;
  esac

  [[ -z "${second:-}" ]] && return 0
  if [[ "${second,,}" == *.qcow2 ]]; then
    fmt="qcow2"
  else
    fmt="${DISK_FMT:-qcow2}"
  fi
  [[ -z "$fmt" ]] && fmt="qcow2"
  DISK_OPTS="-drive file=${second},format=${fmt},if=ide,index=${idx},cache=${mode}${rest:+ ${rest}}"
}

_osworld_apply_disk_cache_mode

if [[ "${ENABLE_SNAPSHOTS:-}" == [Yy1]* ]] && [[ "${OSWORLD_QMP_VMSTATE_SHM:-}" =~ ^(1|[Yy]|[Yy][Ee][Ss]|[Tt][Rr][Uu][Ee]|[Oo][Nn])$ ]]; then
  : "${OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE:=osworld-vmstate}"
  VMSTATE_DIR="${OSWORLD_QMP_VMSTATE_DIR:-${OSWORLD_QMP_VMSTATE_ROOT:-/dev/shm/osworld-qmp-vmstate}/${HOST_QMP_PORT}}"
  VMSTATE_FILE="${VMSTATE_DIR}/vmstate.qcow2"
  if [[ -z "${OSWORLD_QMP_VMSTATE_SIZE:-}" ]]; then
    VMSTATE_MIB=$(_osworld_size_to_mib "${RAM_SIZE}")
    VMSTATE_MIB=$(( VMSTATE_MIB + 1024 ))
    OSWORLD_QMP_VMSTATE_SIZE="${VMSTATE_MIB}M"
  fi
  mkdir -p "$VMSTATE_DIR"
  if [[ ! -f "$VMSTATE_FILE" ]]; then
    qemu-img create -f qcow2 "$VMSTATE_FILE" "$OSWORLD_QMP_VMSTATE_SIZE" >/dev/null
  fi
  # On a reflink root (XFS over a loop image) buffered I/O would cache each
  # reflink copy separately on top of the tmpfs backing pages; O_DIRECT avoids
  # that. tmpfs itself is the page cache, so the default root stays buffered.
  VMSTATE_CACHE=""
  [[ -n "${OSWORLD_QMP_VMSTATE_ROOT:-}" ]] && VMSTATE_CACHE=",cache.direct=on"
  ARGUMENTS+=" -blockdev driver=file,node-name=${OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE}-file,filename=${VMSTATE_FILE},locking=off${VMSTATE_CACHE}"
  ARGUMENTS+=" -blockdev driver=qcow2,node-name=${OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE},file=${OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE}-file"
fi

ARGS="$DEF_OPTS $CPU_OPTS $RAM_OPTS $MAC_OPTS $DISPLAY_OPTS $MON_OPTS $SERIAL_OPTS $USB_OPTS $NET_OPTS $DISK_OPTS $BOOT_OPTS $DEV_OPTS $ARGUMENTS"

ARGS=$(echo "$ARGS" | sed 's/\t/ /g' | tr -s ' ')

if [[ "${DISPLAY,,}" == "web" ]]; then
  [ ! -f "$INFO" ] && error "File $INFO not found?!"
  rm -f "$INFO"
  [ ! -f "$PAGE" ] && error "File $PAGE not found?!"
  rm -f "$PAGE"
else
  if [[ "${DISPLAY,,}" == "vnc" ]]; then
    html "You can now connect to VNC on port 5900." "0"
  else
    html "The virtual machine was booted successfully." "0"
  fi
fi

# Check available memory as the very last step

if [[ "$RAM_CHECK" != [Nn]* ]]; then

  RAM_AVAIL=$(free -b | grep -m 1 Mem: | awk '{print $7}')
  AVAIL_GB=$(( RAM_AVAIL/1073741824 ))

  if (( (RAM_WANTED + RAM_SPARE) > RAM_AVAIL )); then
    error "Your configured RAM_SIZE of $WANTED_GB GB is too high for the $AVAIL_GB GB of memory available, please set a lower value."
    exit 17
  fi

  if (( (RAM_WANTED + (RAM_SPARE * 3)) > RAM_AVAIL )); then
    warn "your configured RAM_SIZE of $WANTED_GB GB is very close to the $AVAIL_GB GB of memory available, please consider a lower value."
  fi

fi

if [[ "$DEBUG" == [Yy1]* ]]; then
  printf "Arguments:\n\n%s" "${ARGS// -/$'\n-'}" && echo
fi

return 0
