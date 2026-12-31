# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "pillow",
#   "imagehash",
#   "numpy",
#   "pillow-heif",
# ]
# ///
"""
Detect consecutive burst / near-similar photos offline (zero LLM / zero tokens).

Per-folder recursive design:
- Treats every folder (root and each subfolder) as an independent scope and repeats
  the exact same burst & near-duplicate check inside each folder.
- Photos already organized into <Scope>/YYYY/MM or <Scope>/_unknown_date automatically
  map back to <Scope> so already-formatted folders are still checked cleanly without
  mixing photos across unrelated subfolders.
- Uses timestamp proximity + perceptual hashing (dHash & pHash) + pure-math sharpness
  (Laplacian variance) to suggest the sharpest frame.
- Read-only by default: outputs console summary, JSON report, and an interactive offline
  HTML review page (saved outside TargetDir in %TEMP% so OneDrive folders stay clean).
"""

from __future__ import annotations

import argparse
import base64
import csv
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import imagehash
import numpy as np
from PIL import Image, ImageOps

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_ENABLED = True
except Exception:
    HEIF_ENABLED = False


STANDARD_EXTS = {"jpg", "jpeg", "png", "webp", "tif", "tiff", "heic", "heif", "hif"}
RAW_EXTS = {"cr2", "cr3", "arw", "nef", "nrw", "raf", "dng", "orf", "rw2"}
ALL_EXTS = STANDARD_EXTS | RAW_EXTS

FILENAME_TS_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})(?:$|[_-])")
EXIF_TS_RE = re.compile(r"^(\d{4}):(\d{2}):(\d{2})\s+(\d{2}):(\d{2}):(\d{2})")
YEAR_RE = re.compile(r"^\d{4}$")
MONTH_RE = re.compile(r"^(0[1-9]|1[0-2])$")
BURST_DIR_RE = re.compile(r"^(\d{8}_\d{6}(-\d+)?|unknown_\d{3,})$", re.IGNORECASE)


@dataclass
class PhotoItem:
    path: Path
    rel_path: str
    scope_dir: Path
    scope_label: str
    ext: str
    capture_time: Optional[datetime] = None
    time_source: str = ""
    dhash: Optional[imagehash.ImageHash] = None
    phash: Optional[imagehash.ImageHash] = None
    sharpness: float = 0.0
    width: int = 0
    height: int = 0
    file_size: int = 0
    thumb_b64: str = ""
    in_unknown_folder: bool = False
    error: str = ""


@dataclass
class BurstGroup:
    group_id: str
    scope_dir: Path
    scope_label: str
    kind: str  # "burst" or "unknown_similar"
    items: List[PhotoItem] = field(default_factory=list)
    distances: List[float] = field(default_factory=list)


def is_under_root(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def resolve_scope_dir(file_path: Path, root_dir: Path, unknown_folder: str) -> Tuple[Path, bool]:
    """
    Resolve the owner folder scope for a photo:
    - <Scope>/_unknown_date/<file> -> (<Scope>, in_unknown=True)
    - <Scope>/YYYY/MM/<file>       -> (<Scope>, in_unknown=False)
    - <AnyFolder>/<file>           -> (<AnyFolder>, in_unknown=False)
    Never climbs above root_dir.
    """
    parent = file_path.parent
    if parent == root_dir:
        return root_dir, False

    leaf = parent.name
    grand = parent.parent

    if leaf.lower() == unknown_folder.lower() and is_under_root(grand, root_dir):
        return grand, True

    if MONTH_RE.match(leaf) and YEAR_RE.match(grand.name):
        great_grand = grand.parent
        if is_under_root(great_grand, root_dir):
            return great_grand, False

    return parent, False


def parse_timestamp_from_filename(name: str) -> Optional[datetime]:
    m = FILENAME_TS_RE.match(name)
    if not m:
        return None
    try:
        dt = datetime(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            int(m.group(6)),
        )
        if 1990 <= dt.year <= datetime.now().year + 1:
            return dt
    except ValueError:
        return None
    return None


def parse_exif_date(raw: str) -> Optional[datetime]:
    if not raw:
        return None
    m = EXIF_TS_RE.match(str(raw).strip())
    if not m:
        return None
    yr = int(m.group(1))
    if yr < 1990 or yr > datetime.now().year + 1:
        return None
    try:
        return datetime(
            yr,
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            int(m.group(6)),
        )
    except ValueError:
        return None


def read_exif_timestamps_batch(paths: List[Path], exiftool_bin: Optional[str]) -> Dict[str, Tuple[datetime, str]]:
    """Batch-read capture timestamps via exiftool for files without YYYYMMDD_HHMMSS_ prefix."""
    results: Dict[str, Tuple[datetime, str]] = {}
    if not paths or not exiftool_bin:
        return results

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", delete=False) as tf:
        argfile = tf.name
        for p in paths:
            tf.write(str(p) + "\n")

    try:
        cmd = [
            exiftool_bin,
            "-j",
            "-s",
            "-charset",
            "filename=UTF8",
            "-DateTimeOriginal",
            "-CreateDate",
            "-DateCreated",
            "-@",
            argfile,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.stdout.strip():
            data = json.loads(proc.stdout)
            for rec in data:
                src = rec.get("SourceFile", "")
                if not src:
                    continue
                norm = os.path.normcase(os.path.abspath(src.replace("/", os.sep)))
                for tag in ("DateTimeOriginal", "CreateDate", "DateCreated"):
                    val = rec.get(tag)
                    dt = parse_exif_date(val) if val else None
                    if dt:
                        results[norm] = (dt, tag)
                        break
    except Exception as exc:
        print(f"[WARN] exiftool batch timestamp read failed: {exc}", file=sys.stderr)
    finally:
        try:
            os.remove(argfile)
        except OSError:
            pass

    return results


def open_image_any(path: Path, ext: str, exiftool_bin: Optional[str], draft_max: int = 1024) -> Image.Image:
    """Open standard images with Pillow (using fast JPEG draft decode), or extract preview JPEG for RAW."""
    if ext in RAW_EXTS:
        if not exiftool_bin:
            raise RuntimeError("exiftool required to extract preview from RAW files")
        for tag in ("-PreviewImage", "-JpgFromRaw", "-ThumbnailImage"):
            proc = subprocess.run(
                [exiftool_bin, "-b", tag, str(path)],
                capture_output=True,
            )
            if proc.returncode == 0 and len(proc.stdout) > 512:
                img = Image.open(io.BytesIO(proc.stdout))
                if img.format == "JPEG" and draft_max > 0:
                    img.draft("RGB", (draft_max, draft_max))
                img.load()
                return ImageOps.exif_transpose(img)
        raise RuntimeError("No embedded JPEG preview found in RAW file")

    with Image.open(path) as img:
        if img.format == "JPEG" and draft_max > 0:
            img.draft("RGB", (draft_max, draft_max))
        img = ImageOps.exif_transpose(img)
        img.load()
        return img.copy()


def compute_sharpness(img: Image.Image) -> float:
    """Pure-math Laplacian variance on a standardized grayscale image (higher = sharper)."""
    gray = img.convert("L")
    max_edge = 1024
    if max(gray.size) > max_edge:
        gray.thumbnail((max_edge, max_edge), Image.Resampling.BILINEAR)
    arr = np.asarray(gray, dtype=np.float32)
    if arr.shape[0] < 3 or arr.shape[1] < 3:
        return 0.0
    lap = (
        -4.0 * arr[1:-1, 1:-1]
        + arr[:-2, 1:-1]
        + arr[2:, 1:-1]
        + arr[1:-1, :-2]
        + arr[1:-1, 2:]
    )
    return float(lap.var())


def make_thumbnail_b64(img: Image.Image, max_size: int = 320) -> str:
    thumb = img.convert("RGB")
    thumb.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    thumb.save(buf, format="JPEG", quality=78, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def hash_distance(a: PhotoItem, b: PhotoItem) -> float:
    """Combined perceptual hash distance (average of dHash and pHash, 0..64)."""
    if a.dhash is None or b.dhash is None or a.phash is None or b.phash is None:
        return 999.0
    d_dist = a.dhash - b.dhash
    p_dist = a.phash - b.phash
    return (d_dist + p_dist) / 2.0


def detect_burst_groups_for_scope(
    scope_dir: Path,
    scope_label: str,
    items: List[PhotoItem],
    max_gap_seconds: float,
    max_hash_dist: float,
) -> List[BurstGroup]:
    """Group consecutive photos close in capture time AND visually similar within a single folder scope."""
    dated = [it for it in items if it.capture_time is not None and it.dhash is not None]
    dated.sort(key=lambda x: (x.capture_time, x.rel_path.lower()))

    groups: List[BurstGroup] = []
    if len(dated) < 2:
        return groups

    current: List[PhotoItem] = [dated[0]]
    current_dists: List[float] = [0.0]

    for item in dated[1:]:
        prev = current[-1]
        anchor = current[0]
        gap = abs((item.capture_time - prev.capture_time).total_seconds())

        time_ok = (max_gap_seconds <= 0) or (gap <= max_gap_seconds)
        if time_ok:
            d_prev = hash_distance(prev, item)
            d_anchor = hash_distance(anchor, item)
            best_d = min(d_prev, d_anchor)
            if best_d <= max_hash_dist:
                current.append(item)
                current_dists.append(round(best_d, 2))
                continue

        if len(current) >= 2:
            groups.append(
                BurstGroup(
                    group_id="",
                    scope_dir=scope_dir,
                    scope_label=scope_label,
                    kind="burst",
                    items=current,
                    distances=current_dists,
                )
            )
        current = [item]
        current_dists = [0.0]

    if len(current) >= 2:
        groups.append(
            BurstGroup(
                group_id="",
                scope_dir=scope_dir,
                scope_label=scope_label,
                kind="burst",
                items=current,
                distances=current_dists,
            )
        )

    used_ids: Dict[str, int] = {}
    for g in groups:
        if g.items and g.items[0].capture_time is not None:
            base_id = g.items[0].capture_time.strftime("%Y%m%d_%H%M%S")
        else:
            base_id = "burst"
        count = used_ids.get(base_id, 0)
        used_ids[base_id] = count + 1
        g.group_id = base_id if count == 0 else f"{base_id}-{count}"
    return groups


def detect_unknown_similar_for_scope(
    scope_dir: Path,
    scope_label: str,
    items: List[PhotoItem],
    strict_hash_dist: float,
) -> List[BurstGroup]:
    """Find near-duplicate undated photos within a single folder scope using strict hash."""
    undated = [it for it in items if it.capture_time is None and it.dhash is not None]
    if len(undated) < 2:
        return []

    visited = [False] * len(undated)
    groups: List[BurstGroup] = []

    for i in range(len(undated)):
        if visited[i]:
            continue
        cluster = [undated[i]]
        dists = [0.0]
        visited[i] = True
        for j in range(i + 1, len(undated)):
            if visited[j]:
                continue
            d = hash_distance(undated[i], undated[j])
            if d <= strict_hash_dist:
                visited[j] = True
                cluster.append(undated[j])
                dists.append(round(d, 2))
        if len(cluster) >= 2:
            groups.append(
                BurstGroup(
                    group_id=f"unknown_{len(groups) + 1:03d}",
                    scope_dir=scope_dir,
                    scope_label=scope_label,
                    kind="unknown_similar",
                    items=cluster,
                    distances=dists,
                )
            )
    return groups


def render_html_report(
    target_dir: Path,
    groups: List[BurstGroup],
    total_scanned: int,
    scope_count: int,
    max_gap_seconds: float,
    max_hash_dist: float,
    out_path: Path,
) -> None:
    cards_html = []
    for g in groups:
        best_idx = max(range(len(g.items)), key=lambda i: g.items[i].sharpness)
        if g.items[0].capture_time and g.items[-1].capture_time:
            t0 = g.items[0].capture_time.strftime("%Y-%m-%d %H:%M:%S")
            t1 = g.items[-1].capture_time.strftime("%H:%M:%S")
            span = (g.items[-1].capture_time - g.items[0].capture_time).total_seconds()
            time_range = f"{t0} &rarr; {t1} ({span:.0f}s)"
        else:
            time_range = "No capture timestamp (strict hash match)"

        photo_divs = []
        for i, item in enumerate(g.items):
            is_best = i == best_idx
            badge = '<span class="badge best">SHARPEST</span>' if is_best else ""
            esc_path = html.escape(str(item.path))
            esc_rel = html.escape(item.rel_path)
            ts_str = item.capture_time.strftime("%H:%M:%S") if item.capture_time else "N/A"
            size_mb = item.file_size / (1024 * 1024)
            dist_str = "anchor" if i == 0 else f"dist {g.distances[i]:.1f}"
            img_tag = (
                f'<img src="data:image/jpeg;base64,{item.thumb_b64}" loading="lazy" alt="{esc_rel}">'
                if item.thumb_b64
                else '<div class="no-thumb">No preview</div>'
            )
            photo_divs.append(
                f"""
                <label class="photo-card {'is-best' if is_best else ''}" data-path="{esc_path}">
                  <div class="img-wrap">{img_tag}{badge}</div>
                  <div class="meta">
                    <div class="check-row">
                      <input type="checkbox" class="del-cb" value="{esc_path}" onchange="updateSelection()">
                      <span class="fname" title="{esc_rel}">{esc_rel}</span>
                    </div>
                    <div class="sub">
                      <span>Time: {ts_str}</span>
                      <span>Sharp: <b>{item.sharpness:.0f}</b></span>
                      <span>{dist_str}</span>
                      <span>{item.width}x{item.height} ({size_mb:.1f} MB)</span>
                    </div>
                  </div>
                </label>
                """
            )

        cards_html.append(
            f"""
            <section class="group">
              <div class="group-hdr">
                <div>
                  <span class="scope-pill">{html.escape(g.scope_label)}</span>
                  <strong>{html.escape(g.group_id)}</strong>
                  <span class="pill">{len(g.items)} photos</span>
                  <span class="time-range">{time_range}</span>
                </div>
                <button type="button" class="btn-sm" onclick="selectNonBest(this)">Tick all except sharpest</button>
              </div>
              <div class="grid">
                {''.join(photo_divs)}
              </div>
            </section>
            """
        )

    body_content = "".join(cards_html) if cards_html else '<p class="empty">No burst or near-similar photo groups detected.</p>'

    html_doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Burst &amp; Similar Photo Review - {html.escape(target_dir.name)}</title>
<style>
  body {{ font-family: Segoe UI, system-ui, sans-serif; margin: 0; background: #111418; color: #e6edf3; }}
  header {{ position: sticky; top: 0; z-index: 10; background: #161b22; border-bottom: 1px solid #30363d; padding: 12px 20px; display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; }}
  h1 {{ font-size: 16px; margin: 0; }}
  .stats {{ font-size: 13px; color: #8b949e; }}
  .toolbar {{ display: flex; gap: 8px; align-items: center; }}
  button {{ background: #238636; color: #fff; border: 0; border-radius: 6px; padding: 7px 12px; font-size: 13px; cursor: pointer; }}
  button:hover {{ background: #2ea043; }}
  button.secondary {{ background: #30363d; }}
  button.secondary:hover {{ background: #484f58; }}
  button.btn-sm {{ padding: 4px 9px; font-size: 12px; background: #30363d; }}
  main {{ padding: 16px 20px 60px; max-width: 1600px; margin: 0 auto; }}
  .group {{ background: #161b22; border: 1px solid #30363d; border-radius: 8px; margin-bottom: 18px; padding: 12px; }}
  .group-hdr {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; gap: 8px; flex-wrap: wrap; }}
  .scope-pill {{ background: #8957e533; color: #d2a8ff; padding: 2px 8px; border-radius: 4px; font-size: 12px; font-family: Consolas, monospace; margin-right: 6px; }}
  .pill {{ background: #1f6feb33; color: #58a6ff; padding: 2px 8px; border-radius: 12px; font-size: 12px; margin-left: 6px; }}
  .time-range {{ color: #8b949e; font-size: 12px; margin-left: 8px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 12px; }}
  .photo-card {{ display: flex; flex-direction: column; background: #0d1117; border: 2px solid #30363d; border-radius: 6px; overflow: hidden; cursor: pointer; }}
  .photo-card.is-best {{ border-color: #238636; }}
  .photo-card.selected {{ border-color: #f85149; opacity: 0.72; }}
  .img-wrap {{ position: relative; background: #000; height: 220px; display: flex; align-items: center; justify-content: center; }}
  .img-wrap img {{ max-width: 100%; max-height: 100%; object-fit: contain; }}
  .badge {{ position: absolute; top: 6px; right: 6px; font-size: 11px; font-weight: 700; padding: 2px 6px; border-radius: 4px; }}
  .badge.best {{ background: #238636; color: #fff; }}
  .meta {{ padding: 8px; font-size: 12px; }}
  .check-row {{ display: flex; align-items: center; gap: 6px; margin-bottom: 4px; }}
  .fname {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 600; }}
  .sub {{ display: flex; flex-wrap: wrap; gap: 8px; color: #8b949e; font-size: 11px; }}
  .empty {{ color: #8b949e; text-align: center; padding: 40px; }}
  #output-modal {{ display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.7); z-index: 20; align-items: center; justify-content: center; }}
  #output-box {{ background: #161b22; border: 1px solid #30363d; border-radius: 8px; width: min(820px, 92vw); padding: 16px; }}
  textarea {{ width: 100%; height: 260px; background: #0d1117; color: #e6edf3; border: 1px solid #30363d; border-radius: 6px; padding: 8px; font-family: Consolas, monospace; font-size: 12px; box-sizing: border-box; }}
</style>
</head>
<body>
<header>
  <div>
    <h1>Burst &amp; Similar Photo Review: {html.escape(str(target_dir))}</h1>
    <div class="stats">Scanned: {total_scanned} photos across {scope_count} folder scope(s) &middot; Groups: {len(groups)} &middot; Max gap: {max_gap_seconds}s &middot; Max hash dist: {max_hash_dist} &middot; Tick photos you want to remove (green border = sharpest suggestion)</div>
  </div>
  <div class="toolbar">
    <span id="sel-count" class="stats">0 selected</span>
    <button type="button" class="secondary" onclick="clearAll()">Clear all</button>
    <button type="button" onclick="showExport()">Export selected list</button>
  </div>
</header>
<main>
  {body_content}
</main>
<div id="output-modal" onclick="if(event.target===this)this.style.display='none'">
  <div id="output-box">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
      <strong>Selected files to remove (copy &amp; send to agent or run in PowerShell)</strong>
      <button type="button" class="secondary" onclick="document.getElementById('output-modal').style.display='none'">Close</button>
    </div>
    <textarea id="export-text" readonly></textarea>
    <div style="margin-top:8px;display:flex;gap:8px;">
      <button type="button" onclick="copyText()">Copy to clipboard</button>
    </div>
  </div>
</div>
<script>
function updateSelection() {{
  const cbs = document.querySelectorAll('.del-cb');
  let count = 0;
  cbs.forEach(cb => {{
    const card = cb.closest('.photo-card');
    if (cb.checked) {{ card.classList.add('selected'); count++; }}
    else {{ card.classList.remove('selected'); }}
  }});
  document.getElementById('sel-count').textContent = count + ' selected';
}}
function selectNonBest(btn) {{
  const grp = btn.closest('.group');
  grp.querySelectorAll('.photo-card').forEach(card => {{
    const cb = card.querySelector('.del-cb');
    cb.checked = !card.classList.contains('is-best');
  }});
  updateSelection();
}}
function clearAll() {{
  document.querySelectorAll('.del-cb').forEach(cb => cb.checked = false);
  updateSelection();
}}
function showExport() {{
  const paths = Array.from(document.querySelectorAll('.del-cb:checked')).map(cb => cb.value);
  if (!paths.length) {{ alert('No photos selected.'); return; }}
  const lines = [
    '# Selected ' + paths.length + ' photos to remove:',
    ...paths.map(p => 'Remove-Item -LiteralPath "' + p.replace(/"/g, '`"') + '"')
  ];
  document.getElementById('export-text').value = lines.join('\\n');
  document.getElementById('output-modal').style.display = 'flex';
}}
function copyText() {{
  const ta = document.getElementById('export-text');
  ta.select();
  navigator.clipboard.writeText(ta.value);
}}
</script>
</body>
</html>
"""
    out_path.write_text(html_doc, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Detect burst / near-similar photos offline per folder scope using timestamp + perceptual hash + sharpness."
    )
    parser.add_argument("target_dir", help="Local photo folder to scan (treats root and each subfolder independently).")
    parser.add_argument("--max-gap-seconds", type=float, default=10.0, help="Max seconds between consecutive burst shots (default: 10; 0 = ignore time).")
    parser.add_argument("--max-hash-dist", type=float, default=10.0, help="Max avg (dHash+pHash) distance 0..64 for burst match (default: 10; lower = stricter).")
    parser.add_argument("--unknown-hash-dist", type=float, default=6.0, help="Strict hash distance for undated photos in unknown folder (default: 6).")
    parser.add_argument("--unknown-folder", default="_unknown_date", help="Name of unknown-date folder (default: _unknown_date).")
    parser.add_argument("--skip-unknown", action="store_true", help="Do not scan undated photos in unknown folder.")
    parser.add_argument("--no-recurse", action="store_true", help="Scan only top-level directory (plus its YYYY/MM and _unknown_date).")
    parser.add_argument("--html-out", default="", help="Path for offline HTML review report (default: in %%TEMP%%).")
    parser.add_argument("--json-out", default="", help="Path for JSON report (default: in %%TEMP%%).")
    parser.add_argument("--group-in-place", action="store_true", help="Move detected groups inline alongside the photos (e.g., <Scope>/YYYY/MM/<YYYYMMDD_HHMMSS>/; requires --execute).")
    parser.add_argument("--best-suffix", default="_best", help="Suffix appended to the sharpest photo stem in each group when --group-in-place --execute is used (default: _best; empty to disable).")
    parser.add_argument("--execute", action="store_true", help="Apply --group-in-place moves (without this flag, strictly read-only).")

    args = parser.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    target_dir = Path(args.target_dir).resolve()
    if not target_dir.is_dir():
        print(f"ERROR: Target directory does not exist: {target_dir}", file=sys.stderr)
        return 1

    exiftool_bin = shutil.which("exiftool")

    # 1. Discover image files and resolve their owner folder scope
    photo_items: List[PhotoItem] = []
    need_exif_paths: List[Path] = []

    candidates: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(target_dir):
        dirnames[:] = [
            d for d in dirnames
            if d.lower() != "_burst_review" and not BURST_DIR_RE.match(d)
        ]
        cur = Path(dirpath)
        for fn in filenames:
            candidates.append(cur / fn)
        if args.no_recurse and cur == target_dir:
            # In no-recurse mode, still descend into root's own YYYY/MM and _unknown_date
            dirnames[:] = [
                d for d in dirnames
                if YEAR_RE.match(d) or d.lower() == args.unknown_folder.lower()
            ]
        elif args.no_recurse and cur.parent == target_dir and YEAR_RE.match(cur.name):
            dirnames[:] = [d for d in dirnames if MONTH_RE.match(d)]
        elif args.no_recurse:
            dirnames[:] = []

    for p in sorted(candidates):
        ext = p.suffix.lstrip(".").lower()
        if ext not in ALL_EXTS:
            continue
        scope_dir, in_unknown = resolve_scope_dir(p, target_dir, args.unknown_folder)
        if in_unknown and args.skip_unknown:
            continue
        rel = str(p.relative_to(target_dir))
        scope_label = "(root)" if scope_dir == target_dir else str(scope_dir.relative_to(target_dir))

        item = PhotoItem(
            path=p,
            rel_path=rel,
            scope_dir=scope_dir,
            scope_label=scope_label,
            ext=ext,
            file_size=p.stat().st_size,
            in_unknown_folder=in_unknown,
        )

        # Fast path: parse timestamp from YYYYMMDD_HHMMSS_ filename prefix (already formatted!)
        fn_dt = parse_timestamp_from_filename(p.name)
        if fn_dt is not None:
            item.capture_time = fn_dt
            item.time_source = "filename"
        elif not in_unknown:
            need_exif_paths.append(p)

        photo_items.append(item)

    if not photo_items:
        print(f"No matching image files found in: {target_dir}")
        return 0

    # 2. Fallback EXIF read only for files without YYYYMMDD_HHMMSS_ prefix
    print(f"[1/4] Discovered {len(photo_items)} photos ({len(need_exif_paths)} need EXIF timestamp lookup)...", flush=True)
    if need_exif_paths:
        exif_map = read_exif_timestamps_batch(need_exif_paths, exiftool_bin)
        matched = 0
        for item in photo_items:
            if item.capture_time is None and not item.in_unknown_folder:
                norm = os.path.normcase(os.path.abspath(str(item.path)))
                if norm in exif_map:
                    item.capture_time, item.time_source = exif_map[norm]
                    matched += 1
        print(f"      Matched {matched}/{len(need_exif_paths)} EXIF timestamps.", flush=True)

    # 3. Compute perceptual hashes + sharpness in parallel (pure math, offline, 0 tokens)
    print(f"[2/4] Hashing & scoring sharpness for {len(photo_items)} photos...", flush=True)
    errors = 0
    done_count = 0
    total_count = len(photo_items)
    step = max(250, total_count // 10)

    def _process_one(it: PhotoItem) -> Tuple[PhotoItem, str]:
        try:
            # Read true image dimensions before draft decode shrinks them
            if it.ext in RAW_EXTS:
                img = open_image_any(it.path, it.ext, exiftool_bin, draft_max=1024)
                it.width, it.height = img.size
            else:
                with Image.open(it.path) as raw_img:
                    it.width, it.height = raw_img.size
                    if raw_img.format == "JPEG":
                        raw_img.draft("RGB", (1024, 1024))
                    img = ImageOps.exif_transpose(raw_img)
                    img.load()
                    img = img.copy()
            it.dhash = imagehash.dhash(img)
            it.phash = imagehash.phash(img)
            it.sharpness = compute_sharpness(img)
            img.close()
            return it, ""
        except Exception as exc:
            return it, str(exc)

    workers = min(8, max(2, (os.cpu_count() or 4)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = [ex.submit(_process_one, it) for it in photo_items]
        for fut in as_completed(futures):
            it, err = fut.result()
            done_count += 1
            if err:
                it.error = err
                errors += 1
            if done_count % step == 0 or done_count == total_count:
                print(f"      Progress: {done_count}/{total_count} (errors: {errors})", flush=True)

    # 4. Run burst & near-duplicate detection independently per folder scope
    print("[3/4] Grouping consecutive burst & near-duplicate photos per folder...", flush=True)
    by_scope: Dict[Path, List[PhotoItem]] = defaultdict(list)
    for item in photo_items:
        by_scope[item.scope_dir].append(item)

    burst_groups: List[BurstGroup] = []
    unknown_groups: List[BurstGroup] = []

    for scope_dir in sorted(by_scope.keys(), key=lambda d: str(d).lower()):
        scope_items = by_scope[scope_dir]
        scope_label = scope_items[0].scope_label
        burst_groups.extend(
            detect_burst_groups_for_scope(
                scope_dir, scope_label, scope_items, args.max_gap_seconds, args.max_hash_dist
            )
        )
        if not args.skip_unknown:
            unknown_groups.extend(
                detect_unknown_similar_for_scope(
                    scope_dir, scope_label, scope_items, args.unknown_hash_dist
                )
            )

    all_groups = burst_groups + unknown_groups

    # Generate thumbnails ONLY for photos in detected groups (fast 320px draft decode)
    grouped_items = [it for g in all_groups for it in g.items]
    print(f"[4/4] Generating thumbnails for {len(grouped_items)} grouped photos across {len(all_groups)} groups...", flush=True)
    for item in grouped_items:
        try:
            img = open_image_any(item.path, item.ext, exiftool_bin, draft_max=320)
            item.thumb_b64 = make_thumbnail_b64(img)
            img.close()
        except Exception:
            item.thumb_b64 = ""

    # 5. Write JSON & HTML reports OUTSIDE target_dir (in %TEMP% by default)
    ts_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    temp_dir = Path(tempfile.gettempdir())
    json_out = Path(args.json_out) if args.json_out else temp_dir / f"burst-report-{ts_stamp}.json"
    html_out = Path(args.html_out) if args.html_out else temp_dir / f"burst-review-{ts_stamp}.html"

    report_payload = {
        "target_dir": str(target_dir),
        "scope_count": len(by_scope),
        "scanned_photos": len(photo_items),
        "decode_errors": errors,
        "max_gap_seconds": args.max_gap_seconds,
        "max_hash_dist": args.max_hash_dist,
        "burst_group_count": len(burst_groups),
        "unknown_similar_group_count": len(unknown_groups),
        "groups": [],
    }

    for g in all_groups:
        best_idx = max(range(len(g.items)), key=lambda i: g.items[i].sharpness)
        report_payload["groups"].append(
            {
                "scope": g.scope_label,
                "group_id": g.group_id,
                "kind": g.kind,
                "count": len(g.items),
                "suggested_sharpest": g.items[best_idx].rel_path,
                "photos": [
                    {
                        "rel_path": it.rel_path,
                        "full_path": str(it.path),
                        "capture_time": it.capture_time.isoformat(sep=" ") if it.capture_time else None,
                        "time_source": it.time_source,
                        "hash_distance": g.distances[i],
                        "sharpness": round(it.sharpness, 2),
                        "is_sharpest": i == best_idx,
                        "resolution": f"{it.width}x{it.height}",
                        "file_size": it.file_size,
                    }
                    for i, it in enumerate(g.items)
                ],
            }
        )

    json_out.write_text(json.dumps(report_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    render_html_report(
        target_dir, all_groups, len(photo_items), len(by_scope), args.max_gap_seconds, args.max_hash_dist, html_out
    )

    # 6. Console summary
    total_grouped_photos = sum(len(g.items) for g in all_groups)
    print("")
    print("============================================================")
    print("  BURST & SIMILAR PHOTO DETECTION (OFFLINE / 0 TOKENS)")
    print("============================================================")
    print(f"Target folder        : {target_dir}")
    print(f"Folder scopes        : {len(by_scope)} (each checked independently)")
    print(f"Total photos scanned : {len(photo_items)} (errors: {errors})")
    print(f"Burst groups found   : {len(burst_groups)}")
    print(f"Unknown near-dups    : {len(unknown_groups)}")
    print(f"Photos in groups     : {total_grouped_photos}")
    print(f"HTML review report   : {html_out}")
    print(f"JSON report          : {json_out}")

    if all_groups:
        print("")
        print("--- Detected Groups (up to 15) ---")
        for g in all_groups[:15]:
            best_idx = max(range(len(g.items)), key=lambda i: g.items[i].sharpness)
            print(f"  [{g.scope_label}] [{g.group_id}] ({len(g.items)} photos) - sharpest: {g.items[best_idx].rel_path}")
            for i, it in enumerate(g.items):
                mark = "*" if i == best_idx else " "
                t_str = it.capture_time.strftime("%Y-%m-%d %H:%M:%S") if it.capture_time else "no-date"
                print(f"    {mark} {it.rel_path}  (time={t_str}, sharp={it.sharpness:.0f}, dist={g.distances[i]:.1f})")

    # 7. Optional in-place grouping into <Scope>/_burst_review/burst_XXX (ONLY with --group-in-place AND --execute)
    if args.group_in_place:
        if not args.execute:
            print("")
            print("[DRY RUN] --group-in-place requested without --execute. No files were moved.")
        elif all_groups:
            undo_csv = temp_dir / f"burst-group-undo-{ts_stamp}.csv"
            moved = 0
            with undo_csv.open("w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["Scope", "GroupId", "IsSharpest", "SourcePath", "TargetPath"])
                for g in all_groups:
                    best_idx = max(range(len(g.items)), key=lambda i: g.items[i].sharpness)
                    # Place group folder inline alongside its photos (same level as the earliest photo in the group)
                    grp_parent = g.items[0].path.parent
                    grp_dir = grp_parent / g.group_id
                    if grp_dir.exists():
                        c = 1
                        while (grp_parent / f"{g.group_id}-{c}").exists():
                            c += 1
                        grp_dir = grp_parent / f"{g.group_id}-{c}"
                    grp_dir.mkdir(parents=True, exist_ok=True)
                    for i, it in enumerate(g.items):
                        is_best = i == best_idx
                        stem = it.path.stem
                        if is_best and args.best_suffix and not stem.endswith(args.best_suffix):
                            stem = stem + args.best_suffix
                        dest = grp_dir / f"{stem}{it.path.suffix}"
                        suffix = 0
                        while dest.exists():
                            suffix += 1
                            dest = grp_dir / f"{stem}-{suffix}{it.path.suffix}"
                        shutil.move(str(it.path), str(dest))
                        writer.writerow([g.scope_label, g.group_id, "YES" if is_best else "NO", str(it.path), str(dest)])
                        moved += 1
            print("")
            print(f"Moved {moved} grouped photos in-place into inline burst folders alongside their photos.")
            print(f"Undo log saved to: {undo_csv}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
