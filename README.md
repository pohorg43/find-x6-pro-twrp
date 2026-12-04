# YARP (Based on TWRP 16) for OPPO Find X6 Pro (PGEM10)

## Compatibility
- **Device:** OPPO Find X6 Pro (`PGEM10`), unlocked bootloader required.
- **OS:** ColorOS 16 (tested on `16.0.1.300`; newer `16.0.5.x` builds should work on Header v4 via automatic OS/SPL detection; ColorOS 15 untested).

## Features
- `/data` decryption (PIN / password).
- Working touchscreen, vibration, MTP, USB ADB, VOOC charging info, and partition backups (including EFS).
- **Wi-Fi (WCN7850 / `kiwi_v2`)** with on-demand driver & `cnss-daemon` bringup (temporary `vendor`/`vendor_dlkm` mounts are unmounted immediately), DHCP (`toybox dhcp` + `set_default_gw`), DNS, and connectivity checks (`ping`).
- **Web Terminal** (`microhttpd` on port `80` and `ttyd` on port `7681`) and **Wireless ADB** (`adb connect <IP>:5555`, works alongside USB ADB / MTP) over Wi-Fi.
- Working `fastbootd` with touch UI and USB switching *(note: `fastboot oem` commands are unsupported, same as stock)*.
- **Flashlight** control with full 10–100% brightness adjustment.
- **Modules Manager** for Magisk / KernelSU / APatch (enable/disable, delete, or disable all modules).
- **File Manager «Run with bash»** action for `.sh` scripts in the PTY terminal with `[exit N]` status reporting, plus fixed `/system/bin/bash` (`getcwd` and `eaccess`) and built-in CLI utilities (`sqlite3`, `nano`, `lptools`, `zstd`, `magiskboot`, etc.).

> **Security note for Wi-Fi:** Recovery `ttyd` (`:7681`) and Wireless ADB (`:5555`) provide root access without authentication. Only enable Wi-Fi on trusted private networks or your own hotspot.

## Choosing an Image: Header v4 vs Standalone Header v2

| Variant | Artifact | How it boots | When to choose |
|---|---|---|---|
| **Header v4** *(recommended for most users)* | `recovery.img` (`twrp-pgem10-recovery`) | Uses the device's `boot` kernel + `vendor_boot` DTB/modules. | Works across ColorOS 16 updates without matching kernel KMI; smallest and safest default. |
| **Standalone Header v2** | `recovery-v2-<firmware>.img` (`twrp-pgem10-recovery-v2-*`) | Self-contained 100 MiB image with its own GKI kernel, `vendor_ramdisk` modules, `rec_dtbo`, 5 DTBs, `#BOOTCONFIG` trailer, and AVB hash footer. | Boots independently even if `boot` / `vendor_boot` are modified or broken. **Tied to the exact ColorOS firmware / kernel KMI** listed in the filename (currently `cos16.0.1.300`, `5.15.167`). |

### Build Your Own Standalone v2 (BYOB) for Any ColorOS Version
If your ColorOS build differs from the CI blobs branch, you can repack the official Header v4 `recovery.img` with your own device's dumps using [`scripts/ci/repack-v2.py`](scripts/ci/repack-v2.py):

```sh
# From local partition dumps (Linux / Termux; requires python3, lz4, fdtget/fdtput optional):
python3 scripts/ci/repack-v2.py \
  --v4-recovery recovery.img \
  --from-dumps boot.img vendor_boot.img dtbo.img \
  -o recovery-v2-custom.img

# Or directly on-device in Termux (read-only access to active slot /dev/block/by-name/*):
su -c "python3 scripts/ci/repack-v2.py --v4-recovery /sdcard/Download/recovery.img --from-device -o /sdcard/Download/recovery-v2.img"
```

Verify the resulting image before flashing:
```sh
bash scripts/ci/verify-image-v2.sh recovery-v2-custom.img
```

## Important PGEM10 Warnings
> **No bootloader `fastboot` on PGEM10:** OPPO removed classic bootloader `fastboot` on this device (only userspace `fastbootd` inside recovery and EDL 9008 exist).
- **Always back up your stock `recovery` partition first** and make sure you have a working **EDL 9008** recovery path before flashing a standalone Header v2 build.
- Do not flash a standalone Header v2 image built for a different ColorOS / kernel KMI version without repacking it via BYOB.
- For a safe first-time test without persisting a boot loop in `misc`, use a one-shot reboot into recovery (`reboot recovery` / `LINUX_REBOOT_CMD_RESTART2` with `"recovery"`).

## Removed for Safety
- Hidden in the UI to protect against accidental soft-bricks: **Disable AVB 2.0**, **Install Kernel**, **Fix Contexts**, and **Flash Current YARP**.

## Flashing

### Backup stock recovery first
```sh
su -c 'dd if=/dev/block/by-name/recovery$(getprop ro.boot.slot_suffix) of=/sdcard/Download/stock_recovery.img bs=4194304'
```

### 1. From current TWRP / YARP
`Install` → `Install Image` → choose `recovery.img` (or `recovery-v2-*.img`) → select **Recovery** → swipe to flash.

### 2. Via Root (one-liner)
```sh
su -c 'dd if=/sdcard/Download/recovery.img of=/dev/block/by-name/recovery$(getprop ro.boot.slot_suffix) bs=4194304 conv=fsync && sync'
```

### 3. Via Fastboot (`fastbootd`)
```sh
fastboot flash recovery recovery.img
```

### Keep recovery after an OTA update (before rebooting)
```sh
su -c 'S=$([ "$(getprop ro.boot.slot_suffix)" = "_a" ] && echo _b || echo _a); dd if=/sdcard/Download/recovery.img of=/dev/block/by-name/recovery${S} bs=4194304 conv=fsync && sync'
```
*(For Standalone Header v2, repack against the new OTA slot's `boot`/`vendor_boot`/`dtbo` via BYOB before flashing.)*

---

Licensed under [GPL-3.0](https://www.gnu.org/licenses/gpl-3.0.html).
