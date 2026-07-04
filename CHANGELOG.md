# Changelog

## v0.9.13 — The tool download you can actually see

The ExifTool/FFmpeg first-run download reported nothing to the cmd window
and its console lines were invisible unless a pipeline job happened to be
polling — so on machines where the download failed, it failed silently and
the tools simply never appeared. This release makes the whole bootstrap
loud, visible, and retryable, and closes out the pre-1.0 wording pass.

### Tool downloads: visible everywhere, resilient, retryable
- **Every log line now also prints to the cmd window** (stdout is
  reconfigured to UTF-8 on launch so the ✓/⚠/⬇ symbols can't crash a
  legacy-codepage console). The window shows a startup banner, the tool
  check, and every download step as it happens.
- **The in-page console shows the download live.** Bootstrap state rides on
  `/api/status`; the page keeps polling while a download is active (it used
  to stop the moment no *pipeline job* was running), and if a download is
  in flight when the page opens, the console opens itself.
- **The header pills are now live**: green = ready (tooltip shows the path),
  amber + pulsing = downloading with a live percentage, red = missing or
  failed (tooltip shows the exact error). A red pill is a button — click it
  to retry the download. Same pills on the Help page, plus a
  **⬇ Download missing tools now** button in the install section that also
  re-checks manually dropped exes without a restart.
- **Downloads are hardened**: a fallback mirror per tool (ExifTool:
  SourceForge → direct downloads host · FFmpeg: gyan.dev → BtbN GitHub
  builds), two attempts per mirror, a browser-acceptable User-Agent, and a
  verified-TLS-first policy that recovers from broken Windows certificate
  stores (with a clear warning when verification had to be skipped —
  the connection itself stays encrypted).
- New `POST /api/tools/install` re-runs the check/download on demand;
  `/api/tools/status` now reports per-tool state, progress %, path, and
  the last error. Concurrent download passes are prevented.

### Local-only hardening
- Requests are rejected unless the Host header is actually
  `127.0.0.1`/`localhost` (blocks DNS-rebinding tricks) and unless
  browser-flagged cross-site requests are same-origin (blocks malicious
  web pages poking the local API). Normal use is unaffected.

### Wording & docs (final pre-1.0 pass)
- README: first-run section rewritten around the visible installer; new
  **Privacy & local-only by design** section; stale "database next to
  app.py" note corrected to `projects/<name>/`.
- Help → *Installing ExifTool & FFmpeg*: live pills, the download/re-check
  button, and mirror/retry behavior documented; manual route clarified
  (no restart needed).
- Tool-pill styles moved from per-page inline CSS to the shared stylesheet;
  both pages now share one `tools.js`.
- `tools/` added to `.gitignore`; license attribution updated to the
  current project name.

## v0.9.10 — Interface polish & the Help / Guide build

The last planned pass before v1.0: the interface says less, a new in-app
guide says everything, the project picker grew up, and the two external
helper tools now install themselves.

### In-app Help & guide — the words moved out of the interface
- New **/help** page (button at the top of the main page): the complete
  guide, section by section — quick start, safety guarantees, projects &
  snapshots, worker threads & speed, Auto Run, every pipeline step 01–07,
  resets, the console & full log, starting over, and themes. Sticky table
  of contents, styled to match the app, theme-aware.
- Every long explanation that used to sit permanently on screen now lives
  there instead. The main page keeps one short line per step; a small **ⓘ**
  icon next to each section header (and next to denser controls like the
  large-video cap, date-source chips, and Takeout extras) deep-links to that
  exact section of the guide.
- The review screens and the Verification Tree got the same treatment: the
  multi-paragraph explainers are now one-line hints + ⓘ, with the full
  detail (shift-click ranges, decided-mark bookmarking, icon meanings,
  thumbnail-cache behavior) in the guide.

### ExifTool & FFmpeg install themselves (Windows)
- First launch now checks for `exiftool` and `ffmpeg` and, if missing,
  automatically downloads the official builds (exiftool.org / gyan.dev)
  into a local `tools\` folder next to `app.py` — no command line, no PATH
  editing, no admin rights. Progress streams to the console; the app is
  fully usable while the download runs in the background.
- Nothing is installed system-wide: delete `tools\` and they're gone. If
  the download fails (offline / firewall), the app still runs and the
  guide's *Installing ExifTool & FFmpeg* section covers the manual route
  (drop the two exes into `tools\`), plus the brew/apt one-liners for
  macOS/Linux.
- The ExifTool download URL is built from exiftool.org's published version
  number at runtime, so it never goes stale.

### A real project picker
- The row of seven project buttons is now a proper picker: the current
  project (with live file count) is a single button that opens a popover
  listing every project — file counts, a ✓ on the open one, one-click
  switching, and a hover **🗑** on any other project to delete it (same
  guarantee as before: only the tracking database is removed, with a
  confirmation).
- **+ New project** and **Import snapshot…** moved into the picker's
  footer; **✎ Rename**, **💾 Snapshot**, and **⬇ Log** sit as compact
  actions beside it. The old "type the name of the project to delete"
  prompt is gone.

### Interface de-cluttering
- Step hints on the main page cut from paragraph-length to a single line
  each; the worker-threads and Auto Run bars likewise. The ignored-file-
  types explainer, the copy step's three explanatory blocks, and both
  checkbox annotations were trimmed to their essentials.
- Net effect: the same information hierarchy at a glance, with the prose
  one ⓘ-click away instead of always on screen.

### Docs
- README rewritten around the new flow: install Python → pip install →
  run (tools fetch themselves). Manual tool installation, the new picker,
  and the Help page are documented; requirements.txt notes why the two
  tools can't ship through pip.

## v0.9.9.1 — Reset, projects, and a consistency pass before v1.0

A late pre-1.0 pass focused on things that only show up after heavy real
use: undoing steps, running more than one photo library through the tool,
and cleaning up rough edges in the review screens.

### Reset any step — cascading, always confirmed, never touches disk
- Every step on the main page now has an **↺ Reset** button next to its
  status chip. Resetting a step redoes it **and every step after it**, by
  fixed pipeline position — the goal is a simple mental model ("start over
  from here") rather than a fine-grained dependency graph.
- A confirmation dialog lists exactly what will be discarded first —
  manually-reviewed dates, reviewed near-dup group decisions, manual
  Verify-tree edits, and how many files will flip back to not-copied.
- **Nothing on disk is ever touched by a reset.** Resetting Copy only clears
  the tracking flag; re-running Copy afterward recognizes files that are
  already correctly sitting at their destination (see below) instead of
  writing duplicates.
- `/verify` gets a lighter, separate **↺ Undo all manual edits** for
  reverting just your manual keep/skip/exclude/promotion clicks, without
  resetting any computed data (hashes, dates, near-dup groups).

### Verification Tree: trash works on group keepers too
- The 🗑 remove-from-plan button, previously only available on standalone
  keepers, now also works on keepers inside a near-duplicate group —
  alongside the existing ⊘ skip toggle, not instead of it. Multi-keep and
  keep+skip families can now be fully curated from the tree.

### Projects — separate databases for separate photo batches
- A new **📁 Project** bar lets you keep independent runs — different photo
  batches, different sources — each with its own index, review state,
  thumbnails, and console log, under `projects/<name>/`.
- **+ New project**, **Rename**, and **🗑 Delete project** (which only ever
  removes that project's tracking data — never source photos or copied
  output). **Import DB snapshot…** restores a saved snapshot as a new
  project alongside whatever's currently open.
- **💾 Save DB snapshot** writes a checkpointed, consistent copy of the
  current database to a folder of your choice (defaults to the Copy step's
  output folder) — a restore point you can keep with the organized library.
- Existing installs upgrade automatically: a pre-0.9.9.1 `organizer.db` (and
  `Thumbnails/`) is moved into `projects/Default/` on first launch.

### Copy: filename-collision awareness
- If a destination filename is already taken by a genuinely different file,
  the copy still gets a `_1`/`_2`/... suffix as before — but now a summary
  line in the console reports how many. New: if the file already at the
  destination is byte-identical to the one about to be copied (the exact
  scenario a Reset Copy + re-run creates), it's recognized and left alone
  instead of being duplicated with a spurious suffix.

### Console: full history, not just the visible buffer
- The live console buffer grew from 300 to 5,000 lines, but more
  importantly, **every line is now also appended to `projects/<name>/run.log`**
  on disk — a complete, unbounded record of everything that's happened in a
  project, downloadable anytime via **⬇ Full log**.

### Fixed: unexpected scroll-to-top mid-review
- The Verification Tree's and Source Browser's page-number box fired its
  "jump to page" handler on *any* loss of focus — including the whole
  browser window losing focus (alt-tab, clicking the taskbar) — even when
  the typed value hadn't changed. That forced a reload and a hard
  `scrollTo(0,0)` for no reason, which is exactly the "screen jumps to top
  out of nowhere" behavior reported while reviewing large libraries. It now
  only navigates when the page number actually changes.

### Layout consistency pass
- The five screens' content width had drifted to five independently
  hand-tuned values across different versions. Consolidated into three
  shared scale variables in `style.css` (`--w-tight` / `--w-medium` /
  `--w-wide`) that every template now references, so future width tuning
  happens in one place instead of drifting apart again.

### Note on this changelog
- No changelog entries were recorded between v0.9.4 and v0.9.9 — the
  version number moved but the log wasn't kept up. The only change from
  that gap that left a trace in the code is the Verification Tree's screen
  widening (now folded into the layout consistency pass above). If anything
  else shipped in that window, it isn't reflected here.


## v0.9.4 — Date embedding becomes opt-in per source · the ignored-files census

### Choose which assigned dates get embedded (Step 7)
- The copy step now has **four checkboxes** controlling which assigned-date
  sources are written into copies: **Takeout `.json` sidecar** (the sidecar
  itself is never copied — this is how its capture date survives),
  **filename pattern**, **filesystem mtime** (lowest confidence), and
  **manual review edits**. All four default to on (v0.9.2 behavior);
  untick everything to turn embedding off entirely.
- Unchanged guarantees: files with genuine embedded dates copy
  byte-identical, and source files are never modified.
- New endpoint `POST /api/settings/stamp_sources`; the setting persists in
  the run database like the other settings.

### Ignored file types (Step 1)
- The index step now keeps a **census of every file it deliberately walks
  past** — `.json` sidecars, documents, archives, `(system junk)` like
  Thumbs.db, `(._ AppleDouble)` stubs, `(no extension)` — with live counts
  during the scan, a panel on the main page that survives reloads, a summary
  line in the console log, and `ignored_by_ext` / `ignored_total` in the
  phase result. Nothing about what gets indexed changed; you can now just
  *see* it, and confirm the scan covered everything.


## v0.9.3 — The Verification Tree (new Step 6)

The paranoia check: proof of exactly what happens to every file, before the
copy runs. Optional — the copy step (now **Step 7**) works exactly as before.

- **`/verify` — the Verification Tree.** One row per *family*: on the right,
  the file(s) the copy step will actually write, with their destination path
  (`Photos/YYYY/MM/…`); on the left, **every original that rolls up to them** —
  the keeper as it sits in your source folders, near-duplicate members marked
  *skip*, and every byte-identical exact duplicate. The keeper appears on both
  sides by design: once among the originals, once as the copy-to-be.
- **Reconciliation strip** at the top proves the math per category:
  *indexed = will-copy + near-dup skips + exact duplicates + errors +
  unprocessed*, with a loud ✗ if it ever fails to balance and a warning count
  of undecided near-dup members (which WILL copy).
- **Real thumbnails** for every source file (lazy-loaded; click for a large
  lightbox view), full source path shown, and **📂 Open folder** /
  click-the-directory to open Explorer with the file selected.
- **Mark KEEP in the tree** — fix mistakes without redoing earlier phases:
  - an exact duplicate is promoted to a copyable file and safely inherits its
    canonical's resolved date (the bytes are identical, so the metadata is
    identical); filename clashes get the copier's existing `_1` suffix;
  - a skipped near-dup member is flipped back to keep;
  - both are undoable, and files already copied are locked against changes.
  Promotion never touches disk — it only edits the copy plan.
- Filters: photos/videos, only-families-with-duplicates (default), search by
  filename or source path (matches duplicates' paths too), sort by most
  sources or index order, 25–200 families per page.
- Performance: family assembly uses per-request indexed temp tables and a new
  `duplicate_of` index (auto-migrated) — pages render in ~¼ second on a
  90,000-file database.
- `/api/thumbnail/<id>` accepts `?s=` up to 1600px and now sends cache
  headers.


## v0.9.2 — Assigned dates travel with the file

- The copy phase now **embeds the resolved date into the copy's metadata**,
  but *only* for files whose date the app had to assign — Takeout JSON
  sidecar, filename pattern, filesystem mtime, or a manual edit in the
  review screen (`date_source` of `json` / `filename` / `filesystem` /
  `manual`). Files with a genuine embedded EXIF/container date are copied
  byte-identical, exactly as before. **Source files are never modified.**
- Photos get `AllDates` (DateTimeOriginal + CreateDate + ModifyDate);
  videos get `CreateDate` + `MediaCreateDate` + `TrackCreateDate`, falling
  back to `CreateDate` alone for containers without per-track atoms.
  Timestamps are written at **12:00 noon** so timezone reinterpretation
  can never roll the date to an adjacent day.
- Uses one persistent exiftool process for the whole run (`-overwrite_original`
  so no `*_original` litter, `-P` so file modification times are untouched).
- The manifest's `action` column now says `copied + date embedded`, or
  `copied (date embed failed: …)` for formats exiftool can't write (rare —
  e.g. some AVI/WMV); those files still copy and sort by folder normally.
- If exiftool isn't configured, copying proceeds as before with a single
  warning — nothing is blocked.
- New result counters: `dates_written`, `date_write_failures`.

## v0.9.1 — Panels that don't forget

- **Indexed by file type**, **Hashed by file type (quick-scan / full-hash)**,
  the photo panel's near-duplicate **hashed** column, and the **copied**
  columns now persist across page reloads and trips to the review screens.
  A new `/api/panels` endpoint rebuilds them from the database on every page
  load, so they only change when you actually re-run a step.
- Renamed the near-duplicate progress column from *scanned* to **hashed**
  (legend: *hashed / total per period*) to make clear it's the count of
  photos perceptually hashed in each year/month.
- Panel titles no longer say *(live)* — they're live during a run and
  permanent afterwards.

## v0.9.0 — Review overhaul: built for 10,000 files, not 10

### Two dedicated review screens
- Step 5 on the main page is now **two cards** — *Uncertain dates* and
  *Near-duplicate groups* — each with its own page, a **done / total counter**,
  and a progress bar. Counters update live and refresh the moment you return
  to the main page, so you always know the work you did was saved (it was:
  every click writes straight to the database).

### Uncertain dates (`/review/dates`)
- **Shift-click range selection**: click one row, shift-click another, and
  everything in between is selected — then one **Accept proposed dates**
  button marks the whole batch (500, 2000, whatever) as reviewed in a single
  save. No more clicking once per file when the filesystem date was the only
  option anyway.
- Rows are ordered filename-guesses first, then filesystem fallbacks, so
  ranges stay homogeneous; a source filter, a hide-reviewed toggle, and
  page sizes up to 5000 keep big libraries manageable.
- Individually edited dates still work per-row and count toward the same
  progress counter (they keep `source=manual`).

### Near-duplicate groups (`/review/dups`)
- **Biggest file is always leftmost**; sizes strictly decrease to the right,
  and the leftmost card is tagged *· biggest*. Every card now shows its
  **filename** (full path on hover) plus exact size.
- Groups are **sorted smallest-first** so the classic original+thumbnail
  pairs come before the messy many-member groups, each with a stable
  display number (#1, #2, …).
- **Keep biggest / Keep 2 biggest / Keep all** buttons per group.
- **Bulk operations**: shift-click group headers to select a run of groups,
  *or* type a number range (e.g. #1–#310) — then apply Keep biggest (or the
  others) to all of them server-side in one shot, even across pages.
- **📂 Open location** on every file opens Explorer with the file selected
  (Windows `explorer /select`, macOS `open -R`, Linux folder open).
- A group counts as *decided* once every member has an explicit keep/skip;
  decided groups get a badge and can be hidden with a toggle.

### Plumbing
- New `date_reviewed` column (auto-migrated on existing databases).
- New endpoints: `POST /api/review/dates/accept`,
  `POST /api/review/dups/apply` (group ids or ordinal range),
  `POST /api/open_location`; `/api/status` now carries review progress.
- Old `/review` URL redirects to `/review/dates`.

## v0.8.0

- **Renamed to Objectif.Resolve** — resolve decades of scattered, copied, and
  duplicated photos into one organized directory structure.
- **Dedicated Resume buttons.** Any phase that is stopped, errors out, or is
  interrupted by closing the app now shows a `⏵ Resume` button on its step
  (and `⏵ Resume Auto Run` picks up a stopped auto sequence from the exact
  step it was on). Interruption state is stored in the database, so it
  survives restarts and even hard kills of the app.
- **Resume actually works now** — three bugs fixed:
  - Stopping mid-hash used to wait for every in-flight file to finish
    (minutes, for multi-GB videos on a slow drive), during which clicking a
    Run button *silently did nothing*. Full-hashing now aborts within one
    1 MB chunk of a Stop, and a refused start shows a clear message instead
    of failing silently.
  - A stopped **date resolution** or **copy** run was incorrectly recorded as
    completed. Both now report their interruption properly.
  - Stopping **indexing** only skipped the current source directory and kept
    scanning the rest; it now stops everything (and no longer marks the phase
    done).
- **Photo and video dates split into two panels**: photos on the left edge of
  the page, videos on the right, each clearly labeled, with month rows shown
  as `03 · March`. Panels appear the moment date resolution starts (no more
  refreshing to see them) and update live.
- **Live per-file-type counters**: indexing shows a running count for every
  extension (`.jpg 12,431 · .heic 2,207 …`), and the dedupe step shows
  cumulative quick-scan and full-hash counts per file type as they happen.
- **Live progress everywhere**: the near-duplicate scan adds a `scanned /
  total` column per year and month to the photo panel; the copy step adds a
  `copied / total` column to both panels; the progress banner now shows
  `done / total` numbers for every phase.

## v0.7.0

- **Auto Run**: one button chains steps 1–4 (index → exact dedupe → date
  resolution → near-duplicate scan) using your saved settings, then stops
  before copying so you always review first. Stopping mid-chain is safe;
  every phase remains individually resumable.
- **Step status chips** on every phase — pending / running / done / error —
  persisted across restarts, and automatically reset to pending for indexing
  when new source directories are added.
- **Per-phase metrics**, recorded and shown under each step: elapsed time and
  files/sec throughput; reclaimable space (total size of redundant copies);
  quick-scan vs full-hash counts; date sources breakdown and the year span
  your archive covers; near-duplicate group and member counts; copied file
  count and gigabytes.
- Live "Reclaimable" counter on the dedupe step.


## v0.6.0

First public release.

- Five-phase pipeline: index → exact dedupe → date resolution → near-duplicate
  scan → copy. Every phase is resumable and nothing ever deletes or moves an
  original file.
- Exact duplicates decided by content (size → 256KB head hash → full SHA-256),
  never by size alone. Multithreaded hashing with an adjustable worker count.
- Large-video cap: skip full-hashing videos over a chosen size; suspected
  duplicates are parked in `Videos/Unsorted_Large` (all copies kept, named
  `NAME-1`, `NAME-2`, …) for manual review.
- Date resolution priority: embedded EXIF/video metadata → Google Takeout JSON
  sidecar (`photoTakenTime`) → filename date pattern → filesystem date →
  Unsorted. Parallel exiftool workers; a broken file can no longer stall the run.
- Near-duplicate photo detection across the whole library (perceptual hash +
  BK-tree), with adjustable sensitivity and a thumbnail review screen. All
  group members are kept unless manually skipped.
- Live console showing the exact file being processed, a Stop button with
  save-and-resume, a live year/month date sidebar, per-run stats, and an
  auditable copy manifest CSV.
- Five UI themes: Blueprint, Darkroom, Phosphor, Gallery (light), Midnight.
