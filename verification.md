# TB351FU (MT8781 / Helio G99) — Image Build & Boot Verification Knowledge

This document captures everything needed to safely rebuild, sign, and flash boot images
(`boot`, `vendor_boot`, `init_boot`) for the Lenovo Tab Plus TB351FU so that the device
accepts them AND pmOS boots. It is the distilled result of extensive debugging, including
a bootloop caused by NOT re-signing after modifying a DTB.

> **TL;DR / golden rule:** Any time you change the content of an image (kernel, DTB, ramdisk,
> bootconfig), you MUST regenerate the AVB hash footer (`add_hash_footer`) over the
> **mkbootimg-sized** (content-only) image. Do NOT splice a new DTB into a full 64 MB image and
> keep the old stock footer — the bootloader verifies a SHA256 over the content and will reject it.

---

## 1. Device / Partition Background

- **SoC**: MediaTek MT8781 (a.k.a. Helio G99 / MT6789), board `t808aa`, hardware `mt8781`.
- **GPU**: Arm Mali-G57 MC2 (Valhall `arm,mali-valhall`), registers at `0x13000000`, size `0x4000`.
  MFGCFG / `g3d_config` / gpufreq block at `0x13fbf000` (`mediatek,mt6789-mfg`, `syscon`, `#clock-cells=<1>`, **phandle `0x88`**).
- **Bootloader**: LK (Little Kernel). It does NOT support modifying `vendor_boot` DTBO contents
  without breaking AVB (see below).
- **A/B slots**: `_a` (stock Android 16) and `_b` (pmOS from SD card). GPIO/slot switching is manual
  via fastboot `set_active`.
- **Root on SD**: pmOS rootfs on `/dev/mmcblk0p2` (UUID `50602725-3455-46c0-88d8-50a940396f58`).

### Partition map (from `BOOT_PROCESS.md`)
| Partition | Slot A | Slot B (pmOS) | Notes |
|-----------|--------|---------------|-------|
| `boot`     | Stock A17 boot.img | Pure GKI v4 pmOS kernel | kernel + cmdline (v4 has NO dtb section) |
| `init_boot`| Stock A17 init_boot | pmOS initramfs | 8 MB partition |
| `vendor_boot`| Stock vendor_boot | **Stock** vendor_boot (for DTBO) | supplies the DTB the kernel boots with |
| `dtbo`, `vbmeta`, `vbmeta_system`, ... | Stock | Stock | vbmeta flags=3 (verification off) |
| `misc` | cleared | cleared | |

**Critical fact:** For a GKI `boot` image built with `--header_version 4` and **no `--dtb`**, the
kernel receives its device tree (DTB) from the **`vendor_boot` DTBO table**, NOT from `boot`.
So the mali node panfrost sees at runtime comes from the vendor_boot DTBO.

---

## 2. AVB Signing Parameters (verified, authoritative)

Measured from the actual images with `avbtool info_image` and direct parsing.

### 2.1 Working `boot_b` (pmOS kernel — PROVEN to boot)
- VBMeta (`AVB0`) offset: `0xf19000`
- Authentication block: `0x240` (512) bytes
- Auxiliary block: `1344` bytes
- Flags: `0x2` (`AVB_VBMETA_IMAGE_FLAGS_HASHTREE_DISABLED`? – but the device accepts it)
- Algorithm: `SHA256_RSA4096` (test key)
- Rollback index: 0
- Hash footer (`AVBf`) at partition end: `0x3ffffc0`
- `original_image_size`: `0xf19000`

### 2.2 Stock `vendor_boot` (Lenovo factory) — device REQUIRES this boot-valid signature scheme
- VBMeta (`AVB0`) offset: `0x18a9000`
- Authentication block: `0` (Algorithm **NONE** — NO RSA signature, hash descriptor only!)
- Auxiliary block: `384` bytes
- Flags: `0x0`
- Algorithm: `NONE` (release string `avbtool 1.3.0`)
- Hash descriptor:
  - `Image Size`: `25858048` bytes = **`0x18a9000`** (this is the mkbootimg content size, NOT 64 MB)
  - Algorithm: `sha256`, Salt present, Digest present
  - `com.android.build.vendor_boot.fingerprint`: `alps/TB351FU/TB351FU:16/BP2A.250605.031.A3/ZUI_17.5.10.110_260414_ROW`

**Interpretation:** Lenovo's stock vendor_boot does NOT use an RSA signature. It uses a plain
SHA256 **hash descriptor** over the mkbootimg-sized content `[0 .. 0x18a9000]`. The bootloader computes
SHA256 over that content region and compares it to the stored digest. Changing any covered content
(changing the DTB) invalidates the digest → bootloop.

### 2.3 Why `add_hash_footer` failed on the 64 MB image
```
Image size of 67108864 exceeds maximum image size of 67039232 in order to fit in a partition size of 67108864
```
`add_hash_footer` computes `original_image_size = file byte length`. If you feed it a full
64 MB (partition-padded) file, there is no room left for the VBMeta/footer. **You must feed it the
mkbootimg-sized (content-only) image** (e.g. `25858048` bytes for stock vendor_boot). mkbootimg
(v4) outputs exactly this content size; it is NOT padded to the partition.

---

## 3. Bootloop Root Cause (the bug we fixed)

**Symptom:** Lenovo logo → orange "bootloader unlocked" → power-press → bootloop, no pmOS GUI.

**Cause (misdiagnosed initially):** We patched the mali DTB in-place inside the full 64 MB
`vendor_boot_surgical2.img`, keeping the stock AVB footer. Because the stock vendor_boot uses a
SHA256 hash descriptor over `[0 .. 0x18a9000]`, and our DTB edit changed bytes in that range, the
stored digest no longer matched. The bootloader rejected the vendor_boot → bootloop.

**Fix:** regenerate the AVB hash footer (or rebuild via mkbootimg) over the changed content so the
digest matches. The working `boot_b` uses RSA(testkey)+flags=0x2 and boots, so a re-signed
vendor_boot with the same scheme is accepted by the bootloader.

**However — the practical, proven solution for pmOS slot B is to leave `vendor_boot_b` 100% STOCK**
and make the mali fix in the **kernel** (see §7). Modifying vendor_boot's DTBO is fragile because
it is AVB-protected and MT6789's mali node is not yet mainline-shaped.

---

## 4. Verified Rebuild Recipe (`rebuild_vendor_boot.sh` + `splice_header.py`)

This is the PROVEN process that produces a boot-valid vendor_boot (used for the working recovery
image). Steps:

1. **mkbootimg** — produce content-only image (NOT padded to 64 MB):
   ```bash
   python3 tools/mkbootimg/mkbootimg.py \
     --header_version 4 --pagesize 4096 \
     --vendor_cmdline "bootopt=64S3,32N2,64N2 bootconfig" \
     --dtb <DTBO_TABLE.dtbo> \
     --vendor_bootconfig <bootconfig> \
     --ramdisk_type platform --ramdisk_name "" --vendor_ramdisk_fragment <vendor_ramdisk00_pristine> \
     --ramdisk_type recovery --ramdisk_name "recovery" --vendor_ramdisk_fragment <vendor_ramdisk01> \
     --vendor_boot vendor_boot_raw.img
   ```
   - `--dtb` expects a **DTBO table** (magic `0xd7b7ab1e`), not a raw FDT.
   - The `--vendor_ramdisk_fragment` for fragment 0 MUST be the **pristine stock** fragment
     (do NOT repack with mkbootfs). Signature: `vendor_ramdisk00` = 24,240,050 bytes, type 0x1.
2. **splice_header.py** — restore the Lenovo-validated 4096-byte header page
   (copies fields at offsets 24:28, 112:116, 124:128, 136:140 from the new header into `stock_header.bin`).
   ```bash
   python3 splice_header.py vendor_boot_raw.img
   ```
3. **add_hash_footer** — regenerate AVB hash footer (partition_size 67108864):
   ```bash
   python3 avbtool.py add_hash_footer \
     --image vendor_boot_raw.img \
     --partition_size 67108864 --partition_name vendor_boot \
     --algorithm SHA256_RSA4096 --key testkey_rsa4096.pem
   ```
   This pads the image to 64 MB and writes the footer. Because the input was the small content-only
   image, it fits and produces `original_image_size` = content size.

**Verification of the result (all must hold):**
- `header [0:0x1000]` matches the Lenovo `stock_header.bin` (except the 4 spliced mutable fields).
- `vendor_ramdisk00`, `vendor_ramdisk01`, `bootconfig` are byte-identical to pristine stock.
- AVB footer `AVBf` at `0x3ffffc0`; VBMeta `AVB0` present; `flags` = `0x2`; testkey RSA4096.
- `avbtool verify_image` reports `vbmeta: Successfully verified footer and SHA256_RSA4096`.
  (A "sha256 digest does not match digest in descriptor" message is a **red herring** — the
  known-good `boot_b` produces the same message and boots fine. It comes from comparing the hash
  over the padded partition image rather than the content region.)

---

## 5. DTBO Table Layout (vendor_boot `--dtb`)

Parsed from stock (big-endian):
- Table at file offset `0x1877000`:
  - `magic` `0xd7b7ab1e`, `total_size` `194978`, `header_size` 32, `dt_entry_size` 32,
    `dt_entry_count` 1, `dt_entries_offset` 32, `page_size` 2048, `version` 0.
  - entry: `dt_size`, `dt_offset` 64.
- FDT at `0x1877040`, `194914` bytes (stock). The **slot budget is exactly `194978`** — the DTBO
  table MUST stay exactly 194978 bytes so the bootconfig/footer don't shift.
- After the DTBO table comes `bootconfig` (size 94), then the AVB VBMeta at `0x18a9000`.

Verifier header fields (file offsets, little-endian): `header_size@0x830`, `dtb_size@0x834`,
`dtb_addr@0x838` (`0x47c80000`), `bootconfig_size@0x84c`, bootconfig starts at `0x18a69a2`.
FDT header (big-endian): bytes 8-11 `off_dt_struct`, 12-15 `off_dt_strings`, 16-19 `off_mem_rsvmap`.

---

## 6. Boot / vendor_boot Build for pmOS (`boot_b`)

From `new_pmos.md` — the pure GKI v4 boot image:
```bash
python3 tools/mkbootimg/mkbootimg.py \
  --kernel out/Image.lz4 \
  --cmdline "console=tty0,115200 androidboot.hardware=mt8781 androidboot.boot_devices=soc/11270000.ufshci androidboot.selinux=permissive ramoops.mem_address=0x48090000 ramoops.mem_size=0xe0000 ... root=/dev/mmcblk0p2 pmos_root_uuid=50602725-3455-46c0-88d8-50a940396f58 rootwait rw pmos.debug-shell pmos.force_display" \
  --header_version 4 --pagesize 4096 -o boot_unsigned.img
python3 avbtool.py add_hash_footer \
  --image boot_unsigned.img --partition_size 67108864 --partition_name boot \
  --algorithm SHA256_RSA4096 --key testkey_rsa4096.pem
```
Flash to `/dev/block/by-name/boot_b` (dd from Android root). Works with the device.

**Known-good `boot_b` md5:** `17ec4d6e34e6579996cb49687326d60a`
(MFGCFG-mali patched kernel). This image is verified to boot pmOS on slot B with stock vendor_boot.

---

## 7. Mali GPU (panfrost) — the Correct Layer

**This is the answer to "how do other devs import mali/gpu support":** other developers add the
mali node and clock wiring to the **SoC's device tree in the KERNEL** (`*.dtsi` / kernel DTB), NOT to
the bootloader's vendor_boot DTBO. Panfrost on mainline requires a **mainline-shaped** mali node.

**The mali node we have** (from the stock DTBO / `mt8781_pmos.dts`) is MediaTek/proprietary-shaped:
```
mali@13000000 {
    compatible = "mediatek,mali", "arm,mali-valhall";
    reg = <0 0x13000000 0 0x4000>;
    interrupts = <0 0x18c 4 0 ... 0x190 4 0>;
    interrupt-names = "GPU","MMU","JOB","EVENT","PWR";
    operating-points-v2 = <0x86>;
    #cooling-cells = <2>;
    ged-supply = <0x87>;          // <-- proprietary, blocks panfrost
    phandle = <0x1d>;
}
```
- `ged-supply` (phandle `0x87` = `mediatek,ged`) is a **devlink blocker**: panfrost requests the
  `mediatek,ged` supplier for a regulator that doesn't exist in mainline → `-EPROBE_DEFER` forever
  → panfrost never binds → **llvmpipe** (software) everywhere. This is the ~86% phoc CPU / slow
  rendering symptom.
- There is **no `clocks`/`clock-names`** property, so panfrost cannot gate the GPU clock.

**To enable panfrost, the mali node must be mainline-shaped** — add:
```
clocks = <&mfgcfg 0>;      /* &mfgcfg = phandle 0x88 = syscon@13fbf000 */
clock-names = "core";
```
and **remove** `ged-supply`. The kernel's MFGCFG clk driver
(`drivers/clk/mediatek/clk-mt6789-mfgcfg.c`) provides that clock (id 0 = `subsys_bg3d`).
`CONFIG_DRM_PANFROST=m` is already in defconfig.

**Because the vendor_boot DTBO is AVB-protected and MT6789 has no mainline `.dtsi`, the fix must be
applied in the KERNEL's device-tree view at boot**, not by editing the bootloader vendor_boot.
Approaches:
- Kernel-side DT fixup at boot (board/early fixup that rewrites the mali node: add `clocks`,
  remove `ged-supply`) before panfrost probes. This is the robust path.
- Rebuild `boot` with a bundled DTB (needs change to the GKI packaging) — larger change.

**Panfrost hardware notes:** Mali-G57 = Valhall arch v9 (GLES 3.1). The MT8370 patchset
("Add Mali GPU support for Mediatek MT8370", Mali-G57 MC2) is the closest upstream reference for
the identical GPU and its `mfgcfg`/SCPSYS wiring. On some MTK SoCs (e.g. MT8188) panfrost can
constantly fault even when bound, so full bring-up may also require DVFS/SCPSYS power-domain wiring.

### §7a. IMPLEMENTED: panfrost Mali-G57 bring-up (kernel-side, all in-tree)

Done for the GPU-fix boot (`623f73a9`). All changes are in the kernel boot image; `vendor_boot_b`
stays stock and the SD rootfs/initramfs are untouched.

1. **`CONFIG_DRM_PANFROST=y`** + **`CONFIG_COMMON_CLK_MT6789_MFGCFG=y`** added to the device
   `kernel.config` fragment (`twrp/sync/device/lenovo/tb351fu/kernel.config`). Panfrost is built-in
   (`=y`) so NO `.ko` needs to be pushed to the SD rootfs, and deprecates the "ged"-driven path.
2. **`drivers/gpu/drm/panfrost/panfrost_drv.c`**: added `mediatek_mt6789_mali_data`
   (`num_supplies=1` ["mali"], `num_pm_domains=1`, NULL names, `GPU_PM_CLK_DIS|GPU_PM_VREG_OFF`)
   and a `mediatek,mt6789-mali` compatible. Using `num_pm_domains=1` means panfrost skips named
   power-domain attach (avoids MT6789 SCPSYS exposing `mfg0..mfg3` instead of `core0/core1`).
3. **`drivers/soc/mediatek/mtk-mt6789-gpu-fixup.c`** (new, `core_initcall`, added to Makefile):
   rewrites the mali node (from the locked vendor_boot DTBO, which is proprietary-shaped) on the
   live unflattened tree BEFORE `of_platform_default_populate` (arch_initcall_sync) binds panfrost:
   - `compatible` → `"mediatek,mt6789-mali"` `"arm,mali-valhall-jm"`
   - `interrupt-names` → `"gpu","mmu","job","event"` (lowercase; panfrost uses get_irq_byname)
   - add `clocks = <&syscon@13fbf000 0>` + `clock-names = "core"` (mfgcfg clock, id 0 = bg3d)
   - add `mali-supply = <&buck-vgpu>` (resolves to the vgpu PMIC rail)
   - remove `ged-supply` and `operating-points-v2` (defers DVFS; clock gated + mali rail enabled only)
4. **Incremental rebuild** of the `build_61223_sdcard` tree (NOT a clean `rm -rf` run — rerun the
   config merge + olddefconfig + `make Image` against the EXISTING build dir to keep it fast).
   UTS kept `6.12.15-android16-5-gd2c91f0c3b11-4k` so vendor modules retain vermagic match.
5. **Package exactly like known-good boot_b**: `lz4 -l -9` (legacy, magic `0x184C2102`), mkbootimg
   header v4 (EMPTY cmdline, no ramdisk, no `--dtb`, os 17.0.0/2026-08), then
   `add_hash_footer --image` IN-PLACE (partition_size 67108864, testkey SHA256_RSA4096, rollback 0)
   → 64 MB flashable image. Do NOT use `--output` (that writes only a 2176-byte footer blob, not
   the padded boot image).

**Flash:** push `boot_gpufix.img` to `/data/local/tmp`, then
`adb shell su 0 dd if=/data/local/tmp/boot_gpufix.img of=/dev/block/by-name/boot_b bs=4194304 conv=fsync`,
md5-verify, reboot to slot B. Verify panfrost bind via
`dmesg | grep -i panfrost` (look for "clock rate =", absence of "failed to get pm-domain",
and `/dev/dri/renderD*` present / llvmpipe gone from phoc logs).

### §7b. WORKING GPU (2026-11-14, kernel 6.12.23): MTCMOS sequence is mandatory

The §7a image still failed: panfrost reached `clock rate = 364000000` and then
`gpu soft reset timed out` / `gpu hard reset timed out` (-110). The mfgcfg clock
and mali rail were fine; the four MFG MTCMOS domains were never actually powered
and the GPU clock stayed on the 364 MHz reference path. Root cause: MT6789 has no
mainline SCPSYS driver, and neither the SCPSYS power-on nor the vendor gpufreq
clock-control sequence was being run.

The authoritative sequences are in the vendor
`vendor_dlkm/lib/modules/mtk_gpufreq_mt6789.ko` (not `mtk-scpsys`).

Working validation setup (runtime, no flashing):

1. `mt6789_mfg_pd.ko` (out-of-tree, `deploy/modules/mt6789_mfg_pd/`) runs the
   exact vendor `__gpufreq_power_control(1)`:
   VGPU -> VSRAM_GPU -> MFG0 -> MFG1 -> `mfg_ref_sel` enable -> MFG2 -> MFG3 ->
   `__gpufreq_clock_control(1)`.
   Per-domain enable must use read-modify-write, the `0x16c`/`0x170` status gate
   (10 us polls, max 501), `udelay(100)`, separate clears of bits 4/1, set bit 0,
   clear bit 8, then poll CTL bit 12 clear. MFG1 additionally releases the EMI
   handshake in `infracfg_ao` (`+0x718`, `+0x2a4`, `+0x718`, `+0x2ac`).
   Clock control: enable `mfg_pll_sel`, reparent to `mfgpll_ck`, wait
   `topckgen+0x50` bit 18, enable `subsys_bg3d`, program `mfg_top_config`
   (`+0x20`, `+0xb0`, `+0xb4`, `+0x24`, `+0xf60`), write 3 to `+0x130`, then
   `infracfg_ao+0x290 |= 0x200`.
2. `insmod gpu-sched.ko`, `insmod panfrost.ko`.
3. Verified: `MFG status 0xf87a1bfe`, CTLs `0x0d`, mfgpll/mfg_pll_sel/mfgcfg_bg3d
   all 390 MHz, `mali-g57 id 0x9093`, `/dev/dri/renderD128`, Mesa
   `Mali-G57 MC2 (Panfrost)` GLES 3.1, correct clear+readback, 30/30 runs, no faults.

Full details and evidence: `logs/2026-11-14_panfrost/PANFROST_BRINGUP_SUCCESS.md`.

**Boot-time persistence and live compositor (verified 2026-11-15):** the three
modules live in `/lib/modules/extra/` (`mt6789_mfg_pd.ko`, `gpu-sched.ko`,
`panfrost.ko`), and `/usr/local/bin/init_wifi_sensors.sh` section 0.0 loads
them as its first action, before XO/WiFi bring-up. The block is idempotent and
fail-safe: if `mt6789_mfg_pd` does not stay loaded it skips Panfrost instead
of triggering a reset timeout. `pmos-hardware-init.service` runs before
greetd, so the render node exists before the user session.

**Compositor verified live (2026-11-15):** `/usr/bin/phosh-session` (backup
`.pre-gpu`) now unsets `LIBGL_ALWAYS_SOFTWARE` and, when
`/dev/dri/renderD128` exists, exports
`WLR_RENDER_DRM_DEVICE=/dev/dri/renderD128`; KMS output stays on pmosfb
(card0). The TB351FU `phosh-nopoweroff.so` `LD_PRELOAD` workaround is
preserved. This was validated without a session restart:

- EGL on a GBM device from `renderD128` + GBM window surface ->
  `Mali-G57 MC2 (Panfrost)`, GLES 3.1, `eglSwapBuffers` OK.
- Panfrost dmabuf imported into card0 (`drmPrimeFDToHandle` ret 0) and
  `drmModeAddFB2` ret 0 at the native 1200x2000 mode (with and without an
  explicit LINEAR modifier). 64x64 failed only because pmosfb enforces the
  panel-sized minimum.

The 2026-11-15 boot (slot B, 10:49 IST) is running on Panfrost, not software
rendering: `phoc` logged `Opening DRM render node '/dev/dri/renderD128' from
WLR_RENDER_DRM_DEVICE`, `EGL driver name: panfrost`, `GL renderer:
Mali-G57 MC2 (Panfrost)`, and `Using OpenGL ES 3.1 Mesa 26.1.6`. The live
environment no longer contains `LIBGL_ALWAYS_SOFTWARE=1`. No MMU faults or
reset messages appeared in the first 40 minutes. If GPU init fails after
reboot, phoc still falls back to pixman. A future built-in build may fold the
MFG sequence into `mtk-mt6789-gpu-fixup.c` and set
`CONFIG_DRM_PANFROST=y`, but that needs explicit approval and a `boot_b`
flash; it is not required for the module path that is now verified.

---

## 8. Flash & Recovery Procedure

- Verify every partition md5 right after (dd) flashing, matching the local file.
- If a bad `vendor_boot`/`boot` causes a bootloop, the device falls back / can be brought back to
  slot A (adb works in Android slot A). Restore the **stock** backup:
  - Stock `vendor_boot_b`: `/data/local/tmp/vendor_boot_b_stock_backup.img` on device
    (md5 `56f18044a0d4c806c6980846a80f1817`), also `artifacts/vendor_boot_b_stock_backup.img`.
- Stock `boot_b` / `init_boot_b` are side-by-side in `artifacts/` with a restore path.
- Slot switching: `fastboot set_active b` then `fastboot reboot` (UFS). Manual power-off/power-on
  also enters the desired slot if `misc` cleared.

---

## 9. Known-Good md5sums (slot B, pmOS bootable)

| Partition | Content | md5 |
|-----------|---------|-----|
| `boot_b` | MFGCFG-mali GKI kernel | `17ec4d6e34e6579996cb49687326d60a` |
| `vendor_boot_b` | **Stock** (must remain stock) | `56f18044a0d4c806c6980846a80f1817` |
| `init_boot_b` | pmOS initramfs | `daeb308b620603ac556e18afb29d1fa9` |
| (amended `vendor_boot_b` attempt) | surgical mali DTBO + testkey RSA re-sign | `9b5f930f8cb89ea5e8d751e8cad15e66` — REJECTED by device |
| `boot_b` (panfrost GPU fix) | GKI kernel + `CONFIG_DRM_PANFROST=y`, mfgcfg clk, DT mali fixup | `623f73a9bdeffd76a1cba310abd1e05b` — flash to boot_b, TEST (md5 of 64 MB `boot_gpufix.img`) |
| `boot_b` (2026-11-14 current) | GKI 6.12.23 + DT mali fixup; panfrost/mfg modules loaded at runtime | `dbde774a0347447f94156302803b21aa` (`boot_panfrost_m_20261114.img`) — GPU fully verified, see §7b |

> GPU-fix boot (`623f73a9`): all four changes are kernel-side, so `vendor_boot_b` stays stock and NO
> changes are needed on the SD rootfs or initramfs. Kernel UTS kept `6.12.15-android16-5-gd2c91f0c3b11-4k`
> to preserve vendor-module vermagic. See §7 note below.

> The `9b5f930f` image (mkbootimg + splice + testkey add_hash_footer, correct AVB) was still
> **rejected by the device**. Conclusion: LK rejects a modified vendor_boot DTBO regardless of a
> valid re-sign. Keep `vendor_boot_b` stock and do the mali fix in the kernel.

---

## 10. Tool Paths

- avbtool: `kernel_gki_6.12/external/avb/avbtool.py`
- test key: `kernel_gki_6.12/external/avb/test/data/testkey_rsa4096.pem`
- mkbootimg: `kernel_gki_6.12/tools/mkbootimg/mkbootimg.py`
- unpack_bootimg: `kernel_gki_6.12/tools/mkbootimg/unpack_bootimg.py`
- rebuild/splice: `device/lenovo/tb351fu/`
  (`rebuild_vendor_boot.sh`, `splice_header.py`, `stock_header.bin`, `prebuilt/dtb.dtb`)
- pmOS device tree: `mt8781_pmos.dts` (mali node at ~line 4513)
- MFGCFG clk driver: `common/drivers/clk/mediatek/clk-mt6789-mfgcfg.c`

---

## 11. Audio Stack Verification (2026-11-19)

The speaker path was verified on the live slot-B pmOS system with kernel
`6.12.23-android16-5-gd2c91f0c3b11-4k-g9cfa397996e7-dirty`.

### Modules

Both helpers are built from `common/deploy/modules/audio/` and included in
`common/deploy/modules.tar.xz`:

| Module | SHA-256 |
| --- | --- |
| `mt6789_audio_pd.ko` | `e1179305876e095634854d610e66d4689aea74aa3493e4b46879aa7473747ee2` |
| `mt6789_i2s3_mclk.ko` | `712f3e379fe65243afdad1e8a67e6002258765daaecef3997663c9e7147c2f64` |

They are loaded in this order by `pmos-audio-pd.service` before
`sysinit.target` (with `init_wifi_sensors.sh` as an idempotent fallback):

```sh
insmod /lib/modules/extra/mt6789_audio_pd.ko
insmod /lib/modules/extra/mt6789_i2s3_mclk.ko
```

The I2S3 clock tree must read back:

```text
aud_2_sel             196608000  parent=apll2_ck
apll_i2s3_mck_sel     196608000  parent=aud_2_sel
apll12_div3             6144000  parent=apll_i2s3_mck_sel
```

and the module log must end with:

```text
mt6789_i2s3_mclk: mux3=196608000 div3=6144000 (want 6144000)
```

An earlier build logged `div3=5200000` because `aud_2_sel` was left on
`tck_26m_mx9_ck`; the module now selects `apll2_ck` explicitly.

### Userspace

The image was switched from the PulseAudio backend to:

```text
postmarketos-base-ui-audio-backend-pipewire
```

which installs `pipewire-pulse`, `pipewire-alsa` and `pipewire-spa-bluez` and
removes `pulseaudio-wireplumber` (the package that disabled WirePlumber's
hardware audio profile).  In the user session:

```sh
export XDG_RUNTIME_DIR=/run/user/10000
pactl info
pactl list sinks short
speaker-test -D pulse -c 2 -t sine -f 440 -l 1
```

`pactl info` reports `PulseAudio (on PipeWire 1.6.8)`, the default sink is
`alsa_output.platform-sound.HiFi__Speaker__sink`, and `speaker-test` completes
with exit status 0.  All eight AW88395 amplifiers log `start success`, and the
AFE logs `memif 0 (DL1)` DMA enable.  `failed to set tdm slot` messages during
profile changes are harmless.

### Jack watcher

`pmos-jack-profile.service` is now a **user** unit installed under
`/usr/lib/systemd/user/` and enabled via
`/etc/systemd/user/default.target.wants/`.  It runs as the logged-in user,
finds the speaker/headphone profile from the live card, and logged:

```text
jack=off -> HiFi (Mic, Speaker) (alsa_output.platform-sound.HiFi__Speaker__sink)
```

The old system-wide unit ran as root, targeted `/run/user/0`, and looped on
`pactl info` forever.

## 12. Whole-device Direct-Rootfs Verification (2026-11-19)

Whole-device mode is implemented for the approved layout:

- ext4 rootfs written **directly to userdata**,
- encrypted by `dm-default-key` with the existing Android metadata key,
- no nested `rootfs.img`, no fscrypt layer, no loop mount,
- pmOS boot chain flashed to slots A and B,
- `super`, `metadata`, `frp` and `userdata` erased; slot B stays active,
- firmware/calibration partitions preserved, `misc` never written.

### Init

`pmos_init_src/pmos_init.c` now:

1. mounts userdata (through dm-default-key when the metadata key is present),
2. checks `/data_host/pmos_whole_device`,
3. if present, mounts that same userdata/mapping directly on `/root` with
   `MS_NOATIME` and returns `direct_rootfs=1`,
4. otherwise continues with the dual-boot fscrypt + loopback path.

`_start()` sets `is_loopback = !direct_rootfs`, so the whole-device path does
not move `/data_host` under `/root`; it unmounts it before the root switch.

The init compiles with the cross toolchain. The direct-rootfs path has **not**
been booted yet; the currently flashed boot chain still uses the dual-boot
loopback init.

### Package

`install_pmos_rootfs.sh --mode whole` now requires:

- `PMOS_DM_METADATA_KEY` in the 0600 storage key file,
- `boot_latest.img`, `init_boot_latest.img` and `vbmeta_latest.img` (or the
  `PMOS_WHOLE_*` overrides).

It copies those images plus `pmos-dm-key` (0600), `pmos-dm.conf`, the pack and
the recovery installer into `--whole-output`. The rootfs payload includes the
GNSS runtime collected from stock slot A (see section 13). `SHA256SUMS` covers
every file except `pmos-dm-key`, which must never be committed or shared.

### Apply

`deploy/installer/whole_device_install.sh` is the recovery-side destructive
installer. It:

- requires `PMOS_WHOLE_CONFIRM='ERASE ANDROID SLOT A'` or a typed prompt,
- requires `--remove-legacy` for a real run,
- supports `--dry-run` (plan only, no writes),
- refuses to run when `/data` or zygote is mounted/running,
- creates `pmos_whole_install` from `pmos-dm.conf` + `pmos-dm-key` using the
  same `allow_discards sector_size:4096 iv_large_sectors` options as the init,
- writes and verifies the pack through the dm mapping,
- read-only mounts the result when possible and checks
  `/pmos_whole_device`,
- flashes `boot`/`init_boot`/`vbmeta` (and optional
  `vendor_boot`/`dtbo`) to both slots, verifying bytes written,
- erases `super`, `metadata` and `frp`,
- preserves low-level firmware and calibration/identity partitions,
- never writes `misc`, never changes the active slot,
- removes the dm mapping and deletes `pmos-dm-key` after success.

Not verified:

- a real recovery/offline apply on the tablet,
- a boot of the direct-rootfs init,
- dm-default-key readback of a rootfs written by `sparse_pack apply` (only
  pack-to-file verify and table construction were checked).

No flash or reboot was performed as part of this work.

## 13. GNSS Payload Integration (2026-11-20)

The working NMEA-only GNSS stack is now part of both install modes. Because
`mnld` and its libraries are proprietary, nothing is committed; the installer
copies them read-only from stock slot A while Android is running.

### Builder

`deploy/tools/gnss_payload.py` is invoked at installer progress 29, before the
customization tar is applied. It:

1. copies `/vendor/bin/mnld`, `/vendor/etc/MNL_Config.xml`, `mpe.conf`, the
   repo scripts/units/modules, and 121 host CA certificates;
2. resolves the vendor namespace closure from `mnld` (28 vendor libraries;
   vendor-first, then the linker's `link.system.shared_libs`);
3. resolves the system namespace closure system-first (14 libraries), never
   following a system dependency into `/vendor/lib64`;
4. extracts `/apex/com.android.runtime` and follows every absolute
   `/system/lib64` symlink target through the same closure, adding `libz.so`
   for `libunwindstack.so`;
5. verifies each namespace against the actual shipped files and APEX contents,
   including `mnld` itself;
6. builds `runtime-apex.img` as a 14,884,864-byte ext2 image (`mke2fs -d`,
   4096-byte blocks) and runs `e2fsck -fn`.

The helper uses its own ELF `DT_NEEDED` parser, so host `readelf` is not
required. Missing `mnld`, `MNL_Config.xml`, or an unresolved library aborts the
build before transfer.

### Payload layout

```
/opt/tb351fu-gps/vendor/bin/mnld
/opt/tb351fu-gps/vendor/lib64/*.so             28 vendor libraries (plus mnld)
/opt/tb351fu-gps/vendor/etc/MNL_Config.xml
/opt/tb351fu-gps/vendor/etc/mpe.conf
/opt/tb351fu-gps/system/lib64/*.so             14 system libraries
/opt/tb351fu-gps/system/bin/linker64 -> /apex/com.android.runtime/bin/linker64
/opt/tb351fu-gps/system/vendor -> /vendor
/opt/tb351fu-gps/system/etc/security/cacerts/*.0
/opt/tb351fu-gps/runtime-apex.img
/opt/tb351fu-gps/{run-gps.sh,run-mnld.sh,gps-runtime-inner.sh,...}
/etc/systemd/system/tb351fu-gps.{socket,service}
/etc/systemd/system/sockets.target.wants/tb351fu-gps.socket
/lib/modules/extra/gps_pwr.ko
/lib/modules/extra/gps_drv_stp.ko
/etc/geoclue/geoclue.conf                      NMEA-only
```

### Validation performed

- Standalone builder: 42 libraries plus mnld (28 vendor, 14 system), 121 CA
  certificates, 33 MB payload, `runtime-apex.img` 14,884,864 bytes and
  `e2fsck -fn` clean.
- Namespace check: vendor and system closures both resolve; the only earlier
  gap, `libunwindstack.so -> libz.so`, is fixed.
- Whole package built at 6G logical size: `SHA256SUMS` verifies; the dm key is
  0600 and absent from the checksum file; boot/init_boot/vbmeta hashes match
  `artifacts/`.
- Host-applied package: all 21 extent CRCs valid, `e2fsck -fn` clean,
  `/pmos_whole_device` present, `fstab` UUID
  `4bbf2d3a-173f-4e5a-8108-f0225fec988f`, `/boot` commented.
- Applied image: `mnld` md5 `675e8542c71a259602d3240282f8fe52`,
  `MNL_Config.xml` md5 `8c472104545364d72866f243731a14d7`,
  `mpe.conf` md5 `d5078e6bbbca7acdadd0ded1e66a7609`, GPS module hashes match
  `deploy/gnss/modules/`, 14 system libs, 121 certs, socket symlink and
  `/system/vendor` symlink correct.
- Android dry-run of the final package: checksums verified, userdata
  `/dev/block/sdc64`, super `sdc62`, metadata `sdc13`, frp `sdc4`; no writes.
  `/data/pmos` remained untouched and the staged package/key were removed.
- Installer self-tests: 16 unit tests, all 13 CLI self-test checks, and
  `--gui-smoke-test` pass.

Not verified: an actual GNSS start inside a freshly installed whole-device
rootfs (the direct-rootfs boot itself is still untested).

## 14. Installer Account Prompt (2026-11-20)

The installer now asks for the login during installation instead of requiring
a separately prepared hash file:

- **GUI:** the account section has no disable checkbox. Username, password and
  confirmation are required whenever a dual-boot or whole-device rootfs is
  installed. The username has no default; the placeholder is only an example.
  Validation rejects an empty or invalid username, an empty password, and a
  mismatch. The confirmation dialog shows the login, and the hash is passed to
  `install_pmos_rootfs.sh` through a mode-0600 temporary file that is deleted
  after the helper exits.
- **CLI:** interactive runs prompt `pmOS username:` with no default, then ask
  for the password twice without echo. Invalid or empty input still aborts
  rather than substituting `user`. `--username` plus `--password-file` or
  `--password-hash-file` remains available for unattended runs.
- **Whole-device mode:** the same account is applied to the staging rootfs, so
  the prepared package contains the entered login and hash.
- **Advanced override:** `--no-account` remains a CLI-only explicit opt-out that
  keeps the image default. The GUI never selects it.

Two interactive-shell bugs were fixed as part of this change:

- `is_tty` only checked stdin now. Prompt answers are read through command
  substitution, so stdout is a pipe even in a real terminal; the old stdin+stdout
  check silently skipped the mode/source/account prompts.
- `ask_password` writes its cosmetic newlines to stderr. They previously landed
  in the captured password value and would have been hashed as part of it.

Validation for this change: 16 backend unit tests, all 13 CLI self-test checks,
`--gui-smoke-test`, `bash -n install_pmos_rootfs.sh`, Python compilation, and
`git diff --check` pass. A PTY run prompted `pmOS username: promptuser`, read
the password twice without echo, and printed
`Account: promptuser (only a SHA-512 crypt hash leaves the host)`. That run was
stopped during host-side payload preparation before any device staging; the
temporary host tree was removed and `/data/pmos` was untouched.

## 15. Bluetooth A2DP/OPP and Jack-Profile Fixes (2026-11-22)

This round fixed the Bluetooth bridge framing, restored the RFCOMM/HIDP
protocol modules, made the adapter identity match stock Android, added OBEX
auto-accept, and corrected the headphone-jack control lookup. Device:
TB351FU on slot B, kernel
`6.12.23-android16-5-gd2c91f0c3b11-4k-g9cfa397996e7-dirty #417`.

### H4 framing in `btbridge.py`

The old bridge copied fixed 512-byte chunks from the pty to `/dev/stpbt`.
`/dev/stpbt` treats every `write()` as one complete STP/HCI packet, so a
612-byte A2DP ACL packet arrived as 512 + 100 bytes and the firmware parsed
the tail as a new packet. The stock HCI snoop shows a maximum record of 617
bytes (612-byte ACL payload plus the 5-byte H4/ACL header), confirming the
problem.

`deploy/root_scripts/btbridge.py` now:

- parses H4 Command/ACL/SCO/Event/ISO lengths,
- buffers partial packets from the pty,
- writes exactly one complete HCI packet per `/dev/stpbt` write,
- handles short writes and `EINTR`/`EAGAIN`,
- keeps the pty/`btattach` topology and SIGTERM cleanup.

Verified with A2DP to `94:88:69:29:50:22`: **25,000 packets sent,
`max=681`, no WMT/STP assert**. This is the same speaker that stock Android
drove with SBC 44.1 kHz/16-bit/stereo, so the codec path is equivalent.

### RFCOMM and HIDP modules

`deploy/scripts/init_bt.sh` now loads:

```
bluetooth rfcomm hidp pwrseq-core btbcm btqca hci_uart bt_drv_connac1x
```

`rfcomm.ko` is required for HFP and OBEX; `hidp.ko` is required for Bluetooth
keyboards/mice. `bluetooth.ko` still loads first. `deploy/modules.tar.xz` now
contains **36 modules**, including `rfcomm.ko` and `hidp.ko`; `bluetooth.ko`
was already present.

### Adapter identity

`deploy/configs/bluetooth-main.conf` sets the stock identity:

```
[General]
Name = Lenovo Tab Plus
Class = 0x5e020c
DiscoverableTimeout = 0
PairableTimeout = 0
```

The name is also set through `/etc/machine-info`. Stock Android's host-side
class observation was `0x5e020c`; before this change the host saw
`0x007c020c`.

### OBEX / Object Push

`deploy/services/user/pmos-obex.service` runs
`/usr/lib/bluetooth/obexd -n -a -r %h/Downloads` as a per-user service.
Phosh has no OBEX authorization agent, so `-a` is required for incoming
pushes. `install_pmos_rootfs.sh` now honors each unit's `WantedBy=` target
instead of forcing every service into `multi-user.target.wants`.

Verified: host -> pmOS 48-byte transfer completed 48/48 bytes. Host -> stock
Android was verified separately (16/16 bytes, explicit Accept). Tablet ->
host OPP is still blocked by a host-side `org.bluez.obex` name conflict
(`obexd_recv.log`: `Name already in use`, `manager_init failed`).

### Jack-profile control name

`deploy/scripts/pmos-jack-profile.sh` now looks for `Headphone Jack` first and
keeps `Headset Jack` as a fallback. The old code only looked for
`Headset Jack`, a control that does not exist on the current card, so the
watcher always read `jack=off` and never switched to the headphone/AUX
profile. It also suspends/reopens the headphone PCM after a switch so
PipeWire does not keep the old profile's stream open.

### What is still not verified

- **Aux playback with wired headphones** is still unverified. The live DT has
  no ACCDET/headset-codec wiring and `CONFIG_SND_SOC_MT6359_ACCDET` is not
  set. Stock DT does contain `mt6358-accdet` (`status = "okay"`), so the
  hardware wiring exists; a kernel/DT change is required and awaits explicit
  approval plus a headset to test.
- **Tablet -> PC A2DP** is blocked by the host-side BlueZ A2DP sink
  registration, not by the tablet bridge. The host card
  `bluez_card.00_00_46_67_61_01` disappeared after the reboot.
- **Tablet -> host OPP** awaits the D-Bus activation override for
  `org.bluez.obex`.
- **Stock OPP send** from the tablet was not exercised.

### Validation run

```
bash -n install_pmos_rootfs.sh
bash -n deploy/scripts/init_bt.sh
bash -n deploy/scripts/pmos-jack-profile.sh
bash -n deploy/scripts/pmos-session-guard.sh
python3 -m py_compile deploy/root_scripts/btbridge.py
PYTHONPATH=installer python3 -m tb351fu_installer --self-test
git diff --check
```

The self-test reports **17 passed, 0 failed, 0 skipped**, including the
sysinit-ordered MT6789 audio modules and the `Headphone Jack` lookup.
