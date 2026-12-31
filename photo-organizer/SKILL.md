---
name: photo-organizer
description: >-
  Organize, rename, and detect burst/similar photos in local folders in-place
  using ExifTool and offline perceptual hashing (0 LLM tokens). Use this skill
  when the user asks to rename photos by capture timestamp (YYYYMMDD_HHMMSS_orig.ext),
  group photos into Year/Month folders (e.g., 2026/01, 2026/02), separate files
  missing EXIF capture dates into an unknown folder, detect consecutive burst or
  near-similar shots (even if files are already renamed/organized), run a dry-run
  preview before batch organizing a local copy synced from OneDrive/cloud, or add
  support for additional camera brands.
---

# Photo Organizer (ExifTool + Offline Burst Detection, Local In-Place)

Organize a local working copy of photos using `exiftool` and detect consecutive
burst / near-similar shots offline (`uv` + `imagehash` + Laplacian sharpness,
zero LLM tokens), with mandatory dry-run verification before moving/renaming
files in-place.

## Core Rules

1. **Always dry-run first.** Never run `-Execute` on the first pass. Always show
   the dry-run summary and sample rename mappings to the user and wait for
   confirmation before applying changes.
2. **In-place only (no extra copies).** Modify files directly inside the user's
   working directory (`Move-Item` on the same volume preserves exact file bytes
   and `QuickXorHash`, enabling fast server-side moves with `rclone sync --track-renames`
   back to OneDrive).
3. **Strict EXIF capture timestamps.** Only classify files using valid capture
   metadata tags (never fall back to `FileModifyDate`). Files missing EXIF
   capture dates (e.g., downloaded from social/messaging platforms) or having
   bogus dates (`0000:00:00`) go into `_unknown_date\`.
4. **Per-folder recursive layout (treat every folder equally):**
   - Root and every subfolder are processed as **independent scopes** repeating the exact same workflow (subfolders are NOT flattened into root unless the user explicitly passes `-Flatten`).
   - Inside each folder `<Scope>`:
     - Classified files use **clean naming (Option A — never modifies file bytes / preserves OneDrive `QuickXorHash`):**
       - Auto-generated timestamp originals (`IMG_20181219_221237`, `P_20181122_160952`, `VID_...`, `beauty_...`, `PANO_...`, `CN_YYYY-MM-DD-HH-MM-SS`, etc.) → `<Scope>\YYYY\MM\YYYYMMDD_HHMMSS.<ext>` (drops the redundant original timestamp; collisions auto-suffix `-1`, `-2`).
       - Human-named files or short camera sequences (`Ông ngoại bánh chưng.mp4`, `_MG_1393.jpg`, `DSC_0123.jpg`, etc.) → `<Scope>\YYYY\MM\YYYYMMDD_HHMMSS_<cleanOriginal>.<ext>` (leading `_` trimmed to avoid `__`).
       - Original names are always recorded in the undo/audit CSV log in `%TEMP%`.
     - Unknown-date files: `<Scope>\_unknown_date\<originalName>.<ext>`.
   - **Anti-nesting & idempotency:** Existing `<Scope>\YYYY\MM` and `<Scope>\_unknown_date` folders automatically map back to `<Scope>` (never creating `YYYY\MM\YYYY\MM`), and files already starting with `YYYYMMDD_HHMMSS` are never double-prefixed.
   - Collisions: auto-suffixed with `-1`, `-2`, ... (never overwrites).
   - OneDrive-safe filenames (no `* : < > ? / \ |`, no trailing spaces/dots).
5. **Always check burst / similar photos per folder — even if already named correctly.**
   If `organize-photos.ps1` reports that all or some files are already named
   `YYYYMMDD_HHMMSS_*` and in `YYYY\MM\` (`AlreadyOrganized`), STILL run Step 5
   ([detect-bursts.py](./scripts/detect-bursts.py)) across `<TargetDir>`. It
   runs independently per folder scope so unrelated subfolders are never mixed.
6. **Never auto-delete similar/burst photos.** Only report them (with sharpness
   suggestions and an offline HTML visual review page) and wait for explicit
   user choice on which frames to delete or keep.
7. **Keep reports & audit logs outside `<TargetDir>`.** Never write CSV plans,
   JSON reports, or HTML review files inside `<TargetDir>` so the folder stays
   clean for `rclone sync`.

## Workflow

### Step 1: Confirm Target Folder & Options

Verify the local working copy path with the user. Both photos and videos
(`.mp4`, `.mov`, `.m4v`, `.3gp`, `.avi`, `.mkv`, `.mts`, `.m2ts`, `.wmv`) are
processed by default (QuickTime UTC timestamps are converted to local time via
`-api QuickTimeUTC=1`). Pass `-PhotosOnly` only if the user asks to skip videos.

### Step 2: Run Dry-Run Preview (Rename & Group)

Run [organize-photos.ps1](./scripts/organize-photos.ps1) without `-Execute`:

```powershell
powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\skills\photo-organizer\scripts\organize-photos.ps1" -TargetDir "<TARGET_DIR>"
```

> **Windows Sandbox Note:** `exiftool.exe` is a packed Perl executable and may
> fail inside the Windows sandbox with `{Illegal System DLL Relocation}`. If
> that error occurs, re-run the same command with `BypassSandbox: true`.

Optional flags:
- `-PhotosOnly`: skip video files and process photos only (by default, both photos and videos are processed with `-api QuickTimeUTC=1` local-time conversion).
- `-Extensions jpg,cr3`: restrict to specific extensions.
- `-NoRecurse`: process only `<TargetDir>` without descending into user subfolders.
- `-Flatten`: explicitly merge all subfolders into `<TargetDir>\YYYY\MM` (off by default; default treats every subfolder independently).
- `-UnknownFolder "ChuaXacDinh"`: customize the unknown-date folder name (default: `_unknown_date`).
- `-PlanCsvPath "$env:TEMP\photo-plan.csv"`: export full dry-run mapping to CSV outside `<TargetDir>`.

### Step 3: Present Dry-Run Verification to User

Summarize clearly before asking to proceed:
- Counts: classified (`YYYY\MM`), unknown-date (`_unknown_date`), already organized, collisions.
- Detected cameras (`Make / Model`) and whether any camera is `[unlisted camera]` (offer to inspect its EXIF tags and add a profile if needed).
- Target folder breakdown (`2026\01`, `2026\02`, `_unknown_date`, ...).
- Representative sample rename/move lines.

*(If `0` files need moving because all files are already properly named and grouped, inform the user and proceed directly to Step 5 to check for burst / similar photos!)*

### Step 4: Execute In-Place Rename & Group (After User Approval)

Once the user confirms the dry-run output is correct, re-run with `-Execute`
(add `-RemoveEmptyDirs` if the user wants empty source subfolders removed):

```powershell
powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\skills\photo-organizer\scripts\organize-photos.ps1" -TargetDir "<TARGET_DIR>" -Execute
```

Report total files moved, any errors, and the automatic undo CSV log path in `%TEMP%`.

### Step 5: Detect Consecutive Burst & Near-Similar Photos (Offline / 0 Tokens)

Run [detect-bursts.py](./scripts/detect-bursts.py) via `uv run` (read-only by default — modifies no files). This step **must run even when photos were already named `YYYYMMDD_HHMMSS_*` and organized**; the script parses timestamps directly from the `YYYYMMDD_HHMMSS_` prefix (with `exiftool` fallback for unformatted files) and compares perceptual hashes (`dHash` + `pHash`) + sharpness (`Laplacian variance`).

```powershell
uv run "$env:USERPROFILE\.gemini\config\skills\photo-organizer\scripts\detect-bursts.py" "<TARGET_DIR>"
```

> **Note:** On the first run, `uv` downloads `pillow`, `imagehash`, `numpy`, and `pillow-heif` into its local cache (requires network if not yet cached; retry with `BypassSandbox: true` if sandbox blocks network or `exiftool` for RAW previews).

Useful tuning options:
- `--max-gap-seconds 10`: max seconds between consecutive burst frames (default `10`; set `0` to ignore time gap).
- `--max-hash-dist 10`: perceptual hash similarity threshold `0..64` (default `10`; lower = stricter, e.g., `7–8`; higher = looser, e.g., `13–14`).
- `--unknown-hash-dist 6`: strict hash threshold for undated files in `_unknown_date` (pass `--skip-unknown` to skip them).
- `--group-in-place --execute`: *(only if explicitly requested by the user)* moves detected groups inline alongside their photos — directly inside `<Scope>\YYYY\MM\<YYYYMMDD_HHMMSS>\` (or `<Scope>\_unknown_date\unknown_XXX\` for undated groups), with NO separate `_burst_review\` wrapper — appends `_best` (configurable via `--best-suffix`) to the highest-sharpness photo in each group, and writes an undo CSV log in `%TEMP%`.
- **Always run burst detection AFTER rename & group (`organize-photos.ps1 -Execute`)** when both steps are requested, so burst files and their timestamp-named folders align chronologically (`YYYYMMDD_HHMMSS`). Both scripts automatically skip existing inline burst folders (`YYYYMMDD_HHMMSS` / `unknown_XXX`).

Present to the user:
- Total burst groups & near-duplicate count, with the sharpest suggested shot in each group.
- Clickable link to the generated offline **HTML visual review report** in `%TEMP%` (shows side-by-side thumbnails, sharpness scores, `SHARPEST` badge, and checkboxes to export a removal list).
- Remind the user of the OneDrive `rclone sync` dry-run command once culling is done:
  ```powershell
  rclone sync "<TARGET_DIR>" "onedrive:<REMOTE_PATH>" --track-renames --track-renames-strategy hash --tpslimit 5 --transfers 4 --checkers 4 --dry-run -v
  ```

## Extending Camera Profiles

Camera brand rules live in [camera-profiles.json](./references/camera-profiles.json).

When encountering a new camera brand, RAW format, or unexpected date behavior:
1. Inspect all timestamp tags on 1–2 sample files from that camera:
   ```powershell
   exiftool -G1 -a -s -Make -Model -time:all "<SAMPLE_FILE>"
   ```
2. Add or update the brand entry under `cameras` (and any new RAW extensions in
   `defaultExtensions`) in [camera-profiles.json](./references/camera-profiles.json).
3. Re-run Step 2 (dry-run) to confirm the camera is recognized and timestamps
   parse accurately.

## Direct ExifTool Reference (Canon Baseline)

For quick single-folder reference without the wrapper script:
- **Dry-run (`-testname`):**
  ```powershell
  exiftool "-testname<DateTimeOriginal" -d "%Y/%m/%Y%m%d_%H%M%S_%%f%%-c.%%e" *.jpg
  ```
- **Execute (`-FileName`):**
  ```powershell
  exiftool "-FileName<DateTimeOriginal" -d "%Y/%m/%Y%m%d_%H%M%S_%%f%%-c.%%e" *.jpg
  ```
  *(Note: the wrapper script is preferred because it also handles `_unknown_date`,
  idempotency against double-prefixing, multiple camera profiles, and Windows
  UTF-8 paths in one pass.)*
