<#
.SYNOPSIS
    Organize and rename local photos in-place using ExifTool metadata.
    Treats every folder (root and each subfolder) equally, repeating the same
    rename + YYYY\MM + _unknown_date workflow independently inside each folder.
    Runs in DRY-RUN mode by default; pass -Execute to apply changes in-place.

.DESCRIPTION
    - Reads capture timestamps using exiftool (never falls back to FileModifyDate).
    - Per-folder mode (default): each folder organizes its own photos into:
        <Folder>\YYYY\MM\YYYYMMDD_HHMMSS_<originalBase>.<ext>
        <Folder>\<UnknownFolder>\<originalBase>.<ext>
      Already-organized YYYY\MM and <UnknownFolder> folders map back to their parent
      folder scope so re-running never nests YYYY\MM\YYYY\MM.
    - Pass -Flatten only if you explicitly want to merge all subfolders into <TargetDir>.
    - Modifies files strictly in-place (Move-Item on the same volume, no extra copies,
      preserves exact bytes/QuickXorHash for rclone sync --track-renames).

.EXAMPLE
    .\organize-photos.ps1 -TargetDir "D:\Work\AnhLocal"
    (Dry-run preview across root and every subfolder)

.EXAMPLE
    .\organize-photos.ps1 -TargetDir "D:\Work\AnhLocal" -Execute
    (Apply in-place after reviewing dry-run)
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$TargetDir,

    [switch]$Execute,

    [switch]$NoRecurse,

    [switch]$Flatten,

    [switch]$IncludeVideos,

    [switch]$PhotosOnly,

    [string[]]$Extensions,

    [string]$UnknownFolder,

    [switch]$RemoveEmptyDirs,

    [string]$PlanCsvPath,

    [int]$SampleCount = 15
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Ensure UTF-8 console output for Vietnamese paths
try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

# Resolve and validate TargetDir
if (-not (Test-Path -LiteralPath $TargetDir -PathType Container)) {
    throw "Target directory does not exist: $TargetDir"
}
$rootDir = (Resolve-Path -LiteralPath $TargetDir).Path.TrimEnd('\')

# Load camera profiles
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$profilesPath = Join-Path (Split-Path -Parent $scriptDir) "references\camera-profiles.json"
if (-not (Test-Path -LiteralPath $profilesPath -PathType Leaf)) {
    throw "Camera profiles file not found: $profilesPath"
}
$config = Get-Content -LiteralPath $profilesPath -Raw -Encoding UTF8 | ConvertFrom-Json

if ([string]::IsNullOrWhiteSpace($UnknownFolder)) {
    $UnknownFolder = $config.unknownFolder
}

# Verify exiftool is available
$exiftoolCmd = Get-Command exiftool -ErrorAction SilentlyContinue
if (-not $exiftoolCmd) {
    throw "exiftool not found in PATH. Please install exiftool or add it to PATH."
}
$exiftoolPath = $exiftoolCmd.Source

# Determine extensions to scan
$activeExtensions = New-Object System.Collections.Generic.List[string]
if ($Extensions -and $Extensions.Count -gt 0) {
    foreach ($ext in $Extensions) {
        $clean = $ext.Trim().TrimStart('.').ToLowerInvariant()
        if ($clean -and -not $activeExtensions.Contains($clean)) {
            $activeExtensions.Add($clean)
        }
    }
} else {
    foreach ($ext in $config.defaultExtensions) {
        $clean = $ext.ToLowerInvariant()
        if (-not $activeExtensions.Contains($clean)) {
            $activeExtensions.Add($clean)
        }
    }
    if (-not $PhotosOnly) {
        foreach ($ext in $config.videoExtensions) {
            $clean = $ext.ToLowerInvariant()
            if (-not $activeExtensions.Contains($clean)) {
                $activeExtensions.Add($clean)
            }
        }
    }
}

$videoExtSet = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
foreach ($v in $config.videoExtensions) {
    [void]$videoExtSet.Add($v)
}

# Build exiftool arguments
$argList = New-Object System.Collections.Generic.List[string]
$argList.Add("-api")
$argList.Add("QuickTimeUTC=1")
$argList.Add("-j")
$argList.Add("-s")
$argList.Add("-charset")
$argList.Add("filename=UTF8")
if (-not $NoRecurse) {
    $argList.Add("-r")
    $argList.Add("-i")
    $argList.Add("_burst_review")
}
$argList.Add("-FileName")
$argList.Add("-Directory")
$argList.Add("-FileTypeExtension")
$argList.Add("-Make")
$argList.Add("-Model")
$argList.Add("-DateTimeOriginal")
$argList.Add("-CreateDate")
$argList.Add("-DateCreated")
$argList.Add("-CreationDate")
$argList.Add("-MediaCreateDate")
$argList.Add("-TrackCreateDate")

foreach ($ext in $activeExtensions) {
    $argList.Add("-ext")
    $argList.Add($ext)
}
$argList.Add($rootDir)

function Format-Arg([string]$a) {
    if ($a -match '[\s"]') {
        return '"' + ($a -replace '"', '\"') + '"'
    }
    return $a
}

# Run exiftool via System.Diagnostics.Process for guaranteed UTF-8 stdout
$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $exiftoolPath
$psi.Arguments = ($argList | ForEach-Object { Format-Arg $_ }) -join ' '
$psi.UseShellExecute = $false
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $true
$psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
$psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
$psi.CreateNoWindow = $true

$proc = New-Object System.Diagnostics.Process
$proc.StartInfo = $psi
[void]$proc.Start()
$stdout = $proc.StandardOutput.ReadToEnd()
$stderr = $proc.StandardError.ReadToEnd()
$proc.WaitForExit()

if ($proc.ExitCode -ne 0 -and [string]::IsNullOrWhiteSpace($stdout)) {
    throw "exiftool exited with code $($proc.ExitCode). Stderr: $stderr"
}

if ([string]::IsNullOrWhiteSpace($stdout)) {
    Write-Host "No matching media files found in: $rootDir"
    exit 0
}

$records = $stdout | ConvertFrom-Json
if ($records -isnot [System.Array]) {
    $records = @($records)
}

# Helper: check if path is at or beneath $rootDir
function Test-UnderRoot([string]$candidate, [string]$root) {
    $c = $candidate.TrimEnd('\')
    $r = $root.TrimEnd('\')
    if ($c.Equals($r, [System.StringComparison]::OrdinalIgnoreCase)) { return $true }
    return $c.StartsWith($r + '\', [System.StringComparison]::OrdinalIgnoreCase)
}

# Helper: resolve the owner folder scope for a file (prevents nesting YYYY\MM\YYYY\MM or _unknown_date\_unknown_date)
function Resolve-ScopeDir([string]$fileFullPath, [string]$root, [string]$unkName, [bool]$flattenMode) {
    if ($flattenMode) {
        return $root
    }
    $dir = [System.IO.Path]::GetDirectoryName($fileFullPath).TrimEnd('\')
    if ($dir.Equals($root, [System.StringComparison]::OrdinalIgnoreCase)) {
        return $root
    }

    $leaf = [System.IO.Path]::GetFileName($dir)
    $parent = [System.IO.Path]::GetDirectoryName($dir)

    # Inside <Scope>\_unknown_date -> owner scope is <Scope>
    if ($parent -and $leaf.Equals($unkName, [System.StringComparison]::OrdinalIgnoreCase) -and (Test-UnderRoot $parent $root)) {
        return $parent.TrimEnd('\')
    }

    # Inside <Scope>\YYYY\MM -> owner scope is <Scope>
    if ($parent -and ($leaf -match '^(0[1-9]|1[0-2])$')) {
        $parentLeaf = [System.IO.Path]::GetFileName($parent)
        $grandParent = [System.IO.Path]::GetDirectoryName($parent)
        if ($grandParent -and ($parentLeaf -match '^\d{4}$') -and (Test-UnderRoot $grandParent $root)) {
            return $grandParent.TrimEnd('\')
        }
    }

    return $dir
}

# Helper: parse ExifTool date strings like "2026:01:15 14:30:22", "2026:01:15 14:30:22+07:00"
$maxValidYear = (Get-Date).Year + 1
function Parse-ExifDate([string]$raw) {
    if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
    if ($raw -match '^(\d{4}):(\d{2}):(\d{2})\s+(\d{2}):(\d{2}):(\d{2})') {
        $yr = [int]$Matches[1]
        $mo = [int]$Matches[2]
        $dy = [int]$Matches[3]
        $hr = [int]$Matches[4]
        $mi = [int]$Matches[5]
        $sc = [int]$Matches[6]
        if ($yr -lt 1990 -or $yr -gt $maxValidYear) { return $null }
        try {
            return [DateTime]::new($yr, $mo, $dy, $hr, $mi, $sc)
        } catch {
            return $null
        }
    }
    return $null
}

# Helper: sanitize filename for Windows + OneDrive safety
function Sanitize-FileName([string]$name) {
    $clean = $name -replace '[\*:<>\?\/\\\|"]', '_'
    $clean = $clean.Trim().TrimEnd('.')
    if ([string]::IsNullOrWhiteSpace($clean)) {
        return "unnamed"
    }
    return $clean
}

# Helper: build clean target base name (Option A: drop redundant auto-generated timestamps, keep meaningful names, never touch file bytes)
function Get-CleanTargetBase([string]$safeBase, [DateTime]$captureDate) {
    $tsPrefix = $captureDate.ToString("yyyyMMdd_HHmmss")

    # Idempotent: already starts with YYYYMMDD_HHMMSS (alone or followed by _ or -)
    if ($safeBase -match '^\d{8}_\d{6}($|[_-])') {
        return $safeBase
    }

    # Auto-generated timestamp filenames (IMG_YYYYMMDD_HHMMSS, P_..., VID_..., V_..., PANO_..., beauty_..., CN_YYYY-MM-DD-HH-MM-SS...)
    $isAutoTs = (
        $safeBase -match '^(?i)(IMG|VID|P|V|PANO|beauty|B612|Screenshot|MVIMG|PXL|DSC|BURST|WIN|SAVE|IMG_E)?[-_]?\d{8}[-_]?\d{6}([-_.\s()]*[A-Za-z0-9]{0,6})*$' -or
        $safeBase -match '^(?i)(CN|WP)[-_]\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}([-_~]\d+)*$' -or
        $safeBase -match '^(?i)(IMG|VID|P|V|PANO|beauty)[-_]\d{8}[-_]?\d{6}\s*\(\d+\)$'
    )
    if ($isAutoTs) {
        return $tsPrefix
    }

    # Keep meaningful/human names & short camera sequences (_MG_1393 -> MG_1393)
    $trimmed = $safeBase.TrimStart('_').Trim()
    if ([string]::IsNullOrWhiteSpace($trimmed)) {
        return $tsPrefix
    }
    return "{0}_{1}" -f $tsPrefix, $trimmed
}

# Helper: match camera profile by Make
$cameraProps = @($config.cameras.PSObject.Properties)
function Resolve-CameraProfile([string]$make, [string]$ext) {
    if ($videoExtSet.Contains($ext)) {
        return [PSCustomObject]@{
            Name     = "video"
            DateTags = @($config.videoDateTags)
            Matched  = $true
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($make)) {
        foreach ($prop in $cameraProps) {
            foreach ($pattern in $prop.Value.makePatterns) {
                if ($make -like "*$pattern*") {
                    return [PSCustomObject]@{
                        Name     = $prop.Name
                        DateTags = @($prop.Value.dateTags)
                        Matched  = $true
                    }
                }
            }
        }
    }
    return [PSCustomObject]@{
        Name     = "default"
        DateTags = @($config.defaultDateTags)
        Matched  = [string]::IsNullOrWhiteSpace($make)
    }
}

# Pre-collect all source paths being processed (skip anything inside _burst_review)
$sourceSet = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
$items = New-Object System.Collections.Generic.List[object]

foreach ($rec in $records) {
    $srcPath = $rec.SourceFile -replace '/', '\'
    if (-not (Test-Path -LiteralPath $srcPath -PathType Leaf)) {
        continue
    }
    $fullSrc = (Resolve-Path -LiteralPath $srcPath).Path
    $relCheck = $fullSrc.Substring($rootDir.Length).TrimStart('\')
    if ($relCheck -match '(^|\\)(_burst_review|\d{8}_\d{6}(-\d+)?|unknown_\d{3,})(\\|$)') {
        continue
    }
    [void]$sourceSet.Add($fullSrc)
    $items.Add([PSCustomObject]@{
        FullPath = $fullSrc
        Record   = $rec
    })
}

# Sort deterministically for repeatable collision suffixing
$sortedItems = $items | Sort-Object FullPath

# Reserved destination set (case-insensitive on Windows/OneDrive)
$reservedTargets = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)

# Plan all moves (per-folder scope by default)
$plan = New-Object System.Collections.Generic.List[object]
$cameraStats = @{}
$folderStats = @{}
$scopeStats = @{}
$collisionCount = 0

foreach ($entry in $sortedItems) {
    $srcPath = $entry.FullPath
    $rec = $entry.Record

    $scopeDir = Resolve-ScopeDir -fileFullPath $srcPath -root $rootDir -unkName $UnknownFolder -flattenMode ([bool]$Flatten)
    $scopeLabel = if ($scopeDir.Equals($rootDir, [System.StringComparison]::OrdinalIgnoreCase)) {
        "(root)"
    } else {
        $scopeDir.Substring($rootDir.Length).TrimStart('\')
    }

    $baseName = [System.IO.Path]::GetFileNameWithoutExtension($srcPath)
    $extWithDot = [System.IO.Path]::GetExtension($srcPath)
    $extLower = $extWithDot.TrimStart('.').ToLowerInvariant()

    $make = if ($rec.PSObject.Properties['Make']) { [string]$rec.Make } else { "" }
    $model = if ($rec.PSObject.Properties['Model']) { [string]$rec.Model } else { "" }
    $cameraLabel = if ($make -or $model) { ("$make $model").Trim() } else { "(No camera EXIF)" }

    $profile = Resolve-CameraProfile -make $make -ext $extLower
    $profileTag = if ($profile.Matched) { $profile.Name } else { "default [unlisted camera]" }

    $camKey = "$cameraLabel | $profileTag"
    if (-not $cameraStats.ContainsKey($camKey)) { $cameraStats[$camKey] = 0 }
    $cameraStats[$camKey]++

    # Extract capture date by profile tag priority
    $captureDate = $null
    $usedTag = ""
    foreach ($tag in $profile.DateTags) {
        if ($rec.PSObject.Properties[$tag]) {
            $parsed = Parse-ExifDate ([string]$rec.$tag)
            if ($null -ne $parsed) {
                $captureDate = $parsed
                $usedTag = $tag
                break
            }
        }
    }

    if ($null -ne $captureDate) {
        $subFolder = "{0}\{1}" -f $captureDate.ToString("yyyy"), $captureDate.ToString("MM")
        $safeBase = Sanitize-FileName $baseName
        $targetBase = Get-CleanTargetBase -safeBase $safeBase -captureDate $captureDate
        $category = "Classified"
        $dateStr = $captureDate.ToString("yyyy-MM-dd HH:mm:ss")
    } else {
        $subFolder = $UnknownFolder
        $targetBase = Sanitize-FileName $baseName
        $category = "UnknownDate"
        $dateStr = ""
    }

    $targetDirFull = Join-Path $scopeDir $subFolder
    $candidatePath = Join-Path $targetDirFull ($targetBase + $extWithDot)

    # Check if already at exact target location
    if ($srcPath.Equals($candidatePath, [System.StringComparison]::OrdinalIgnoreCase)) {
        [void]$reservedTargets.Add($candidatePath)
        $status = "AlreadyOrganized"
        $finalTarget = $candidatePath
    } else {
        # Resolve collisions against reserved targets or untouched files on disk
        $finalTarget = $candidatePath
        $suffix = 0
        while (
            $reservedTargets.Contains($finalTarget) -or
            ((Test-Path -LiteralPath $finalTarget -PathType Leaf) -and -not $sourceSet.Contains($finalTarget))
        ) {
            $suffix++
            $finalTarget = Join-Path $targetDirFull ("{0}-{1}{2}" -f $targetBase, $suffix, $extWithDot)
        }
        if ($suffix -gt 0) {
            $collisionCount++
        }
        [void]$reservedTargets.Add($finalTarget)
        $status = if ($category -eq "Classified") { "MoveClassified" } else { "MoveUnknown" }
    }

    $relTargetDir = $targetDirFull.Substring($rootDir.Length).TrimStart('\')
    if (-not $folderStats.ContainsKey($relTargetDir)) { $folderStats[$relTargetDir] = 0 }
    $folderStats[$relTargetDir]++

    if (-not $scopeStats.ContainsKey($scopeLabel)) { $scopeStats[$scopeLabel] = 0 }
    $scopeStats[$scopeLabel]++

    $mediaType = if ($videoExtSet.Contains($extLower)) { "Video" } else { "Photo" }
    $plan.Add([PSCustomObject]@{
        Status      = $status
        Scope       = $scopeLabel
        MediaType   = $mediaType
        Category    = $category
        Profile     = $profileTag
        Camera      = $cameraLabel
        DateTagUsed = $usedTag
        CaptureDate = $dateStr
        RelFolder   = $relTargetDir
        SourcePath  = $srcPath
        TargetPath  = $finalTarget
        SourceRel   = $srcPath.Substring($rootDir.Length).TrimStart('\')
        TargetRel   = $finalTarget.Substring($rootDir.Length).TrimStart('\')
    })
}

# Summary counts
$photoCount       = @($plan | Where-Object { $_.MediaType -eq "Photo" }).Count
$videoCount       = @($plan | Where-Object { $_.MediaType -eq "Video" }).Count
$toMoveClassified = @($plan | Where-Object { $_.Status -eq "MoveClassified" })
$toMoveUnknown    = @($plan | Where-Object { $_.Status -eq "MoveUnknown" })
$alreadyOrganized = @($plan | Where-Object { $_.Status -eq "AlreadyOrganized" })
$totalToMove      = $toMoveClassified.Count + $toMoveUnknown.Count
$modeText         = if ($Flatten) { "Flatten into root" } elseif ($NoRecurse) { "Top-level only" } else { "Per-folder recursive (each folder independent)" }

# Print report
Write-Host ""
if ($Execute) {
    Write-Host "============================================================"
    Write-Host "  PHOTO ORGANIZER - EXECUTING IN-PLACE"
    Write-Host "============================================================"
} else {
    Write-Host "============================================================"
    Write-Host "  PHOTO ORGANIZER - DRY RUN (NO FILES MODIFIED)"
    Write-Host "============================================================"
}
Write-Host "Target folder      : $rootDir"
Write-Host "Mode               : $modeText"
Write-Host "Folder scopes      : $($scopeStats.Count)"
Write-Host "Total media files  : $($plan.Count) (Photos: $photoCount, Videos: $videoCount)"
Write-Host "  Move & rename    : $($toMoveClassified.Count) (classified by EXIF/QuickTime date)"
Write-Host "  Move to unknown  : $($toMoveUnknown.Count) (-> $UnknownFolder)"
Write-Host "  Already organized: $($alreadyOrganized.Count) (skipped)"
Write-Host "  Collisions fixed : $collisionCount (auto-suffixed -1, -2...)"

Write-Host ""
Write-Host "--- Detected Cameras ---"
$cameraStats.GetEnumerator() | Sort-Object Value -Descending | ForEach-Object {
    Write-Host ("  {0,6}  {1}" -f $_.Value, $_.Key)
}

Write-Host ""
Write-Host "--- Folder Scopes Processed ---"
$scopeStats.GetEnumerator() | Sort-Object Name | ForEach-Object {
    Write-Host ("  {0,6}  {1}" -f $_.Value, $_.Key)
}

Write-Host ""
Write-Host "--- Target Folder Breakdown ---"
$folderStats.GetEnumerator() | Sort-Object Name | ForEach-Object {
    Write-Host ("  {0,6}  {1}" -f $_.Value, $_.Key)
}

if (-not $Execute) {
    if ($toMoveClassified.Count -gt 0) {
        Write-Host ""
        Write-Host "--- Sample Classified Moves (up to $SampleCount) ---"
        $toMoveClassified | Select-Object -First $SampleCount | ForEach-Object {
            Write-Host ("  {0}  -->  {1}  [{2}: {3}]" -f $_.SourceRel, $_.TargetRel, $_.DateTagUsed, $_.CaptureDate)
        }
    }
    if ($toMoveUnknown.Count -gt 0) {
        $unkSample = [Math]::Min($SampleCount, 10)
        Write-Host ""
        Write-Host "--- Sample Unknown-Date Moves (up to $unkSample) ---"
        $toMoveUnknown | Select-Object -First $unkSample | ForEach-Object {
            Write-Host ("  {0}  -->  {1}" -f $_.SourceRel, $_.TargetRel)
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($PlanCsvPath)) {
        $plan | Select-Object Status, Scope, MediaType, Profile, Camera, DateTagUsed, CaptureDate, SourcePath, TargetPath |
            Export-Csv -LiteralPath $PlanCsvPath -NoTypeInformation -Encoding UTF8
        Write-Host ""
        Write-Host "Full dry-run plan exported to: $PlanCsvPath"
    }
    Write-Host ""
    Write-Host "Dry run complete. Re-run with -Execute to apply changes in-place."
    exit 0
}

# Execute in-place moves
if ($totalToMove -eq 0) {
    Write-Host ""
    Write-Host "Nothing to move. All folders are already organized."
    exit 0
}

$logTimestamp = (Get-Date).ToString("yyyyMMdd_HHmmss")
$undoLogPath = if (-not [string]::IsNullOrWhiteSpace($PlanCsvPath)) {
    $PlanCsvPath
} else {
    Join-Path $env:TEMP "photo-organizer-log-$logTimestamp.csv"
}

$executedLog = New-Object System.Collections.Generic.List[object]
$movedCount = 0
$errorCount = 0

foreach ($item in ($plan | Where-Object { $_.Status -ne "AlreadyOrganized" })) {
    try {
        $destDir = [System.IO.Path]::GetDirectoryName($item.TargetPath)
        if (-not (Test-Path -LiteralPath $destDir -PathType Container)) {
            [void](New-Item -ItemType Directory -Path $destDir -Force)
        }
        Move-Item -LiteralPath $item.SourcePath -Destination $item.TargetPath -Force
        $movedCount++
        $executedLog.Add([PSCustomObject]@{
            Result      = "OK"
            Scope       = $item.Scope
            Category    = $item.Category
            DateTagUsed = $item.DateTagUsed
            SourcePath  = $item.SourcePath
            TargetPath  = $item.TargetPath
            Error       = ""
        })
    } catch {
        $errorCount++
        Write-Warning "Failed to move '$($item.SourceRel)': $($_.Exception.Message)"
        $executedLog.Add([PSCustomObject]@{
            Result      = "ERROR"
            Scope       = $item.Scope
            Category    = $item.Category
            DateTagUsed = $item.DateTagUsed
            SourcePath  = $item.SourcePath
            TargetPath  = $item.TargetPath
            Error       = $_.Exception.Message
        })
    }
}

$executedLog | Export-Csv -LiteralPath $undoLogPath -NoTypeInformation -Encoding UTF8

# Optionally clean up empty subdirectories inside TargetDir
$removedDirs = 0
if ($RemoveEmptyDirs) {
    $subDirs = Get-ChildItem -LiteralPath $rootDir -Directory -Recurse |
        Sort-Object { $_.FullName.Length } -Descending
    foreach ($dir in $subDirs) {
        $children = @(Get-ChildItem -LiteralPath $dir.FullName -Force)
        if ($children.Count -eq 0) {
            Remove-Item -LiteralPath $dir.FullName -Force
            $removedDirs++
        }
    }
}

Write-Host ""
Write-Host "============================================================"
Write-Host "  EXECUTION COMPLETE"
Write-Host "============================================================"
Write-Host "Moved successfully : $movedCount"
Write-Host "Errors             : $errorCount"
if ($RemoveEmptyDirs) {
    Write-Host "Empty dirs removed : $removedDirs"
}
Write-Host "Undo / audit log   : $undoLogPath"
