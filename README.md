# agent-skills

Personal collection of Antigravity / AI agent skills.

## Skills

### [`photo-organizer`](./photo-organizer/SKILL.md)
Local, offline (zero LLM tokens) photo & video organizer built around **ExifTool** and **perceptual hashing (`uv`)**.

- **Per-folder recursive workflow:** Processes root and every subfolder independently without flattening.
- **Clean, hash-safe naming (OneDrive-friendly):** Drops redundant auto-generated timestamps (`IMG_`, `P_`, `VID_`, `PANO_`, `beauty_`, `CN_YYYY-MM-DD-HH-MM-SS`, etc.) while keeping meaningful human names and camera sequence codes, without modifying file bytes (preserves `QuickXorHash` for `rclone sync --track-renames`).
- **Video support with local timezone conversion:** Handles `.mp4`, `.mov`, `.m4v`, `.3gp`, `.avi`, `.mkv`, `.mts`, `.m2ts`, `.wmv` using `-api QuickTimeUTC=1`.
- **Year/Month & unknown-date grouping:** Classifies into `YYYY/MM/` and separates missing/invalid capture dates into `_unknown_date/`.
- **Offline burst & near-similar photo detection:** Runs after renaming (even if files are already formatted), detects consecutive burst shots via timestamp + `dHash`/`pHash`, scores sharpness (Laplacian variance), generates an offline HTML review page in `%TEMP%`, and optionally groups bursts inline (`<YYYYMMDD_HHMMSS>/`) with `_best` appended to the sharpest shot.
- **Mandatory dry-run & undo logs:** Always previews before modifying files; keeps audit/undo CSV logs outside the media folder.

#### Requirements
- Windows PowerShell 5.1+
- [ExifTool](https://exiftool.org/) in `PATH`
- [uv](https://docs.astral.sh/uv/) (for `detect-bursts.py` — dependencies declared inline via PEP 723)

## Installing on Windows (Directory Junction)

Link any skill from this repo into your global Antigravity skills folder so edits are immediately active and ready to commit:

```cmd
mklink /J "%USERPROFILE%\.gemini\config\skills\photo-organizer" "F:\Projects\agent-skills\photo-organizer"
```
