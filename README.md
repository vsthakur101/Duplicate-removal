# dupes

A local Python CLI for finding duplicate files and reviewing which copies to
move to macOS Trash. Python 3.9 or newer is required. File contents and reports
stay on your machine.

## Install on macOS

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install '.[mac,media]'
```

Use `'.[mac]'` if you only need exact matching and cleanup. A read-only exact
scan can run from this checkout without installing dependencies via
`python3 -m dupes scan ~/Downloads --report-only`.

## Guided menu

Run `dupes` with no arguments to open the interactive menu. Use the arrow keys
to highlight a command and read its description, then press Enter to open it.
In a terminal that reports mouse movement, hovering also highlights a command
and clicking opens it. Press Esc or q to quit. After you choose a command, the
prompts guide you through its inputs and optional filters. Enter folder paths
as plain text, without shell quotes.

You can still run commands directly. With no interactive terminal, bare
`dupes` prints command help.

## Find and review exact duplicates

```sh
dupes scan ~/Downloads
dupes scan ~/Downloads ~/Pictures/Exports --type image,video --min-size 1MiB
dupes scan ~/Downloads --exclude 'Exports/**' --include-hidden --json
dupes review ~/Downloads
dupes review ~/Downloads ~/Pictures/Exports --prefer-dir ~/Pictures/Exports --save-plan cleanup.json
dupes apply cleanup.json --dry-run
dupes apply cleanup.json
dupes restore
dupes restore ID_FROM_THE_LIST
```

A normal `scan` shows how many extra copies it found. In an interactive
terminal it asks once whether to move the eligible extras from all groups
to Trash. It keeps the first copy by sorted path, with protected copies
taking precedence. Use `review` to choose individual keepers. Use
`--report-only` to skip the prompt, `--details` to see file paths and the
cleanup plan, or `--json` for scripts.

Review displays the proposed keeper and the full paths to be moved. Choose a
number, reveal a file with `r NUMBER`, skip with `s`, or stop with `q`.
Pressing Enter at the Trash confirmation keeps the files where they are.
A saved plan requires a fresh confirmation when applied. Treat reports and
saved plans as private because they contain local file paths. Entries chosen
with `--prefer-dir` are protected during review. Keep saved plans unmodified.

The scan is recursive unless you add `--no-recursive`. Type and extension
filters are based on filenames and include their combined set. Exact matching
compares file bytes and macOS resource forks. Hard links are reported
separately. Symlinks, recognized packages, nested volumes, and detectable
online-only items are skipped. Cleanup skips known sync folders. Cloud storage
detection depends on the provider and macOS metadata. Local files in
unrecognized sync folders may still sync when moved. If macOS denies access,
the scanner reports the affected paths and returns a nonzero status for partial
results.

After confirmation, the tool verifies the keeper and each candidate again
before using macOS Trash. It records actions in
`~/Library/Application Support/dupes/history.jsonl`. Restore requires the
trashed file to remain available and the original location to be vacant.
Duplicate logical bytes describe redundant file content. Actual space recovered
depends on Trash contents and filesystem allocation.

## Review similar files

```sh
dupes similar image ~/Pictures/Exports --review
dupes similar video ~/Movies --duration-tolerance 0.05 --json
dupes similar pdf ~/Documents --threshold 0.85
```

Similarity reports and previews are read-only. Image matching uses a perceptual
fingerprint, color, and aspect ratio. Video matching compares frames sampled
across the clip. FFmpeg is supplied by the media extra or can be provided on
PATH. ffprobe on PATH improves metadata detection. PDF matching compares
extractable text and flags forms or annotations when detected. Image-only,
encrypted, and short PDFs may be skipped. Image format support depends on the
installed Pillow decoders. Similarity scores are heuristic and the default
threshold is 0.90. Pair comparison grows quadratically with the number of
matching media files, so use a focused folder for large libraries.

## Compare with a reference folder

```sh
dupes compare ~/Downloads --against /Volumes/Backup
dupes compare ~/Downloads --against /Volumes/Backup --type image,video --review
dupes compare ~/Downloads --against /Volumes/Backup --save-plan verified.json
```

Matches are verified by file contents, even when the filenames differ. Filters
apply to the source. The reference is searched recursively, including hidden
entries in its supported scope. A source file is marked unverified when
reference coverage is incomplete and a match could not be proved. Only
eligible source copies can be queued for Trash. A hard-linked reference to
the same underlying file does not qualify as an independent backup copy.

## Review batches and resume a queue

```sh
dupes batch ~/Downloads --keep clean-name --dry-run
dupes batch ~/Downloads ~/Pictures/Exports --prefer-dir ~/Pictures/Exports
dupes queue ~/Downloads --session downloads-review.json
dupes queue --session downloads-review.json
```

Use `--keep path` for alphabetical path order, `--keep oldest` for the
earliest modification date, or `--keep clean-name` to prefer names without
common copy markers and shorter names. Protected folders take precedence.
A batch starts with suggestions selected. A queue starts empty and saves your
review position and choices when you navigate or edit. Both accept
`--save-plan FILE` if you want to save the finished choices for later instead
of confirming a Trash operation.

Inside a review, use `search TEXT`, `largest`, or `goto N` to jump to a group.
Use `keep N`, `accept`, or `skip` to edit its choice. Use `preview 1 2` to
compare paths and text excerpts side by side, with terminal image thumbnails
when Pillow is installed. Use `open 1 2` for full previews in macOS apps.
`plan` shows all choices and `finish` opens final batch review. Queue files
contain local paths. With no `--session`, the queue is stored in the dupes
application support folder.

## Find duplicate folders

```sh
dupes folders ~/Documents
dupes folders ~/Documents --diff 'Old Export' 'New Export'
dupes folders ~/Documents --clean 'Old Export' 'New Export'
```

Paths for `--diff` and `--clean` are real subfolders of the specified root.
Folder matches require identical relative paths, file contents and resource
forks, and matching subdirectory structure, including empty subdirectories.
Hidden entries are included. A tree containing an unsupported entry, such as
a symlink, a hard link, a package, or an online-only file, is ineligible for
whole-folder cleanup. Metadata such as permissions and Finder tags can differ
between exact matches. For `--clean`, the first folder stays and the second
folder moves to Trash only after confirmation and full revalidation. It can
be restored with `dupes restore`.

## Storage and scan performance

```sh
dupes storage ~/Downloads --baseline before.json
dupes storage ~/Downloads --since before.json
dupes scan ~/Downloads --progress
dupes scan ~/Downloads --no-cache
```

Storage reports break down suggested duplicate bytes by folder and type.
The baseline compares the volume's measured available space over time.
That figure includes all volume activity. Trash retains the file data until
it is emptied, and APFS allocation can differ from duplicate logical size.

Exact scans, folder comparisons, and storage reports reuse fingerprints from
a local SQLite cache in the dupes application support folder. Changes to
file identity, size, or timestamps invalidate cached fingerprints.
Verified matches still use byte comparisons, and cleanup rechecks the live
files. Use `--no-cache` to bypass the cache, `--progress` or `--no-progress`
to control status messages on stderr, and Ctrl-C to cancel a scan or stop
a review. Completed Trash moves remain in the action history.

## See what's taking up disk space

```sh
dupes space ~/Downloads
dupes space ~/Downloads --depth 2 --top 30
dupes space --whole-mac --progress
dupes space ~/Pictures --depth all --logical --json
```

You can also choose **See what is taking up space** from the guided menu.
The report starts with the selected folder's total and ranks its subfolders
by size. `--depth` controls which levels are listed. Each listed total includes
files in deeper subfolders. Totals for a parent and its children overlap.
With no folder specified, the command scans the current directory.

`--whole-mac` scans the macOS startup Data and System volumes. Attached drives
can be scanned by passing their mount paths separately. The scanner includes
hidden files and package contents. It skips symlinks and counts hard-linked
files once, under the first path visited.

The default report estimates allocated file bytes. Use `--logical` for file
lengths. APFS clones, snapshots, and filesystem metadata can make these
figures differ from Finder's volume usage. Permission errors mark results
partial and return a nonzero exit status. A scan reads filesystem metadata
without hashing contents or modifying files. Press Ctrl-C to stop a scan.

## Group files by size and review a whole category

```sh
dupes sizes ~/Downloads
dupes sizes ~/Downloads --review
dupes sizes ~/Downloads --trash 400MB
dupes sizes ~/Downloads --bucket-size 50MB --json
```

Choose **File size categories** from the guided menu or use `--review` to
highlight a range and open its file list. The scan lists populated 100 MB
ranges by default, with a file count and combined logical size for each.
Ranges include the lower bound and exclude the upper bound. A file of
exactly 500 MB goes in the 500–600 MB range. The scan is recursive by
default and supports the usual include, exclude, and file type filters.

Open a range, type `all` to select its eligible files in one step, or
type `except 1,2` to leave specific listed files in place. Confirm once
to move the selection to macOS Trash. File size selection applies even
to unique files. The command revalidates each file before moving it,
skips changed and protected files, and records successful moves for
`dupes restore`. `--trash` takes the lower bound of the range and opens
the same interactive preview and confirmation.

## Organize videos into size folders

Choose **Organize videos by size** from the guided menu, or run
`dupes sizes ~/Downloads --organize-videos`. Preview the counts, then
confirm once to move videos into `Videos by size` inside the scanned folder.
It creates only populated ranges, skips previously organized videos, and
adds a numbered suffix when a filename is already taken. Other file types
stay in place. Use `--bucket-size 50MB` to change the range width.

## Transfer files or folders to another drive

```sh
dupes transfer ~/Downloads/video.mp4 /Volumes/MAC-COMP --dry-run
dupes transfer ~/Downloads/video.mp4 /Volumes/MAC-COMP
dupes transfer ~/Downloads/Exports /Volumes/MAC-COMP
```

The destination must already exist. After confirmation, a cross-drive
transfer verifies the copied file bytes and resource fork before removing
the original. A single-file name collision gets a numbered suffix. A
folder transfer preserves relative paths and empty folders and requires
an unused destination folder name. It stops on error, leaving any
completed moves and untransferred originals where they are. The dry-run
command previews the transfer without creating files or folders.
