#!/usr/bin/env python3
"""Standalone Header v2 recovery repacker for OPPO Find X6 Pro (PGEM10 / SM8550).

Builds a self-contained 100 MiB Header v2 recovery image from:
  - an input Header v4 YARP/TWRP recovery image (or raw recovery ramdisk), and
  - firmware blobs via one of:
      1) --blobs-dir DIR        (verified against manifest.json SHA-256 + trim_dtb_bootargs)
      2) --from-dumps B VB DTBO (BYOB from boot, vendor_boot, dtbo images)
      3) --from-device          (BYOB read-only from active slot /dev/block/by-name/*)
      4) individual overrides   (--kernel, --vendor-ramdisk, --dtb, --dtbo)
  - --self-test                 (fully offline synthetic round-trip + negative tests for CI dry_run)
"""

import argparse
import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

BOOTCONFIG_MAGIC = b"#BOOTCONFIG\n"
LZ4_LEGACY_MAGIC = b"\x02\x21\x4c\x18"
FDT_MAGIC = 0xD00DFEED
DTBO_MAGIC = 0xD7B7AB1E
FDT_BEGIN_NODE = 1
FDT_END_NODE = 2
FDT_PROP = 3
FDT_NOP = 4
FDT_END = 9

DEFAULT_SPEC = {
    "V2_HEADER_VERSION": "2",
    "V2_HEADER_SIZE": "1660",
    "V2_PAGE_SIZE": "4096",
    "V2_PARTITION_SIZE": "104857600",
    "V2_PARTITION_NAME": "recovery",
    "V2_OS_VERSION_RAW": "0x1a00019b",
    "V2_KERNEL_ADDR": "0x00008000",
    "V2_RAMDISK_ADDR": "0x04000000",
    "V2_SECOND_ADDR": "0x00000000",
    "V2_TAGS_ADDR": "0x00000100",
    "V2_DTB_ADDR": "0x08000000",
    "V2_HEADER_CMDLINE": "bootconfig",
    "V2_DEFAULT_CMDLINE_SIZE": "2048",
    "V2_CMDLINE_FIXED_OVERHEAD": "1662",
    "V2_EXPECTED_DTB_COUNT": "5",
    "V2_DTB_BOOTARGS_KEEP": (
        "console=ttynull console=ttyMSM0,115200n8 loglevel=6 kpti=0 log_buf_len=1M "
        "service_locator.enable=1 swiotlb=noforce loop.max_part=7 fw_devlink.strict=1 "
        "pcie_ports=compat disable_dma32=on cgroup.memory=nokmem,nosocket "
        "cgroup_disable=pressure kvm-arm.mode=protected"
    ),
    "V2_BOOTCONFIG_HARDWARE": "qcom",
    "V2_BOOTCONFIG_MEMCG": "1",
    "V2_BOOTCONFIG_USBCONTROLLER": "a600000.dwc3",
    "V2_BOOTCONFIG_MODE": "recovery",
    "V2_BOOTCONFIG_PRJNAME": "21131",
    "V2_BOOTCONFIG_FORBIDDEN": "chipid chipecid",
}


def align(n: int, p: int) -> int:
    return ((n + p - 1) // p) * p


def pad_to(b: bytes, p: int) -> bytes:
    rem = len(b) % p
    return b if rem == 0 else b + b"\x00" * (p - rem)


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def load_spec(spec_path: Path | None = None) -> dict[str, str]:
    spec = dict(DEFAULT_SPEC)
    if spec_path is None:
        candidate = Path(__file__).resolve().parents[2] / "ci" / "v2-spec.env"
        if candidate.is_file():
            spec_path = candidate
    if spec_path is not None and spec_path.is_file():
        for raw_line in spec_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
                v = v[1:-1]
            spec[k] = v
    return spec


def find_avbtool(explicit: str | None = None) -> str | None:
    if explicit:
        if os.path.isfile(explicit):
            return explicit
        raise RuntimeError(f"Specified --avbtool does not exist: {explicit}")
    found = shutil.which("avbtool")
    if found:
        return found
    for env_var in ("ANDROID_BUILD_TOP", "GITHUB_WORKSPACE"):
        base = os.environ.get(env_var)
        if not base:
            continue
        for rel in (
            "out/host/linux-x86/bin/avbtool",
            "out/soong/host/linux-x86/bin/avbtool",
            "external/avb/avbtool.py",
        ):
            cand = os.path.join(base, rel)
            if os.path.isfile(cand):
                return cand
    for cand in (
        "/home/runner/twrp_src/out/host/linux-x86/bin/avbtool",
        "/home/runner/twrp_src/out/soong/host/linux-x86/bin/avbtool",
        "/home/runner/twrp_src/external/avb/avbtool.py",
    ):
        if os.path.isfile(cand):
            return cand
    return None


# ---------------------------------------------------------------------------
# Pure-Python minimal legacy LZ4 codec (used ONLY as offline --self-test fallback)
# ---------------------------------------------------------------------------
def _lz4_block_encode_literals(raw: bytes) -> bytes:
    """Encode arbitrary bytes as a valid LZ4 literal-only block."""
    out = bytearray()
    pos = 0
    n = len(raw)
    while pos < n:
        chunk = raw[pos : pos + 65535]
        pos += len(chunk)
        l = len(chunk)
        if l < 15:
            out.append(l << 4)
        else:
            out.append(0xF0)
            rem = l - 15
            while rem >= 255:
                out.append(255)
                rem -= 255
            out.append(rem)
        out.extend(chunk)
    return bytes(out)


def _lz4_legacy_encode_pure(data: bytes) -> bytes:
    out = bytearray(LZ4_LEGACY_MAGIC)
    chunk_sz = 8 * 1024 * 1024
    for i in range(0, len(data), chunk_sz):
        blk = _lz4_block_encode_literals(data[i : i + chunk_sz])
        out.extend(struct.pack("<I", len(blk)))
        out.extend(blk)
    return bytes(out)


def _lz4_legacy_decode_pure(data: bytes) -> bytes:
    if data[:4] != LZ4_LEGACY_MAGIC:
        raise RuntimeError(f"Bad LZ4 legacy magic: {data[:4].hex()}")
    pos = 4
    out = bytearray()
    while pos < len(data):
        if pos + 4 > len(data):
            raise RuntimeError("Truncated LZ4 legacy block header")
        (blk_sz,) = struct.unpack_from("<I", data, pos)
        pos += 4
        if blk_sz == 0:
            break
        if pos + blk_sz > len(data):
            raise RuntimeError("Truncated LZ4 legacy block data")
        blk = data[pos : pos + blk_sz]
        pos += blk_sz
        bp = 0
        while bp < len(blk):
            tok = blk[bp]
            bp += 1
            lit_len = tok >> 4
            if lit_len == 15:
                while True:
                    b = blk[bp]
                    bp += 1
                    lit_len += b
                    if b != 255:
                        break
            out.extend(blk[bp : bp + lit_len])
            bp += lit_len
            if bp >= len(blk):
                break
            (offset,) = struct.unpack_from("<H", blk, bp)
            bp += 2
            match_len = (tok & 0x0F) + 4
            if (tok & 0x0F) == 15:
                while True:
                    b = blk[bp]
                    bp += 1
                    match_len += b
                    if b != 255:
                        break
            for _ in range(match_len):
                out.append(out[-offset])
    return bytes(out)


def lz4_decompress(data: bytes, allow_pure_fallback: bool = False) -> bytes:
    lz4_bin = shutil.which("lz4")
    if lz4_bin:
        res = subprocess.run([lz4_bin, "-dc"], input=data, capture_output=True)
        if res.returncode != 0:
            raise RuntimeError(f"lz4 -dc failed: {res.stderr.decode('utf-8', 'ignore').strip()}")
        return res.stdout
    if allow_pure_fallback:
        return _lz4_legacy_decode_pure(data)
    raise RuntimeError("lz4 utility not found in PATH")


def lz4_compress_legacy(data: bytes, allow_pure_fallback: bool = False) -> bytes:
    lz4_bin = shutil.which("lz4")
    if lz4_bin:
        res = subprocess.run([lz4_bin, "-l", "-9", "-c"], input=data, capture_output=True)
        if res.returncode != 0:
            raise RuntimeError(f"lz4 -l -9 failed: {res.stderr.decode('utf-8', 'ignore').strip()}")
        out = res.stdout
    elif allow_pure_fallback:
        out = _lz4_legacy_encode_pure(data)
    else:
        raise RuntimeError("lz4 utility not found in PATH")
    if out[:4] != LZ4_LEGACY_MAGIC:
        raise RuntimeError(f"Compressed ramdisk missing legacy LZ4 magic: {out[:4].hex()}")
    return out


# ---------------------------------------------------------------------------
# Pure-Python FDT /chosen/bootargs parser & editor (fdtget/fdtput used when present)
# ---------------------------------------------------------------------------
def _fdt_read_chosen_bootargs_pure(dtb: bytes) -> str:
    magic, totalsize, off_struct, off_strings, off_rsv, ver, comp, boot_cpu, sz_strings, sz_struct = (
        struct.unpack_from(">10I", dtb, 0)
    )
    if magic != FDT_MAGIC or totalsize > len(dtb):
        raise RuntimeError(f"Invalid FDT header: magic=0x{magic:08x} totalsize={totalsize}")
    strings = dtb[off_strings : off_strings + sz_strings]
    pos = off_struct
    end = off_struct + sz_struct
    path: list[str] = []
    while pos < end:
        (tok,) = struct.unpack_from(">I", dtb, pos)
        pos += 4
        if tok == FDT_BEGIN_NODE:
            nul = dtb.index(b"\x00", pos)
            name = dtb[pos:nul].decode("ascii", "replace")
            pos = align(nul + 1, 4)
            path.append(name)
        elif tok == FDT_END_NODE:
            path.pop()
        elif tok == FDT_PROP:
            plen, nameoff = struct.unpack_from(">II", dtb, pos)
            pos += 8
            val = dtb[pos : pos + plen]
            pos = align(pos + plen, 4)
            pnul = strings.index(b"\x00", nameoff)
            pname = strings[nameoff:pnul].decode("ascii", "replace")
            if path == ["", "chosen"] and pname == "bootargs":
                return val.rstrip(b"\x00").decode("utf-8", "replace")
        elif tok == FDT_NOP:
            continue
        elif tok == FDT_END:
            break
        else:
            raise RuntimeError(f"Unknown FDT token {tok} at 0x{pos - 4:x}")
    raise RuntimeError("FDT missing /chosen/bootargs")


def _fdt_set_chosen_bootargs_pure(dtb: bytes, new_bootargs: str) -> bytes:
    """Replace /chosen/bootargs inside an FDT blob while keeping exact FDT layout valid."""
    magic, totalsize, off_struct, off_strings, off_rsv, ver, comp, boot_cpu, sz_strings, sz_struct = (
        struct.unpack_from(">10I", dtb, 0)
    )
    if magic != FDT_MAGIC or totalsize != len(dtb):
        raise RuntimeError(f"Invalid FDT header: magic=0x{magic:08x} totalsize={totalsize} len={len(dtb)}")
    strings = dtb[off_strings : off_strings + sz_strings]
    struct_blk = dtb[off_struct : off_struct + sz_struct]
    new_val = new_bootargs.encode("utf-8") + b"\x00"
    new_val_padded = pad_to(new_val, 4)

    out_struct = bytearray()
    pos = 0
    end = len(struct_blk)
    path: list[str] = []
    replaced = False

    while pos < end:
        (tok,) = struct.unpack_from(">I", struct_blk, pos)
        pos += 4
        out_struct.extend(struct.pack(">I", tok))
        if tok == FDT_BEGIN_NODE:
            nul = struct_blk.index(b"\x00", pos)
            name = struct_blk[pos:nul].decode("ascii", "replace")
            nxt = align(nul + 1, 4)
            out_struct.extend(struct_blk[pos:nxt])
            pos = nxt
            path.append(name)
        elif tok == FDT_END_NODE:
            path.pop()
        elif tok == FDT_PROP:
            plen, nameoff = struct.unpack_from(">II", struct_blk, pos)
            pos += 8
            val_end = align(pos + plen, 4)
            pnul = strings.index(b"\x00", nameoff)
            pname = strings[nameoff:pnul].decode("ascii", "replace")
            if path == ["", "chosen"] and pname == "bootargs":
                out_struct.extend(struct.pack(">II", len(new_val), nameoff))
                out_struct.extend(new_val_padded)
                replaced = True
            else:
                out_struct.extend(struct.pack(">II", plen, nameoff))
                out_struct.extend(struct_blk[pos:val_end])
            pos = val_end
        elif tok == FDT_NOP:
            continue
        elif tok == FDT_END:
            break
        else:
            raise RuntimeError(f"Unknown FDT token {tok}")

    if not replaced:
        raise RuntimeError("FDT missing /chosen/bootargs property")

    new_sz_struct = len(out_struct)
    delta = new_sz_struct - sz_struct
    if off_strings < off_struct:
        raise RuntimeError("Unsupported FDT layout: strings precede struct")

    prefix = bytearray(dtb[:off_struct])
    mid = dtb[off_struct + sz_struct : off_strings]
    suffix = dtb[off_strings:]
    new_off_strings = off_strings + delta
    new_totalsize = totalsize + delta
    struct.pack_into(">I", prefix, 4, new_totalsize)
    struct.pack_into(">I", prefix, 12, new_off_strings)
    struct.pack_into(">I", prefix, 36, new_sz_struct)
    res = bytes(prefix) + bytes(out_struct) + mid + suffix
    assert len(res) == new_totalsize
    return res


def trim_dtbs(
    dtb_blob: bytes,
    keep_tokens: set[str],
    do_trim: bool,
    expected_count: int | None,
    cmdline_size: int,
    fixed_overhead: int,
) -> tuple[bytes, list[dict]]:
    """Parse concatenated DTBs, optionally filter /chosen/bootargs via whitelist, verify cmdline budget."""
    fdtget = shutil.which("fdtget")
    fdtput = shutil.which("fdtput")
    out_blobs: list[bytes] = []
    report: list[dict] = []
    off = 0
    idx = 0

    with tempfile.TemporaryDirectory(prefix="v2_dtb_") as tmp_dir:
        while off + 8 <= len(dtb_blob):
            magic, totalsize = struct.unpack_from(">II", dtb_blob, off)
            if magic != FDT_MAGIC:
                raise RuntimeError(f"Bad FDT magic at offset 0x{off:x}: 0x{magic:08x}")
            if off + totalsize > len(dtb_blob):
                raise RuntimeError(f"DTB#{idx} truncated at offset 0x{off:x}")

            single = dtb_blob[off : off + totalsize]
            if fdtget and fdtput:
                dtb_path = os.path.join(tmp_dir, f"dtb_{idx}.dtb")
                Path(dtb_path).write_bytes(single)
                orig_ba = subprocess.check_output(
                    [fdtget, dtb_path, "/chosen", "bootargs"], text=True
                ).strip()
            else:
                dtb_path = None
                orig_ba = _fdt_read_chosen_bootargs_pure(single).strip()

            if do_trim:
                new_tokens = [t for t in orig_ba.split() if t in keep_tokens]
                if not new_tokens:
                    raise RuntimeError(f"DTB#{idx} bootargs became empty after whitelist filtering")
                new_ba = " ".join(new_tokens)
                if dtb_path and fdtput and fdtget:
                    subprocess.run(
                        [fdtput, "-t", "s", dtb_path, "/chosen", "bootargs", new_ba],
                        check=True,
                    )
                    mod_dtb = Path(dtb_path).read_bytes()
                    verify_ba = subprocess.check_output(
                        [fdtget, dtb_path, "/chosen", "bootargs"], text=True
                    ).strip()
                else:
                    mod_dtb = _fdt_set_chosen_bootargs_pure(single, new_ba)
                    verify_ba = _fdt_read_chosen_bootargs_pure(mod_dtb).strip()
                if verify_ba != new_ba:
                    raise RuntimeError(f"DTB#{idx} bootargs readback mismatch")
            else:
                new_ba = orig_ba
                mod_dtb = single

            mod_magic, mod_size = struct.unpack_from(">II", mod_dtb, 0)
            if mod_magic != FDT_MAGIC or mod_size != len(mod_dtb):
                raise RuntimeError(
                    f"Modified DTB#{idx} invalid: magic=0x{mod_magic:08x} totalsize={mod_size} len={len(mod_dtb)}"
                )

            est_cmdline = fixed_overhead + len(new_ba)
            max_usable = cmdline_size - 1
            if est_cmdline > max_usable:
                raise RuntimeError(
                    f"DTB#{idx} estimated /proc/cmdline ({est_cmdline} B) exceeds kernel limit "
                    f"{max_usable} B (COMMAND_LINE_SIZE={cmdline_size})"
                )

            report.append(
                {
                    "index": idx,
                    "orig_size": totalsize,
                    "new_size": mod_size,
                    "orig_bootargs_len": len(orig_ba),
                    "new_bootargs_len": len(new_ba),
                    "est_cmdline_len": est_cmdline,
                    "bootargs": new_ba,
                }
            )
            out_blobs.append(mod_dtb)
            off += totalsize
            idx += 1

    if off != len(dtb_blob):
        raise RuntimeError(f"Unparsed trailing DTB bytes: {len(dtb_blob) - off}")
    if expected_count is not None and idx != expected_count:
        raise RuntimeError(f"Expected {expected_count} DTBs, found {idx}")

    return b"".join(out_blobs), report


# ---------------------------------------------------------------------------
# Pure-Python unsigned AVB 1.0 hash footer writer (fallback when avbtool absent)
# ---------------------------------------------------------------------------
def add_avb_hash_footer_pure(
    image_path: str,
    partition_name: str,
    partition_size: int,
    salt: bytes | None = None,
) -> None:
    """Append an AVB 1.0 Algorithm=NONE SHA-256 hash footer matching libavb/avbtool."""
    raw = Path(image_path).read_bytes()
    orig_size = len(raw)
    if orig_size + 4096 > partition_size:
        raise RuntimeError(f"Image too large ({orig_size} B) for partition_size={partition_size}")

    salt_bytes = salt if salt is not None else secrets.token_bytes(32)
    digest = hashlib.sha256(salt_bytes + raw).digest()
    pname_bytes = partition_name.encode("utf-8")

    # AvbHashDescriptor (tag=2) per external/avb/libavb/avb_hash_descriptor.h:
    #   uint64_t tag (2); uint64_t num_bytes_following;
    #   uint64_t image_size; uint8_t hash_algorithm[32];
    #   uint32_t partition_name_len; uint32_t salt_len; uint32_t digest_len; uint32_t flags;
    #   uint8_t reserved[60];
    body = (
        struct.pack(
            ">Q32sIIII60s",
            orig_size,
            b"sha256".ljust(32, b"\x00"),
            len(pname_bytes),
            len(salt_bytes),
            len(digest),
            0,
            b"\x00" * 60,
        )
        + pname_bytes
        + salt_bytes
        + digest
    )
    body_padded = pad_to(body, 8)
    desc = struct.pack(">QQ", 2, len(body_padded)) + body_padded
    aux_block = pad_to(desc, 64)

    # Exact AvbVBMetaImageHeader (256 bytes, big-endian) per avb_vbmeta_image.h:
    # 0..4: magic ("AVB0")
    # 4..8: required_libavb_version_major (1)
    # 8..12: required_libavb_version_minor (0)
    # 12..20: authentication_data_block_size (0)
    # 20..28: auxiliary_data_block_size (len(aux_block))
    # 28..32: algorithm_type (0 = NONE)
    # 32..96: 8 x uint64 (hash/sig/pk/pk_meta off+sz = 0)
    # 96..104: descriptors_offset (0)
    # 104..112: descriptors_size (len(desc))
    # 112..120: rollback_index (0)
    # 120..124: flags (0)
    # 124..128: rollback_index_location (0)
    # 128..176: release_string (48 bytes, NUL-terminated)
    # 176..256: reserved (80 zero bytes)
    vbmeta_hdr = (
        struct.pack(
            ">4sIIQQI8QQQQII48s80s",
            b"AVB0",
            1,
            0,
            0,
            len(aux_block),
            0,
            0, 0, 0, 0, 0, 0, 0, 0,
            0,
            len(desc),
            0,
            0,
            0,
            b"repack-v2.py 1.0".ljust(48, b"\x00"),
            b"\x00" * 80,
        )
    )
    assert len(vbmeta_hdr) == 256
    vbmeta_blob = vbmeta_hdr + aux_block
    vbmeta_offset = align(orig_size, 4096)
    vbmeta_size = len(vbmeta_blob)
    if vbmeta_offset + vbmeta_size + 64 > partition_size:
        raise RuntimeError("VBMeta + footer exceeds partition_size")

    # AvbFooter (64 bytes at partition_size - 64):
    # magic="AVBf", version_major=1, version_minor=0, orig_img_sz, vbmeta_off, vbmeta_sz, reserved[28]
    footer = struct.pack(
        ">4sIIQQQ28s",
        b"AVBf",
        1,
        0,
        orig_size,
        vbmeta_offset,
        vbmeta_size,
        b"\x00" * 28,
    )
    assert len(footer) == 64

    with open(image_path, "wb") as f:
        f.write(raw)
        if vbmeta_offset > orig_size:
            f.write(b"\x00" * (vbmeta_offset - orig_size))
        f.write(vbmeta_blob)
        pad_tail = partition_size - 64 - (vbmeta_offset + vbmeta_size)
        f.write(b"\x00" * pad_tail)
        f.write(footer)


def attach_avb_footer(
    image_path: str,
    partition_name: str,
    partition_size: int,
    avbtool_path: str | None = None,
    salt_hex: str | None = None,
    allow_pure_fallback: bool = True,
) -> str:
    tool = find_avbtool(avbtool_path)
    if tool:
        cmd = [
            tool,
            "add_hash_footer",
            "--image",
            image_path,
            "--partition_name",
            partition_name,
            "--partition_size",
            str(partition_size),
        ]
        if salt_hex:
            cmd.extend(["--salt", salt_hex])
        if tool.endswith(".py"):
            cmd = [sys.executable] + cmd
        subprocess.run(cmd, check=True)
        return f"avbtool ({tool})"
    if allow_pure_fallback:
        salt = bytes.fromhex(salt_hex) if salt_hex else None
        add_avb_hash_footer_pure(image_path, partition_name, partition_size, salt=salt)
        return "pure-python AVB 1.0 fallback"
    raise RuntimeError("avbtool not found in PATH")


# ---------------------------------------------------------------------------
# Extraction helpers (Header v4 recovery, boot, vendor_boot, dtbo, ARM64 kernel)
# ---------------------------------------------------------------------------
def inspect_and_normalize_kernel(kernel_raw: bytes) -> tuple[bytes, int, int, int]:
    """Return (kernel_gz, decomp_size, arm64_text_offset, arm64_image_size)."""
    if kernel_raw[:2] == b"\x1f\x8b":
        kernel_gz = kernel_raw
        decomp = gzip.decompress(kernel_gz)
    elif len(kernel_raw) >= 64 and kernel_raw[56:60] == b"ARMd":
        decomp = kernel_raw
        kernel_gz = gzip.compress(kernel_raw, compresslevel=9, mtime=0)
    else:
        raise RuntimeError(f"Unsupported kernel format (magic={kernel_raw[:8].hex()}); expected gzip or ARM64 Image")

    if len(decomp) < 64 or decomp[56:60] != b"ARMd":
        raise RuntimeError("Decompressed kernel missing ARM64 Image magic 'ARMd' at offset 0x38")
    text_offset, image_size = struct.unpack_from("<QQ", decomp, 8)
    if image_size == 0:
        image_size = len(decomp)
    return kernel_gz, len(decomp), text_offset, image_size


def extract_recovery_ramdisk_from_v4(path: str) -> bytes:
    with open(path, "rb") as f:
        hdr = f.read(4096)
        if hdr[:8] != b"ANDROID!":
            raise RuntimeError(f"{path}: not an ANDROID! boot/recovery image")
        hdr_ver = struct.unpack_from("<I", hdr, 40)[0]
        if hdr_ver not in (3, 4):
            raise RuntimeError(f"{path}: expected Header v3/v4 recovery image, got v{hdr_ver}")
        k_sz, r_sz = struct.unpack_from("<II", hdr, 8)
        if r_sz == 0:
            raise RuntimeError(f"{path}: ramdisk_size is 0")
        r_off = 4096 + align(k_sz, 4096)
        f.seek(r_off)
        rd = f.read(r_sz)
    if rd[:4] != LZ4_LEGACY_MAGIC:
        raise RuntimeError(f"{path}: recovery ramdisk is not legacy LZ4 (magic={rd[:4].hex()})")
    return rd


def extract_kernel_from_boot(path: str) -> bytes:
    with open(path, "rb") as f:
        hdr = f.read(4096)
        if hdr[:8] != b"ANDROID!":
            raise RuntimeError(f"{path}: not an ANDROID! boot image")
        hdr_ver = struct.unpack_from("<I", hdr, 40)[0]
        if hdr_ver in (3, 4):
            (k_sz,) = struct.unpack_from("<I", hdr, 8)
            page_sz = 4096
        elif hdr_ver in (0, 1, 2):
            k_sz, _, _, _, _, _, _, page_sz = struct.unpack_from("<8I", hdr, 8)
        else:
            raise RuntimeError(f"{path}: unsupported boot header version {hdr_ver}")
        if k_sz == 0:
            raise RuntimeError(f"{path}: kernel_size is 0")
        f.seek(page_sz)
        return f.read(k_sz)


def extract_from_vendor_boot(path: str) -> tuple[bytes, bytes]:
    with open(path, "rb") as f:
        hdr = f.read(4096)
        if hdr[:8] != b"VNDRBOOT":
            raise RuntimeError(f"{path}: not a VNDRBOOT image")
        vb_ver, page_sz = struct.unpack_from("<II", hdr, 8)
        if vb_ver not in (3, 4):
            raise RuntimeError(f"{path}: expected vendor_boot v3/v4, got v{vb_ver}")
        (vr_sz,) = struct.unpack_from("<I", hdr, 24)
        vb_hdr_sz, dtb_sz = struct.unpack_from("<II", hdr, 2096)
        vr_off = align(vb_hdr_sz, page_sz)
        dtb_off = vr_off + align(vr_sz, page_sz)
        f.seek(vr_off)
        vendor_rd = f.read(vr_sz)
        f.seek(dtb_off)
        dtb_blob = f.read(dtb_sz)
    if vendor_rd[:4] != LZ4_LEGACY_MAGIC:
        raise RuntimeError(f"{path}: vendor_ramdisk is not legacy LZ4 (magic={vendor_rd[:4].hex()})")
    return vendor_rd, dtb_blob


def extract_rec_dtbo(path: str) -> bytes:
    with open(path, "rb") as f:
        hdr = f.read(32)
        magic, total_sz, _hdr_sz, _entry_sz, entry_cnt = struct.unpack_from(">5I", hdr, 0)
        if magic != DTBO_MAGIC:
            raise RuntimeError(f"{path}: bad DTBO magic 0x{magic:08x} (expected 0x{DTBO_MAGIC:08x})")
        if entry_cnt == 0 or total_sz < 32:
            raise RuntimeError(f"{path}: invalid DTBO table (entries={entry_cnt}, total_size={total_sz})")
        f.seek(0)
        data = f.read(total_sz)
    if len(data) != total_sz:
        raise RuntimeError(f"{path}: truncated DTBO ({len(data)} < {total_sz})")
    return data


def build_bootconfig_text(spec: dict[str, str]) -> str:
    entries = [
        ("androidboot.hardware", spec["V2_BOOTCONFIG_HARDWARE"]),
        ("androidboot.memcg", spec["V2_BOOTCONFIG_MEMCG"]),
        ("androidboot.usbcontroller", spec["V2_BOOTCONFIG_USBCONTROLLER"]),
        ("androidboot.mode", spec["V2_BOOTCONFIG_MODE"]),
        ("androidboot.prjname", spec["V2_BOOTCONFIG_PRJNAME"]),
    ]
    text = "".join(f'{k} = "{v}"\n' for k, v in entries)
    forbidden = [t.strip().lower() for t in spec.get("V2_BOOTCONFIG_FORBIDDEN", "chipid chipecid").split() if t.strip()]
    low = text.lower()
    for bad in forbidden:
        if bad in low:
            raise RuntimeError(f"Forbidden key '{bad}' detected in public bootconfig!")
    return text


def build_bootconfig_trailer_final_style(lz4_ramdisk: bytes, bc_text_str: str, forbidden: list[str]) -> bytes:
    """Build #BOOTCONFIG\\n trailer with verified build_v2_final.py alignment:
    no padding bytes after LZ4 stream; NUL-pad bc_data so (len(lz4) + len(bc_data)) % 4 == 0.
    """
    low = bc_text_str.lower()
    for bad in forbidden:
        if bad in low:
            raise RuntimeError(f"Forbidden personal key '{bad}' found in bootconfig")
    bc_text = bc_text_str.encode("ascii")
    bc_data = bc_text + b"\x00"
    pad_len = (4 - ((len(lz4_ramdisk) + len(bc_data)) % 4)) % 4
    bc_data += b"\x00" * pad_len
    bc_csum = sum(bc_data) & 0xFFFFFFFF
    trailer = bc_data + struct.pack("<2I", len(bc_data), bc_csum) + BOOTCONFIG_MAGIC
    assert (len(lz4_ramdisk) + len(trailer)) % 4 == 0
    return trailer


def build_v2_image(
    *,
    kernel_raw: bytes,
    vendor_ramdisk_lz4: bytes,
    recovery_ramdisk_lz4: bytes,
    rec_dtbo: bytes,
    dtb_blob: bytes,
    output_path: str,
    spec: dict[str, str],
    trim_dtb: bool,
    cmdline_size: int,
    expected_dtb_count: int | None,
    bootconfig_text: str | None = None,
    avbtool_path: str | None = None,
    avb_salt_hex: str | None = None,
    allow_pure_lz4: bool = False,
) -> dict:
    page_sz = int(spec["V2_PAGE_SIZE"], 0)
    hdr_sz = int(spec["V2_HEADER_SIZE"], 0)
    hdr_ver = int(spec["V2_HEADER_VERSION"], 0)
    part_sz = int(spec["V2_PARTITION_SIZE"], 0)
    part_name = spec["V2_PARTITION_NAME"]
    os_ver_raw = int(spec["V2_OS_VERSION_RAW"], 0)

    k_addr = int(spec["V2_KERNEL_ADDR"], 0)
    r_addr = int(spec["V2_RAMDISK_ADDR"], 0)
    s_addr = int(spec["V2_SECOND_ADDR"], 0)
    t_addr = int(spec["V2_TAGS_ADDR"], 0)
    dtb_addr = int(spec["V2_DTB_ADDR"], 0)
    hdr_cmd = spec["V2_HEADER_CMDLINE"]
    fixed_overhead = int(spec["V2_CMDLINE_FIXED_OVERHEAD"], 0)
    keep_tokens = set(spec["V2_DTB_BOOTARGS_KEEP"].split())
    forbidden = [t.lower() for t in spec["V2_BOOTCONFIG_FORBIDDEN"].split() if t.strip()]

    cmd_bytes = hdr_cmd.encode("ascii")
    if len(cmd_bytes) >= 511:
        raise RuntimeError(f"Header v2 cmdline too long ({len(cmd_bytes)} B)")

    # 1. Kernel normalization + ARM64 image_size check
    kernel_gz, k_decomp_sz, k_text_off, k_img_sz = inspect_and_normalize_kernel(kernel_raw)
    k_runtime_span = max(len(kernel_gz), k_decomp_sz, k_img_sz)
    if t_addr >= k_addr:
        raise RuntimeError(f"tags_addr (0x{t_addr:x}) >= kernel_addr (0x{k_addr:x})")
    if k_addr + k_runtime_span >= r_addr:
        raise RuntimeError(
            f"Kernel overlaps ramdisk in RAM: 0x{k_addr:x} + 0x{k_runtime_span:x} "
            f"(ARM64 image_size=0x{k_img_sz:x}) = 0x{k_addr + k_runtime_span:x} >= 0x{r_addr:x}"
        )

    # 2. Validate DTBO table header
    d_magic, d_total_sz, _, _, d_entries = struct.unpack_from(">5I", rec_dtbo, 0)
    if d_magic != DTBO_MAGIC or d_total_sz != len(rec_dtbo) or d_entries == 0:
        raise RuntimeError(
            f"Invalid rec_dtbo: magic=0x{d_magic:08x} total_size={d_total_sz} len={len(rec_dtbo)} entries={d_entries}"
        )

    # 3. Concatenate vendor_ramdisk + recovery_ramdisk cpio streams -> legacy LZ4
    vendor_cpio = lz4_decompress(vendor_ramdisk_lz4, allow_pure_fallback=allow_pure_lz4)
    recovery_cpio = lz4_decompress(recovery_ramdisk_lz4, allow_pure_fallback=allow_pure_lz4)
    combined_cpio = pad_to(vendor_cpio, 4) + pad_to(recovery_cpio, 4)
    lz4_ramdisk = lz4_compress_legacy(combined_cpio, allow_pure_fallback=allow_pure_lz4)

    # 4. Append #BOOTCONFIG\n trailer (build_v2_final.py alignment)
    bc_str = bootconfig_text if bootconfig_text is not None else build_bootconfig_text(spec)
    bc_trailer = build_bootconfig_trailer_final_style(lz4_ramdisk, bc_str, forbidden)
    final_ramdisk = lz4_ramdisk + bc_trailer
    assert len(final_ramdisk) % 4 == 0

    if r_addr + len(final_ramdisk) >= dtb_addr:
        raise RuntimeError(
            f"Ramdisk overlaps DTB in RAM: 0x{r_addr:x} + 0x{len(final_ramdisk):x} = "
            f"0x{r_addr + len(final_ramdisk):x} >= 0x{dtb_addr:x}"
        )

    # 5. Trim & validate DTBs
    new_dtb, dtb_report = trim_dtbs(
        dtb_blob,
        keep_tokens=keep_tokens,
        do_trim=trim_dtb,
        expected_count=expected_dtb_count,
        cmdline_size=cmdline_size,
        fixed_overhead=fixed_overhead,
    )

    # 6. Build Header v2 (1660 B inside 4096 B page)
    k_sz = len(kernel_gz)
    r_sz = len(final_ramdisk)
    s_sz = 0
    dtbo_sz = len(rec_dtbo)
    dtb_sz = len(new_dtb)
    dtbo_off = page_sz + align(k_sz, page_sz) + align(r_sz, page_sz)

    hdr = bytearray(page_sz)
    hdr[0:8] = b"ANDROID!"
    struct.pack_into(
        "<10I",
        hdr,
        8,
        k_sz,
        k_addr,
        r_sz,
        r_addr,
        s_sz,
        s_addr,
        t_addr,
        page_sz,
        hdr_ver,
        os_ver_raw,
    )
    # name[16] at 48..64 stays NUL
    hdr[64 : 64 + 512] = cmd_bytes.ljust(512, b"\x00")
    # id[32] at 576..608: SHA-1 digest of sections (standard mkbootimg convention)
    sha1 = hashlib.sha1()
    for part in (kernel_gz, final_ramdisk, b"", rec_dtbo, new_dtb):
        sha1.update(part)
        sha1.update(struct.pack("<I", len(part)))
    hdr[576 : 576 + 20] = sha1.digest()
    hdr[608 : 608 + 1024] = b"\x00" * 1024
    struct.pack_into("<IQIIQ", hdr, 1632, dtbo_sz, dtbo_off, hdr_sz, dtb_sz, dtb_addr)

    out_raw = (
        bytes(hdr)
        + pad_to(kernel_gz, page_sz)
        + pad_to(final_ramdisk, page_sz)
        + pad_to(rec_dtbo, page_sz)
        + pad_to(new_dtb, page_sz)
    )
    if len(out_raw) + 4096 > part_sz:
        raise RuntimeError(f"Raw image ({len(out_raw)} B) exceeds 100 MiB partition budget ({part_sz} B)")

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    Path(output_path).write_bytes(out_raw)
    raw_sha256 = sha256_bytes(out_raw)

    avb_backend = attach_avb_footer(
        output_path,
        partition_name=part_name,
        partition_size=part_sz,
        avbtool_path=avbtool_path,
        salt_hex=avb_salt_hex,
    )
    final_sz = os.path.getsize(output_path)
    if final_sz != part_sz:
        raise RuntimeError(f"Final image size mismatch: {final_sz} != {part_sz}")

    return {
        "output": output_path,
        "final_size": final_sz,
        "raw_size": len(out_raw),
        "raw_sha256": raw_sha256,
        "kernel_gz_size": k_sz,
        "kernel_decomp_size": k_decomp_sz,
        "kernel_arm64_image_size": k_img_sz,
        "ramdisk_lz4_size": len(lz4_ramdisk),
        "bootconfig_trailer_size": len(bc_trailer),
        "ramdisk_final_size": r_sz,
        "rec_dtbo_size": dtbo_sz,
        "dtb_size": dtb_sz,
        "dtb_report": dtb_report,
        "avb_backend": avb_backend,
    }


def load_blobs_from_dir(blobs_dir: str) -> tuple[bytes, bytes, bytes, bytes, dict]:
    bdir = Path(blobs_dir)
    manifest_path = bdir / "manifest.json"
    if not manifest_path.is_file():
        raise RuntimeError(f"Missing manifest.json in {blobs_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files_meta = manifest.get("files", {})
    loaded = {}
    for fname in ("kernel.gz", "vendor_ramdisk.lz4", "rec_dtbo.img", "dtb.img"):
        fp = bdir / fname
        if not fp.is_file():
            raise RuntimeError(f"Missing blob {fname} in {blobs_dir}")
        data = fp.read_bytes()
        meta = files_meta.get(fname)
        if not meta or "sha256" not in meta:
            raise RuntimeError(f"manifest.json missing sha256 entry for {fname}")
        if "size" in meta and len(data) != int(meta["size"]):
            raise RuntimeError(f"{fname}: size mismatch ({len(data)} != {meta['size']})")
        actual_sha = sha256_bytes(data)
        if actual_sha != meta["sha256"]:
            raise RuntimeError(f"{fname}: SHA-256 mismatch ({actual_sha} != {meta['sha256']})")
        loaded[fname] = data
    return (
        loaded["kernel.gz"],
        loaded["vendor_ramdisk.lz4"],
        loaded["rec_dtbo.img"],
        loaded["dtb.img"],
        manifest,
    )


# ---------------------------------------------------------------------------
# Offline synthetic --self-test (for CI dry_run with zero network access)
# ---------------------------------------------------------------------------
def _make_newc_entry(ino: int, mode: int, name: str, data: bytes) -> bytes:
    name_b = name.encode("utf-8") + b"\x00"
    hdr = (
        f"070701{ino:08x}{mode:08x}{0:08x}{0:08x}{1:08x}{0:08x}"
        f"{len(data):08x}{0:08x}{0:08x}{0:08x}{0:08x}{len(name_b):08x}{0:08x}"
    ).encode("ascii")
    return pad_to(hdr + name_b, 4) + pad_to(data, 4)


def _make_synthetic_dtb(model: str, bootargs: str) -> bytes:
    """Build a valid minimal FDT binary with /model and /chosen/bootargs."""
    strtab = b"model\x00bootargs\x00"
    off_model = 0
    off_bootargs = 6

    sb = bytearray()
    # root node ""
    sb.extend(struct.pack(">I", FDT_BEGIN_NODE))
    sb.extend(pad_to(b"\x00", 4))
    m_b = model.encode("ascii") + b"\x00"
    sb.extend(struct.pack(">III", FDT_PROP, len(m_b), off_model))
    sb.extend(pad_to(m_b, 4))
    # child node "chosen"
    sb.extend(struct.pack(">I", FDT_BEGIN_NODE))
    sb.extend(pad_to(b"chosen\x00", 4))
    ba_b = bootargs.encode("ascii") + b"\x00"
    sb.extend(struct.pack(">III", FDT_PROP, len(ba_b), off_bootargs))
    sb.extend(pad_to(ba_b, 4))
    sb.extend(struct.pack(">I", FDT_END_NODE))
    sb.extend(struct.pack(">I", FDT_END_NODE))
    sb.extend(struct.pack(">I", FDT_END))

    hdr_sz = 40
    rsv_map = b"\x00" * 16  # terminating (0, 0) entry
    off_rsv = hdr_sz
    off_struct = off_rsv + len(rsv_map)
    off_strings = off_struct + len(sb)
    totalsize = off_strings + len(strtab)

    hdr = struct.pack(
        ">10I",
        FDT_MAGIC,
        totalsize,
        off_struct,
        off_strings,
        off_rsv,
        17,  # version
        16,  # last_comp_version
        0,   # boot_cpuid_phys
        len(strtab),
        len(sb),
    )
    return hdr + rsv_map + bytes(sb) + strtab


def run_self_test(spec: dict[str, str]) -> None:
    print("=== Running repack-v2.py offline --self-test ===")
    with tempfile.TemporaryDirectory(prefix="repack_v2_selftest_") as td:
        tdp = Path(td)
        # 1. Synthetic ARM64 Image (64 KiB, image_size = 0x100000 = 1 MiB)
        img_raw = bytearray(65536)
        struct.pack_into("<QQ", img_raw, 8, 0, 0x100000)
        img_raw[56:60] = b"ARMd"
        kernel_gz = gzip.compress(bytes(img_raw), compresslevel=9, mtime=0)

        # Synthetic boot.img v4 containing uncompressed ARM64 Image
        bhdr = bytearray(4096)
        bhdr[0:8] = b"ANDROID!"
        struct.pack_into("<4I", bhdr, 8, len(img_raw), 0, 0x1A00019B, 1580)
        struct.pack_into("<I", bhdr, 40, 4)
        boot_img = tdp / "boot.img"
        boot_img.write_bytes(bytes(bhdr) + pad_to(bytes(img_raw), 4096))

        # 2. Synthetic vendor_ramdisk + recovery_ramdisk (legacy LZ4)
        v_cpio = (
            _make_newc_entry(1, 0o100644, "lib/modules/fake_ufs.ko", b"\x7fELFfakeko")
            + _make_newc_entry(0, 0, "TRAILER!!!", b"")
        )
        r_cpio = (
            _make_newc_entry(2, 0o100755, "system/bin/recovery", b"\x7fELFrecovery")
            + _make_newc_entry(0, 0, "TRAILER!!!", b"")
        )
        v_lz4 = lz4_compress_legacy(v_cpio, allow_pure_fallback=True)
        r_lz4 = lz4_compress_legacy(r_cpio, allow_pure_fallback=True)

        # Synthetic recovery_v4.img
        rhdr = bytearray(4096)
        rhdr[0:8] = b"ANDROID!"
        struct.pack_into("<4I", rhdr, 8, 0, len(r_lz4), 0x1A00019B, 1580)
        struct.pack_into("<I", rhdr, 40, 4)
        rec_v4 = tdp / "recovery_v4.img"
        rec_v4.write_bytes(bytes(rhdr) + pad_to(r_lz4, 4096))

        # 3. Synthetic 5 DTBs with stock-length debug bootargs
        long_ba = (
            "console=ttynull loglevel=6 kpti=0 log_buf_len=1M kernel.panic_on_rcu_stall=1 "
            "service_locator.enable=1 msm_rtb.filter=0x237 rcupdate.rcu_expedited=1 "
            "ftrace_dump_on_oops swiotlb=noforce loop.max_part=7 fw_devlink.strict=1 "
            "allow_mismatched_32bit_el0 kasan=off pcie_ports=compat disable_dma32=on "
            "no-steal-acc cgroup.memory=nokmem,nosocket"
        )
        dtb_blob = b"".join(_make_synthetic_dtb(f"Synthetic Kalama #{i}", long_ba) for i in range(5))

        # Synthetic vendor_boot.img v4
        vhdr = bytearray(4096)
        vhdr[0:8] = b"VNDRBOOT"
        struct.pack_into("<II", vhdr, 8, 4, 4096)
        struct.pack_into("<I", vhdr, 24, len(v_lz4))
        struct.pack_into("<IIQ", vhdr, 2096, 2128, len(dtb_blob), 0x01F00000)
        vboot_img = tdp / "vendor_boot.img"
        vboot_img.write_bytes(bytes(vhdr) + pad_to(v_lz4, 4096) + pad_to(dtb_blob, 4096))

        # 4. Synthetic dtbo.img (dt_table_header + 1 dummy 32-byte entry)
        dtbo_body = b"\x00" * 64
        dtbo_total = 32 + 32 + len(dtbo_body)
        dtbo_bytes = struct.pack(">8I", DTBO_MAGIC, dtbo_total, 32, 32, 1, 32, 4096, 0) + (b"\x00" * 32) + dtbo_body
        dtbo_img = tdp / "dtbo.img"
        dtbo_img.write_bytes(dtbo_bytes + b"\x00" * 4096)

        # 5. Prepare blobs-dir + manifest.json
        bdir = tdp / "blobs"
        bdir.mkdir()
        (bdir / "kernel.gz").write_bytes(kernel_gz)
        (bdir / "vendor_ramdisk.lz4").write_bytes(v_lz4)
        (bdir / "rec_dtbo.img").write_bytes(dtbo_bytes)
        (bdir / "dtb.img").write_bytes(dtb_blob)
        manifest = {
            "schema_version": 1,
            "kernel": {"cmdline_size": 2048, "trim_dtb_bootargs": True},
            "files": {
                fn: {"size": (bdir / fn).stat().st_size, "sha256": sha256_bytes((bdir / fn).read_bytes())}
                for fn in ("kernel.gz", "vendor_ramdisk.lz4", "rec_dtbo.img", "dtb.img")
            },
        }
        (bdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        # Test A: --blobs-dir path
        out_a = str(tdp / "out_blobs.img")
        k_b, vr_b, dtbo_b, dtb_b, m_b = load_blobs_from_dir(str(bdir))
        res_a = build_v2_image(
            kernel_raw=k_b,
            vendor_ramdisk_lz4=vr_b,
            recovery_ramdisk_lz4=extract_recovery_ramdisk_from_v4(str(rec_v4)),
            rec_dtbo=dtbo_b,
            dtb_blob=dtb_b,
            output_path=out_a,
            spec=spec,
            trim_dtb=bool(m_b["kernel"]["trim_dtb_bootargs"]),
            cmdline_size=int(m_b["kernel"]["cmdline_size"]),
            expected_dtb_count=5,
            avb_salt_hex="00" * 32,
            allow_pure_lz4=True,
        )

        # Test B: --from-dumps path (must produce byte-identical raw image AND final image with same salt)
        out_b = str(tdp / "out_dumps.img")
        vr_d, dtb_d = extract_from_vendor_boot(str(vboot_img))
        res_b = build_v2_image(
            kernel_raw=extract_kernel_from_boot(str(boot_img)),
            vendor_ramdisk_lz4=vr_d,
            recovery_ramdisk_lz4=extract_recovery_ramdisk_from_v4(str(rec_v4)),
            rec_dtbo=extract_rec_dtbo(str(dtbo_img)),
            dtb_blob=dtb_d,
            output_path=out_b,
            spec=spec,
            trim_dtb=True,
            cmdline_size=2048,
            expected_dtb_count=5,
            avb_salt_hex="00" * 32,
            allow_pure_lz4=True,
        )
        assert res_a["raw_sha256"] == res_b["raw_sha256"], "blobs-dir vs from-dumps raw SHA256 mismatch!"
        assert Path(out_a).read_bytes() == Path(out_b).read_bytes(), "blobs-dir vs from-dumps final image mismatch!"

        # Verify #BOOTCONFIG trailer, LZ4 decompression, trimmed DTB, and AVBf footer
        built = Path(out_a).read_bytes()
        assert len(built) == int(spec["V2_PARTITION_SIZE"])
        r_sz = struct.unpack_from("<I", built, 16)[0]
        k_sz = struct.unpack_from("<I", built, 8)[0]
        r_off = 4096 + align(k_sz, 4096)
        rd = built[r_off : r_off + r_sz]
        assert len(rd) % 4 == 0 and rd[-12:] == BOOTCONFIG_MAGIC
        bc_sz, bc_csum = struct.unpack_from("<2I", rd, len(rd) - 20)
        bc_data = rd[len(rd) - 20 - bc_sz : len(rd) - 20]
        assert bc_data[-1] == 0 and (sum(bc_data) & 0xFFFFFFFF) == bc_csum
        bc_txt = bc_data.rstrip(b"\x00").decode("ascii")
        assert len(bc_txt.splitlines()) == 5
        assert "chipid" not in bc_txt and "chipecid" not in bc_txt and "buildvariant" not in bc_txt
        dec_cpio = lz4_decompress(rd[: len(rd) - 20 - bc_sz], allow_pure_fallback=True)
        assert b"lib/modules/fake_ufs.ko" in dec_cpio and b"system/bin/recovery" in dec_cpio
        assert built[-64:-60] == b"AVBf"
        for d in res_a["dtb_report"]:
            assert "kasan=off" not in d["bootargs"] and "msm_rtb.filter=0x237" not in d["bootargs"]
            assert "console=ttynull" in d["bootargs"] and "fw_devlink.strict=1" in d["bootargs"]

        # Negative test 1: ARM64 image_size overlapping ramdisk must fail
        bad_img = bytearray(img_raw)
        struct.pack_into("<Q", bad_img, 16, 0x05000000)  # 80 MiB > 0x04000000 - 0x8000
        try:
            build_v2_image(
                kernel_raw=bytes(bad_img),
                vendor_ramdisk_lz4=vr_b,
                recovery_ramdisk_lz4=r_lz4,
                rec_dtbo=dtbo_b,
                dtb_blob=dtb_b,
                output_path=str(tdp / "fail_overlap.img"),
                spec=spec,
                trim_dtb=True,
                cmdline_size=2048,
                expected_dtb_count=5,
                allow_pure_lz4=True,
            )
            raise AssertionError("Expected RAM overlap check to fail!")
        except RuntimeError as exc:
            assert "overlaps ramdisk" in str(exc)

        # Negative test 2: personal chipid in bootconfig must fail
        try:
            build_v2_image(
                kernel_raw=k_b,
                vendor_ramdisk_lz4=vr_b,
                recovery_ramdisk_lz4=r_lz4,
                rec_dtbo=dtbo_b,
                dtb_blob=dtb_b,
                output_path=str(tdp / "fail_bc.img"),
                spec=spec,
                trim_dtb=True,
                cmdline_size=2048,
                expected_dtb_count=5,
                bootconfig_text='androidboot.chipid = "deadbeef"\n',
                allow_pure_lz4=True,
            )
            raise AssertionError("Expected forbidden chipid check to fail!")
        except RuntimeError as exc:
            assert "chipid" in str(exc).lower()

    print(f"✓ --self-test PASSED (blobs-dir == from-dumps, AVB={res_a['avb_backend']}, negative checks OK)")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Repack OPPO Find X6 Pro (PGEM10) Header v4 recovery into standalone Header v2."
    )
    parser.add_argument("--spec", help="Path to ci/v2-spec.env (optional; auto-detected)")
    parser.add_argument("--self-test", action="store_true", help="Run offline synthetic self-test and exit")
    parser.add_argument("--v4-recovery", help="Input Header v4 recovery.img (source of recovery_ramdisk)")
    parser.add_argument("--recovery-ramdisk", help="Direct legacy-LZ4 recovery ramdisk (alternative to --v4-recovery)")
    parser.add_argument("--blobs-dir", help="Directory with manifest.json + kernel.gz/vendor_ramdisk.lz4/rec_dtbo.img/dtb.img")
    parser.add_argument(
        "--from-dumps",
        nargs=3,
        metavar=("BOOT_IMG", "VENDOR_BOOT_IMG", "DTBO_IMG"),
        help="BYOB mode: extract kernel, vendor_ramdisk, dtb, rec_dtbo from local dump images",
    )
    parser.add_argument(
        "--from-device",
        action="store_true",
        help="BYOB on-device mode (read-only): read boot/vendor_boot/dtbo from active slot /dev/block/by-name/*",
    )
    parser.add_argument("--slot", help="Slot suffix for --from-device (_a or _b; auto-detected via getprop)")
    parser.add_argument("--kernel", help="Override kernel (gzip Image.gz or uncompressed ARM64 Image)")
    parser.add_argument("--vendor-ramdisk", help="Override vendor_ramdisk (legacy LZ4)")
    parser.add_argument("--dtb", help="Override concatenated DTB blob")
    parser.add_argument("--dtbo", help="Override DTBO image (raw dtbo partition or trimmed rec_dtbo)")
    trim_grp = parser.add_mutually_exclusive_group()
    trim_grp.add_argument("--trim-dtb", action="store_true", help="Force whitelist trimming of DTB /chosen/bootargs")
    trim_grp.add_argument("--no-trim-dtb", action="store_true", help="Disable DTB /chosen/bootargs trimming (e.g. COMMAND_LINE_SIZE=4096)")
    parser.add_argument("--cmdline-size", type=int, help="Override kernel COMMAND_LINE_SIZE (default from manifest or 2048)")
    parser.add_argument("--avbtool", help="Explicit path to avbtool / avbtool.py")
    parser.add_argument("--avb-salt", help="Optional hex salt for deterministic AVB hash footer")
    parser.add_argument("-o", "--output", help="Output path for standalone Header v2 recovery image")

    args = parser.parse_args()
    spec = load_spec(Path(args.spec) if args.spec else None)

    if args.self_test:
        run_self_test(spec)
        return

    if not args.output:
        parser.error("--output is required unless --self-test is set")
    if not args.v4_recovery and not args.recovery_ramdisk:
        parser.error("Provide --v4-recovery or --recovery-ramdisk")

    recovery_rd = (
        Path(args.recovery_ramdisk).read_bytes()
        if args.recovery_ramdisk
        else extract_recovery_ramdisk_from_v4(args.v4_recovery)
    )

    kernel_raw = None
    vendor_rd = None
    rec_dtbo = None
    dtb_blob = None
    manifest = {}

    if args.blobs_dir:
        kernel_raw, vendor_rd, rec_dtbo, dtb_blob, manifest = load_blobs_from_dir(args.blobs_dir)
    elif args.from_dumps:
        boot_p, vboot_p, dtbo_p = args.from_dumps
        kernel_raw = extract_kernel_from_boot(boot_p)
        vendor_rd, dtb_blob = extract_from_vendor_boot(vboot_p)
        rec_dtbo = extract_rec_dtbo(dtbo_p)
    elif args.from_device:
        slot = args.slot
        if not slot:
            slot = subprocess.check_output(["getprop", "ro.boot.slot_suffix"], text=True).strip()
        if slot not in ("_a", "_b"):
            raise RuntimeError(f"Invalid or undetected slot suffix: {slot!r}; pass --slot _a|_b")
        kernel_raw = extract_kernel_from_boot(f"/dev/block/by-name/boot{slot}")
        vendor_rd, dtb_blob = extract_from_vendor_boot(f"/dev/block/by-name/vendor_boot{slot}")
        rec_dtbo = extract_rec_dtbo(f"/dev/block/by-name/dtbo{slot}")

    # Apply individual component overrides (for custom kernel / DTB / DTBO builds)
    if args.kernel:
        kernel_raw = Path(args.kernel).read_bytes()
    if args.vendor_ramdisk:
        vendor_rd = Path(args.vendor_ramdisk).read_bytes()
    if args.dtb:
        dtb_blob = Path(args.dtb).read_bytes()
    if args.dtbo:
        rec_dtbo = extract_rec_dtbo(args.dtbo)

    missing = [
        name
        for name, val in (
            ("kernel", kernel_raw),
            ("vendor_ramdisk", vendor_rd),
            ("rec_dtbo", rec_dtbo),
            ("dtb", dtb_blob),
        )
        if val is None
    ]
    if missing:
        parser.error(f"Missing required components {missing}; provide --blobs-dir, --from-dumps, --from-device, or individual flags")

    k_meta = manifest.get("kernel", {})
    if args.no_trim_dtb:
        trim_dtb = False
    elif args.trim_dtb:
        trim_dtb = True
    else:
        trim_dtb = bool(k_meta.get("trim_dtb_bootargs", True))

    cmdline_size = (
        args.cmdline_size
        if args.cmdline_size is not None
        else int(k_meta.get("cmdline_size", spec["V2_DEFAULT_CMDLINE_SIZE"]))
    )
    expected_dtbs = int(k_meta.get("dtb_count", spec["V2_EXPECTED_DTB_COUNT"]))

    res = build_v2_image(
        kernel_raw=kernel_raw,
        vendor_ramdisk_lz4=vendor_rd,
        recovery_ramdisk_lz4=recovery_rd,
        rec_dtbo=rec_dtbo,
        dtb_blob=dtb_blob,
        output_path=args.output,
        spec=spec,
        trim_dtb=trim_dtb,
        cmdline_size=cmdline_size,
        expected_dtb_count=expected_dtbs,
        avbtool_path=args.avbtool,
        avb_salt_hex=args.avb_salt,
    )

    print(f"=== Built standalone Header v2 recovery: {res['output']} ===")
    print(f"Final size        : {res['final_size']} B (raw {res['raw_size']} B, raw_sha256={res['raw_sha256'][:16]})")
    print(f"Kernel            : gz={res['kernel_gz_size']} B, decomp={res['kernel_decomp_size']} B, ARM64 image_size=0x{res['kernel_arm64_image_size']:x}")
    print(f"Ramdisk           : lz4={res['ramdisk_lz4_size']} B + bootconfig={res['bootconfig_trailer_size']} B = {res['ramdisk_final_size']} B")
    print(f"DTBO / DTB        : rec_dtbo={res['rec_dtbo_size']} B, dtb={res['dtb_size']} B (trim_dtb={trim_dtb}, cmdline_size={cmdline_size})")
    for d in res["dtb_report"]:
        print(
            f"  DTB#{d['index']}: {d['orig_size']} -> {d['new_size']} B | "
            f"bootargs {d['orig_bootargs_len']} -> {d['new_bootargs_len']} B | est /proc/cmdline ~{d['est_cmdline_len']} B"
        )
    print(f"AVB footer        : {res['avb_backend']}")


if __name__ == "__main__":
    main()
