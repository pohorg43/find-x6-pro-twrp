#!/system/bin/sh
# On-demand WCN7850 (kiwi_v2) Wi-Fi bringup for OPPO Find X6 Pro (PGEM10) recovery.
# Copies cnss-daemon + 2 vendor libs + WCNSS_qcom_cfg.ini into /tmp/wifi/, loads
# kiwi_v2 modules from vendor_dlkm, immediately unmounts vendor/vendor_dlkm, and
# execs wpa_supplicant so init tracks/stops it cleanly via ctl.start/ctl.stop.

umask 0022

SCRIPTNAME="start-wifi.sh"
WIFI_DIR="/tmp/wifi"
MNT_VENDOR="/tmp/wifi_mnt_vendor"
MNT_DLKM="/tmp/wifi_mnt_dlkm"
SOCK_DIR="/tmp/recovery/sockets"
WPA_CONF="$WIFI_DIR/wpa_supplicant.conf"
WIFI_UID_GID="1010:1010"

log() {
    echo "I:$SCRIPTNAME: $1" > /dev/kmsg 2>/dev/null || true
    echo "I:$SCRIPTNAME: $1" >> /tmp/recovery.log 2>/dev/null || true
}

unmount_dir() {
    MNT="$1"
    if [ -d "$MNT" ]; then
        if grep -q " $MNT " /proc/mounts 2>/dev/null; then
            umount -f -l "$MNT" 2>/dev/null || umount "$MNT" 2>/dev/null || true
        fi
        rmdir "$MNT" 2>/dev/null || true
    fi
}

cleanup() {
    unmount_dir "$MNT_DLKM"
    unmount_dir "$MNT_VENDOR"
}

trap cleanup EXIT INT TERM

SLOT=$(getprop ro.boot.slot_suffix)
if [ -z "$SLOT" ]; then
    SLOT="_a"
fi

# wpa_supplicant_recovery and wpa_cli_recovery drop UID/GID to wifi (1010).
# Ensure /tmp, /tmp/wifi, and /tmp/recovery are traversable/writable as required.
chmod 1777 /tmp 2>/dev/null || true
mkdir -p "$WIFI_DIR/lib64" /tmp/recovery "$SOCK_DIR"
chmod 0755 "$WIFI_DIR" "$WIFI_DIR/lib64" /tmp/recovery
# Allow toybox ping (SOCK_DGRAM IPPROTO_ICMP) used by YARP "Test connection".
echo "0 2147483647" > /proc/sys/net/ipv4/ping_group_range 2>/dev/null || true

# 1. One-time copy of cnss-daemon + vendor-only libs + WCNSS_qcom_cfg.ini from vendor
if [ ! -x "$WIFI_DIR/cnss-daemon" ] || \
   [ ! -f "$WIFI_DIR/lib64/libcld80211.so" ] || \
   [ ! -f "$WIFI_DIR/lib64/libperipheral_client.so" ] || \
   [ ! -f "$WIFI_DIR/WCNSS_qcom_cfg.ini" ]; then
    VENDOR_BLK="/dev/block/mapper/vendor${SLOT}"
    if [ ! -e "$VENDOR_BLK" ]; then
        log "ERROR: $VENDOR_BLK not found"
        exit 1
    fi
    mkdir -p "$MNT_VENDOR"
    if ! mount -t erofs -o ro "$VENDOR_BLK" "$MNT_VENDOR" 2>/dev/null && \
       ! mount -t ext4 -o ro "$VENDOR_BLK" "$MNT_VENDOR" 2>/dev/null && \
       ! mount -o ro "$VENDOR_BLK" "$MNT_VENDOR" 2>/dev/null; then
        log "ERROR: failed to mount $VENDOR_BLK"
        exit 1
    fi
    cp -f "$MNT_VENDOR/bin/cnss-daemon" "$WIFI_DIR/cnss-daemon"
    chmod 0755 "$WIFI_DIR/cnss-daemon"
    cp -f "$MNT_VENDOR/lib64/libcld80211.so" "$WIFI_DIR/lib64/libcld80211.so"
    cp -f "$MNT_VENDOR/lib64/libperipheral_client.so" "$WIFI_DIR/lib64/libperipheral_client.so"
    chmod 0644 "$WIFI_DIR/lib64/libcld80211.so" "$WIFI_DIR/lib64/libperipheral_client.so"
    cp -f "$MNT_VENDOR/etc/wifi/kiwi_v2/WCNSS_qcom_cfg.ini" "$WIFI_DIR/WCNSS_qcom_cfg.ini"
    chmod 0644 "$WIFI_DIR/WCNSS_qcom_cfg.ini"
    unmount_dir "$MNT_VENDOR"
    log "Staged cnss-daemon, 2 vendor libs, and WCNSS_qcom_cfg.ini in $WIFI_DIR"
fi

# 2. Place WCNSS_qcom_cfg.ini in BOTH paths requested by ueventd and qca_cld3_kiwi_v2
mkdir -p /vendor/firmware/wlan /vendor/firmware/wlan/qca_cld/kiwi_v2
chmod 0755 /vendor/firmware/wlan /vendor/firmware/wlan/qca_cld /vendor/firmware/wlan/qca_cld/kiwi_v2
cp -f "$WIFI_DIR/WCNSS_qcom_cfg.ini" /vendor/firmware/wlan/WCNSS_qcom_cfg.ini
cp -f "$WIFI_DIR/WCNSS_qcom_cfg.ini" /vendor/firmware/wlan/qca_cld/kiwi_v2/WCNSS_qcom_cfg.ini
chmod 0644 /vendor/firmware/wlan/WCNSS_qcom_cfg.ini /vendor/firmware/wlan/qca_cld/kiwi_v2/WCNSS_qcom_cfg.ini

mod_loaded() {
    MOD_NAME=$(echo "$1" | sed 's/\.ko$//; s/-/_/g')
    grep -q "^${MOD_NAME} " /proc/modules 2>/dev/null
}

insmod_if_needed() {
    MOD_DIR="$1"
    MOD_FILE="$2"
    if mod_loaded "$MOD_FILE"; then
        return 0
    fi
    if [ -f "$MOD_DIR/$MOD_FILE" ]; then
        insmod "$MOD_DIR/$MOD_FILE" 2>/dev/null || log "WARN: insmod $MOD_FILE failed"
    fi
}

start_cnss_daemon() {
    if ! pidof cnss-daemon >/dev/null 2>&1; then
        LD_LIBRARY_PATH="$WIFI_DIR/lib64:/vendor/lib64:/system/lib64" \
            "$WIFI_DIR/cnss-daemon" -n -l >>"$WIFI_DIR/cnss-daemon.log" 2>&1 &
        log "Started cnss-daemon"
        sleep 0.2
    fi
}

# 3. Load missing WCN7850 / kiwi_v2 kernel modules from vendor_dlkm, start cnss-daemon
#    after cnss2 is loaded, trigger fs_ready, load kiwi_v2, then immediately unmount vendor_dlkm.
#    Note: qca_cld3_kiwi_v2.ko registers itself in /proc/modules as "kiwi_v2".
if ! grep -q "^kiwi_v2 " /proc/modules 2>/dev/null; then
    DLKM_BLK="/dev/block/mapper/vendor_dlkm${SLOT}"
    if [ ! -e "$DLKM_BLK" ]; then
        log "ERROR: $DLKM_BLK not found"
        exit 1
    fi
    mkdir -p "$MNT_DLKM"
    if ! mount -t erofs -o ro "$DLKM_BLK" "$MNT_DLKM" 2>/dev/null && \
       ! mount -t ext4 -o ro "$DLKM_BLK" "$MNT_DLKM" 2>/dev/null && \
       ! mount -o ro "$DLKM_BLK" "$MNT_DLKM" 2>/dev/null; then
        log "ERROR: failed to mount $DLKM_BLK"
        exit 1
    fi

    MOD_DIR="$MNT_DLKM/lib/modules"
    for m in \
        pci-msm-drv.ko \
        mhi.ko \
        qrtr-mhi.ko \
        qcom_va_minidump.ko \
        cfg80211.ko \
        cnss_utils.ko \
        cnss_prealloc.ko \
        cnss_nl.ko \
        wlan_firmware_service.ko \
        cnss_plat_ipc_qmi_svc.ko \
        cnss2.ko; do
        insmod_if_needed "$MOD_DIR" "$m"
    done

    start_cnss_daemon

    for FS_READY in \
        /sys/devices/platform/soc/b0000000.qcom,cnss-qca-converged/fs_ready \
        /sys/kernel/cnss/fs_ready; do
        if [ -e "$FS_READY" ]; then
            echo 1 > "$FS_READY" 2>/dev/null || true
            log "Wrote 1 to $FS_READY"
        fi
    done

    sleep 1
    if [ -f "$MOD_DIR/qca_cld3_kiwi_v2.ko" ]; then
        insmod "$MOD_DIR/qca_cld3_kiwi_v2.ko" 2>/dev/null || log "WARN: insmod qca_cld3_kiwi_v2.ko failed"
    fi
    unmount_dir "$MNT_DLKM"
    log "Loaded kiwi_v2 and unmounted vendor_dlkm"
else
    start_cnss_daemon
fi

# 4. Bring up /dev/wlan if needed and wait up to 20s for wlan0
if [ ! -d /sys/class/net/wlan0 ]; then
    if [ ! -c /dev/wlan ]; then
        WLAN_MAJ=$(awk '$2 == "wlan" { print $1; exit }' /proc/devices 2>/dev/null || true)
        if [ -n "$WLAN_MAJ" ]; then
            mknod /dev/wlan c "$WLAN_MAJ" 0 2>/dev/null || true
            chmod 0660 /dev/wlan 2>/dev/null || true
        fi
    fi
    if [ -e /dev/wlan ]; then
        printf 'ENABLE' > /dev/wlan 2>/dev/null || true
        log "Wrote ENABLE to /dev/wlan"
    fi
    i=0
    while [ "$i" -lt 100 ]; do
        [ -d /sys/class/net/wlan0 ] && break
        i=$((i + 1))
        sleep 0.2
    done
fi

if [ ! -d /sys/class/net/wlan0 ]; then
    log "ERROR: /sys/class/net/wlan0 did not appear after 20s"
    exit 1
fi

# 5. Write ON to /dev/wlan to prevent hdd_psoc_idle_timeout_callback EBUSY, then bring wlan0 up
if [ -e /dev/wlan ]; then
    printf 'ON' > /dev/wlan 2>/dev/null || true
fi
ifconfig wlan0 up 2>/dev/null || true
log "wlan0 is up"

# 6. Prepare wpa_supplicant socket dir & config owned by wifi (1010:1010), then exec wpa_supplicant
mkdir -p "$SOCK_DIR"
rm -f "$SOCK_DIR/wlan0"
chown "$WIFI_UID_GID" "$SOCK_DIR" 2>/dev/null || true
chmod 0775 "$SOCK_DIR"

cat > "$WPA_CONF" <<'EOF'
ctrl_interface=/tmp/recovery/sockets
update_config=1
EOF
chown "$WIFI_UID_GID" "$WPA_CONF" 2>/dev/null || true
chmod 0664 "$WPA_CONF"

# Unmounts are complete; disarm trap before exec
cleanup
trap - EXIT INT TERM

log "Executing /system/bin/wpa_supplicant on wlan0"
exec /system/bin/wpa_supplicant -iwlan0 -Dnl80211 -c"$WPA_CONF" -O"$SOCK_DIR"
