import os
import re
import sys
import glob
import socket
import subprocess
import urllib.request
import json
import asyncio
import uuid
import threading
import time
import shutil
import base64
import ctypes
import tempfile
import urllib.parse
import webbrowser
import tkinter as tk
from tkinter import filedialog
from typing import List, Dict, Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response, FileResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
import uvicorn

from ps2_utility.core import (
    extract_game_id,
    format_size,
    to_ascii_safe,
    AnsiSafeFile,
    resource_path,
    get_drive_info,
    split_iso_to_ul,
    read_ul_cfg_ids,
    verify_disc_image,
    read_opl_cfg,
    write_opl_cfg,
    detect_bin_track_mode,
    generate_cue_for_bin,
)
from ps2_utility.pfs import (
    is_admin,
    is_pfs_target,
    sanitize_hdl_title,
    sanitize_pfs_token,
    probe_iso_with_hdl_dump,
    query_ps2_hdd_drives,
    inspect_ps2_hdd,
    pfs_list_dir,
    pfs_download_files,
    pfs_upload_files,
    pfs_delete_entries,
    pfs_mkdir,
    pfs_create_opl_partition,
    hdl_rename_game,
    pfs_remove_hdl_partition,
    upload_opl_assets_to_pfs,
    list_physical_disks_for_format,
    format_drive_to_pfs,
)
from ps2_utility.updater import (
    APP_VERSION,
    GITHUB_RELEASES_WEB,
    is_allowed_github_url,
    check_for_updates,
    download_and_verify_update,
    launch_self_replace_updater,
)

# Redirect stdout/stderr when running as a windowed PyInstaller executable (console=False)
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

app = FastAPI(title="PS2 ISO Manager Web")
templates = Jinja2Templates(directory=resource_path("templates"))

# --- Load GameDB in memory ---
game_db = {}
game_meta_db = {}
db_path = resource_path("PS2.data.json")
if os.path.exists(db_path):
    try:
        with open(db_path, 'r', encoding='utf-8', errors='ignore') as f:
            data = json.load(f)
            for raw_id, game_info in data.items():
                if not isinstance(game_info, dict):
                    continue
                game_title = (game_info.get("title") or "").strip()
                clean_key = raw_id.replace('_', '').replace('-', '').replace('.', '').replace(' ', '').upper()
                if clean_key and game_title:
                    game_db[clean_key] = game_title
                    game_meta_db[clean_key] = game_info
        print(f"[SYSTEM] Loaded {len(game_db)} titles from local database.")
    except Exception as e:
        print(f"[ERROR] Failed to parse database: {e}")


def format_meta_field(value, default: str) -> str:
    """Normalize string or list metadata fields from PS2.data.json."""
    if isinstance(value, list):
        cleaned = [str(v).strip().rstrip('.') for v in value if str(v).strip()]
        return ", ".join(cleaned) if cleaned else default
    if isinstance(value, str) and value.strip():
        return value.strip().rstrip('.')
    return default


# --- Shared File Helpers ---
ILLEGAL_FS_CHARS = re.compile(r'[\\/*?:"<>|]')

# .bin is deliberately excluded: renaming a .bin breaks the FILE reference inside its .cue.
RENAMEABLE_EXTS = ('.iso', '.zso', '.chd')

def lookup_title(clean_id):
    """Database title transliterated to pure printable ASCII and safe for Windows/OPL/APA, or ''."""
    if not clean_id:
        return ""
    raw_title = game_db.get(clean_id, "")
    ascii_title = to_ascii_safe(raw_title)
    return ILLEGAL_FS_CHARS.sub("", ascii_title).strip()

def build_rename_target(fpath, clean_id, raw_id, include_id):
    """Full path the file should be renamed to (canonical OPL underscore format, pure ASCII), or None."""
    ext = os.path.splitext(fpath)[1].lower()
    title = lookup_title(clean_id)
    if not raw_id or not title or ext not in RENAMEABLE_EXTS:
        return None
    # Preserve canonical Sony/OPL underscore ID (e.g. SLUS_211.15.Okami.iso), never replace '_' with '-'
    canon_id = raw_id.upper()
    new_name = f"{canon_id}.{title}{ext}" if include_id else f"{title}{ext}"
    return os.path.join(os.path.dirname(fpath), new_name)


def compute_dest_filename(fpath, clean_id, raw_id, enable_rename: bool, include_id: bool, ext_override: str = None) -> str:
    """Compute the destination filename on USB/SMB OPL drive without ever mutating the source file."""
    orig_name = os.path.basename(fpath)
    orig_stem, orig_ext = os.path.splitext(orig_name)
    ext = (ext_override or orig_ext).lower()
    if enable_rename and raw_id and clean_id:
        title = lookup_title(clean_id)
        if title:
            canon_id = raw_id.upper()
            return f"{canon_id}.{title}{ext}" if include_id else f"{title}{ext}"
    safe_stem = ILLEGAL_FS_CHARS.sub("", to_ascii_safe(orig_stem)).strip() or orig_stem
    return f"{safe_stem}{ext}"


def evaluate_rename(fpath, clean_id, raw_id, include_id):
    """Evaluate what a rename operation will do for `fpath`.

    Returns (op_status, new_path, message):
      - 'rename': file will be renamed to `new_path`
      - 'already_named': filename already matches the target name exactly
      - 'conflict': another distinct file already exists at `new_path`
      - 'not_in_db': Game ID was extracted, but is not in PS2.data.json
      - 'no_id': no Game ID could be extracted from header or filename
    """
    filename = os.path.basename(fpath)
    new_path = build_rename_target(fpath, clean_id, raw_id, include_id)
    if not new_path:
        if clean_id:
            return "not_in_db", None, "Game ID not found in database"
        return "no_id", None, "No Game ID detected"

    new_name = os.path.basename(new_path)
    if filename == new_name:
        return "already_named", new_path, "No change needed (already matches standard name)"

    if os.path.exists(new_path):
        try:
            is_same = os.path.samefile(fpath, new_path)
        except OSError:
            is_same = (os.path.normcase(os.path.abspath(fpath)) == os.path.normcase(os.path.abspath(new_path)))
        if not is_same:
            return "conflict", new_path, f"Target '{new_name}' already exists"

    return "rename", new_path, new_name

def find_cue(bin_path):
    """The .cue sitting next to a .bin (same base name), or None."""
    base, _ = os.path.splitext(bin_path)
    for ext in ('.cue', '.CUE', '.Cue'):
        if os.path.exists(base + ext):
            return base + ext
    return None

def remove_quietly(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass

async def run_tool(cmd, session, tag, stream=True, env=None, cwd=None):
    """Run an external tool, logging its output, and terminate it as soon as the user cancels.

    Output is read in chunks rather than with readline(), so the pipe can never fill up and stall
    the tool, and '\\r'-redrawn progress lines collapse to their final state.
    Returns (returncode, cancelled).
    """
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        cwd=cwd,
        creationflags=creationflags,
    )

    async def watch_cancel():
        while proc.returncode is None:
            if session.cancel_requested:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                return
            await asyncio.sleep(0.2)

    def log_line(raw):
        text = raw.split(b'\r')[-1].decode('utf-8', errors='ignore').strip()
        if text and stream:
            session.logs.append(f"[{tag}] {text}")

    watcher = asyncio.create_task(watch_cancel())
    try:
        buf = b""
        while True:
            chunk = await proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            *lines, buf = buf.split(b'\n')
            for raw in lines:
                log_line(raw)
        log_line(buf)
        await proc.wait()
    finally:
        watcher.cancel()
    return proc.returncode, session.cancel_requested

async def convert_bin_to_iso(bin_path, session, stream=True):
    """Convert a BIN/CUE pair to '<name>_converted.iso'. Auto-recreates a missing .cue file if needed."""
    name = os.path.basename(bin_path)
    cue_path = find_cue(bin_path)
    if not cue_path:
        try:
            cue_path, track_mode = generate_cue_for_bin(bin_path)
            session.logs.append(f"[CUE] {name}: Missing .cue file detected — automatically recreated '{os.path.basename(cue_path)}' ({track_mode}).")
        except Exception as e:
            session.logs.append(f"[ERROR] {name}: Failed to auto-generate missing .cue file ({e}).")
            return None

    base_path, _ = os.path.splitext(bin_path)
    out_prefix = base_path + "_converted"
    final_iso = out_prefix + ".iso"
    if os.path.exists(final_iso):
        session.logs.append(f"[SKIP] {name}: {os.path.basename(final_iso)} already exists, using it.")
        return final_iso

    # bchunk appends a track number to its output (e.g. game_converted01.iso), so find what it made.
    track_pattern = glob.escape(out_prefix) + "[0-9][0-9].*"
    before = set(glob.glob(track_pattern))
    rc, cancelled = await run_tool([resource_path("bchunk.exe"), bin_path, cue_path, out_prefix], session, "BCHUNK", stream)
    produced = sorted(set(glob.glob(track_pattern)) - before)

    if cancelled or rc != 0:
        for p in produced:
            remove_quietly(p)
        if not cancelled:
            session.logs.append(f"[ERROR] bchunk failed on {name} (exit code {rc}).")
        return None

    data_tracks = [p for p in produced if p.lower().endswith('.iso')]
    if not data_tracks:
        session.logs.append(f"[ERROR] bchunk produced no ISO data track for {name}.")
        return None

    os.replace(data_tracks[0], final_iso)
    extras = [p for p in produced if p != data_tracks[0]]
    if extras:
        session.logs.append(f"[SYSTEM] {name}: kept {len(extras)} extra track file(s) alongside the ISO.")
    return final_iso

async def compress_iso_to_zso(iso_path, session, stream=True):
    """Compress an ISO to ZSO. Returns the ZSO path, or None (any partial output is removed)."""
    name = os.path.basename(iso_path)
    out_zso = os.path.splitext(iso_path)[0] + ".zso"
    if os.path.exists(out_zso):
        session.logs.append(f"[SKIP] {name}: {os.path.basename(out_zso)} already exists.")
        return None

    rc, cancelled = await run_tool([resource_path("ziso.exe"), "-i", iso_path, "-o", out_zso], session, "ZISO", stream)
    if cancelled or rc != 0 or not os.path.exists(out_zso) or os.path.getsize(out_zso) == 0:
        remove_quietly(out_zso)
        if not cancelled:
            session.logs.append(f"[ERROR] ziso failed on {name} (exit code {rc}).")
        return None
    return out_zso


async def decompress_zso_to_iso(zso_path, session, stream=True):
    """Decompress a ZSO back to standard ISO. Returns the ISO path, or None on failure."""
    name = os.path.basename(zso_path)
    out_iso = os.path.splitext(zso_path)[0] + ".iso"
    if os.path.exists(out_iso):
        session.logs.append(f"[SKIP] {name}: {os.path.basename(out_iso)} already exists.")
        return None

    rc, cancelled = await run_tool([resource_path("ziso.exe"), "-i", zso_path, "-o", out_iso], session, "ZISO", stream)
    if cancelled or rc != 0 or not os.path.exists(out_iso) or os.path.getsize(out_iso) == 0:
        remove_quietly(out_iso)
        if not cancelled:
            session.logs.append(f"[ERROR] ziso decompression failed on {name} (exit code {rc}).")
        return None
    return out_iso


async def convert_chd_to_iso(chd_path, session, stream=True):
    """Extract a CHD disc image into '<name>_converted.iso'. Handles both raw/DVD and CD-track CHDs."""
    name = os.path.basename(chd_path)
    base_path, _ = os.path.splitext(chd_path)
    final_iso = base_path + "_converted.iso"
    if os.path.exists(final_iso):
        session.logs.append(f"[SKIP] {name}: {os.path.basename(final_iso)} already exists, using it.")
        return final_iso

    chdman_exe = resource_path("chdman.exe")
    if not os.path.exists(chdman_exe):
        session.logs.append(f"[ERROR] chdman.exe not found; cannot convert {name}.")
        return None

    # Inspect CHD metadata to determine whether it is a CD-track CHD (CHT2/CHTR/CHCD) or a raw/DVD CHD
    is_cd_chd = False
    try:
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        proc = await asyncio.create_subprocess_exec(
            chdman_exe, "info", "-i", chd_path,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=creationflags
        )
        out_bytes, _ = await proc.communicate()
        info_txt = out_bytes.decode('utf-8', errors='ignore')
        if any(tag in info_txt for tag in ("Tag='CHT2'", "Tag='CHTR'", "Tag='CHCD'")):
            is_cd_chd = True
    except Exception:
        pass

    if is_cd_chd:
        tmp_cue = base_path + "_chdtmp.cue"
        tmp_bin = base_path + "_chdtmp.bin"
        remove_quietly(tmp_cue)
        remove_quietly(tmp_bin)
        rc, cancelled = await run_tool(
            [chdman_exe, "extractcd", "-f", "-i", chd_path, "-o", tmp_cue, "-ob", tmp_bin],
            session, "CHDMAN", stream
        )
        if cancelled or rc != 0 or not os.path.exists(tmp_bin):
            remove_quietly(tmp_cue)
            remove_quietly(tmp_bin)
            if not cancelled:
                session.logs.append(f"[ERROR] chdman extractcd failed on {name} (exit code {rc}).")
            return None
        converted = await convert_bin_to_iso(tmp_bin, session, stream=stream)
        remove_quietly(tmp_cue)
        remove_quietly(tmp_bin)
        if converted and os.path.exists(converted):
            os.replace(converted, final_iso)
            return final_iso
        return None
    else:
        rc, cancelled = await run_tool(
            [chdman_exe, "extractraw", "-f", "-i", chd_path, "-o", final_iso],
            session, "CHDMAN", stream
        )
        if cancelled or rc != 0 or not os.path.exists(final_iso) or os.path.getsize(final_iso) == 0:
            remove_quietly(final_iso)
            if not cancelled:
                session.logs.append(f"[ERROR] chdman extractraw failed on {name} (exit code {rc}).")
            return None
        return final_iso


def build_default_cfg_for_game(raw_id: str, clean_id: str = "", existing: dict = None) -> dict:
    """Build a dictionary of OPL CFG fields using PS2.data.json metadata merged with any existing CFG."""
    if not clean_id and raw_id:
        clean_id = raw_id.replace('_', '').replace('-', '').replace('.', '').replace(' ', '').upper()
    db_info = game_meta_db.get(clean_id, {})
    base = dict(existing or {})
    base["CfgVersion"] = base.get("CfgVersion", "8")
    base["$ConfigSource"] = base.get("$ConfigSource", "1")
    base["Title"] = base.get("Title") or to_ascii_safe(game_db.get(clean_id, "")) or raw_id
    dev = format_meta_field(db_info.get("developer"), "")
    pub = format_meta_field(db_info.get("publisher"), "")
    genre = format_meta_field(db_info.get("genre"), "")
    rel = format_meta_field(db_info.get("release_date") or db_info.get("date"), "")
    reg = format_meta_field(db_info.get("region"), "")
    if dev and not base.get("Developer"):
        base["Developer"] = dev
    if pub and not base.get("Publisher"):
        base["Publisher"] = pub
    if genre and not base.get("Genre"):
        base["Genre"] = genre
    if rel and not base.get("Release"):
        base["Release"] = rel
    if reg and not base.get("Region"):
        base["Region"] = reg
    return base


def generate_opl_cfg_sync(opl_root: str, raw_id: str, clean_id: str = "", overwrite: bool = False) -> bool:
    """Create or update CFG/{raw_id}.cfg on an OPL root folder. Returns True if written."""
    if not raw_id:
        return False
    cfg_dir = os.path.join(opl_root, "CFG")
    os.makedirs(cfg_dir, exist_ok=True)
    cfg_path = os.path.join(cfg_dir, f"{raw_id}.cfg")
    if os.path.exists(cfg_path) and not overwrite:
        return False
    existing = read_opl_cfg(cfg_path) if os.path.exists(cfg_path) else {}
    # If overwriting metadata, clear auto metadata keys while preserving user compatibility/VMC keys
    if overwrite and existing:
        for k in ("Title", "Developer", "Publisher", "Genre", "Release", "Region"):
            existing.pop(k, None)
    merged = build_default_cfg_for_game(raw_id, clean_id, existing)
    write_opl_cfg(cfg_path, merged)
    return True


# --- Data Models ---
class FolderResponse(BaseModel):
    path: str
    error: str = ""

class ScanRequest(BaseModel):
    source_path: str

class DestRequest(BaseModel):
    dest_path: str

class ParseRequest(BaseModel):
    filepath: str

class GameFile(BaseModel):
    filename: str
    path: str
    ext: str
    size: str
    size_bytes: int = 0
    raw_id: str
    clean_id: str
    clean_title: str
    missing_cue: bool = False

class RunQueueRequest(BaseModel):
    source: str
    target: str
    dest_mode: str = "folder"
    files: List[GameFile]
    keep_bin: bool
    enable_rename: bool
    rename_id: bool
    comp_choice: str
    auto_art: bool
    auto_cfg: bool = True
    split_fat32: bool = True

class PfsInspectRequest(BaseModel):
    device: str

class PfsLsRequest(BaseModel):
    device: str
    partition: str = "+OPL"
    path: str = "/"

class PfsMkdirRequest(BaseModel):
    device: str
    partition: str = "+OPL"
    path: str = "/"
    folder_name: str

class PfsRmRequest(BaseModel):
    device: str
    partition: str = "+OPL"
    path: str = "/"
    name: str
    is_dir: bool = False

class PfsUploadRequest(BaseModel):
    device: str
    partition: str = "+OPL"
    path: str = "/"
    filename: str
    data_b64: str

class PfsDownloadRequest(BaseModel):
    device: str
    partition: str = "+OPL"
    path: str = "/"
    filename: str

class PfsCreateOplRequest(BaseModel):
    device: str
    size_mb: int = 256

class PfsRenameGameRequest(BaseModel):
    device: str
    current_title: str
    new_title: str

class PfsDeleteGameRequest(BaseModel):
    device: str
    partition_name: str

class PfsFormatDriveRequest(BaseModel):
    device: str
    confirm_phrase: str
    create_opl: bool = True
    opl_size_mb: int = 256
    clear_windows_layout: bool = True

class UsbInspectRequest(BaseModel):
    root_path: str

class UsbLsRequest(BaseModel):
    root_path: str
    rel_path: str = ""

class UsbMkdirRequest(BaseModel):
    root_path: str
    rel_path: str = ""
    folder_name: str

class UsbRenameRequest(BaseModel):
    root_path: str
    rel_path: str = ""
    old_name: str
    new_name: str

class UsbRmRequest(BaseModel):
    root_path: str
    rel_path: str = ""
    name: str
    ul_game_id: str = ""

class UsbUploadRequest(BaseModel):
    root_path: str
    rel_path: str = ""
    filename: str
    data_b64: str

class UsbFileRequest(BaseModel):
    root_path: str
    rel_path: str = ""
    filename: str

class ToolkitRequest(BaseModel):
    target_path: str
    action: str
    rename_id: bool = True
    keep_bin: bool = False
    keep_iso: bool = False
    keep_zso: bool = False
    art_mode: str = "missing_partial"
    cfg_mode: str = "missing"
    clean_mode: str = "all"
    selected_paths: List[str] = []

class ToolkitPreviewRequest(BaseModel):
    target_path: str
    action: str
    rename_id: bool = True
    keep_bin: bool = False
    keep_iso: bool = False
    keep_zso: bool = False
    art_mode: str = "missing_partial"
    cfg_mode: str = "missing"
    clean_mode: str = "all"
    filepaths: List[str] = []

class CustomArtUploadRequest(BaseModel):
    target_path: str
    raw_id: str
    art_type: str
    data_url: str

class GameCfgRequest(BaseModel):
    target_path: str
    raw_id: str

class SaveGameCfgRequest(BaseModel):
    target_path: str
    raw_id: str
    cfg_data: Dict[str, Any]

class OpenUrlRequest(BaseModel):
    url: str

# --- Native Dialogs via Tkinter (Compatible with PyInstaller & PyWebView) ---
def pick_folder_native(title: str) -> str:
    print(f"\n[SYSTEM] Triggering folder picker: {title}")
    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes('-topmost', True)
    except Exception:
        pass
    path = filedialog.askdirectory(title=title)
    root.destroy()
    return path.strip() if path else ""

def pick_file_native(title: str, action: str) -> str:
    print(f"\n[SYSTEM] Triggering file picker for: {action}")
    tk_filters = "*.iso;*.zso;*.bin;*.chd"
    if action == "convert":
        tk_filters = "*.bin;*.chd"
    elif action == "compress":
        tk_filters = "*.iso"
    elif action == "decompress":
        tk_filters = "*.zso"

    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes('-topmost', True)
    except Exception:
        pass
    path = filedialog.askopenfilename(
        title=title, 
        filetypes=[('PS2 Images', tk_filters), ('All files', '*.*')]
    )
    root.destroy()
    return path.strip() if path else ""

# --- Routes ---
@app.get("/", response_class=HTMLResponse)
def serve_ui(request: Request):
    return templates.TemplateResponse(request=request, name="index.html", context={"request": request, "app_version": APP_VERSION})

@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    icon_path = resource_path("app_icon.ico")
    if os.path.exists(icon_path):
        return FileResponse(icon_path, media_type="image/x-icon")
    return Response(content=b"", media_type="image/x-icon")


# --- GitHub Auto-Updater State & Endpoints ---
_update_cache = {"ts": 0.0, "data": None}
_update_state = {
    "state": "idle",  # idle | downloading | verifying | ready | installing | error
    "downloaded_bytes": 0,
    "total_bytes": 0,
    "percent": 0.0,
    "downloaded_fmt": "0 B",
    "total_fmt": "0 B",
    "message": "",
    "error": "",
    "staged_path": "",
    "target_version": "",
}
_update_lock = threading.Lock()


@app.get("/api/update/check")
def api_update_check(force: int = 0):
    now = time.time()
    if not force and _update_cache["data"] and (now - _update_cache["ts"]) < 60.0:
        return _update_cache["data"]
    result = check_for_updates(APP_VERSION)
    if result.get("status") == "ok":
        _update_cache["ts"] = now
        _update_cache["data"] = result
    return result


@app.get("/api/update/status")
def api_update_status():
    with _update_lock:
        return {k: v for k, v in _update_state.items() if k != "staged_path"}


@app.post("/api/update/download")
def api_update_download():
    with _update_lock:
        if _update_state["state"] in ("downloading", "verifying", "installing"):
            return {"status": "busy", "error": "An update download is already in progress."}

    info = _update_cache["data"] or check_for_updates(APP_VERSION)
    if info.get("status") != "ok":
        return {"status": "error", "error": info.get("error") or "Could not check GitHub for updates."}
    if not info.get("update_available"):
        return {"status": "up_to_date", "error": f"Already running the latest version (v{APP_VERSION})."}
    if not info.get("download_url"):
        return {"status": "error", "error": "Latest GitHub release does not contain a PS2-ISO-Manager.exe asset."}

    with _update_lock:
        _update_state.update({
            "state": "downloading",
            "downloaded_bytes": 0,
            "total_bytes": int(info.get("asset_size") or 0),
            "percent": 0.0,
            "downloaded_fmt": "0 B",
            "total_fmt": info.get("asset_size_fmt") or "Unknown",
            "message": f"Starting download for v{info.get('latest_version')}...",
            "error": "",
            "staged_path": "",
            "target_version": info.get("latest_version") or "",
        })

    def progress_cb(downloaded: int, total: int, msg: str):
        pct = round((downloaded / total) * 100.0, 1) if total > 0 else 0.0
        with _update_lock:
            _update_state["state"] = "verifying" if "verifying" in msg.lower() else "downloading"
            _update_state["downloaded_bytes"] = downloaded
            _update_state["total_bytes"] = total
            _update_state["percent"] = min(100.0, pct)
            _update_state["downloaded_fmt"] = format_size(downloaded)
            _update_state["total_fmt"] = format_size(total) if total > 0 else "Unknown"
            _update_state["message"] = msg

    def worker():
        ok, staged_path, err = download_and_verify_update(
            download_url=info["download_url"],
            expected_size=int(info.get("asset_size") or 0),
            sha256_url=info.get("sha256_url") or "",
            asset_name=info.get("asset_name") or "PS2-ISO-Manager.exe",
            progress_cb=progress_cb,
        )
        with _update_lock:
            if ok:
                _update_state["state"] = "ready"
                _update_state["percent"] = 100.0
                _update_state["staged_path"] = staged_path
                _update_state["message"] = f"v{info.get('latest_version')} verified and ready to install!"
                _update_state["error"] = ""
            else:
                _update_state["state"] = "error"
                _update_state["error"] = err or "Update download failed."
                _update_state["message"] = "Update failed."

    threading.Thread(target=worker, daemon=True).start()
    return {"status": "started"}


@app.post("/api/update/apply")
def api_update_apply():
    if is_running or any(s.is_running for s in active_sessions.values()):
        return {"status": "error", "error": "Please wait for active file or drive operations to finish before installing the update."}

    with _update_lock:
        if _update_state["state"] != "ready" or not _update_state.get("staged_path"):
            return {"status": "error", "error": "No verified update is ready to install."}
        staged = _update_state["staged_path"]
        _update_state["state"] = "installing"
        _update_state["message"] = "Replacing executable and restarting..."

    ok, err = launch_self_replace_updater(staged)
    if not ok:
        with _update_lock:
            _update_state["state"] = "error"
            _update_state["error"] = err
        return {"status": "error", "error": err}

    # Exit shortly after returning the JSON response so the detached updater can swap the EXE cleanly
    def delayed_exit():
        time.sleep(0.45)
        os._exit(0)

    threading.Thread(target=delayed_exit, daemon=True).start()
    return {"status": "restarting"}


@app.post("/api/open-url")
def api_open_url(req: OpenUrlRequest):
    url = (req.url or "").strip() or GITHUB_RELEASES_WEB
    if not is_allowed_github_url(url):
        return {"status": "error", "error": "Only official GitHub URLs can be opened from here."}
    try:
        webbrowser.open(url)
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "error": str(e)}

@app.get("/api/select-source", response_model=FolderResponse)
def select_source_folder():
    path = pick_folder_native("Select Source Folder (Games)")
    return FolderResponse(path=path if path else "No Folder Selected")

@app.get("/api/select-destination", response_model=FolderResponse)
def select_dest_folder():
    path = pick_folder_native("Select OPL Target Destination")
    return FolderResponse(path=path if path else "No OPL Destination Selected")

@app.get("/api/select-toolkit-folder", response_model=FolderResponse)
def select_toolkit_folder(action: str = "all"):
    opl_actions = ("art", "cfg", "clean")
    title = "Select Target OPL Root Folder (Must contain CD/DVD/ART)" if action in opl_actions else "Select Target Folder for Toolkit Action"
    path = pick_folder_native(title)
    return FolderResponse(path=path if path else "")

@app.get("/api/select-file", response_model=FolderResponse)
def select_single_file(action: str = "all"):
    path = pick_file_native("Select Target Game File", action)
    return FolderResponse(path=path if path else "")

@app.post("/api/get-source-files")
def get_source_files(req: ScanRequest):
    files = []
    if not os.path.exists(req.source_path):
        return {"files": files}
    for root_dir, _, filenames in os.walk(req.source_path):
        for filename in filenames:
            if filename.lower().endswith(('.iso', '.zso', '.chd', '.bin')):
                files.append(os.path.join(root_dir, filename))
    return {"files": files}

@app.post("/api/get-dest-files")
def get_dest_files(req: DestRequest):
    files = set()
    for sub in ["CD", "DVD"]:
        p = os.path.join(req.dest_path, sub)
        if os.path.exists(p):
            for fn in os.listdir(p):
                files.add(fn.lower())
    drive_info = get_drive_info(req.dest_path)
    ul_ids = list(read_ul_cfg_ids(req.dest_path))
    return {"files": list(files), "drive_info": drive_info, "ul_ids": ul_ids}


# --- APA / PFS Internal PS2 HDD Endpoints ---
@app.get("/api/pfs/status")
def pfs_status():
    return {
        "is_admin": is_admin(),
        "hdl_dump_available": os.path.exists(resource_path("hdl_dump.exe")),
        "pfsshell_available": os.path.exists(resource_path("pfsshell.exe")),
    }


@app.get("/api/pfs/drives")
def pfs_list_drives():
    return query_ps2_hdd_drives(
        resource_path("hdl_dump.exe"),
        resource_path("pfsshell.exe"),
    )


@app.post("/api/pfs/inspect")
def pfs_inspect_drive(req: PfsInspectRequest):
    if not is_admin():
        return {"error": "Administrator privileges are required to inspect an APA/PFS drive."}
    try:
        data = inspect_ps2_hdd(
            resource_path("hdl_dump.exe"),
            resource_path("pfsshell.exe"),
            req.device,
        )
        return data
    except Exception as e:
        return {"error": str(e)}


@app.post("/api/pfs/restart-admin")
def pfs_restart_admin():
    """Relaunch PS2 ISO Manager with Windows Administrator privileges (UAC) and exit current instance."""
    if os.name != "nt":
        return {"status": "unsupported", "error": "UAC elevation is only available on Windows."}
    if is_admin():
        return {"status": "already_admin"}

    try:
        if getattr(sys, "frozen", False):
            exe = sys.executable
            params = " ".join(f'"{a}"' for a in sys.argv[1:])
        else:
            exe = sys.executable
            script_path = os.path.abspath(sys.argv[0])
            extra = " ".join(f'"{a}"' for a in sys.argv[1:])
            params = f'"{script_path}"' + (f" {extra}" if extra else "")

        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, os.getcwd(), 1)
        if rc <= 32:
            return {"status": "cancelled", "error": "Administrator elevation was cancelled or denied."}

        def _exit_soon():
            time.sleep(0.5)
            os._exit(0)

        threading.Thread(target=_exit_soon, daemon=True).start()
        return {"status": "elevating"}
    except Exception as e:
        return {"status": "error", "error": str(e)}


# --- Phase 2: PFS Drive Browser & Local Temp Cache Helpers ---
def get_pfs_cache_root(hdd_device: str) -> str:
    """Return a per-device local temp cache folder (with ART/ and CFG/) for serving PFS assets."""
    dev_clean = re.sub(r'[^a-zA-Z0-9]', '', (hdd_device or 'hdd').lower()) or 'hdd'
    root = os.path.join(tempfile.gettempdir(), "ps2_iso_mgr_pfs_cache", dev_clean)
    os.makedirs(os.path.join(root, "ART"), exist_ok=True)
    os.makedirs(os.path.join(root, "CFG"), exist_ok=True)
    os.makedirs(os.path.join(root, "DL"), exist_ok=True)
    return root


def sync_pfs_opl_art_to_cache(hdd_device: str) -> tuple[str, list[dict]]:
    """Sync `+OPL/ART` image files into the local PFS cache dir in one pfsshell batch call."""
    cache_root = get_pfs_cache_root(hdd_device)
    art_cache = os.path.join(cache_root, "ART")
    pfsshell_exe = resource_path("pfsshell.exe")

    ls_res = pfs_list_dir(pfsshell_exe, hdd_device, "+OPL", "/ART")
    entries = ls_res.get("entries", [])
    remote_images = [e for e in entries if e.get("is_image")]
    remote_names = {e["name"] for e in remote_images}

    # Remove stale cached art files that no longer exist on the PS2 HDD
    try:
        for fn in os.listdir(art_cache):
            if fn not in remote_names:
                remove_quietly(os.path.join(art_cache, fn))
    except OSError:
        pass

    # Only download files missing or whose size differs from remote
    to_fetch = []
    for e in remote_images:
        local_p = os.path.join(art_cache, e["name"])
        if not os.path.exists(local_p) or os.path.getsize(local_p) != e["size_bytes"]:
            to_fetch.append(e["name"])

    if to_fetch:
        pfs_download_files(pfsshell_exe, hdd_device, "+OPL", "/ART", to_fetch, art_cache)

    return cache_root, remote_images


@app.post("/api/pfs/ls")
def api_pfs_ls(req: PfsLsRequest):
    if not is_admin():
        return {"error": "Administrator privileges are required to browse APA/PFS drives.", "entries": []}
    try:
        return pfs_list_dir(resource_path("pfsshell.exe"), req.device, req.partition, req.path)
    except Exception as e:
        return {"error": str(e), "entries": []}


@app.post("/api/pfs/mkdir")
def api_pfs_mkdir(req: PfsMkdirRequest):
    if not is_admin():
        return {"status": "error", "error": "Administrator privileges required."}
    try:
        ok, out = pfs_mkdir(resource_path("pfsshell.exe"), req.device, req.partition, req.path, req.folder_name)
        return {"status": "ok" if ok else "error", "error": "" if ok else out}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@app.post("/api/pfs/rm")
def api_pfs_rm(req: PfsRmRequest):
    if not is_admin():
        return {"status": "error", "error": "Administrator privileges required."}
    try:
        ok, out = pfs_delete_entries(
            resource_path("pfsshell.exe"), req.device, req.partition, req.path, [(req.name, req.is_dir)]
        )
        # Keep local cache clean if deleting from +OPL/ART or +OPL/CFG
        if ok and req.partition.upper() == "+OPL":
            norm_p = req.path.strip("/").upper()
            if norm_p in ("ART", "CFG"):
                remove_quietly(os.path.join(get_pfs_cache_root(req.device), norm_p, req.name))
        return {"status": "ok" if ok else "error", "error": "" if ok else out}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@app.post("/api/pfs/upload")
def api_pfs_upload(req: PfsUploadRequest):
    if not is_admin():
        return {"status": "error", "error": "Administrator privileges required."}
    tmp_dir = None
    try:
        safe_name = sanitize_pfs_token(os.path.basename(req.filename))
        b64 = req.data_b64.split(",", 1)[1] if "," in req.data_b64 else req.data_b64
        raw_bytes = base64.b64decode(b64)
        tmp_dir = tempfile.mkdtemp(prefix="ps2_pfs_up_")
        with open(os.path.join(tmp_dir, safe_name), "wb") as f:
            f.write(raw_bytes)
        ok, out = pfs_upload_files(
            resource_path("pfsshell.exe"), req.device, req.partition, req.path, tmp_dir, [safe_name], ensure_dir=True
        )
        return {"status": "ok" if ok else "error", "filename": safe_name, "error": "" if ok else out}
    except Exception as e:
        return {"status": "error", "error": str(e)}
    finally:
        if tmp_dir and os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)


@app.post("/api/pfs/download")
def api_pfs_download(req: PfsDownloadRequest):
    if not is_admin():
        return Response(content="Administrator privileges required.", status_code=403)
    try:
        safe_name = sanitize_pfs_token(req.filename)
        dl_dir = os.path.join(get_pfs_cache_root(req.device), "DL")
        target_local = os.path.join(dl_dir, safe_name)
        remove_quietly(target_local)
        ok, out = pfs_download_files(
            resource_path("pfsshell.exe"), req.device, req.partition, req.path, [safe_name], dl_dir
        )
        if not ok or not os.path.isfile(target_local):
            return Response(content=out or "Download failed.", status_code=500)
        return FileResponse(target_local, filename=safe_name)
    except Exception as e:
        return Response(content=str(e), status_code=500)


@app.post("/api/pfs/preview-image")
def api_pfs_preview_image(req: PfsDownloadRequest):
    if not is_admin():
        return {"error": "Administrator privileges required."}
    try:
        safe_name = sanitize_pfs_token(req.filename)
        art_cache = os.path.join(get_pfs_cache_root(req.device), "ART")
        target_local = os.path.join(art_cache, safe_name)
        ok, out = pfs_download_files(
            resource_path("pfsshell.exe"), req.device, req.partition, req.path, [safe_name], art_cache
        )
        if not ok or not os.path.isfile(target_local):
            return {"error": out or "Failed to extract image from PFS."}
        encoded = urllib.parse.quote(target_local, safe='')
        return {"status": "ok", "url": f"/api/art-image/{encoded}?t={int(time.time() * 1000)}"}
    except Exception as e:
        return {"error": str(e)}


@app.post("/api/pfs/create-opl")
def api_pfs_create_opl(req: PfsCreateOplRequest):
    if not is_admin():
        return {"status": "error", "error": "Administrator privileges required."}
    try:
        ok, out = pfs_create_opl_partition(resource_path("pfsshell.exe"), req.device, req.size_mb)
        return {"status": "ok" if ok else "error", "error": "" if ok else out}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@app.post("/api/pfs/rename-game")
def api_pfs_rename_game(req: PfsRenameGameRequest):
    if not is_admin():
        return {"status": "error", "error": "Administrator privileges required."}
    try:
        ok, out = hdl_rename_game(resource_path("hdl_dump.exe"), req.device, req.current_title, req.new_title)
        return {"status": "ok" if ok else "error", "error": "" if ok else out}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@app.post("/api/pfs/delete-game")
def api_pfs_delete_game(req: PfsDeleteGameRequest):
    if not is_admin():
        return {"status": "error", "error": "Administrator privileges required."}
    try:
        ok, out = pfs_remove_hdl_partition(resource_path("pfsshell.exe"), req.device, req.partition_name)
        return {"status": "ok" if ok else "error", "error": "" if ok else out}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@app.get("/api/pfs/physical-disks")
def api_pfs_physical_disks():
    return list_physical_disks_for_format(resource_path("hdl_dump.exe"))


@app.post("/api/pfs/format-drive")
def api_pfs_format_drive(req: PfsFormatDriveRequest):
    global is_running
    if not is_admin():
        return {"status": "error", "error": "Administrator privileges are required to format a physical drive."}
    if is_running or any(s.is_running for s in active_sessions.values()):
        return {"status": "already_running", "error": "Another operation is currently running. Please wait for it to finish."}

    dev = (req.device or "").strip().lower()
    expected = f"FORMAT {dev}".upper()
    if (req.confirm_phrase or "").strip().upper() != expected:
        return {"status": "error", "error": f"Confirmation mismatch. Please type '{expected}' exactly."}

    session_id = str(uuid.uuid4())
    session = LogSession()
    active_sessions[session_id] = session
    is_running = True
    session.logs.append(f"[SYSTEM] Starting PS2 APA / PFS Format for {dev}...")

    def worker():
        global is_running
        try:
            ok, err = format_drive_to_pfs(
                pfsshell_exe=resource_path("pfsshell.exe"),
                hdl_dump_exe=resource_path("hdl_dump.exe"),
                hdd_device=dev,
                confirm_phrase=req.confirm_phrase,
                create_opl=req.create_opl,
                opl_size_mb=req.opl_size_mb,
                clear_windows_layout=req.clear_windows_layout,
                log_cb=lambda msg: session.logs.append(msg),
            )
            if ok:
                session.logs.append(f"[DONE] {dev} is now formatted for PlayStation 2 APA / PFS and ready for OPL!")
            else:
                session.logs.append(f"[ERROR] {err or 'Format failed.'}")
        except Exception as e:
            session.logs.append(f"[ERROR] Unexpected error during format: {e}")
        finally:
            session.is_running = False
            is_running = False

    threading.Thread(target=worker, daemon=True).start()
    return {"status": "started", "session_id": session_id}


# --- USB / exFAT / FAT32 / SMB File Browser Endpoints ---
USB_OPL_FOLDERS = ["DVD", "CD", "ART", "CFG", "VMC", "CHT", "THM", "APPS", "POPS"]
USB_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif"}
USB_GAME_EXTS = {".iso", ".zso", ".chd", ".bin"}


def _resolve_usb_safe_path(root_path: str, rel_path: str = "") -> tuple:
    """Resolve root_path + rel_path safely without allowing traversal outside root_path."""
    if not root_path or not root_path.strip():
        raise ValueError("No folder or drive path specified.")
    raw_root = root_path.strip()
    if is_pfs_target(raw_root):
        raise ValueError("Use the PFS Drive Browser for APA/PFS raw HDD targets.")
    root_abs = os.path.abspath(raw_root)
    if not os.path.isdir(root_abs):
        raise ValueError(f"Path not found or unreachable: {raw_root}")

    clean_rel = (rel_path or "").replace("\\", "/").strip("/")
    parts = [p for p in clean_rel.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError("Invalid relative path.")

    target = os.path.abspath(os.path.join(root_abs, *parts)) if parts else root_abs
    # Guard against path traversal outside root_abs
    try:
        common = os.path.commonpath([os.path.normcase(root_abs), os.path.normcase(target)])
    except ValueError:
        raise ValueError("Path escapes selected drive root.")
    if common != os.path.normcase(root_abs):
        raise ValueError("Path escapes selected drive root.")
    return root_abs, target, parts


def _read_ul_cfg_entries(opl_root: str) -> list:
    """Parse 64-byte USBUtil ul.cfg entries with title, raw_id, parts count, and total size."""
    ul_cfg_path = os.path.join(opl_root, "ul.cfg")
    if not os.path.isfile(ul_cfg_path):
        return []
    entries = []
    try:
        with open(ul_cfg_path, "rb") as f:
            data = f.read()
        for offset in range(0, len(data), 64):
            rec = data[offset:offset + 64]
            if len(rec) < 64:
                continue
            title = rec[0:32].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
            raw_field = rec[32:47].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
            if not raw_field.upper().startswith("UL."):
                continue
            raw_id = raw_field[3:].upper()
            parts_cnt = rec[47]
            media_byte = rec[48]
            media = "CD" if media_byte == 0x12 else "DVD"
            # Sum size of matching ul.*.<raw_id>.* chunk files on root
            total_sz = 0
            part_files = []
            try:
                for fn in os.listdir(opl_root):
                    low = fn.lower()
                    if low.startswith("ul.") and f".{raw_id.lower()}." in low:
                        fp = os.path.join(opl_root, fn)
                        if os.path.isfile(fp):
                            total_sz += os.path.getsize(fp)
                            part_files.append(fn)
            except OSError:
                pass
            entries.append({
                "title": title or raw_id,
                "raw_id": raw_id,
                "parts": parts_cnt,
                "media": media,
                "size_bytes": total_sz,
                "part_files": part_files,
            })
    except Exception:
        pass
    return entries


def _delete_ul_cfg_game(opl_root: str, raw_id: str) -> tuple:
    """Remove a USBUtil split game from ul.cfg and delete its ul.<CRC>.<ID>.* part files."""
    rid = (raw_id or "").strip().upper()
    if not rid:
        return False, "Missing ul.cfg Game ID."
    ul_cfg_path = os.path.join(opl_root, "ul.cfg")
    if os.path.isfile(ul_cfg_path):
        with open(ul_cfg_path, "rb") as f:
            data = f.read()
        kept = []
        for offset in range(0, len(data), 64):
            rec = data[offset:offset + 64]
            if len(rec) == 64:
                raw_field = rec[32:47].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip().upper()
                if raw_field != f"UL.{rid}":
                    kept.append(rec)
        if kept:
            with open(ul_cfg_path, "wb") as f:
                for rec in kept:
                    f.write(rec)
        else:
            remove_quietly(ul_cfg_path)
    for fn in os.listdir(opl_root):
        if fn.lower().startswith("ul.") and f".{rid.lower()}." in fn.lower():
            fp = os.path.join(opl_root, fn)
            if os.path.isfile(fp):
                os.remove(fp)
    return True, ""


def _list_windows_drives() -> list:
    """Enumerate mounted Windows drives (USB/Removable, Network/SMB, External/Fixed) with OPL detection."""
    drives = []
    if os.name != "nt":
        return drives
    try:
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        type_names = {
            2: ("USB / Removable", "removable"),
            3: ("Local / External", "fixed"),
            4: ("Network / SMB", "network"),
        }
        for i in range(26):
            if not (bitmask & (1 << i)):
                continue
            letter = f"{chr(65 + i)}:\\"
            dtype = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(letter))
            if dtype not in type_names:
                continue
            # Skip unready removable drives cleanly
            try:
                usage = shutil.disk_usage(letter)
            except OSError:
                continue
            fs_buf = ctypes.create_unicode_buffer(64)
            vol_buf = ctypes.create_unicode_buffer(261)
            fs_type = "SMB" if dtype == 4 else "UNKNOWN"
            label = ""
            try:
                ok = ctypes.windll.kernel32.GetVolumeInformationW(
                    ctypes.c_wchar_p(letter), vol_buf, ctypes.sizeof(vol_buf),
                    None, None, None, fs_buf, ctypes.sizeof(fs_buf)
                )
                if ok:
                    label = vol_buf.value.strip()
                    if fs_buf.value:
                        fs_type = fs_buf.value.upper()
            except Exception:
                pass
            has_opl = any(os.path.exists(os.path.join(letter, sub)) for sub in ("DVD", "CD", "ART", "CFG", "ul.cfg"))
            type_label, kind = type_names[dtype]
            used_pct = round((usage.used / usage.total) * 100, 1) if usage.total > 0 else 0.0
            drives.append({
                "path": letter,
                "label": label or type_label,
                "kind": kind,
                "type_label": type_label,
                "fs_type": fs_type,
                "total_fmt": format_size(usage.total),
                "free_fmt": format_size(usage.free),
                "used_pct": used_pct,
                "has_opl": has_opl,
            })
        # Prioritize OPL-ready drives, then removable USB & network SMB, then local drives
        order = {"removable": 0, "network": 1, "fixed": 2}
        drives.sort(key=lambda d: (0 if d["has_opl"] else 1, order.get(d["kind"], 9), d["path"]))
    except Exception:
        pass
    return drives


@app.get("/api/usb/drives")
def api_usb_drives():
    return {"drives": _list_windows_drives()}


@app.post("/api/usb/inspect")
def api_usb_inspect(req: UsbInspectRequest):
    try:
        root_abs, _, _ = _resolve_usb_safe_path(req.root_path, "")
        dinfo = get_drive_info(root_abs)
        is_unc = root_abs.startswith("\\\\")
        if is_unc and dinfo["fs_type"] in ("UNKNOWN", ""):
            dinfo["fs_type"] = "SMB"
        elif is_unc and "SMB" not in dinfo["fs_type"]:
            dinfo["fs_type"] = f"SMB ({dinfo['fs_type']})"

        # Inspect OPL folder structure
        folders = []
        art_dir = os.path.join(root_abs, "ART")
        cfg_dir = os.path.join(root_abs, "CFG")
        art_names = set()
        if os.path.isdir(art_dir):
            try:
                art_names = {f.upper() for f in os.listdir(art_dir)}
            except OSError:
                pass
        cfg_names = set()
        if os.path.isdir(cfg_dir):
            try:
                cfg_names = {f.upper() for f in os.listdir(cfg_dir)}
            except OSError:
                pass

        for sub in USB_OPL_FOLDERS:
            sp = os.path.join(root_abs, sub)
            exists = os.path.isdir(sp)
            cnt = 0
            sz = 0
            if exists:
                try:
                    for entry in os.scandir(sp):
                        if entry.is_file():
                            cnt += 1
                            try:
                                sz += entry.stat().st_size
                            except OSError:
                                pass
                        elif entry.is_dir():
                            cnt += 1
                except OSError:
                    pass
            folders.append({
                "name": sub,
                "exists": exists,
                "count": cnt,
                "size_bytes": sz,
                "size_fmt": format_size(sz),
            })

        # Scan games from DVD/, CD/, and ul.cfg
        games = []
        for media in ("DVD", "CD"):
            mp = os.path.join(root_abs, media)
            if not os.path.isdir(mp):
                continue
            try:
                for entry in sorted(os.scandir(mp), key=lambda e: e.name.lower()):
                    if not entry.is_file():
                        continue
                    ext = os.path.splitext(entry.name)[1].lower()
                    if ext not in USB_GAME_EXTS:
                        continue
                    fpath = entry.path
                    try:
                        sz = entry.stat().st_size
                    except OSError:
                        sz = 0
                    clean_id, raw_id = extract_game_id(fpath)
                    rid = (raw_id or "").upper()
                    clean_key = (clean_id or rid).replace("_", "").replace("-", "").replace(".", "").replace(" ", "").upper()
                    db_title = game_db.get(clean_key, "") if clean_key else ""
                    display_title = db_title or os.path.splitext(entry.name)[0]
                    has_cov = bool(rid and (f"{rid}_COV.JPG" in art_names or f"{rid}_COV.PNG" in art_names))
                    has_cfg = bool(rid and f"{rid}.CFG" in cfg_names)
                    games.append({
                        "title": display_title,
                        "filename": entry.name,
                        "rel_dir": media,
                        "raw_id": rid or "UNKNOWN",
                        "clean_id": clean_id or "",
                        "media": media,
                        "format": ext.replace(".", "").upper(),
                        "size_bytes": sz,
                        "size_fmt": format_size(sz),
                        "has_art": has_cov,
                        "has_cfg": has_cfg,
                        "is_ul": False,
                    })
            except OSError:
                pass

        for u in _read_ul_cfg_entries(root_abs):
            rid = u["raw_id"]
            clean_id = rid.replace("_", "").replace("-", "").replace(".", "").replace(" ", "").upper()
            db_title = game_db.get(clean_id, "")
            has_cov = bool(f"{rid}_COV.JPG" in art_names or f"{rid}_COV.PNG" in art_names)
            has_cfg = bool(f"{rid}.CFG" in cfg_names)
            games.append({
                "title": db_title or u["title"],
                "filename": f"ul.cfg ({u['parts']} parts)",
                "rel_dir": "",
                "raw_id": rid,
                "clean_id": clean_id,
                "media": u["media"],
                "format": "UL SPLIT",
                "size_bytes": u["size_bytes"],
                "size_fmt": format_size(u["size_bytes"]),
                "has_art": has_cov,
                "has_cfg": has_cfg,
                "is_ul": True,
            })

        games.sort(key=lambda g: g["title"].lower())
        opl_ready = any(f["exists"] and f["name"] in ("DVD", "CD", "ART", "CFG") for f in folders) or os.path.isfile(os.path.join(root_abs, "ul.cfg"))
        missing_core = [name for name in ("DVD", "CD", "ART", "CFG", "VMC") if not os.path.isdir(os.path.join(root_abs, name))]

        return {
            "root_path": root_abs,
            "drive_info": dinfo,
            "opl_ready": opl_ready,
            "missing_core_folders": missing_core,
            "folders": folders,
            "games": games,
            "error": "",
        }
    except Exception as e:
        return {"error": str(e), "games": [], "folders": []}


@app.post("/api/usb/init-opl")
def api_usb_init_opl(req: UsbInspectRequest):
    try:
        root_abs, _, _ = _resolve_usb_safe_path(req.root_path, "")
        created = []
        for sub in ("DVD", "CD", "ART", "CFG", "VMC", "CHT", "THM", "APPS"):
            sp = os.path.join(root_abs, sub)
            if not os.path.exists(sp):
                os.makedirs(sp, exist_ok=True)
                created.append(sub)
        return {"status": "ok", "created": created}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@app.post("/api/usb/ls")
def api_usb_ls(req: UsbLsRequest):
    try:
        _, target_dir, segments = _resolve_usb_safe_path(req.root_path, req.rel_path)
        if not os.path.isdir(target_dir):
            return {"error": "Directory does not exist.", "entries": [], "path": "/" + "/".join(segments), "segments": segments}
        entries = []
        for entry in os.scandir(target_dir):
            try:
                st = entry.stat()
                is_dir = entry.is_dir()
                ext = "" if is_dir else os.path.splitext(entry.name)[1].lower()
                mod = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
                entries.append({
                    "name": entry.name,
                    "is_dir": is_dir,
                    "ext": ext,
                    "size_bytes": 0 if is_dir else st.st_size,
                    "size_fmt": "-" if is_dir else format_size(st.st_size),
                    "modified": mod,
                    "is_image": (not is_dir) and (ext in USB_IMAGE_EXTS),
                    "is_game": (not is_dir) and (ext in USB_GAME_EXTS),
                    "is_cfg": (not is_dir) and (ext == ".cfg"),
                })
            except OSError:
                continue
        entries.sort(key=lambda e: (0 if e["is_dir"] else 1, e["name"].lower()))
        return {
            "path": "/" + "/".join(segments) if segments else "/",
            "segments": segments,
            "entries": entries,
            "error": "",
        }
    except Exception as e:
        return {"error": str(e), "entries": [], "path": "/", "segments": []}


@app.post("/api/usb/mkdir")
def api_usb_mkdir(req: UsbMkdirRequest):
    try:
        _, parent_dir, _ = _resolve_usb_safe_path(req.root_path, req.rel_path)
        clean_name = re.sub(r'[<>:"/\\|?*]', '', (req.folder_name or '').strip())
        if not clean_name or clean_name in (".", ".."):
            return {"status": "error", "error": "Invalid folder name."}
        new_path = os.path.join(parent_dir, clean_name)
        os.makedirs(new_path, exist_ok=True)
        return {"status": "ok", "name": clean_name}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@app.post("/api/usb/rename")
def api_usb_rename(req: UsbRenameRequest):
    try:
        _, parent_dir, _ = _resolve_usb_safe_path(req.root_path, req.rel_path)
        old_base = os.path.basename((req.old_name or "").strip())
        new_base = re.sub(r'[<>:"/\\|?*]', '', (req.new_name or "").strip())
        if not old_base or not new_base or new_base in (".", ".."):
            return {"status": "error", "error": "Invalid filename."}
        src = os.path.join(parent_dir, old_base)
        dst = os.path.join(parent_dir, new_base)
        if not os.path.exists(src):
            return {"status": "error", "error": f"Item not found: {old_base}"}
        if os.path.exists(dst) and os.path.normcase(src) != os.path.normcase(dst):
            return {"status": "error", "error": f"An item named '{new_base}' already exists."}
        os.rename(src, dst)
        return {"status": "ok", "new_name": new_base}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@app.post("/api/usb/rm")
def api_usb_rm(req: UsbRmRequest):
    try:
        root_abs, parent_dir, _ = _resolve_usb_safe_path(req.root_path, req.rel_path)
        if req.ul_game_id:
            ok, err = _delete_ul_cfg_game(root_abs, req.ul_game_id)
            return {"status": "ok" if ok else "error", "error": err}
        base = os.path.basename((req.name or "").strip())
        if not base or base in (".", ".."):
            return {"status": "error", "error": "Invalid target name."}
        target = os.path.join(parent_dir, base)
        if not os.path.exists(target):
            return {"status": "error", "error": f"Not found: {base}"}
        if os.path.isdir(target):
            shutil.rmtree(target)
        else:
            os.remove(target)
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@app.post("/api/usb/upload")
def api_usb_upload(req: UsbUploadRequest):
    try:
        _, target_dir, _ = _resolve_usb_safe_path(req.root_path, req.rel_path)
        safe_name = re.sub(r'[<>:"/\\|?*]', '', os.path.basename((req.filename or "").strip()))
        if not safe_name:
            return {"status": "error", "error": "Invalid filename."}
        b64 = req.data_b64.split(",", 1)[1] if "," in req.data_b64 else req.data_b64
        raw_bytes = base64.b64decode(b64)
        os.makedirs(target_dir, exist_ok=True)
        with open(os.path.join(target_dir, safe_name), "wb") as f:
            f.write(raw_bytes)
        return {"status": "ok", "filename": safe_name}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@app.post("/api/usb/download")
def api_usb_download(req: UsbFileRequest):
    try:
        _, parent_dir, _ = _resolve_usb_safe_path(req.root_path, req.rel_path)
        safe_name = os.path.basename((req.filename or "").strip())
        fp = os.path.join(parent_dir, safe_name)
        if not os.path.isfile(fp):
            return Response(content="File not found.", status_code=404)
        return FileResponse(fp, filename=safe_name)
    except Exception as e:
        return Response(content=str(e), status_code=500)


@app.post("/api/usb/preview-image")
def api_usb_preview_image(req: UsbFileRequest):
    try:
        _, parent_dir, _ = _resolve_usb_safe_path(req.root_path, req.rel_path)
        safe_name = os.path.basename((req.filename or "").strip())
        fp = os.path.join(parent_dir, safe_name)
        if not os.path.isfile(fp):
            return {"error": "Image file not found."}
        encoded = urllib.parse.quote(fp, safe="")
        return {"status": "ok", "url": f"/api/art-image/{encoded}?t={int(time.time() * 1000)}"}
    except Exception as e:
        return {"error": str(e)}

@app.post("/api/parse-file", response_model=GameFile)
def parse_file(req: ParseRequest):
    fpath = req.filepath
    filename = os.path.basename(fpath)
    try:
        size_bytes = os.path.getsize(fpath)
        size = format_size(size_bytes)
        clean_id, raw_id = extract_game_id(fpath)
        # Empty when the ID isn't in the database, so the UI won't plan an "Unknown Title" rename.
        clean_title = lookup_title(clean_id)
        ext = os.path.splitext(filename)[1].lower()
        missing_cue = (ext == '.bin' and find_cue(fpath) is None)
        return GameFile(
            filename=filename,
            path=fpath,
            ext=ext,
            size=size,
            size_bytes=size_bytes,
            raw_id=raw_id if raw_id else "Unknown",
            clean_id=clean_id if clean_id else "",
            clean_title=clean_title,
            missing_cue=missing_cue,
        )
    except Exception:
        return GameFile(filename=filename, path=fpath, ext="", size="0 MB", size_bytes=0, raw_id="Unknown", clean_id="", clean_title="")

OPL_ART_CATEGORIES = ("COV", "COV2", "LAB", "ICO", "LGO", "BG", "SCR")
CORE_CASE_CATEGORIES = ("COV", "COV2", "LAB", "ICO")


def inspect_existing_art(raw_id: str, art_files_upper: set):
    """Return (existing_tags, missing_tags, art_status) for a Game ID against an uppercase set of ART filenames."""
    if not raw_id:
        return [], list(OPL_ART_CATEGORIES), "Missing"
    rid = raw_id.upper()
    existing = []
    missing = []
    checks = {
        "COV": (f"{rid}_COV.PNG", f"{rid}_COV.JPG", f"{rid}_COV.JPEG"),
        "COV2": (f"{rid}_COV2.PNG", f"{rid}_COV2.JPG", f"{rid}_COV2.JPEG"),
        "LAB": (f"{rid}_LAB.PNG", f"{rid}_LAB.JPG", f"{rid}_LAB.JPEG"),
        "ICO": (f"{rid}_ICO.PNG", f"{rid}_ICO.JPG", f"{rid}_ICO.JPEG"),
        "LGO": (f"{rid}_LGO.PNG", f"{rid}_LGO.JPG", f"{rid}_LGO.JPEG"),
        "BG": (f"{rid}_BG_00.PNG", f"{rid}_BG_01.PNG", f"{rid}_BG.PNG", f"{rid}_BG_00.JPG", f"{rid}_BG_01.JPG", f"{rid}_BG.JPG"),
        "SCR": (f"{rid}_SCR_00.PNG", f"{rid}_SCR_01.PNG", f"{rid}_SCR.PNG", f"{rid}_SCR_00.JPG", f"{rid}_SCR_01.JPG", f"{rid}_SCR.JPG"),
    }
    for tag in OPL_ART_CATEGORIES:
        if any(candidate in art_files_upper for candidate in checks[tag]):
            existing.append(tag)
        else:
            missing.append(tag)

    if len(existing) == 0:
        art_status = "Missing"
    elif len(existing) == len(OPL_ART_CATEGORIES) and all(c in existing for c in CORE_CASE_CATEGORIES):
        art_status = "Full Set"
    else:
        art_status = "Partial"

    return existing, missing, art_status


def collect_toolkit_files(target_path: str, action: str):
    """Return (target_files, error_msg) for a toolkit target path and action."""
    if action in ('art', 'cfg', 'clean'):
        has_cd = os.path.exists(os.path.join(target_path, "CD"))
        has_dvd = os.path.exists(os.path.join(target_path, "DVD"))
        has_art = os.path.exists(os.path.join(target_path, "ART"))
        has_cfg = os.path.exists(os.path.join(target_path, "CFG"))
        has_ul = os.path.exists(os.path.join(target_path, "ul.cfg"))
        if not (has_cd or has_dvd or has_art or has_cfg or has_ul):
            return [], "Invalid OPL Folder Structure! Selected folder must contain standard OPL subfolders (CD, DVD, ART, or CFG)."

    files = []
    if action in ('art', 'cfg', 'clean'):
        for sub in ["CD", "DVD", "ART"]:
            sub_p = os.path.join(target_path, sub)
            if os.path.exists(sub_p):
                for root, _, fnames in os.walk(sub_p):
                    for fn in fnames:
                        files.append(os.path.join(root, fn))
    else:
        if os.path.isfile(target_path):
            files = [target_path]
        elif os.path.isdir(target_path):
            for root, _, fnames in os.walk(target_path):
                for fn in fnames:
                    files.append(os.path.join(root, fn))

    valid_exts = {
        'convert': ['.bin', '.chd'],
        'compress': ['.iso'],
        'decompress': ['.zso'],
        'rename': list(RENAMEABLE_EXTS),
        'verify': ['.iso', '.zso', '.bin', '.chd'],
        'cfg': ['.iso', '.zso', '.bin', '.chd', '.png', '.jpg', '.jpeg'],
        'art': ['.iso', '.zso', '.bin', '.chd', '.png', '.jpg', '.jpeg'],
        'clean': ['.iso', '.zso', '.bin', '.chd', '.png', '.jpg', '.jpeg', '.part'],
    }
    allowed = valid_exts.get(action, [])
    target_files = [f for f in files if os.path.splitext(f)[1].lower() in allowed]
    return target_files, ""


def inspect_opl_drive_games(target_path: str):
    """Scan CD/, DVD/, and ul.cfg to return (active_raw_ids, primary_path_by_id)."""
    active_ids = set(read_ul_cfg_ids(target_path))
    games_by_id = {}
    ext_priority = {'.zso': 0, '.iso': 1, '.chd': 2, '.bin': 3}
    for sub in ("CD", "DVD"):
        sub_p = os.path.join(target_path, sub)
        if not os.path.exists(sub_p):
            continue
        for root, _, fnames in os.walk(sub_p):
            for fn in fnames:
                ext = os.path.splitext(fn)[1].lower()
                if ext not in ext_priority:
                    continue
                fpath = os.path.join(root, fn)
                _, raw_id = extract_game_id(fpath)
                if raw_id:
                    rid = raw_id.upper()
                    active_ids.add(rid)
                    games_by_id.setdefault(rid, []).append(fpath)

    primary_by_id = {}
    for rid, paths in games_by_id.items():
        paths_sorted = sorted(paths, key=lambda p: (ext_priority.get(os.path.splitext(p)[1].lower(), 99), p))
        primary_by_id[rid] = os.path.normcase(os.path.abspath(paths_sorted[0]))
    return active_ids, primary_by_id


@app.post("/api/get-toolkit-files")
def get_toolkit_files(req: ToolkitPreviewRequest):
    if is_pfs_target(req.target_path):
        if req.action not in ('art', 'cfg', 'clean'):
            return {"files": [], "error": "This tool operates on local PC files, not APA/PFS partitions.", "action": req.action, "target_path": req.target_path, "is_pfs": True}
        if not is_admin():
            return {"files": [], "error": "Administrator privileges are required to scan a PS2 APA/PFS drive.", "action": req.action, "target_path": req.target_path, "is_pfs": True}
        return {"files": [f"pfs://{req.target_path.lower()}/{req.action}"], "error": "", "action": req.action, "target_path": req.target_path, "is_pfs": True}

    target_files, error = collect_toolkit_files(req.target_path, req.action)
    return {"files": target_files, "error": error, "action": req.action, "target_path": req.target_path, "is_pfs": False}


def _build_pfs_toolkit_preview(hdd_device: str, action: str, cfg_mode: str = "missing"):
    """Single-pass toolkit preview for an APA/PFS PS2 HDD (`art`, `cfg`, or `clean`)."""
    hdl_dump_exe = resource_path("hdl_dump.exe")
    pfsshell_exe = resource_path("pfsshell.exe")
    hdd = inspect_ps2_hdd(hdl_dump_exe, pfsshell_exe, hdd_device)
    games = hdd.get("games", [])
    has_opl = hdd.get("has_opl_partition", False)

    art_entries = pfs_list_dir(pfsshell_exe, hdd_device, "+OPL", "/ART").get("entries", []) if has_opl else []
    cfg_entries = pfs_list_dir(pfsshell_exe, hdd_device, "+OPL", "/CFG").get("entries", []) if has_opl else []
    art_files_upper = {e["name"].upper() for e in art_entries if not e["is_dir"]}
    cfg_files_upper = {e["name"].upper() for e in cfg_entries if not e["is_dir"]}

    items = []
    if action == 'art':
        seen = set()
        for g in games:
            raw_id = g.get("raw_id") or ""
            if not raw_id or raw_id in seen:
                continue
            seen.add(raw_id)
            existing_art, missing_art, art_status = inspect_existing_art(raw_id, art_files_upper)
            items.append({
                "path": f"pfs://{hdd_device.lower()}/game/{raw_id}",
                "filename": g.get("title") or raw_id,
                "size": g.get("size_fmt") or "HDL",
                "size_bytes": g.get("size_bytes", 0),
                "raw_id": raw_id,
                "existing_art": existing_art,
                "missing_art": missing_art,
                "art_status": art_status,
                "op_status": art_status,
                "all_art_types": list(OPL_ART_CATEGORIES),
                "projected": art_status,
            })
    elif action == 'cfg':
        seen = set()
        for g in games:
            raw_id = g.get("raw_id") or ""
            clean_id = g.get("clean_id") or ""
            if not raw_id or raw_id in seen:
                continue
            seen.add(raw_id)
            cfg_exists = f"{raw_id.upper()}.CFG" in cfg_files_upper
            db_title = lookup_title(clean_id) or g.get("title") or raw_id.replace('_', '-')
            if cfg_exists and cfg_mode != "overwrite":
                op_status = "already_named"
                projected = f"+OPL/CFG/{raw_id}.cfg exists ({db_title})"
            else:
                op_status = "ready"
                verb = "Overwrite" if cfg_exists else "Generate"
                projected = f"{verb} +OPL/CFG/{raw_id}.cfg ({db_title})"
            items.append({
                "path": f"pfs://{hdd_device.lower()}/game/{raw_id}",
                "filename": g.get("title") or db_title,
                "size": g.get("size_fmt") or "HDL",
                "size_bytes": g.get("size_bytes", 0),
                "raw_id": raw_id,
                "existing_art": [],
                "missing_art": [],
                "art_status": "",
                "op_status": op_status,
                "all_art_types": [],
                "projected": projected,
            })
    elif action == 'clean':
        active_raw_ids = {(g.get("raw_id") or "").upper() for g in games if g.get("raw_id")}
        for e in art_entries:
            if e["is_dir"]:
                continue
            fn = e["name"]
            ext_low = e.get("ext", "")
            if ext_low == ".part":
                items.append({
                    "path": f"pfs://{hdd_device.lower()}/ART/{fn}",
                    "filename": fn,
                    "size": e["size_fmt"],
                    "size_bytes": e["size_bytes"],
                    "raw_id": "Temp",
                    "existing_art": [],
                    "missing_art": [],
                    "art_status": "temp",
                    "op_status": "ready",
                    "all_art_types": [],
                    "projected": "Delete leftover .part temporary file from +OPL/ART",
                })
            elif ext_low in (".png", ".jpg", ".jpeg"):
                m = re.match(r'^([A-Z]{4}_\d{3}\.\d{2})_', fn.upper())
                rid = m.group(1) if m else ""
                if not rid or rid not in active_raw_ids:
                    items.append({
                        "path": f"pfs://{hdd_device.lower()}/ART/{fn}",
                        "filename": fn,
                        "size": e["size_fmt"],
                        "size_bytes": e["size_bytes"],
                        "raw_id": rid or "Unknown",
                        "existing_art": [],
                        "missing_art": [],
                        "art_status": "orphan_art",
                        "op_status": "ready",
                        "all_art_types": [],
                        "projected": f"Orphaned Art in +OPL/ART — Game {rid or 'Unknown'} not installed on {hdd_device}",
                    })
    return items, ("" if has_opl else f"No '+OPL' PFS partition found on {hdd_device}. Create +OPL in the PFS Drive Browser first.")


@app.post("/api/toolkit-preview")
async def toolkit_preview(req: ToolkitPreviewRequest):
    target_path = req.target_path
    action = req.action

    if is_pfs_target(target_path):
        if not is_admin():
            return {"error": "Administrator privileges are required to scan a PS2 APA/PFS drive.", "items": [], "action": action}
        try:
            loop = asyncio.get_running_loop()
            items, warn = await loop.run_in_executor(None, _build_pfs_toolkit_preview, target_path, action, req.cfg_mode)
            return {"items": items, "action": action, "target_path": target_path, "warning": warn}
        except Exception as e:
            return {"error": str(e), "items": [], "action": action}

    if req.filepaths:
        target_files = req.filepaths
    else:
        target_files, error = collect_toolkit_files(target_path, action)
        if error:
            return {"error": error, "items": [], "action": action}

    preview_items = []
    loop = asyncio.get_running_loop()
    seen_ids = set()

    art_dir = os.path.join(target_path, "ART") if action == 'art' else ""
    art_files_upper = set()
    if action == 'art' and os.path.exists(art_dir):
        try:
            art_files_upper = {fn.upper() for fn in os.listdir(art_dir)}
        except OSError:
            art_files_upper = set()

    active_opl_ids = set()
    primary_game_by_id = {}
    if action == 'clean':
        active_opl_ids, primary_game_by_id = await loop.run_in_executor(None, inspect_opl_drive_games, target_path)

    for fpath in target_files:
        if not os.path.exists(fpath):
            continue
        filename = os.path.basename(fpath)
        ext_lower = os.path.splitext(filename)[1].lower()
        size_bytes = os.path.getsize(fpath)
        size = format_size(size_bytes)
        clean_id, raw_id = await loop.run_in_executor(None, extract_game_id, fpath)
        existing_art = []
        missing_art = []
        art_status = ""

        if action == 'art':
            if not raw_id or raw_id in seen_ids:
                continue
            seen_ids.add(raw_id)
            existing_art, missing_art, art_status = inspect_existing_art(raw_id, art_files_upper)
            if ext_lower in ('.png', '.jpg', '.jpeg'):
                db_title = lookup_title(clean_id)
                filename = f"{db_title} [Art Only]" if db_title else f"{raw_id.replace('_', '-')} [Art Only]"
                size = "ART Folder"
            projected = art_status
            op_status = art_status

        elif action == 'cfg':
            if not raw_id or raw_id in seen_ids:
                continue
            seen_ids.add(raw_id)
            cfg_path = os.path.join(target_path, "CFG", f"{raw_id}.cfg")
            cfg_exists = os.path.exists(cfg_path)
            db_title = lookup_title(clean_id) or raw_id.replace('_', '-')
            if ext_lower in ('.png', '.jpg', '.jpeg'):
                filename = f"{db_title} [Art Only]"
                size = "ART Folder"
            if cfg_exists and req.cfg_mode != "overwrite":
                op_status = "already_named"
                projected = f"CFG/{raw_id}.cfg exists ({db_title})"
            else:
                op_status = "ready"
                verb = "Overwrite" if cfg_exists else "Generate"
                projected = f"{verb} CFG/{raw_id}.cfg ({db_title})"

        elif action == 'clean':
            norm_p = os.path.normcase(os.path.abspath(fpath))
            parent_folder = os.path.basename(os.path.dirname(fpath)).upper()
            if ext_lower == '.part':
                op_status = "ready"
                art_status = "temp"
                projected = "Delete leftover .part temporary file"
            elif parent_folder == "ART" and ext_lower in ('.png', '.jpg', '.jpeg'):
                rid_upper = (raw_id or "").upper()
                if not rid_upper or rid_upper not in active_opl_ids:
                    op_status = "ready"
                    art_status = "orphan_art"
                    projected = f"Orphaned Art — Game {raw_id or 'Unknown'} not on drive"
                else:
                    continue
            elif parent_folder in ("CD", "DVD") and raw_id:
                rid_upper = raw_id.upper()
                primary_p = primary_game_by_id.get(rid_upper)
                if primary_p and norm_p != primary_p:
                    op_status = "ready"
                    art_status = "duplicate"
                    keep_name = os.path.basename(primary_p)
                    projected = f"Duplicate of {keep_name} ({raw_id})"
                else:
                    continue
            else:
                continue

        elif action == 'verify':
            v_info = await loop.run_in_executor(None, verify_disc_image, fpath, True)
            op_status = "already_named" if v_info["healthy"] else "skipped"
            projected = v_info["summary"]

        else:
            op_status = "ready"
            base_name = os.path.splitext(filename)[0]
            projected = filename
            if action == 'rename':
                op_status, _, projected = evaluate_rename(fpath, clean_id, raw_id, req.rename_id)
            elif action == 'convert':
                converted_iso = os.path.join(os.path.dirname(fpath), f"{base_name}_converted.iso")
                if os.path.exists(converted_iso):
                    op_status = "already_named"
                    projected = f"'{base_name}_converted.iso' already exists"
                else:
                    op_status = "ready"
                    src_label = "CHD" if ext_lower == '.chd' else "BIN/CUE"
                    keep_note = f"keeps {src_label}" if req.keep_bin else f"removes {src_label}"
                    if ext_lower == '.bin' and not find_cue(fpath):
                        track_mode = await loop.run_in_executor(None, detect_bin_track_mode, fpath)
                        projected = f"{base_name}_converted.iso (⚡ Auto-recreates missing .cue [{track_mode}] • {keep_note})"
                    else:
                        projected = f"{base_name}_converted.iso ({keep_note})"
            elif action == 'compress':
                target_zso = os.path.join(os.path.dirname(fpath), f"{base_name}.zso")
                if os.path.exists(target_zso):
                    op_status = "already_named"
                    projected = f"'{base_name}.zso' already exists"
                else:
                    op_status = "ready"
                    iso_note = "keeps original ISO" if req.keep_iso else "removes original ISO"
                    projected = f"{base_name}.zso ({iso_note})"
            elif action == 'decompress':
                target_iso = os.path.join(os.path.dirname(fpath), f"{base_name}.iso")
                if os.path.exists(target_iso):
                    op_status = "already_named"
                    projected = f"'{base_name}.iso' already exists"
                else:
                    op_status = "ready"
                    zso_note = "keeps original ZSO" if req.keep_zso else "removes original ZSO"
                    projected = f"{base_name}.iso ({zso_note})"

        preview_items.append({
            "path": fpath,
            "filename": filename,
            "size": size,
            "size_bytes": size_bytes,
            "raw_id": raw_id if raw_id else "Unknown",
            "existing_art": existing_art,
            "missing_art": missing_art,
            "art_status": art_status,
            "op_status": op_status,
            "all_art_types": list(OPL_ART_CATEGORIES) if action == 'art' else [],
            "projected": projected
        })
    return {"items": preview_items, "action": action, "target_path": target_path}

@app.post("/api/toolkit-gallery")
def toolkit_gallery(req: ToolkitPreviewRequest):
    target_path = req.target_path
    is_pfs = is_pfs_target(target_path)
    pfs_games = []
    pfs_cfg_upper = set()

    if is_pfs:
        if not is_admin():
            return {"games": [], "error": "Administrator privileges required for APA/PFS 3D Gallery."}
        cache_root, _ = sync_pfs_opl_art_to_cache(target_path)
        art_dir = os.path.join(cache_root, "ART")
        cfg_dir = os.path.join(cache_root, "CFG")
        try:
            hdd = inspect_ps2_hdd(resource_path("hdl_dump.exe"), resource_path("pfsshell.exe"), target_path)
            pfs_games = hdd.get("games", [])
            if hdd.get("has_opl_partition"):
                cfg_ls = pfs_list_dir(resource_path("pfsshell.exe"), target_path, "+OPL", "/CFG")
                pfs_cfg_upper = {e["name"].upper() for e in cfg_ls.get("entries", []) if not e["is_dir"]}
        except Exception:
            pfs_games = []
    else:
        art_dir = os.path.join(target_path, "ART")
        cfg_dir = os.path.join(target_path, "CFG")
        if not os.path.exists(art_dir):
            return {"games": []}

    games_map = {}

    def _ensure_game_entry(raw_id: str, fallback_title: str = ""):
        if raw_id not in games_map:
            clean_key = raw_id.replace('_', '').replace('-', '').replace('.', '').replace(' ', '').upper()
            db_info = game_meta_db.get(clean_key, {})
            has_cfg = (f"{raw_id.upper()}.CFG" in pfs_cfg_upper) if is_pfs else os.path.exists(os.path.join(cfg_dir, f"{raw_id}.cfg"))
            games_map[raw_id] = {
                "raw_id": raw_id.replace('_', '-'),
                "raw_id_internal": raw_id,
                "title": game_db.get(clean_key) or fallback_title or raw_id.replace('_', '-'),
                "publisher": format_meta_field(db_info.get("publisher"), "Unknown Publisher"),
                "developer": format_meta_field(db_info.get("developer"), "Unknown Developer"),
                "release_date": format_meta_field(db_info.get("release_date") or db_info.get("date"), "Unknown Date"),
                "genre": format_meta_field(db_info.get("genre"), "Unknown Genre"),
                "has_cfg": has_cfg,
                "cov": None,
                "cov2": None,
                "lab": None,
                "ico": None,
                "lgo": None,
                "bg": None,
            }

    # On APA/PFS drives, seed all installed HDL games even if they have no artwork yet
    for g in pfs_games:
        rid = (g.get("raw_id") or "").strip().upper()
        if rid:
            _ensure_game_entry(rid, g.get("title") or "")

    if os.path.exists(art_dir):
        for fn in os.listdir(art_dir):
            if "_" in fn and fn.lower().endswith(('.png', '.jpg', '.jpeg')):
                parts = fn.split("_")
                raw_id = f"{parts[0]}_{parts[1]}" if len(parts) > 2 else parts[0]
                _ensure_game_entry(raw_id)

                full_img_path = os.path.join(art_dir, fn)
                encoded_path = urllib.parse.quote(full_img_path, safe='')

                # Prefer _COV for front cover
                if "_COV." in fn and "_COV2." not in fn:
                    games_map[raw_id]["cov"] = f"/api/art-image/{encoded_path}"
                elif not games_map[raw_id]["cov"] and "_COV2." in fn:
                    games_map[raw_id]["cov"] = f"/api/art-image/{encoded_path}"

                if "_COV2." in fn:
                    games_map[raw_id]["cov2"] = f"/api/art-image/{encoded_path}"
                if "_LAB." in fn:
                    games_map[raw_id]["lab"] = f"/api/art-image/{encoded_path}"
                if "_ICO." in fn:
                    games_map[raw_id]["ico"] = f"/api/art-image/{encoded_path}"
                if "_LGO." in fn:
                    games_map[raw_id]["lgo"] = f"/api/art-image/{encoded_path}"
                if "_BG_00." in fn or "_BG_01." in fn or "_BG." in fn:
                    games_map[raw_id]["bg"] = f"/api/art-image/{encoded_path}"

    return {"games": list(games_map.values())}


@app.post("/api/upload-custom-art")
def upload_custom_art(req: CustomArtUploadRequest):
    """Save a resized custom PNG data URL from the 3D Gallery Viewer into ART/{raw_id}_{art_type}.png (Folder or +OPL PFS)."""
    is_pfs = is_pfs_target(req.target_path)
    if is_pfs and not is_admin():
        return {"error": "Administrator privileges required to upload artwork to APA/PFS."}

    art_dir = os.path.join(get_pfs_cache_root(req.target_path), "ART") if is_pfs else os.path.join(req.target_path, "ART")
    os.makedirs(art_dir, exist_ok=True)
    raw_id = req.raw_id.strip()
    art_type = req.art_type.strip().upper()
    valid_slots = {"COV": "COV", "COV2": "COV2", "LAB": "LAB", "ICO": "ICO", "LGO": "LGO", "BG": "BG_00"}
    if not raw_id or art_type not in valid_slots:
        return {"error": "Invalid art slot or Game ID."}

    suffix = valid_slots[art_type]
    try:
        header, b64_data = req.data_url.split(",", 1) if "," in req.data_url else ("", req.data_url)
        img_bytes = base64.b64decode(b64_data)
    except Exception as e:
        return {"error": f"Invalid image data: {e}"}

    # Remove any conflicting .jpg/.jpeg for the same slot so OPL and the gallery load the new .png
    for ext in ("png", "jpg", "jpeg", "PNG", "JPG", "JPEG"):
        remove_quietly(os.path.join(art_dir, f"{raw_id}_{suffix}.{ext}"))

    fname = f"{raw_id}_{suffix}.png"
    dest_file = os.path.join(art_dir, fname)
    with open(dest_file, "wb") as f:
        f.write(img_bytes)

    if is_pfs:
        ok, out = pfs_upload_files(
            resource_path("pfsshell.exe"), req.target_path, "+OPL", "/ART", art_dir, [fname], ensure_dir=True
        )
        if not ok:
            return {"error": f"Failed uploading {fname} to +OPL/ART: {out}"}

    encoded_path = urllib.parse.quote(dest_file, safe='')
    return {
        "status": "ok",
        "url": f"/api/art-image/{encoded_path}?t={int(time.time() * 1000)}",
        "slot": art_type.lower(),
    }


@app.post("/api/get-game-cfg")
def get_game_cfg(req: GameCfgRequest):
    """Read CFG/{raw_id}.cfg (Folder or +OPL PFS) or build defaults from PS2.data.json."""
    raw_id = req.raw_id.strip()
    clean_id = raw_id.replace('_', '').replace('-', '').replace('.', '').replace(' ', '').upper()
    if is_pfs_target(req.target_path):
        cfg_cache = os.path.join(get_pfs_cache_root(req.target_path), "CFG")
        cfg_path = os.path.join(cfg_cache, f"{raw_id}.cfg")
        remove_quietly(cfg_path)
        if is_admin():
            pfs_download_files(resource_path("pfsshell.exe"), req.target_path, "+OPL", "/CFG", [f"{raw_id}.cfg"], cfg_cache)
    else:
        cfg_path = os.path.join(req.target_path, "CFG", f"{raw_id}.cfg")

    exists = os.path.exists(cfg_path)
    existing = read_opl_cfg(cfg_path) if exists else {}
    merged = build_default_cfg_for_game(raw_id, clean_id, existing)
    return {"exists": exists, "cfg": merged, "raw_id": raw_id}


@app.post("/api/save-game-cfg")
def save_game_cfg(req: SaveGameCfgRequest):
    """Save user-edited OPL configuration fields to CFG/{raw_id}.cfg (Folder or +OPL PFS)."""
    raw_id = req.raw_id.strip()
    if not raw_id:
        return {"error": "Missing Game ID"}

    is_pfs = is_pfs_target(req.target_path)
    if is_pfs:
        if not is_admin():
            return {"error": "Administrator privileges required to save CFG to APA/PFS."}
        cfg_dir = os.path.join(get_pfs_cache_root(req.target_path), "CFG")
        cfg_path = os.path.join(cfg_dir, f"{raw_id}.cfg")
    else:
        cfg_path = os.path.join(req.target_path, "CFG", f"{raw_id}.cfg")

    existing = read_opl_cfg(cfg_path) if os.path.exists(cfg_path) else {}
    existing.update(req.cfg_data)
    existing["CfgVersion"] = "8"
    existing["$ConfigSource"] = "1"
    write_opl_cfg(cfg_path, existing)

    if is_pfs:
        ok, out = pfs_upload_files(
            resource_path("pfsshell.exe"), req.target_path, "+OPL", "/CFG", cfg_dir, [f"{raw_id}.cfg"], ensure_dir=True
        )
        if not ok:
            return {"error": f"Failed uploading CFG/{raw_id}.cfg to +OPL: {out}"}
    return {"status": "ok", "path": cfg_path}

ALLOWED_IMAGE_EXTS = ('.png', '.jpg', '.jpeg')

@app.get("/api/art-image/{encoded_path:path}")
def get_art_image(encoded_path: str):
    full_path = os.path.abspath(urllib.parse.unquote(encoded_path))
    parent_dir = os.path.basename(os.path.dirname(full_path)).upper()
    if (
        parent_dir == "ART"
        and full_path.lower().endswith(ALLOWED_IMAGE_EXTS)
        and os.path.isfile(full_path)
    ):
        return FileResponse(full_path)
    return Response(status_code=404)

# --- Core Task Logic ---
active_sessions = {}
is_running = False

class LogSession:
    def __init__(self):
        self.logs = []
        self.is_running = True
        self.cancel_requested = False

ART_FILE_SPECS = (
    ("COV", "COV", "png"),
    ("COV2", "COV2", "png"),
    ("LAB", "LAB", "png"),
    ("ICO", "ICO", "png"),
    ("LGO", "LGO", "png"),
    ("BG_00", "BG", "png"),
    ("BG_01", "BG", "png"),
    ("SCR_00", "SCR", "png"),
    ("SCR_01", "SCR", "png"),
)

def fetch_all_art_sync(raw_id: str, art_p: str, overwrite: bool = False, missing_categories: set = None) -> int:
    base_url = f"https://raw.githubusercontent.com/Luden02/psx-ps2-opl-art-database/main/PS2/{raw_id}"
    downloaded = 0
    for art_type, category, ext in ART_FILE_SPECS:
        if not overwrite and missing_categories is not None and category not in missing_categories:
            continue
        file_name = f"{raw_id}_{art_type}.{ext}"
        file_url = f"{base_url}/{file_name}"
        local_path = os.path.join(art_p, file_name)
        if overwrite or not os.path.exists(local_path):
            # Download to a .part file and only move it into place once complete, so a timeout
            # can't leave a truncated image that would be treated as "already downloaded" forever.
            part_path = local_path + ".part"
            try:
                req = urllib.request.Request(file_url, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=3) as resp, open(part_path, 'wb') as out:
                    shutil.copyfileobj(resp, out)
                os.replace(part_path, local_path)
                downloaded += 1
            except Exception:
                remove_quietly(part_path)
    return downloaded

@app.post("/api/cancel-queue")
async def cancel_queue(request: Request):
    data = await request.json()
    session_id = data.get("session_id")
    if session_id in active_sessions:
        active_sessions[session_id].cancel_requested = True
        return {"status": "cancelling"}
    return {"status": "not_found"}

async def queue_worker(session_id: str, config: RunQueueRequest):
    global is_running
    session = active_sessions[session_id]
    src = config.source
    dst = config.target
    is_pfs = (config.dest_mode == "pfs") or is_pfs_target(dst)
    
    session.logs.append("=== QUEUE WIZARD ENGAGED ===")
    session.logs.append(f"Source: {src}")
    session.logs.append(f"Destination: {dst}" + (" (Internal PS2 HDD — APA/PFS)" if is_pfs else ""))
    await asyncio.sleep(0.1)
    
    bchunk_exe = resource_path("bchunk.exe")
    chdman_exe = resource_path("chdman.exe")
    ziso_exe = resource_path("ziso.exe")
    hdl_dump_exe = resource_path("hdl_dump.exe")
    pfsshell_exe = resource_path("pfsshell.exe")
    
    raw_input_files = [f.path for f in config.files]
    current_files = list(dict.fromkeys(raw_input_files))
    pfs_stage_root = None
    pfs_temp_iso_dir = None
    
    try:
        if is_pfs:
            if not is_admin():
                session.logs.append("[ERROR] Administrator privileges are required to write to an APA/PFS PS2 hard drive. Please restart the app as Administrator.")
                return
            if not os.path.exists(hdl_dump_exe):
                session.logs.append("[ERROR] hdl_dump.exe not found; cannot install games to an APA/PFS hard drive.")
                return
            loop = asyncio.get_running_loop()
            query_res = await loop.run_in_executor(None, query_ps2_hdd_drives, hdl_dump_exe, pfsshell_exe)
            valid_devs = {d["device"].lower() for d in query_res.get("drives", [])}
            if dst.strip().lower() not in valid_devs:
                session.logs.append(f"[ERROR] Safety check failed: '{dst}' was not detected as a valid PlayStation 2 APA hard drive.")
                return

        conv_files = [f for f in current_files if f.lower().endswith(('.bin', '.chd'))]
        processed_files = [f for f in current_files if not f.lower().endswith(('.bin', '.chd'))]
        
        if conv_files:
            session.logs.append(f"--- Step 2: Converting {len(conv_files)} BIN/CHD file(s) to ISO ---")
            for c_path in conv_files:
                if session.cancel_requested:
                    session.logs.append("[SYSTEM] ⚠️ Queue aborted by user.")
                    break
                ext_low = os.path.splitext(c_path)[1].lower()
                session.logs.append(f"Converting: {os.path.basename(c_path)}...")
                await asyncio.sleep(0.1)
                try:
                    if ext_low == '.bin':
                        if not os.path.exists(bchunk_exe):
                            session.logs.append("[SYSTEM] bchunk.exe not found, skipping BIN conversion.")
                            processed_files.append(c_path)
                            continue
                        converted_iso = await convert_bin_to_iso(c_path, session)
                        if converted_iso:
                            processed_files.append(converted_iso)
                            if not config.keep_bin:
                                remove_quietly(c_path)
                                remove_quietly(find_cue(c_path))
                    elif ext_low == '.chd':
                        if not os.path.exists(chdman_exe):
                            session.logs.append("[SYSTEM] chdman.exe not found, skipping CHD conversion.")
                            processed_files.append(c_path)
                            continue
                        converted_iso = await convert_chd_to_iso(c_path, session)
                        if converted_iso:
                            processed_files.append(converted_iso)
                            if not config.keep_bin:
                                remove_quietly(c_path)
                except Exception as e:
                    session.logs.append(f"[ERROR] {e}")

        if not session.cancel_requested:
            session.logs.append("--- Step 3: Scanning Game IDs & Planning Target Names (Source folder untouched) ---")
            await asyncio.sleep(0.05)
            renamed_files = [f for f in processed_files if os.path.exists(f)]
        else:
            renamed_files = processed_files

        final_games = []
        zso_temp_dir = None
        if not session.cancel_requested:
            unique_renamed_files = list(dict.fromkeys(renamed_files))
            if is_pfs:
                session.logs.append("--- Step 4: APA/PFS Format Check (.ZSO skipped — raw .ISO required) ---")
            elif config.comp_choice == 'opl' and os.path.exists(ziso_exe):
                session.logs.append("--- Step 4: Streaming .ZSO Compression Enabled (1 game staged in temp at a time) ---")
            else:
                session.logs.append("--- Step 4: Compression Skipped ---")
            final_games = unique_renamed_files
        else:
            final_games = renamed_files

        if not session.cancel_requested and is_pfs:
            session.logs.append(f"--- Step 5: APA/PFS HDD Injection ({dst}) & +OPL Asset Upload ---")
            await asyncio.sleep(0.1)
            loop = asyncio.get_running_loop()
            hdd_info = await loop.run_in_executor(None, inspect_ps2_hdd, hdl_dump_exe, pfsshell_exe, dst)
            installed_ids = set(hdd_info.get("installed_ids", []))
            has_opl_part = bool(hdd_info.get("has_opl_partition", False))

            pfs_stage_root = tempfile.mkdtemp(prefix="ps2_pfs_stage_")
            stage_art_dir = os.path.join(pfs_stage_root, "ART")
            stage_cfg_dir = os.path.join(pfs_stage_root, "CFG")
            os.makedirs(stage_art_dir, exist_ok=True)
            os.makedirs(stage_cfg_dir, exist_ok=True)

            hdl_env = os.environ.copy()
            hdl_env["__COMPAT_LAYER"] = "RunAsInvoker"

            pushed = 0
            seen_game_ids = set()
            unique_final_games = list(dict.fromkeys(final_games))

            for idx_pfs, fpath in enumerate(unique_final_games):
                await asyncio.sleep(0.01)
                if session.cancel_requested:
                    session.logs.append("[SYSTEM] ⚠️ Queue aborted by user (HDD injection stopped).")
                    break
                if not os.path.exists(fpath):
                    continue

                clean_id, raw_id = await loop.run_in_executor(None, extract_game_id, fpath)

                inject_source = fpath
                temp_iso_path = None
                try:
                    # Auto-decompress .ZSO to a pure-ASCII temporary .ISO since HDL partitions require uncompressed ISO
                    if fpath.lower().endswith('.zso'):
                        if not os.path.exists(ziso_exe):
                            session.logs.append(f"[ERROR] {os.path.basename(fpath)}: ziso.exe not found; cannot decompress .ZSO for APA/PFS install.")
                            continue
                        if not pfs_temp_iso_dir:
                            pfs_temp_iso_dir = tempfile.mkdtemp(prefix="ps2_pfs_zso_")
                        temp_iso_path = os.path.join(pfs_temp_iso_dir, f"inject_{idx_pfs}.iso")
                        session.logs.append(f"[ZISO] Decompressing {os.path.basename(fpath)} to temporary ISO for APA/PFS injection...")
                        with AnsiSafeFile(fpath) as safe_zso:
                            rc_z, canc_z = await run_tool([ziso_exe, "-i", safe_zso, "-o", temp_iso_path], session, "ZISO", stream=True)
                        if canc_z or rc_z != 0 or not os.path.exists(temp_iso_path) or os.path.getsize(temp_iso_path) == 0:
                            remove_quietly(temp_iso_path)
                            if not canc_z:
                                session.logs.append(f"[ERROR] Failed decompressing {os.path.basename(fpath)} (exit code {rc_z}).")
                            continue
                        inject_source = temp_iso_path

                    if not inject_source.lower().endswith('.iso'):
                        session.logs.append(f"[SKIP] {os.path.basename(inject_source)}: Unsupported format for APA/PFS injection (expected .ISO).")
                        continue

                    # Authoritative ISO probe via hdl_dump cdvd_info2 (real CD vs DVD media type & real SYSTEM.CNF BOOT2)
                    probe = await loop.run_in_executor(None, probe_iso_with_hdl_dump, hdl_dump_exe, inject_source)
                    verified_startup = probe.get("startup", "") if probe.get("ok") else ""
                    if verified_startup:
                        raw_id = verified_startup
                        clean_id = re.sub(r'[_\-\.\s]', '', verified_startup).upper()
                    elif not raw_id:
                        clean_id, raw_id = await loop.run_in_executor(None, extract_game_id, inject_source)

                    game_identifier = clean_id if clean_id else fpath
                    if game_identifier in seen_game_ids:
                        continue
                    seen_game_ids.add(game_identifier)

                    if clean_id and (clean_id in installed_ids or (raw_id and raw_id in installed_ids)):
                        session.logs.append(f"[SKIP] {os.path.basename(fpath)} ({raw_id}) is already installed on {dst}.")
                        continue

                    size_bytes = os.path.getsize(inject_source)
                    if probe.get("ok"):
                        is_cd = bool(probe["is_cd"])
                    else:
                        is_cd = size_bytes < 700 * 1024 * 1024
                    inject_cmd = "inject_cd" if is_cd else "inject_dvd"

                    # Clean ASCII title ONLY for APA HDL header (never append '[SLUS-xxx.xx]' into APA title)
                    db_title = lookup_title(clean_id)
                    if config.enable_rename and db_title:
                        raw_display = db_title
                    else:
                        raw_display = os.path.splitext(os.path.basename(fpath))[0]
                    hdl_title = sanitize_hdl_title(raw_display, fallback=raw_id or "PS2 Game")

                    # Guarantee a 100% ASCII path (8.3 or zero-copy NTFS hardlink) so hdl_dump.exe never chokes on Unicode
                    media_tag = f"{'CD' if is_cd else ('DVD-9' if probe.get('is_dual_layer') else 'DVD')}"
                    session.logs.append(f"[HDL_DUMP] Injecting '{hdl_title}' ({media_tag}, startup={verified_startup or 'auto'}, {format_size(size_bytes)}) -> {dst}...")
                    with AnsiSafeFile(inject_source) as safe_inject_path:
                        cmd = [hdl_dump_exe, inject_cmd, dst, hdl_title, safe_inject_path]
                        if verified_startup:
                            cmd.append(verified_startup)
                        cmd.append("*u4")
                        rc, cancelled = await run_tool(cmd, session, "HDL_DUMP", stream=True, env=hdl_env, cwd=pfs_stage_root)
                    if cancelled:
                        session.logs.append("[SYSTEM] ⚠️ Injection aborted by user.")
                        break
                    if rc != 0:
                        session.logs.append(f"[ERROR] hdl_dump {inject_cmd} failed on {os.path.basename(fpath)} (exit code {rc}).")
                        continue

                    pushed += 1
                    if clean_id:
                        installed_ids.add(clean_id)
                    session.logs.append(f"[SUCCESS] Installed '{hdl_title}' onto {dst}.")

                    if config.auto_cfg and raw_id and not session.cancel_requested:
                        wrote_cfg = await loop.run_in_executor(None, generate_opl_cfg_sync, pfs_stage_root, raw_id, clean_id, False)
                        if wrote_cfg:
                            session.logs.append(f"  -> Staged OPL config for +OPL: CFG/{raw_id}.cfg")

                    if config.auto_art and raw_id and not session.cancel_requested:
                        session.logs.append(f"Scraping art for {raw_id} (staging for +OPL)...")
                        downloaded_count = await loop.run_in_executor(None, fetch_all_art_sync, raw_id, stage_art_dir)
                        session.logs.append(f"  -> Staged {downloaded_count} artwork asset(s) for {raw_id}.")
                        await asyncio.sleep(0.05)
                except Exception as e:
                    session.logs.append(f"[ERROR] Failed injecting {os.path.basename(fpath)}: {e}")
                finally:
                    if temp_iso_path:
                        remove_quietly(temp_iso_path)

            # Batch-upload all staged ART & CFG files into +OPL in one clean pfsshell session
            if not session.cancel_requested:
                staged_art = sorted(os.listdir(stage_art_dir)) if os.path.exists(stage_art_dir) else []
                staged_cfg = sorted(os.listdir(stage_cfg_dir)) if os.path.exists(stage_cfg_dir) else []
                if staged_art or staged_cfg:
                    if not os.path.exists(pfsshell_exe):
                        session.logs.append("[WARN] pfsshell.exe not found — skipped uploading ART/CFG to +OPL.")
                    elif not has_opl_part:
                        session.logs.append(f"[WARN] No '+OPL' PFS partition detected on {dst}. Boot OPL once on your PS2 (or create a +OPL partition in uLaunchELF) to enable ART/CFG upload.")
                    else:
                        session.logs.append(f"[PFSSHELL] Uploading {len(staged_art)} artwork file(s) and {len(staged_cfg)} CFG file(s) to +OPL on {dst}...")
                        ok_pfs, pfs_out = await loop.run_in_executor(
                            None, upload_opl_assets_to_pfs, pfsshell_exe, dst, pfs_stage_root, staged_art, staged_cfg
                        )
                        if ok_pfs:
                            session.logs.append(f"[SUCCESS] Uploaded {len(staged_art)} ART and {len(staged_cfg)} CFG file(s) into +OPL partition!")
                        else:
                            session.logs.append(f"[ERROR] pfsshell upload to +OPL reported errors: {pfs_out[-300:]}")

            session.logs.append(f"=== QUEUE COMPLETE: {pushed} GAMES INSTALLED TO {dst} ===")

        elif not session.cancel_requested:
            session.logs.append("--- Step 5: OPL Push, CFG & Art Scraper ---")
            await asyncio.sleep(0.1)
            dvd_p = os.path.join(dst, "DVD")
            cd_p = os.path.join(dst, "CD")
            art_p = os.path.join(dst, "ART")
            cfg_p = os.path.join(dst, "CFG")
            os.makedirs(dvd_p, exist_ok=True); os.makedirs(cd_p, exist_ok=True); os.makedirs(art_p, exist_ok=True); os.makedirs(cfg_p, exist_ok=True)
            pushed = 0
            seen_game_ids = set()
            unique_final_games = list(dict.fromkeys(final_games))
            dest_drive_info = get_drive_info(dst)
            is_fat32 = (dest_drive_info.get("fs_type") == "FAT32")
            FAT32_MAX_FILE = 4 * 1024 * 1024 * 1024 - 1

            do_zso_compress = (config.comp_choice == 'opl' and os.path.exists(ziso_exe))
            total_orig_bytes = 0
            total_comp_bytes = 0
            comp_count = 0

            for idx_g, orig_fpath in enumerate(unique_final_games):
                await asyncio.sleep(0.01)
                if session.cancel_requested:
                    session.logs.append("[SYSTEM] ⚠️ Queue aborted by user (Push stopped).")
                    break
                if not os.path.exists(orig_fpath):
                    continue

                loop = asyncio.get_running_loop()
                clean_id, raw_id = await loop.run_in_executor(None, extract_game_id, orig_fpath)

                game_identifier = raw_id if raw_id else orig_fpath
                if game_identifier in seen_game_ids:
                    continue
                seen_game_ids.add(game_identifier)

                orig_size_bytes = os.path.getsize(orig_fpath)
                will_compress = do_zso_compress and orig_fpath.lower().endswith('.iso')
                planned_ext = ".zso" if will_compress else os.path.splitext(orig_fpath)[1].lower()
                dest_name = compute_dest_filename(orig_fpath, clean_id, raw_id, config.enable_rename, config.rename_id, ext_override=planned_ext)

                # Use hdl_dump cdvd_info2 for accurate CD vs DVD folder routing on .iso files
                is_cd_route = orig_size_bytes < 700 * 1024 * 1024
                if orig_fpath.lower().endswith('.iso') and os.path.exists(hdl_dump_exe):
                    probe_u = await loop.run_in_executor(None, probe_iso_with_hdl_dump, hdl_dump_exe, orig_fpath)
                    if probe_u.get("ok"):
                        is_cd_route = bool(probe_u["is_cd"])
                subfolder = "CD" if is_cd_route else "DVD"
                dest_dir = cd_p if subfolder == "CD" else dvd_p
                dest_file = os.path.join(dest_dir, dest_name)

                if os.path.abspath(orig_fpath) == os.path.abspath(dest_file):
                    session.logs.append(f"Skipped {dest_name} (already in destination).")
                    continue
                if os.path.exists(dest_file):
                    session.logs.append(f"[SKIP] {dest_name} already exists in {subfolder}, not overwriting.")
                    continue

                temp_zso_path = None
                push_path = orig_fpath
                try:
                    # Compress one game at a time into %TEMP% and delete immediately after copying to OPL
                    if will_compress:
                        if not zso_temp_dir:
                            zso_temp_dir = tempfile.mkdtemp(prefix="ps2_zso_stage_")
                        session.logs.append(f"Compressing: {os.path.basename(orig_fpath)}...")
                        temp_zso_path = os.path.join(zso_temp_dir, f"game_{idx_g}.zso")
                        with AnsiSafeFile(orig_fpath) as safe_in:
                            rc_c, canc_c = await run_tool([ziso_exe, "-c", "2", "-i", safe_in, "-o", temp_zso_path], session, "ZISO", stream=True)
                        if canc_c or session.cancel_requested:
                            session.logs.append("[SYSTEM] ⚠️ Queue aborted by user (Compression stopped).")
                            break
                        if rc_c == 0 and os.path.exists(temp_zso_path) and os.path.getsize(temp_zso_path) > 0:
                            zso_sz = os.path.getsize(temp_zso_path)
                            total_orig_bytes += orig_size_bytes
                            total_comp_bytes += zso_sz
                            comp_count += 1
                            saved = max(0, orig_size_bytes - zso_sz)
                            pct = round((saved / orig_size_bytes) * 100, 1) if orig_size_bytes > 0 else 0.0
                            session.logs.append(f"[SUCCESS] Compressed {os.path.basename(orig_fpath)} to .ZSO (saved {format_size(saved)}, -{pct}%)")
                            push_path = temp_zso_path
                        else:
                            remove_quietly(temp_zso_path)
                            temp_zso_path = None
                            session.logs.append(f"[WARN] .ZSO compression failed for {os.path.basename(orig_fpath)} (exit code {rc_c}); falling back to original .ISO.")
                            # Recompute destination filename with original extension so we never write an ISO as .zso
                            fallback_ext = os.path.splitext(orig_fpath)[1].lower()
                            dest_name = compute_dest_filename(orig_fpath, clean_id, raw_id, config.enable_rename, config.rename_id, ext_override=fallback_ext)
                            dest_file = os.path.join(dest_dir, dest_name)
                            if os.path.exists(dest_file):
                                session.logs.append(f"[SKIP] {dest_name} already exists in {subfolder}, not overwriting.")
                                continue

                    size_bytes = os.path.getsize(push_path)
                    free_bytes = shutil.disk_usage(dest_dir).free
                    if free_bytes < size_bytes:
                        session.logs.append(f"[ERROR] Not enough space for {dest_name}: needs {format_size(size_bytes)}, {format_size(free_bytes)} free.")
                        continue

                    if is_fat32 and config.split_fat32 and size_bytes > FAT32_MAX_FILE and push_path.lower().endswith('.iso') and raw_id:
                        game_title = lookup_title(clean_id) or to_ascii_safe(os.path.splitext(os.path.basename(orig_fpath))[0])
                        session.logs.append(f"[FAT32] {dest_name} is {format_size(size_bytes)} (>4GB limit). Splitting into USBUtil (ul.cfg) 1GB chunks...")
                        num_parts = await loop.run_in_executor(None, split_iso_to_ul, push_path, dst, raw_id, game_title, None)
                        pushed += 1
                        session.logs.append(f"[SUCCESS] Split {dest_name} into {num_parts} ul.cfg part(s) on OPL Root.")
                    else:
                        part_file = dest_file + ".part"
                        try:
                            await loop.run_in_executor(None, shutil.copy2, push_path, part_file)
                            os.replace(part_file, dest_file)
                        except BaseException:
                            remove_quietly(part_file)
                            raise
                        pushed += 1
                        session.logs.append(f"Pushed {dest_name} to {subfolder} folder.")
                except Exception as e:
                    session.logs.append(f"[ERROR] Failed pushing {os.path.basename(orig_fpath)}: {e}")
                    continue
                finally:
                    # Immediately free temp .ZSO space before moving to the next game
                    if temp_zso_path:
                        remove_quietly(temp_zso_path)

                await asyncio.sleep(0.1)
                if config.auto_cfg and raw_id and not session.cancel_requested:
                    try:
                        wrote_cfg = await loop.run_in_executor(None, generate_opl_cfg_sync, dst, raw_id, clean_id, False)
                        if wrote_cfg:
                            session.logs.append(f"  -> Generated OPL config: CFG/{raw_id}.cfg")
                    except Exception as e:
                        session.logs.append(f"[ERROR] Failed generating CFG for {raw_id}: {e}")

                if config.auto_art and raw_id and not session.cancel_requested:
                    try:
                        session.logs.append(f"Scraping art for {raw_id}...")
                        downloaded_count = await loop.run_in_executor(None, fetch_all_art_sync, raw_id, art_p)
                        session.logs.append(f"  -> Successfully fetched artwork assets for {raw_id} ({downloaded_count} new files).")
                        await asyncio.sleep(0.1)
                    except Exception as e:
                        session.logs.append(f"[ERROR] Failed scraping art for {raw_id}: {e}")

            if comp_count > 0 and total_orig_bytes > 0:
                total_saved = max(0, total_orig_bytes - total_comp_bytes)
                total_pct = round((total_saved / total_orig_bytes) * 100, 1)
                session.logs.append(f"[SUCCESS] 💾 Total Storage Saved: {format_size(total_saved)} ({total_pct}% reduction across {comp_count} game(s))")

            session.logs.append(f"=== QUEUE COMPLETE: {pushed} GAMES PUSHED ===")
        else: session.logs.append("=== QUEUE ABORTED ===")
    except Exception as e: session.logs.append(f"[ERROR] Worker crashed: {e}")
    finally:
        if pfs_stage_root and os.path.exists(pfs_stage_root):
            shutil.rmtree(pfs_stage_root, ignore_errors=True)
        if pfs_temp_iso_dir and os.path.exists(pfs_temp_iso_dir):
            shutil.rmtree(pfs_temp_iso_dir, ignore_errors=True)
        if zso_temp_dir and os.path.exists(zso_temp_dir):
            shutil.rmtree(zso_temp_dir, ignore_errors=True)
        session.is_running = False
        is_running = False

async def toolkit_worker(session_id: str, config: ToolkitRequest):
    global is_running
    session = active_sessions[session_id]
    action = config.action
    target_path = config.target_path
    is_pfs = is_pfs_target(target_path)
    
    session.logs.append(f"=== TOOLKIT ENGINE: {action.upper()} ===")
    session.logs.append(f"Target: {target_path}" + (" (Internal PS2 HDD — APA/PFS)" if is_pfs else ""))
    await asyncio.sleep(0.1)
    
    pfs_stage = None
    try:
        loop = asyncio.get_running_loop()

        if is_pfs:
            if not is_admin():
                session.logs.append("[ERROR] Administrator privileges are required to modify an APA/PFS drive.")
                return
            pfsshell_exe = resource_path("pfsshell.exe")
            hdl_dump_exe = resource_path("hdl_dump.exe")
            hdd = await loop.run_in_executor(None, inspect_ps2_hdd, hdl_dump_exe, pfsshell_exe, target_path)
            if not hdd.get("has_opl_partition"):
                session.logs.append(f"[ERROR] No '+OPL' PFS partition found on {target_path}. Open the PFS Drive Browser to create +OPL first.")
                return

            if action == 'art':
                selected_ids = []
                if config.selected_paths:
                    for p in config.selected_paths:
                        if "/game/" in p:
                            rid = p.split("/game/", 1)[1].strip().upper()
                            if rid and rid not in selected_ids:
                                selected_ids.append(rid)
                else:
                    for g in hdd.get("games", []):
                        rid = (g.get("raw_id") or "").strip().upper()
                        if rid and rid not in selected_ids:
                            selected_ids.append(rid)

                art_ls = await loop.run_in_executor(None, pfs_list_dir, pfsshell_exe, target_path, "+OPL", "/ART")
                art_files_upper = {e["name"].upper() for e in art_ls.get("entries", []) if not e["is_dir"]}
                pfs_stage = tempfile.mkdtemp(prefix="ps2_tk_pfs_art_")
                stage_art_dir = os.path.join(pfs_stage, "ART")
                os.makedirs(stage_art_dir, exist_ok=True)

                art_mode = config.art_mode or "missing_partial"
                session.logs.append(f"[PFSSHELL] Processing {len(selected_ids)} Game ID(s) on {target_path} (+OPL/ART)...")
                success_count = 0
                skipped_count = 0
                for raw_id in selected_ids:
                    if session.cancel_requested:
                        session.logs.append("[SYSTEM] ⚠️ Art scraping aborted by user.")
                        break
                    _, missing_art, art_status = inspect_existing_art(raw_id, art_files_upper)
                    if art_mode == "missing" and art_status != "Missing":
                        session.logs.append(f"[SKIP] {raw_id}: Status is '{art_status}'.")
                        skipped_count += 1
                        continue
                    if art_mode == "missing_partial" and art_status == "Full Set":
                        session.logs.append(f"[SKIP] {raw_id}: Already has Full Set.")
                        skipped_count += 1
                        continue
                    overwrite = (art_mode == "full")
                    missing_set = None if overwrite else set(missing_art)
                    session.logs.append(f"Scraping art for {raw_id} ({art_status})...")
                    dl_count = await loop.run_in_executor(None, fetch_all_art_sync, raw_id, stage_art_dir, overwrite, missing_set)
                    session.logs.append(f"  -> Staged {dl_count} asset(s) for {raw_id}")
                    success_count += 1

                staged_art = sorted(os.listdir(stage_art_dir))
                if staged_art and not session.cancel_requested:
                    session.logs.append(f"[PFSSHELL] Uploading {len(staged_art)} artwork file(s) to +OPL/ART on {target_path}...")
                    ok, out = await loop.run_in_executor(None, upload_opl_assets_to_pfs, pfsshell_exe, target_path, pfs_stage, staged_art, [])
                    if ok:
                        # Update local gallery cache too
                        art_cache = os.path.join(get_pfs_cache_root(target_path), "ART")
                        for fn in staged_art:
                            try:
                                shutil.copy2(os.path.join(stage_art_dir, fn), os.path.join(art_cache, fn))
                            except OSError:
                                pass
                        session.logs.append(f"[SUCCESS] Uploaded {len(staged_art)} artwork asset(s) to +OPL/ART!")
                    else:
                        session.logs.append(f"[ERROR] pfsshell upload failed: {out[-300:]}")
                session.logs.append(f"=== TOOLKIT COMPLETE: {success_count} SCRAPED, {skipped_count} SKIPPED ===")
                return

            if action == 'cfg':
                selected_ids = []
                if config.selected_paths:
                    for p in config.selected_paths:
                        if "/game/" in p:
                            rid = p.split("/game/", 1)[1].strip().upper()
                            if rid and rid not in selected_ids:
                                selected_ids.append(rid)
                else:
                    for g in hdd.get("games", []):
                        rid = (g.get("raw_id") or "").strip().upper()
                        if rid and rid not in selected_ids:
                            selected_ids.append(rid)

                cfg_ls = await loop.run_in_executor(None, pfs_list_dir, pfsshell_exe, target_path, "+OPL", "/CFG")
                existing_cfgs = {e["name"].upper() for e in cfg_ls.get("entries", []) if not e["is_dir"]}
                pfs_stage = tempfile.mkdtemp(prefix="ps2_tk_pfs_cfg_")
                stage_cfg_dir = os.path.join(pfs_stage, "CFG")
                os.makedirs(stage_cfg_dir, exist_ok=True)

                overwrite_cfg = (config.cfg_mode == "overwrite") or bool(config.selected_paths)
                # Pull existing CFGs first so compatibility modes & VMC are preserved when updating
                to_pull = [f"{rid}.cfg" for rid in selected_ids if f"{rid.upper()}.CFG" in existing_cfgs]
                if to_pull and overwrite_cfg:
                    session.logs.append(f"[PFSSHELL] Reading {len(to_pull)} existing CFG file(s) from +OPL/CFG to preserve Compatibility Modes...")
                    await loop.run_in_executor(None, pfs_download_files, pfsshell_exe, target_path, "+OPL", "/CFG", to_pull, stage_cfg_dir)

                success_count = 0
                skipped_count = 0
                for raw_id in selected_ids:
                    if session.cancel_requested:
                        break
                    if f"{raw_id.upper()}.CFG" in existing_cfgs and not overwrite_cfg:
                        session.logs.append(f"[SKIP] +OPL/CFG/{raw_id}.cfg already exists.")
                        skipped_count += 1
                        continue
                    clean_id = re.sub(r'[_\-\.\s]', '', raw_id).upper()
                    wrote = await loop.run_in_executor(None, generate_opl_cfg_sync, pfs_stage, raw_id, clean_id, True)
                    if wrote:
                        title = lookup_title(clean_id) or raw_id
                        session.logs.append(f"  -> Staged CFG/{raw_id}.cfg ({title})")
                        success_count += 1

                staged_cfg = sorted(os.listdir(stage_cfg_dir))
                if staged_cfg and not session.cancel_requested:
                    session.logs.append(f"[PFSSHELL] Uploading {len(staged_cfg)} CFG file(s) to +OPL/CFG on {target_path}...")
                    ok, out = await loop.run_in_executor(None, upload_opl_assets_to_pfs, pfsshell_exe, target_path, pfs_stage, [], staged_cfg)
                    if ok:
                        session.logs.append(f"[SUCCESS] Uploaded {len(staged_cfg)} CFG file(s) into +OPL/CFG!")
                    else:
                        session.logs.append(f"[ERROR] pfsshell CFG upload failed: {out[-300:]}")
                session.logs.append(f"=== TOOLKIT COMPLETE: {success_count} CFG FILES WRITTEN, {skipped_count} SKIPPED ===")
                return

            if action == 'clean':
                to_delete = []
                for p in (config.selected_paths or []):
                    if "/ART/" in p:
                        fname = p.split("/ART/", 1)[1].strip()
                        if fname:
                            to_delete.append((fname, False))
                if not to_delete:
                    session.logs.append("[SYSTEM] No +OPL/ART items selected for cleanup.")
                    return
                session.logs.append(f"[PFSSHELL] Removing {len(to_delete)} orphaned file(s) from +OPL/ART on {target_path}...")
                ok, out = await loop.run_in_executor(None, pfs_delete_entries, pfsshell_exe, target_path, "+OPL", "/ART", to_delete)
                if ok:
                    art_cache = os.path.join(get_pfs_cache_root(target_path), "ART")
                    for fname, _ in to_delete:
                        remove_quietly(os.path.join(art_cache, fname))
                        session.logs.append(f"[SUCCESS] Removed +OPL/ART/{fname}")
                    session.logs.append(f"=== CLEANUP COMPLETE: {len(to_delete)} FILE(S) REMOVED FROM +OPL/ART ===")
                else:
                    session.logs.append(f"[ERROR] pfsshell cleanup failed: {out[-300:]}")
                return

            session.logs.append(f"[ERROR] Action '{action}' is not supported on APA/PFS drives.")
            return

        if config.selected_paths:
            target_files = [p for p in config.selected_paths if os.path.exists(p)]
        else:
            target_files, error = collect_toolkit_files(target_path, action)
            if error:
                session.logs.append(f"[ERROR] {error}")
                return

        if action == 'art':
            unique_raw_ids = []
            seen_raw_ids = set()
            for fpath in target_files:
                _, raw_id = await loop.run_in_executor(None, extract_game_id, fpath)
                if raw_id and raw_id not in seen_raw_ids:
                    seen_raw_ids.add(raw_id)
                    unique_raw_ids.append(raw_id)
            
            art_dir = os.path.join(target_path, "ART")
            os.makedirs(art_dir, exist_ok=True)
            try:
                art_files_upper = {fn.upper() for fn in os.listdir(art_dir)}
            except OSError:
                art_files_upper = set()

            art_mode = config.art_mode or "missing_partial"
            mode_labels = {
                "missing": "Only Missing",
                "missing_partial": "Missing & Partial",
                "full": "Full Rescan (Overwrite All)",
            }
            session.logs.append(f"Art Scan Mode: {mode_labels.get(art_mode, art_mode)}")
            session.logs.append(f"Processing {len(unique_raw_ids)} selected Game ID(s)...")
            
            success_count = 0
            skipped_count = 0
            for raw_id in unique_raw_ids:
                if session.cancel_requested:
                    session.logs.append("[SYSTEM] ⚠️ Art scraping aborted by user.")
                    break

                _, missing_art, art_status = inspect_existing_art(raw_id, art_files_upper)

                if art_mode == "missing" and art_status != "Missing":
                    session.logs.append(f"[SKIP] {raw_id}: Status is '{art_status}' (skipping in Only Missing mode).")
                    skipped_count += 1
                    continue
                if art_mode == "missing_partial" and art_status == "Full Set":
                    session.logs.append(f"[SKIP] {raw_id}: Already has Full Set.")
                    skipped_count += 1
                    continue

                overwrite = (art_mode == "full")
                missing_set = None if overwrite else set(missing_art)
                session.logs.append(f"Scraping art for {raw_id} ({art_status})...")
                downloaded_count = await loop.run_in_executor(
                    None, fetch_all_art_sync, raw_id, art_dir, overwrite, missing_set
                )
                session.logs.append(f"[SUCCESS] Scraped {downloaded_count} asset(s) for {raw_id}")
                success_count += 1
            
            session.logs.append(f"=== TOOLKIT COMPLETE: {success_count} SCRAPED, {skipped_count} SKIPPED ===")
            return

        if action == 'cfg':
            # If the user explicitly checked items in the UI table, write/update all checked items
            overwrite_cfg = (config.cfg_mode == "overwrite") or bool(config.selected_paths)
            seen_raw_ids = set()
            success_count = 0
            skipped_count = 0
            for fpath in target_files:
                if session.cancel_requested:
                    break
                clean_id, raw_id = await loop.run_in_executor(None, extract_game_id, fpath)
                if not raw_id or raw_id in seen_raw_ids:
                    continue
                seen_raw_ids.add(raw_id)
                wrote = await loop.run_in_executor(None, generate_opl_cfg_sync, target_path, raw_id, clean_id, overwrite_cfg)
                if wrote:
                    title = lookup_title(clean_id) or raw_id
                    session.logs.append(f"[SUCCESS] Wrote CFG/{raw_id}.cfg ({title})")
                    success_count += 1
                else:
                    session.logs.append(f"[SKIP] CFG/{raw_id}.cfg already exists.")
                    skipped_count += 1
            session.logs.append(f"=== TOOLKIT COMPLETE: {success_count} CFG FILES WRITTEN, {skipped_count} SKIPPED ===")
            return

        if action == 'clean':
            reclaimed_bytes = 0
            deleted_count = 0
            for fpath in target_files:
                if session.cancel_requested:
                    break
                if not os.path.exists(fpath):
                    continue
                sz = os.path.getsize(fpath)
                fname = os.path.basename(fpath)
                try:
                    os.remove(fpath)
                    reclaimed_bytes += sz
                    deleted_count += 1
                    session.logs.append(f"[SUCCESS] Removed {fname} ({format_size(sz)})")
                except Exception as e:
                    session.logs.append(f"[ERROR] Could not remove {fname}: {e}")
            session.logs.append(f"=== CLEANUP COMPLETE: {deleted_count} FILE(S) REMOVED, {format_size(reclaimed_bytes)} RECLAIMED ===")
            return

        if action == 'verify':
            healthy_count = 0
            issue_count = 0
            for fpath in target_files:
                if session.cancel_requested:
                    break
                fname = os.path.basename(fpath)
                session.logs.append(f"Verifying {fname}...")
                v_info = await loop.run_in_executor(None, verify_disc_image, fpath, True)
                if v_info["healthy"]:
                    healthy_count += 1
                    session.logs.append(f"[SUCCESS] {fname} -> Healthy | CRC32: {v_info['crc32']} | MD5: {v_info['md5']}")
                else:
                    issue_count += 1
                    session.logs.append(f"[ERROR] {fname} -> {v_info['summary']}")
            session.logs.append(f"=== VERIFY COMPLETE: {healthy_count} HEALTHY, {issue_count} WITH ISSUES ===")
            return

        if not target_files:
            session.logs.append(f"[SYSTEM] No valid files found for this operation.")
            return
            
        session.logs.append(f"Found {len(target_files)} valid file(s) for {action}.")
        await asyncio.sleep(0.1)
        
        success_count = 0
        skipped_count = 0
        total_orig_bytes = 0
        total_comp_bytes = 0

        for fpath in target_files:
            await asyncio.sleep(0.05)
            if session.cancel_requested: break
            filename = os.path.basename(fpath)
            ext_low = os.path.splitext(filename)[1].lower()
            
            if action == 'rename':
                clean_id, raw_id = await loop.run_in_executor(None, extract_game_id, fpath)
                op_status, new_path, detail = evaluate_rename(fpath, clean_id, raw_id, config.rename_id)
                if op_status == "already_named":
                    session.logs.append(f"[SKIP] {filename}: Already matches standard name (no change needed).")
                    skipped_count += 1
                    continue
                if op_status != "rename":
                    session.logs.append(f"[SKIP] {filename}: {detail}.")
                    skipped_count += 1
                    continue
                new_name = os.path.basename(new_path)
                try:
                    os.rename(fpath, new_path)
                    session.logs.append(f"[SUCCESS] Renamed: {filename} -> {new_name}")
                    success_count += 1
                except Exception as e:
                    session.logs.append(f"[ERROR] {e}")

            elif action == 'convert':
                try:
                    if ext_low == '.chd':
                        converted_iso = await convert_chd_to_iso(fpath, session, stream=False)
                    else:
                        converted_iso = await convert_bin_to_iso(fpath, session, stream=False)
                    if converted_iso:
                        session.logs.append(f"[SUCCESS] Converted {filename} -> {os.path.basename(converted_iso)}")
                        if not config.keep_bin:
                            remove_quietly(fpath)
                            if ext_low == '.bin':
                                remove_quietly(find_cue(fpath))
                            session.logs.append(f"[SYSTEM] Removed original source for {filename}")
                        success_count += 1
                    else:
                        skipped_count += 1
                except Exception as e: session.logs.append(f"[ERROR] {e}")

            elif action == 'compress':
                try:
                    orig_sz = os.path.getsize(fpath) if os.path.exists(fpath) else 0
                    out_zso = await compress_iso_to_zso(fpath, session, stream=False)
                    if out_zso and os.path.exists(out_zso):
                        zso_sz = os.path.getsize(out_zso)
                        total_orig_bytes += orig_sz
                        total_comp_bytes += zso_sz
                        saved = max(0, orig_sz - zso_sz)
                        pct = round((saved / orig_sz) * 100, 1) if orig_sz > 0 else 0.0
                        session.logs.append(f"[SUCCESS] Compressed {filename} (saved {format_size(saved)}, -{pct}%)")
                        if not config.keep_iso:
                            remove_quietly(fpath)
                            session.logs.append(f"[SYSTEM] Removed original ISO: {filename}")
                        success_count += 1
                    else:
                        skipped_count += 1
                except Exception as e: session.logs.append(f"[ERROR] {e}")

            elif action == 'decompress':
                try:
                    out_iso = await decompress_zso_to_iso(fpath, session, stream=False)
                    if out_iso and os.path.exists(out_iso):
                        session.logs.append(f"[SUCCESS] Decompressed {filename} -> {os.path.basename(out_iso)}")
                        if not config.keep_zso:
                            remove_quietly(fpath)
                            session.logs.append(f"[SYSTEM] Removed original ZSO: {filename}")
                        success_count += 1
                    else:
                        skipped_count += 1
                except Exception as e:
                    session.logs.append(f"[ERROR] {e}")

        if action == 'compress' and success_count > 0 and total_orig_bytes > 0:
            total_saved = max(0, total_orig_bytes - total_comp_bytes)
            total_pct = round((total_saved / total_orig_bytes) * 100, 1)
            session.logs.append(f"[SUCCESS] 💾 Total Storage Saved: {format_size(total_saved)} ({total_pct}% reduction across {success_count} game(s))")

        session.logs.append(f"=== TOOLKIT COMPLETE: {success_count} PROCESSED, {skipped_count} SKIPPED/UNCHANGED ===")
    except Exception as e:
        session.logs.append(f"[ERROR] Toolkit crashed: {e}")
    finally:
        if pfs_stage and os.path.exists(pfs_stage):
            shutil.rmtree(pfs_stage, ignore_errors=True)
        session.is_running = False
        is_running = False


@app.post("/api/process-queue")
async def process_queue(config: RunQueueRequest):
    global is_running
    if is_running:
        return {"session_id": "", "status": "already_running"}
    is_running = True
    session_id = str(uuid.uuid4())
    active_sessions[session_id] = LogSession()
    asyncio.create_task(queue_worker(session_id, config))
    return {"session_id": session_id}

@app.post("/api/process-toolkit")
async def process_toolkit(config: ToolkitRequest):
    global is_running
    if is_running:
        return {"session_id": "", "status": "already_running"}
    is_running = True
    session_id = str(uuid.uuid4())
    active_sessions[session_id] = LogSession()
    asyncio.create_task(toolkit_worker(session_id, config))
    return {"session_id": session_id}

@app.get("/api/poll-logs")
async def poll_logs(session_id: str, last_index: int = 0):
    if session_id not in active_sessions:
        return {"logs": [], "next_index": 0, "is_running": False}
    session = active_sessions[session_id]
    new_logs = session.logs[last_index:]
    return {"logs": new_logs, "next_index": last_index + len(new_logs), "is_running": session.is_running}


def find_available_port(preferred: int = 8000) -> int:
    """Return `preferred` if available on localhost, otherwise pick a free port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


def wait_for_server(host: str, port: int, timeout: float = 5.0) -> None:
    """Block until the TCP port is accepting connections or timeout expires."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.1):
                return
        except OSError:
            time.sleep(0.05)


if __name__ == "__main__":
    host = "127.0.0.1"
    port = find_available_port(8000)
    url = f"http://{host}:{port}"
    print(f"Starting PS2 ISO Manager v{APP_VERSION} Web Server at {url}...")
    
    # 1. Start FastAPI in a background daemon thread
    threading.Thread(
        target=lambda: uvicorn.run(app, host=host, port=port, log_level="warning"), 
        daemon=True
    ).start()
    
    # 2. Wait until the server socket is actively listening
    wait_for_server(host, port)
    
    # 3. Create native window with pywebview on the MAIN thread
    import webview
    window = webview.create_window(
        title=f"PS2 ISO Manager v{APP_VERSION}",
        url=url,
        width=1220,
        height=860,
        resizable=True,
        min_size=(700, 540)
    )
    
    # Start the native window event loop
    webview.start()
    
    print("\n[SYSTEM] Native app window closed. Shutting down server...")
    os._exit(0)