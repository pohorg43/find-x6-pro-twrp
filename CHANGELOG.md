# Changelog

All notable changes to **YARP (TWRP 16) for OPPO Find X6 Pro (PGEM10)** are documented in this file.

## v1.1 (2026-12-04)

### Added
- **Standalone Header v2 pipeline** alongside standard Header v4 in a single unified `main` workflow (`.github/workflows/build.yml`):
  - Added [`scripts/ci/repack-v2.py`](scripts/ci/repack-v2.py) (with `--blobs-dir`, `--from-dumps`, `--from-device` BYOB modes and `--self-test`), [`scripts/ci/verify-image-v2.sh`](scripts/ci/verify-image-v2.sh), and [`ci/v2-spec.env`](ci/v2-spec.env).
  - Bumped `V2_DTB_ADDR` to `0x09000000` for comfortable RAM headroom with the full Wi-Fi + web terminal ramdisk.
  - Integrated public firmware blobs repository (`pohorg43/find-x6-pro-blobs@cos16.0.1.300`) for CI Header v2 repacking.
- **Wi-Fi (WCN7850 / `kiwi_v2`) stack** (`patches/0005-pgem10-wifi-wcn7850.patch`):
  - Enabled `TW_INCLUDE_WIFI := true` with `wpa_supplicant_recovery`, `wpa_cli_recovery`, custom libc-only `set_default_gw` (`SIOCDELRT`/`SIOCADDRT`), `dhcpcd` + `dhcp-script.sh` wrapper over `toybox dhcp`, and `wpa_supplicant.rc`.
  - Added on-demand [`start-wifi.sh`](overlay/recovery/root/system/bin/start-wifi.sh) that stages `cnss-daemon`, `libcld80211.so`, `libperipheral_client.so`, and `WCNSS_qcom_cfg.ini` into `/tmp/wifi/`, loads `cnss*` + `qca_cld3_kiwi_v2.ko` from `vendor_dlkm`, immediately unmounts temporary `vendor`/`vendor_dlkm` mounts, and `exec`s `wpa_supplicant`.
  - Enabled `microhttpd` (`:80`) and `ttyd` (`:7681`) web terminal over Wi-Fi.
  - Enabled **Wireless ADB** (`service.adb.tcp.port 5555` in `on early-init`) alongside USB `ffs.adb` without restarting `adbd`.
- **File Manager «Run with bash» action** (`gui2`):
  - Added `fm_run` card ("Run with bash" / "Выполнить (bash)" / "使用 bash 运行" / "使用 bash 執行") in `file_actions_page` for `.sh` scripts (case-insensitive) when `/system/bin/bash` is executable.
  - Launches scripts in the PTY terminal via `cd <dir> && /system/bin/bash <target>; printf '[exit %d]\n' $?`.

### Fixed
- **Recovery `/system/bin/bash` under Android Bionic**:
  - Fixed `getcwd(d, sizeof(d))` pointer-size bug in `external/bash/builtins/common.c` (`getcwd(0, PATH_MAX)`), restoring `pwd` and relative paths.
  - Fixed `faccessat(AT_FDCWD, path, mode, AT_EACCESS)` returning `EINVAL` in Bionic (`external/bash/lib/sh/eaccess.c`), restoring `[ -r ]`, `[ -w ]`, and `[ -x ]` tests.
- **Wi-Fi permissions, ICMP ping, and cold-start UX**:
  - Fixed `umask 0022`, `/tmp` (`1777`), and `AID_WIFI` (`1010:1010`) ownership on `/tmp/recovery/sockets` and `/tmp/wifi/wpa_supplicant.conf` so `wpa_supplicant_recovery` / `wpa_cli_recovery` do not fail with `EACCES` after `setuid(1010)`.
  - Fixed loaded-module detection (`^kiwi_v2 ` in `/proc/modules`), module/daemon bringup order (`cnss*` → `cnss-daemon` → `fs_ready` → `qca_cld3_kiwi_v2.ko`), and shortened cold-start sleeps.
  - Added `/proc/sys/net/ipv4/ping_group_range "0 2147483647"` in `wpa_supplicant.rc` (`on boot`) and `start-wifi.sh` so `toybox ping` (`SOCK_DGRAM` `IPPROTO_ICMP`) works in YARP "Test connection" and terminal.
  - Added automatic scan start on WLAN enable (`gui2.cpp`), 25 s control-socket wait (`wait_for_supplicant_socket(25000)`), `wpa("scan")` retries, and cold-start second scan pass when 0 networks are returned (`twrp_wifi_backend.cpp`).
- **CI compatibility**:
  - Updated `bootable/recovery/twrp.cpp` flashlight shutdown patch anchor for upstream `battery_monitor` changes.

## v1.0 (2026-11-27)

- Initial release of YARP (TWRP 16) for OPPO Find X6 Pro (`PGEM10`, ColorOS 16 / Header v4 `recovery.img`).
- `/data` FBE decryption, Synaptics TCM2 touch, battery/charging telemetry, KeyMint V2 + Gatekeeper + Boot HAL 1.2, `fastbootd`, Flashlight 10–100% control, Modules Manager (Magisk/KernelSU/APatch), and CLI utilities (`sqlite3`, `nano`, `lptools`, `zstd`, `magiskboot`).
