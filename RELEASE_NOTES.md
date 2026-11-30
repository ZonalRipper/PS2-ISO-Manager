# 🫧 PS2 ISO Manager — Release v2.2 (APA / PFS & Naming Reliability Update)

**PS2 ISO Manager v2.2** is a major reliability update fixing critical real-world bugs reported for **Internal PS2 HDD (APA / PFS)** installations, **source file safety**, **non-ASCII game titles**, and **OPL Game ID formatting**.

---

## 🛠️ Critical Fixes in v2.2

### 1. Read-Only Source Folder Guarantee (No More In-Place Source Renaming!)
- **Fixed:** Auto Pilot previously ran `os.rename()` directly on files inside your **Source Folder** before copying to USB/SMB or injecting to APA/PFS—and deleted source `.iso` files when `.ZSO` compression was enabled.
- **Now:** Auto Pilot **never renames or deletes `.iso` files in your Source Folder**. Standard naming applies strictly to the copied destination file on USB/SMB or the APA display title on your PS2 HDD, and `.ZSO` compression stages through a temporary directory before pushing to your OPL drive. *(Standalone **Local Disc Tools → Standardize Names** remains opt-in when you explicitly want to rename local PC files.)*

### 2. Pure ASCII Transliteration Everywhere (`Ōkami` → `Okami`) + Win32 8.3 Path Fallback
- **Fixed:** 114 titles in `PS2.data.json` contained non-ASCII diacritics/symbols (such as `Ōkami`, `Sébastien`, `Skræmmeøen`, `Sega³`). Passing paths containing non-ANSI glyphs like `Ō` to `hdl_dump.exe` caused Windows ANSI codepage errors and aborted game installs.
- **Now:** All database titles, filenames, APA partition titles, and `CFG` titles are automatically transliterated to clean 7-bit printable ASCII (`Ōkami` → `Okami`, `Sébastien` → `Sebastien`, etc.). In addition, a Windows `GetShortPathNameW` (8.3 short path) fallback is applied automatically before invoking Win32 ANSI CLI tools (`hdl_dump`, `ziso`) so even pre-existing user folders/files containing accents work cleanly.

### 3. Canonical OPL Underscore IDs Preserved (`SLUS_211.15`, Never Hyphens!)
- **Fixed:** Filenames and APA titles previously replaced `_` with `-` (`Title [SLUS-211.15].iso`), breaking legacy OPL filename ID matching, external OPL art/CFG utilities, and wasting APA's 32-byte partition name limit.
- **Now:**
  - USB/SMB naming preserves canonical Sony/OPL underscores: **`SLUS_211.15.Okami.iso`** (with ID prefix) or **`Okami.iso`** (clean title only).
  - APA/PFS injection passes only the clean ASCII game title (`Okami`) to `hdl_dump`—matching **HDL Batch Installer**—since APA already stores `SLUS_211.15` in its dedicated `startup` header field.

### 4. Accurate APA / PFS Injection & Boot Reliability
- **Authoritative CD vs. DVD & `SYSTEM.CNF` Probing (`hdl_dump cdvd_info2`):** Previously, CD vs. DVD was guessed by `< 700 MB` file size (mis-injecting `< 700 MB` PS2 DVD games as CD!) and a raw 15 MB byte regex overrode `hdl_dump`'s own `SYSTEM.CNF` startup ELF reader. Auto Pilot now probes every ISO with **`hdl_dump cdvd_info2 --csv`** to get the true disc media type (`CD`, `DVD`, `DVD-9`) and exact `BOOT2` startup ELF directly from `SYSTEM.CNF`, and `extract_game_id()` now prioritizes `BOOT2 = cdrom0:\...;1` over raw-byte scanning.
- **Post-Format `hdl_dump diag` Check:** Formatting a drive to APA/PFS now automatically runs `hdl_dump diag` afterward to verify APA partition chain integrity (with a clear tip recommending native wLaunchELF HDDManager formatting for problematic 1 TB+ SMR / ex-GPT drives).

---

## 📦 Installation & Usage (Standalone Windows `.exe`)
1. Download **`PS2-ISO-Manager.exe`** from the Assets section below *(and optionally verify against `PS2-ISO-Manager.exe.sha256` using `Get-FileHash .\PS2-ISO-Manager.exe -Algorithm SHA256`)*.
2. Double-click `PS2-ISO-Manager.exe` to launch—no Python installation or external dependencies required.
3. **Windows SmartScreen Note:** Until open-source code signing via SignPath Foundation is active, Windows may show *"Windows protected your PC"* on first run. Click **More info → Run anyway** (or verify the SHA-256 checksum / build from source).
4. Existing **v2.1.1** users can update automatically in one click via the built-in GitHub Auto-Updater!
