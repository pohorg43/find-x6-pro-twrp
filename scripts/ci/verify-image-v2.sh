#!/usr/bin/env bash
set -euo pipefail

IMAGE_PATH="${1:-}"
CMDLINE_SIZE="${2:-}"

if [ -z "$IMAGE_PATH" ]; then
    echo "Usage: $0 <recovery_v2.img> [cmdline_size]" >&2
    exit 1
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SPEC_FILE="$REPO_ROOT/ci/v2-spec.env"
if [ -f "$SPEC_FILE" ]; then
    # shellcheck source=../../ci/v2-spec.env
    source "$SPEC_FILE"
fi

CMDLINE_SIZE="${CMDLINE_SIZE:-${V2_DEFAULT_CMDLINE_SIZE:-2048}}"

echo "=== Verifying standalone Header v2 recovery image: $IMAGE_PATH ==="
[ -f "$IMAGE_PATH" ] || { echo "ERROR: Image not found: $IMAGE_PATH" >&2; exit 1; }

python3 - "$IMAGE_PATH" "$SPEC_FILE" "$CMDLINE_SIZE" <<'PYEOF'
import gzip
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile

img_path, spec_path, cmdline_size_s = sys.argv[1], sys.argv[2], sys.argv[3]
cmdline_size = int(cmdline_size_s)

spec = {
    "V2_PARTITION_SIZE": "104857600",
    "V2_PARTITION_NAME": "recovery",
    "V2_HEADER_VERSION": "2",
    "V2_HEADER_SIZE": "1660",
    "V2_PAGE_SIZE": "4096",
    "V2_OS_VERSION": "13.0.0",
    "V2_OS_PATCH_LEVEL": "2025-11",
    "V2_HEADER_CMDLINE": "bootconfig",
    "V2_CMDLINE_FIXED_OVERHEAD": "1662",
    "V2_EXPECTED_DTB_COUNT": "5",
    "V2_BOOTCONFIG_FORBIDDEN": "chipid chipecid",
}
if os.path.isfile(spec_path):
    for line in open(spec_path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]
        spec[k.strip()] = v

align = lambda n, p: ((n + p - 1) // p) * p

raw = open(img_path, "rb").read()
part_sz = int(spec["V2_PARTITION_SIZE"], 0)
assert len(raw) == part_sz, f"Image size {len(raw)} != expected {part_sz} (100 MiB)"
print(f"✓ Partition size check PASSED: {len(raw)} B")

# 1. Header v2 check
assert raw[:8] == b"ANDROID!", f"Bad magic: {raw[:8]!r}"
k_sz, k_addr, r_sz, r_addr, s_sz, s_addr, t_addr, page_sz, hdr_ver, os_ver_raw = struct.unpack_from("<10I", raw, 8)
cmdline = raw[64 : 64 + 512].split(b"\x00", 1)[0].decode("ascii")
extra_cmd = raw[608 : 608 + 1024].split(b"\x00", 1)[0].decode("ascii")
dtbo_sz, dtbo_off, hdr_sz, dtb_sz, dtb_addr = struct.unpack_from("<IQIIQ", raw, 1632)

os_a = (os_ver_raw >> 25) & 0x7F
os_b = (os_ver_raw >> 18) & 0x7F
os_c = (os_ver_raw >> 11) & 0x7F
patch_yr = 2000 + ((os_ver_raw >> 4) & 0x7F)
patch_mo = os_ver_raw & 0xF
os_str = f"{os_a}.{os_b}.{os_c}"
patch_str = f"{patch_yr:04d}-{patch_mo:02d}"

assert hdr_ver == int(spec["V2_HEADER_VERSION"]), f"Expected hdr_ver=2, got {hdr_ver}"
assert hdr_sz == int(spec["V2_HEADER_SIZE"]), f"Expected hdr_sz=1660, got {hdr_sz}"
assert page_sz == int(spec["V2_PAGE_SIZE"]), f"Expected page_sz=4096, got {page_sz}"
assert os_str == spec["V2_OS_VERSION"], f"OS version {os_str} != {spec['V2_OS_VERSION']}"
assert patch_str == spec["V2_OS_PATCH_LEVEL"], f"Patch level {patch_str} != {spec['V2_OS_PATCH_LEVEL']}"
assert cmdline == spec["V2_HEADER_CMDLINE"], f"Header cmdline {cmdline!r} != {spec['V2_HEADER_CMDLINE']!r}"
assert extra_cmd == "", f"Non-empty extra_cmdline: {extra_cmd!r}"

k_off = align(hdr_sz, page_sz)
r_off = k_off + align(k_sz, page_sz)
s_off = r_off + align(r_sz, page_sz)
calc_dtbo_off = s_off + align(s_sz, page_sz)
dtb_off = calc_dtbo_off + align(dtbo_sz, page_sz)
assert dtbo_off == calc_dtbo_off, f"rec_dtbo_off mismatch: header=0x{dtbo_off:x} calc=0x{calc_dtbo_off:x}"
print(f"✓ Header v2 validated: ver={hdr_ver}, os={os_str}/{patch_str}, cmdline={cmdline!r}, dtbo_off=0x{dtbo_off:x}")

# 2. Kernel decompression & RAM overlap check (including ARM64 image_size)
kernel = raw[k_off : k_off + k_sz]
assert kernel[:2] == b"\x1f\x8b", f"Kernel is not gzip (magic={kernel[:4].hex()})"
k_decomp = gzip.decompress(kernel)
assert len(k_decomp) >= 64 and k_decomp[56:60] == b"ARMd", "Decompressed kernel missing ARM64 magic ARMd"
k_text_off, k_img_sz = struct.unpack_from("<QQ", k_decomp, 8)
k_span = max(k_sz, len(k_decomp), k_img_sz)
assert t_addr < k_addr, f"tags_addr (0x{t_addr:x}) >= kernel_addr (0x{k_addr:x})"
assert k_addr + k_span < r_addr, (
    f"RAM overlap kernel->ramdisk: 0x{k_addr:x}+0x{k_span:x}=0x{k_addr+k_span:x} >= 0x{r_addr:x}"
)
assert r_addr + r_sz < dtb_addr, (
    f"RAM overlap ramdisk->dtb: 0x{r_addr:x}+0x{r_sz:x}=0x{r_addr+r_sz:x} >= 0x{dtb_addr:x}"
)
print(
    f"✓ RAM layout check PASSED (zero overlaps): "
    f"kernel=0x{k_addr:x}..0x{k_addr+k_span:x} (ARM64 image_size=0x{k_img_sz:x}), "
    f"ramdisk=0x{r_addr:x}..0x{r_addr+r_sz:x}, dtb=0x{dtb_addr:x}..0x{dtb_addr+dtb_sz:x}"
)

# 3. #BOOTCONFIG trailer CRC, alignment, and privacy check
ramdisk = raw[r_off : r_off + r_sz]
assert len(ramdisk) % 4 == 0, f"Final ramdisk size {len(ramdisk)} not 4-byte aligned"
assert ramdisk[-12:] == b"#BOOTCONFIG\n", f"Missing #BOOTCONFIG\\n magic at ramdisk tail: {ramdisk[-12:]!r}"
bc_sz, bc_csum = struct.unpack_from("<2I", ramdisk, len(ramdisk) - 20)
assert 0 < bc_sz <= 32768, f"Invalid bootconfig size: {bc_sz}"
bc_data = ramdisk[len(ramdisk) - 20 - bc_sz : len(ramdisk) - 20]
assert bc_data[-1] == 0, "Bootconfig data not NUL-terminated"
calc_csum = sum(bc_data) & 0xFFFFFFFF
assert calc_csum == bc_csum, f"Bootconfig checksum mismatch: calc=0x{calc_csum:08x} hdr=0x{bc_csum:08x}"

bc_text = bc_data.rstrip(b"\x00").decode("ascii")
bc_low = bc_text.lower()
for forbidden in set(spec["V2_BOOTCONFIG_FORBIDDEN"].split() + ["chipid", "chipecid"]):
    if forbidden.lower() in bc_low:
        raise AssertionError(f"HARD FAIL: forbidden personal key '{forbidden}' present in #BOOTCONFIG!")

parsed_bc = {}
for line in bc_text.splitlines():
    assert "=" in line, f"Invalid bootconfig line: {line!r}"
    k, v = line.split("=", 1)
    parsed_bc[k.strip()] = v.strip().strip('"')

for req_k in (
    "androidboot.hardware",
    "androidboot.memcg",
    "androidboot.usbcontroller",
    "androidboot.mode",
    "androidboot.prjname",
):
    assert req_k in parsed_bc and parsed_bc[req_k], f"Missing required bootconfig key: {req_k}"

print(f"✓ #BOOTCONFIG trailer PASSED: size={bc_sz} B, csum=0x{bc_csum:08x} MATCH, keys={list(parsed_bc.keys())}")

# 4. LZ4 decompression + CPIO contents check (recovery binary + .ko modules)
lz4_part = ramdisk[: len(ramdisk) - 20 - bc_sz]
assert lz4_part[:4] == b"\x02\x21\x4c\x18", f"LZ4 portion missing legacy magic: {lz4_part[:4].hex()}"
lz4_bin = shutil.which("lz4")
assert lz4_bin, "lz4 utility not found in PATH"
dec = subprocess.run([lz4_bin, "-dc"], input=lz4_part, capture_output=True)
assert dec.returncode == 0, f"lz4 -dc failed: {dec.stderr.decode('utf-8', 'ignore')}"
cpio = dec.stdout

pos = 0
archives = 0
entries = set()
ko_count = 0
while pos + 110 <= len(cpio):
    while pos < len(cpio) and cpio[pos : pos + 6] != b"070701":
        pos += 1
    if pos + 110 > len(cpio):
        break
    h = cpio[pos : pos + 110].decode("ascii")
    fsz = int(h[54:62], 16)
    nsz = int(h[94:102], 16)
    name = cpio[pos + 110 : pos + 110 + nsz - 1].decode("utf-8", "replace")
    pos = align(pos + 110 + nsz, 4)
    pos = align(pos + fsz, 4)
    if name == "TRAILER!!!":
        archives += 1
    else:
        entries.add(name)
        if name.endswith(".ko"):
            ko_count += 1

assert "system/bin/recovery" in entries, "Missing system/bin/recovery in combined ramdisk!"
assert ko_count >= 100, f"Expected vendor_ramdisk kernel modules (*.ko), found only {ko_count}"
print(f"✓ LZ4 + CPIO PASSED: {len(lz4_part)} B -> {len(cpio)} B, {archives} archives, {len(entries)} entries, {ko_count} .ko, system/bin/recovery present")

# 5. Validate all 5 DTBs + /proc/cmdline budget
dtb_blob = raw[dtb_off : dtb_off + dtb_sz]
expected_dtbs = int(spec["V2_EXPECTED_DTB_COUNT"])
fixed_overhead = int(spec["V2_CMDLINE_FIXED_OVERHEAD"])
fdtget = shutil.which("fdtget")
dtc = shutil.which("dtc")

off = 0
idx = 0
with tempfile.TemporaryDirectory(prefix="v2_verify_dtb_") as td:
    while off + 8 <= len(dtb_blob):
        m, tsz = struct.unpack_from(">II", dtb_blob, off)
        assert m == 0xD00DFEED, f"DTB#{idx} bad magic 0x{m:08x}"
        single = dtb_blob[off : off + tsz]
        if fdtget:
            p = os.path.join(td, f"d{idx}.dtb")
            open(p, "wb").write(single)
            ba = subprocess.check_output([fdtget, p, "/chosen", "bootargs"], text=True).strip()
            if dtc:
                r_dtc = subprocess.run([dtc, "-I", "dtb", "-O", "dts", "-o", "/dev/null", p], capture_output=True)
                assert r_dtc.returncode == 0, f"dtc failed on DTB#{idx}: {r_dtc.stderr.decode()}"
        else:
            # Minimal pure-Python bootargs reader
            _, _, off_s, off_str, _, _, _, _, sz_str, sz_s = struct.unpack_from(">10I", single, 0)
            strs = single[off_str : off_str + sz_str]
            sp, se, path, ba = off_s, off_s + sz_s, [], ""
            while sp < se:
                (tok,) = struct.unpack_from(">I", single, sp)
                sp += 4
                if tok == 1:
                    nul = single.index(b"\x00", sp)
                    path.append(single[sp:nul].decode("ascii", "replace"))
                    sp = align(nul + 1, 4)
                elif tok == 2:
                    path.pop()
                elif tok == 3:
                    pl, no = struct.unpack_from(">II", single, sp)
                    sp += 8
                    pn = strs[no : strs.index(b"\x00", no)].decode("ascii", "replace")
                    if path == ["", "chosen"] and pn == "bootargs":
                        ba = single[sp : sp + pl].rstrip(b"\x00").decode("utf-8", "replace").strip()
                    sp = align(sp + pl, 4)
                elif tok == 9:
                    break
        est_cmd = fixed_overhead + len(ba)
        assert est_cmd <= cmdline_size - 1, (
            f"DTB#{idx} est /proc/cmdline {est_cmd} B > {cmdline_size - 1} B"
        )
        print(f"  ✓ DTB#{idx}: totalsize={tsz} B, bootargs={len(ba)} B, est /proc/cmdline ~{est_cmd} B <= {cmdline_size - 1} B")
        off += tsz
        idx += 1
assert off == len(dtb_blob) and idx == expected_dtbs, f"DTB count/size mismatch: idx={idx}, off={off}/{len(dtb_blob)}"
print(f"✓ All {idx} DTBs validated OK")

# 6. rec_dtbo magic & table size
rec_dtbo = raw[dtbo_off : dtbo_off + dtbo_sz]
dm, dtsz, _, _, dcnt = struct.unpack_from(">5I", rec_dtbo, 0)
assert dm == 0xD7B7AB1E and dtsz == dtbo_sz and dcnt >= 1, f"Invalid rec_dtbo header: magic=0x{dm:08x} sz={dtsz}/{dtbo_sz} cnt={dcnt}"
print(f"✓ rec_dtbo validated: magic=0xd7b7ab1e, size={dtsz} B, entries={dcnt}")

# 7. AVB footer & SHA-256 hash descriptor MATCH verification
footer = raw[-64:]
f_magic, f_maj, f_min, f_orig_sz, f_vbm_off, f_vbm_sz = struct.unpack_from(">4sIIQQQ", footer, 0)
assert f_magic == b"AVBf", f"Missing AVBf footer magic: {f_magic!r}"
vbm = raw[f_vbm_off : f_vbm_off + f_vbm_sz]
assert vbm[:4] == b"AVB0", f"Missing AVB0 magic at 0x{f_vbm_off:x}: {vbm[:4]!r}"
auth_sz, aux_sz = struct.unpack_from(">QQ", vbm, 12)
desc_off, desc_sz = struct.unpack_from(">QQ", vbm, 96)
aux = vbm[256 + auth_sz : 256 + auth_sz + aux_sz]
desc = aux[desc_off : desc_off + desc_sz]
tag, nbf = struct.unpack_from(">QQ", desc, 0)
assert tag == 2, f"Expected AvbHashDescriptor (tag=2), got {tag}"
d_img_sz, d_alg_raw, pn_len, salt_len, dig_len, d_flags = struct.unpack_from(">Q32sIIII", desc, 16)
d_alg = d_alg_raw.split(b"\x00", 1)[0].decode("ascii")
p_start = 16 + 116
d_pname = desc[p_start : p_start + pn_len].decode("utf-8")
d_salt = desc[p_start + pn_len : p_start + pn_len + salt_len]
d_digest = desc[p_start + pn_len + salt_len : p_start + pn_len + salt_len + dig_len]
assert d_img_sz == f_orig_sz, f"AVB image_size mismatch: desc={d_img_sz} footer={f_orig_sz}"
assert d_pname == spec["V2_PARTITION_NAME"], f"AVB partition_name={d_pname!r} != {spec['V2_PARTITION_NAME']!r}"
assert d_alg == "sha256", f"Unexpected AVB hash_alg={d_alg!r}"
calc_digest = hashlib.sha256(d_salt + raw[:d_img_sz]).digest()
assert calc_digest == d_digest, f"AVB SHA-256 digest mismatch! calc={calc_digest.hex()} avb={d_digest.hex()}"
print(f"✓ AVB 1.0 hash footer PASSED: partition={d_pname}, orig_size={d_img_sz} B, sha256={calc_digest.hex()[:16]} MATCH")

avbtool = shutil.which("avbtool")
if avbtool:
    subprocess.run([avbtool, "info_image", "--image", img_path], check=True)
PYEOF

echo "=== All standalone Header v2 checks PASSED ==="
