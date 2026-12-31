# HAL - Technical Specification

## Full Flow Overview

```
VIDEO FILE DISCOVERED
        |
        v
    [SCAN PHASE]
        |-- Has .it.srt / .it.hi.srt already? → SKIP
        |-- Folder in exclude list? → SKIP
        |-- Italian audio track (ffprobe)? → SKIP (e.g. "La Battaglia di Algeri")
        |-- Cached as Italian-original (state["italian_original"])? → SKIP
        |-- Already asked/downloaded/failed (within cooldown)? → SKIP
        |-- TMDb original_language="it"? → SKIP + cache (e.g. "La Grande Bellezza")
        |
        v
    [AUTO-ENQUEUE FOR DOWNLOAD]
        |-- Multiple episodes in same series → 1 batch job + 1 "in coda" message
        |-- Single file → 1 single job + 1 "in coda" message
        |-- No user confirmation prompt — subs are always wanted.
        |   The cost gate is on Claude translation, asked later if only ENG was found.
        |
        v
    [STEP 0: CHECK LOCAL FILES]
        |-- Found .it.srt / .ita.srt in folder? → DONE
        |-- Found .en.srt / .eng.srt in folder? → "en_only" (ask to translate)
        |-- Found generic .srt? → Detect language:
        |     |-- Italian → Copy as .it.srt → DONE
        |     |-- English → "en_only" (ask to translate)
        |     |-- Unknown → Continue
        |
        v
    [STEP 1: TRY ITA — _try_save_ita(subdl, os_client, ...)]
        |-- Subdl ITA → validate_sync(min_score=800) → save .it.srt if OK
        |-- OpenSubtitles ITA → validate_sync → save .it.srt if OK
        |-- Returns True if .it.srt was saved with a good sync
        |
        v
    [STEP 2: ALWAYS TRY ENG TOO — _try_save_eng(...)]
        |-- Subdl ENG → validate_sync → save .en.srt if OK
        |-- OpenSubtitles ENG → validate_sync → save .en.srt if OK
        |-- Returns True if .en.srt was saved with a good sync
        |-- Runs regardless of whether ITA was found, so .en.srt is
        |   always available as a backup / for translation later
        |
        v
    [STEP 3: DECIDE OUTCOME]
        |-- ITA saved? → return True (notify "ITA scaricato" + ENG file if also saved)
        |-- Only ENG saved? → return "en_only" (notify "ENG salvato, tradurre?")
        |-- Neither? → return False (notify failure with trace)
        |
        v
    [TELEGRAM: ASK USER TO TRANSLATE]
        |-- Show cost estimate: "Tradurre in italiano? Costo: $X.XX"
        |-- User clicks "Traduci" → translate EN→IT (paid)
        |-- User clicks "Tieni ENG" → keep English only (free)
        |
        v (if user confirms translation)
    [STEP 4: CLAUDE TRANSLATION]
        |-- Read synced .en.srt
        |-- Translate EN→IT with Claude API (batches of 100 blocks)
        |-- Save .it.srt with SAME timecodes as synced .en.srt
        |-- Track cost in state.json → DONE
        |
        v
    FAIL: Mark as "failed", retry after 24h
```

## Subtitle Providers

### Subdl.com (Primary)
- **API**: REST `https://api.subdl.com/api/v1/subtitles`
- **Auth**: API key (free, via env `SUBDL_API_KEY`)
- **Search**: by film name, IMDB ID, TMDB ID, season/episode
- **Download**: ZIP files from `https://dl.subdl.com/subtitle/{id}.zip`, extracts first .srt
- **Advantages**: No VIP placeholders, real subtitles, 64+ languages
- **Rate limits**: Per API key
- **Episode matching**: Scoring system ensures correct episode is selected (+500 match, -1000 mismatch)

### OpenSubtitles.com REST API v1 (Fallback)
- **API**: REST JSON `https://api.opensubtitles.com/api/v1`
- **Auth**: API key via `Api-Key` header, obtained by registering a consumer at `/en/consumers`. Enable `dev_mode` for 100 downloads/day free.
- **Search**: `GET /subtitles` with any of `moviehash`, `imdb_id`, `query`, plus `season_number`, `episode_number`, `languages` (ISO-639-1 two-letter codes).
- **Download**: `POST /download {file_id}` returns a one-time signed URL; fetch the URL to get raw SRT bytes.
- **Advantage over legacy XML-RPC**: the REST API does NOT return VIP placeholder ads. This alone eliminates the main source of download failures.
- `OSClient._to_legacy` maps REST response items to the old XML-RPC field names (`SubFileName`, `MovieReleaseName`, `IDSubtitleFile`, `SubFormat`, `SubDownloadsCnt`, `SubRating`, `MatchedBy`) so downstream scoring code (`pick_best`, `_download_first_valid`) is untouched.

### TMDb (IMDb ID resolver)
- **API**: `https://api.themoviedb.org/3` (v3 key, passed as `api_key` query param).
- **Flow**: `tmdb_find_imdb_id(title, year, is_tv)` calls `/search/movie` (or `/search/tv`) to get a TMDb ID, then `/movie/{id}/external_ids` to extract the IMDb ID.
- **Used by**: `find_imdb_id`, as a fallback when no `.nfo` file provides an IMDb ID. Turns a dirty filename into a canonical `ttXXXXXXX` so both Subdl and OpenSubtitles can search reliably.
- **No-op if `TMDB_API_KEY` is empty** — the resolver returns `None` and callers degrade to name-based search.

## Key Components

### Media-Server Grace Window (`awaiting_media_server_subs`)
Emby downloads hash-matched subtitles for new videos by itself and saves them next to the video with the same `.it.srt` / `.en.srt` names HAL uses. To let it go first, `scan_missing` holds every newly seen video for `MEDIA_SERVER_SUB_GRACE_MINUTES` (default 30) before queuing it. The first sighting is stamped in `state["first_seen"]`; the stamp is dropped once the window has passed. If both subs appear during the window the video is never queued; if only one appears, or none, HAL runs its normal cascade afterwards. The "new film" Telegram announcement is not delayed. Videos already in `state["seen"]` when the feature was introduced are not held. Division of labour: Emby takes only perfect (hash) matches, HAL covers everything else with `validate_sync`.

### Italian Audio Detection (`has_italian_audio`)
Uses `ffprobe` to inspect audio stream metadata. Checks `language` tag for "ita"/"it"/"italian" and `title` tag for Italian keywords. Videos with Italian audio are skipped (no need for Italian subtitles).

### Italian-Original Detection (`is_italian_original`)
Complementary check that handles Italian-original films whose audio metadata lacks proper language tags (e.g. badly muxed downloads of "La Grande Bellezza"). Calls `tmdb_get_original_language(title, year)` and skips the file if TMDb reports `original_language="it"`. Result is cached in `state["italian_original"]` so subsequent scans don't re-query TMDb. Runs after `has_italian_audio` and after the state checks, so only NEW videos pay the API cost — and only once per file.

### Sync Validation (`validate_sync`)
Writes subtitle content to a temp path, syncs it via `sync_subtitle(min_score=SYNC_MIN_SCORE)`, and validates the score. If the score is too low (< 800 by default), removes the file and returns `{"ok": False, ...}`. This is the gate that decides whether an ITA sub is good enough to save or should be discarded in favour of an ENG fallback.

### Subtitle Sync (`sync_subtitle`)
Uses `ffsubsync` to align subtitle timecodes to the video's audio track via Voice Activity Detection. Analyzes when speech occurs in the audio and aligns subtitle timecodes accordingly. Calculates both time offset (seconds) and framerate scale factor for different video releases. Uses `os.system()` shell execution (not `subprocess.run` with pipes, which interferes with ffsubsync's `rich` library). Non-blocking: if sync fails, the unsynchronized subtitle is kept. Timeout: 5 minutes.

**Sync strategy:**
- **Downloaded EN subs**: Sync `.en.srt` to audio FIRST (with `min_score=1000` validation), THEN translate to `.it.srt` preserving synced timecodes. The `.it.srt` is NEVER synced separately.
- **Local `.en.srt` already present**: Skip sync (timecodes already match the video), translate directly.
- **Downloaded ITA subs**: Sync `.it.srt` directly to audio (no English intermediate).
- **Score validation**: ffsubsync returns a confidence score. Syncs with score < min_score are logged as warnings.
- **Wrong-film gate** (`subtitle_mismatch`, every sync): after the sync the last cue must end within the video length (ffprobe) +10% +5 s; a framerate change > 1% together with a shift > 30 s is refused when the score is below 2×`SYNC_MIN_SCORE` (a real PAL sync scores far higher). A refused sync returns `{"ok": False, "mismatch": reason}`: downloads are discarded like a low score; a translated sub that doesn't fit is deleted (with its .en.srt) and Valerio is told. Case that prompted it: a 93-minute film's sub synced with score 988 on a 12-minute short.
- **No name search without identification**: Subdl and OpenSubtitles search by name only when the film has an IMDb id (nfo or TMDb). Unidentified videos get the hash search only.
- **Protected folders** (`is_protected`): `PROTECTED_FOLDERS` (Valerio's shorts *Non fa ridere (2026)* and *Caramella (2025) [tmdbid=1759979]*) or any film/series folder holding a `.hal-ignore` file. The scanner never asks about them (they count as excluded) and `do_download`, `sync_subtitle`, translation, `/sincronizza` and `/pulisci` never touch their subtitles.
- The `/sync` command re-syncs existing `.it.srt` files on demand.

### Two-Phase Download (Free + Paid)
Download and translation are separated into two phases:
1. **Phase 1 (Free)**: Search and download subtitles. ITA subs saved directly. EN subs saved as `.en.srt` and synced to audio.
2. **Phase 2 (Paid, user-confirmed)**: Translate EN→IT with Claude API. Cost estimate shown BEFORE user confirms. User can keep EN-only for free.

This prevents accidental spending on Claude API translations.

### Dual Subtitle Save
When translating English subtitles, both versions are saved:
- `video.en.srt` — original English (synced to audio)
- `video.it.srt` — Italian translation by Claude (same timecodes as synced EN)

### VIP Placeholder Detection (`is_placeholder_sub`)
Rejects fake subtitles by checking for known ad patterns ("opensubtitles", "vip member", "osdb.link"), fewer than 3 blocks, or single blocks spanning >10 minutes. `_download_first_valid()` tries up to 5 results before giving up.

### Forced/Signs-Only Sub Rejection
Subtitles that only contain foreign language signs or forced dialogue (e.g. `eng-forced.srt`) are rejected:
- **Scoring penalty**: -200 points for subs with "forced", "signs", "songs" in release name
- **ZIP extraction**: Prefers non-forced `.srt` files within ZIP archives
- **Block count check**: Rejects downloaded subs with fewer than 10 dialogue blocks

### Episode Matching (Subdl Scoring)
When searching for series episodes, the scoring system ensures the correct episode is downloaded:
- **Correct episode** (e.g. S01E01 sub for S01E01 video): **+500 points**
- **Wrong episode** (e.g. S01E08 sub for S01E01 video): **-1000 points**
- This prevents downloading a random episode's subtitles

### Filename Parsing (`parse_video`)
Extracts `{type, name, year|season+episode}` from the basename:
1. **Scraper noise stripping** (`_strip_scraper_noise`) — removes leading tracker/scraper prefixes via two regexes applied in a loop: domain-like prefixes (`www.SceneTime.com -`, `rarbg.to.`) and bracketed tags (`[YTS.MX]`, `(RARBG)`). Loops until stable to handle chained prefixes.
2. **Series regex** — `(.+?)[.\s_-]+[Ss]\d+[Ee]\d+` for `SxxEyy` patterns.
3. **Movie regex** — `(.+?)[.\s_-]*\(?(\d{4})\)?(?:[.\s_\-)\]]|$)` supports year with or without parentheses, with or without trailing separator. Crucial for files like `Title (2002).mkv` where `)` is not a separator.
4. **Fallback** — strips common quality/codec tags (`720p`, `x264`, `bluray`, etc.) and returns `type: "unknown"`.
5. **Title normalization** (`_clean_title`) — converts dots/underscores to spaces but preserves internal hyphens (so `Punch-Drunk` is not split).
6. **Edition stripping** (`_strip_edition`, films only) — drops a trailing edition written before the year (`Argo Extended Cut (2012)` → `Argo`), which made TMDb find nothing. Never empties a title, and leaves `Final Cut` alone because it is also a real title.

### English Sub Discovery (`find_english_sub`)
Checks for an existing English subtitle file alongside the video, trying the common suffixes in priority order: `.en.srt` → `.eng.srt` → `.english.srt`. Used everywhere the code needs to look up an English sub (translate prep, batch translate, cost estimation, single-job worker fallback). Centralising this in one helper prevents the class of bugs where a file saved by Radarr/Sonarr as `.eng.srt` is missed by code that hardcodes `.en.srt`.

### IMDB ID Discovery (`find_imdb_id`)
Two-step resolver:
1. **`_find_imdb_id_from_nfo`** — reads `.nfo` files (Sonarr/Radarr) in the video's directory and parent directory, extracts IMDb ID via regex `tt\d{7,}`.
2. **`tmdb_find_imdb_id`** (fallback) — if no `.nfo` is found, uses `parse_video` to get cleaned title + year, queries TMDb, and returns the IMDb ID.

Used by both Subdl and OpenSubtitles for accurate search. Having an IMDb ID routes around messy filenames entirely.

### Search Query Generation (`get_search_queries`)
Returns a deduplicated list of search terms:
1. Name from filename (e.g. "Pluribus")
2. Series folder name (e.g. "PLUR1BUS")
3. Cleaned folder name, alpha-only (e.g. "PLURIBUS")

### OpenSubtitles Quota Tracking
`OSClient.downloads_remaining` is populated from the `remaining` field returned by `POST /download`. The value is appended to the search trace as a `{"_quota": N}` entry and rendered by `format_search_trace` as a final line (`📊 OpenSubtitles download rimanenti: N`). Visible in Telegram failure messages so the user can tell if a failure was caused by quota exhaustion vs. no subs available.

### Claude API Cost Tracking
Each translation tracks `input_tokens`, `output_tokens`, and cost (USD) in `state.json`. Accessible via `/costs` Telegram command. Pre-translation estimate shown on Telegram before user confirms.

## Telegram UX

### Notifications
- **Auto-enqueue on scan**: scan results are automatically queued for download — no "Scarica?" prompt. The bot sends one "⬇️ Scaricando sub per ..." message per video / per series and updates it in place when the download completes (✅ ITA / 🇬🇧 ENG-only / ❌ failed).
- **Cost gate stays**: when only an ENG sub is found, the user is asked whether to translate via Claude (cost shown). This is the only confirmation prompt the bot still issues.
- The legacy `ask_user` and `_send_batch_message` keyboards are still in the codebase for `/sub` manual searches (`search_and_offer`) but are no longer triggered by the periodic scan.

### Two-Phase Batch Flow
1. User clicks "Scarica tutti (9)" → downloads EN subs (free)
2. Bot shows summary: "🇮🇹 3 ITA found, 🇬🇧 6 EN only. Tradurre? Costo: $0.57"
3. User clicks "Traduci in italiano ($0.57)" → translation starts
4. Or clicks "Tieni solo ENG" → keeps English subs only (free)

### Batch Progress
Single message updated in-place with progress bar:
```
⬇️ Scaricando sottotitoli...
[▓▓▓▓░░░░░░] 40%
📊 4/10 — 🇮🇹 2 | 🇬🇧 1 | ❌ 1
```

### Download Queue
All download/translate requests go through a thread-safe FIFO queue processed by a background worker. Supports job types: `batch` (download), `translate` (EN→IT), `single` (individual film). Queue position shown when multiple jobs are pending.

### Manual Search
Type any text in Telegram to search. Handles dots/underscores in filenames (e.g. "Pluribus S01E01" matches "Pluribus.S01E01.720p.x264-FENiX.mkv").

## Telegram Bot Commands
| Command | Description |
|---|---|
| `/status` | Pending/downloaded/failed counts |
| `/scan` | Force manual scan |
| `/costs` | Claude API translation costs |
| `/cleanup` | Remove placeholder subtitles |
| `/excludes` | List excluded folders |
| `/reset` | Clear state cache |
| `/help` | Help |
| `/sync [name]` | Sync all/matching .it.srt to video audio |
| `/subeng <name>` | Dedicated English-sub search for videos matching `<name>` — see "English sub search (`/subeng`)" below |
| `/translate <name>` | For videos matching `<name>` with an English sub (`.en.srt`, `.eng.srt`, `.english.srt`) but no `.it.srt`, sync each EN sub to audio and then ask the user to confirm the EN→IT translation (Claude). Reuses the batch translate flow. |
| `/delete <name>` | List all subtitle files (`.it.srt`, `.ita.srt`, `.en.srt`, `.eng.srt`, `.english.srt`, `.italian.srt`, `.it.hi.srt`) for videos matching `<name>` and offer a confirmation. On confirm: deletes the files, removes the videos from `state["downloaded"]` and `state["asked"]`, and re-queues each video for a fresh download. |
| `/sub <name>` | Manual library search by title (was `/cerca` pre-multi-source) |
| `/cerca <title [year]>` | Multi-source film download — see "Multi-source download (`/cerca`)" below |
| `/scarica <name [year]> [--lang CODE]` | Request a new film via Radarr with optional language filter (see "Language-targeted download" below) |
| `/ita <name [year]>` | Shortcut for `/scarica ... --lang ITA` |
| `<text>` | Search for videos matching text |

### English sub search (`/subeng`)

`/subeng <name>` (aliases `/eng`, `/en`) is the English-side counterpart of the automatic ITA cascade. Everywhere else the `.en.srt` is a by-product of `do_download()`, which cannot be reached once a video already has a subtitle: STEP 0 returns early on an existing sub, and `search_and_offer` filters out anything with an `.it.srt`. `/subeng` closes that gap.

- **Scope** — operates on every video matched by `find_videos_by_name(query)`, **regardless of whether an `.it.srt` exists**. The Italian sub is never read, written or deleted.
- **Provider cascade** — reuses `_try_save_eng()` unchanged: Subdl EN → OpenSubtitles EN → `validate_sync()`. The score gate is not bypassed; a candidate below `SYNC_MIN_SCORE` is discarded like anywhere else.
- **Existing-sub prompt** — if any match already has an English sub (`.en.srt`, `.eng.srt`, `.english.srt`), nothing is downloaded until the user answers an inline prompt: `[🔄 Sostituisci (n)]` re-searches every match, `[⏭️ Salta esistenti (n)]` processes only the ones without an English sub. The pending set is stored in `batches.json` under `{"type": "subeng", "query", "paths", "missing"}` and the choice comes back as the `subeng_replace` / `subeng_skip` callbacks, which re-queue the job with an explicit `paths` list.
- **Non-destructive replace** (`replace_english_sub`) — `validate_sync` writes its candidate directly to the destination and deletes it when the score is too low, so replacing in place would destroy a sub the user already had whenever the new one turns out to be bad. The previous file is therefore copied to a temp file first and restored if the search errors, finds nothing, or fails the sync gate. On success a differently-named predecessor (`.eng.srt` / `.english.srt`) is removed so the media server is not left with two English tracks.
- **Queue** — job type `subeng`, carrying `query` plus an optional `paths` list; shown in `/coda` as `🇬🇧 sub ENG <query>`. No `state.json` mutation: English subs are not tracked in `state["downloaded"]`, so the job needs no state handoff between threads.
- **Cost** — free. Only provider search and `ffsubsync` run; no translation is triggered, so no cost gate applies.

### Multi-source download (`/cerca`)

`/cerca <title [year]>` is an alternative to `/scarica` for films that are not easily found on the configured Radarr indexers. The bot searches the **Internet Archive (`archive.org`) and YouTube in parallel**, downloads the chosen result, remuxes it to MKV and installs it under `/media/films/<Title (Year)>/<Title (Year)>.mkv` — the same layout Radarr/Emby/Jellyfin expect, so the file is picked up automatically.

- **Aliases**: `/search`, `/find`.
- **Sources**:
  - **archive.org**: `advancedsearch.php` with `mediatype:movies`, followed by a `/metadata/<id>` call per result to find the best video file. Prefers MP4 over MKV/WEBM/AVI; bigger files within a format are preferred (better encode). The picked file's `width`/`height` / `format` / `bitrate` is inspected to attach a real `resolution_label` (`2160p` / `1080p` / `720p` / `480p` / `360p` / `None`). The picker uses the readable `metadata.title` from `/metadata/<id>` rather than the ugly slug identifier.
  - **YouTube**: `yt-dlp ytsearchN:<query> --flat-playlist` for the fast initial sweep. For the top 5 candidates the bot then runs a parallel (`ThreadPoolExecutor(max_workers=4)`) `yt-dlp --skip-download --print '%(height)s|%(format_id)s|%(filesize_approx)s'` to discover the real resolution of the best stream. Cookies file (`YT_COOKIES_FILE`, default `/config/secrets/yt_cookies.txt`) is passed when present to bypass age-gates and consent walls; missing cookies degrade silently (fewer results, no hard error).
- **Filters**: YouTube results outside the `60–240 minute` band are dropped (clips, trailers, live streams). Sub-720p / unknown-resolution results are still shown but tagged `⚠️ Bassa qualità`. Any result whose title matches a `_CERCA_PENALTY_PATTERNS` rule that fires `trailer` / `clip` / `behind-the-scenes` / `making-of` / `commentary` / `preview` / `scene` is dropped from the picker entirely (score `< -1500`).
- **Scoring + ordering**: every surviving candidate is run through `score_result(result, tmdb_runtime_min)`. The score combines penalty/bonus patterns (`rescored: -500`, `fan edit: -700`, `recut: -400`, `extended: +100`, `director's cut: +100`), source rank (archive > YouTube), resolution rank (2160p > 1080p > 720p > 480p), file size (capped at 5 GB; bigger == suspect), and duration coherence with TMDb's reported runtime (±5 min → +30, ±15 min → +10, off by 30+ min → -15). Results are sorted by score DESC so the cleanest, most-likely-the-actual-film entries appear first.
- **Confirmation card**: shows the TMDb director (when resolved via `tmdb_get_movie_details`), the real resolution, file size and the readable archive.org metadata title. Results flagged by penalty patterns get an inline `⚠️ Possibilmente versione alternativa: 🎵 rescored / ✂️ fan edit / …` warning line so the user sees the caveat BEFORE confirming.
- **Flow**: TMDb disambiguation (best match) → TMDb runtime + director lookup → parallel search archive.org + YouTube → YouTube resolution enrichment → penalty filtering + score sort → consolidated picker → confirmation card → instant `⬇️ Avvio download…` feedback edit BEFORE enqueueing the job → download (progress bar) → ffmpeg `-c copy` remux to MKV → move into the library folder → Radarr `DownloadedMoviesScan` trigger.
- **Encoding policy**: **remux only** (`ffmpeg -c copy`). No re-encode. If the source is already MKV, the remux step is skipped.
- **State**: a short-lived `pending_cerca` namespace in `requests.json` keyed by film hash holds the picker results between step 1 and step 3, plus the resolved `director`, `tmdb_runtime_min`, `downloading_idx` (idempotency guard) and `last_grab_at` so the user can take their time.
- **Idempotency**: `cerca_grab` callbacks are idempotent per session. The first click sets `downloading_idx` on the pending entry and edits the message to `⬇️ Avvio download…` BEFORE pushing onto the queue. Subsequent clicks for the same result while the worker is still busy answer with `⏳ Download già in corso` and do nothing else. The guard is released on download success (entry removed) or failure (`downloading_idx` reset, picker reopened via inline `↩️ Cambia fonte`).
- **Retries**: archive.org downloads retry on transient 5xx and transport errors with exponential backoff (2 s / 5 s / 10 s — four attempts total). Hard failures (404, 403) fail immediately. YouTube downloads do not retry — yt-dlp already handles its own internal retries.
- **Errors**: any failure (network, yt-dlp missing, ffmpeg failure, disk full, library not writable) surfaces as a friendly Telegram message — no stack traces. The temp dir is wiped in all paths. After a failed `cerca_grab`, the error card includes an inline `↩️ Cambia fonte` button that reopens the picker so the user can fall back to the other source.

### Plain phrases (`handle_free_text` → `understand_phrase`)

A message with no slash and no link goes to `handle_free_text()` (main thread). `understand_phrase(text, library, calls)` is pure: local regex rules, no LLM, no network. It returns `{question, run, options}`, or `None` when the text is not a request it knows (→ `propose_for_text`).

- **`run: true`** — the command only reads, so it starts at once: `/costi`, `/coda`, `/lista`, `/falliti`, `/stato`, `/aiuto`, `/bandi`, `/regione`, `/conosco`, `/motore`, `/copione` (its list), `/lezioni`, `/statistiche`, `/segui info`, and `/sub` only when the phrase names subtitles and a title.
- **`run: false`** — the options become buttons (`nl_go:<key>:<i>`, `nl_cancel:<key>`), stored for 2 days in `requests.json → pending_phrases`. A tap removes the entry first, so a second tap does nothing. No options = HAL only asks for the missing title.
- **Same code path** — `_run_phrase_option` calls the handler from the `COMMANDS` registry. `_PHRASE_COMMANDS` is the closed list of reachable commands; `/reset`, `/ritraduci` and `/pulisci` are not in it because they delete without asking.
- **Titles** — `library_index()` lists film and series folders. A message that is itself a library title is never read as a request ("CODA", "Trova l'infiltrato"). Library commands get the folder name as query; `SxxEyy` narrows it to one file (an episode that is not there is said, never widened to the series); a year picks between films with the same title. If the title is unknown, HAL says so and offers `/scarica`.
- **Calls the radar follows** — `followed_calls()` reads their titles from Turso before each phrase (4 s timeout, at most every 10 minutes, last known titles on failure, none without `TURSO_*`). A phrase that names one by a distinctive word ("Solinas", "Keep Rolling") and asks something runs `/segui info <title>`; "lascia perdere…" and "ho mandato…" become a button for `/segui lascia` / `/segui inviato`. "Segui <name>" becomes a button for `/segui <name>`: the radar looks the name up in the calendar, in its own list and then on the web (`calendar_watch.follow_by_name`). Requests to download and phrases about subtitles are never read this way, and a library title wins over a call with a word in common. The radar writes the answer (`calendar_watch.reply`).
- **Deleting** needs the whole remaining text to be one library title: "cancella Dune Parte Due" must never offer to delete "Dune". `/cancella` and `/rimuovi` then ask their own confirmation.
- **Everything else** (`propose_for_text`) — only answers and asks, never starts a search. A library title, or a sentence that names one → whether it has Italian subs, with buttons that fit (`/sub` if some are missing, `/sincronizza` if some exist, `/scarica` for films); protected works get no buttons. Part of several titles → the list (max 10) and one button for all. Greetings → a short answer. Otherwise "Non ho capito", with `/scarica <text>` and `/aiuto` as buttons. Text that may hold a secret is neither repeated nor stored.
- **Not read** — messages over 160 characters or on several lines: HAL asks for one request on one line.
- **Learning** — a sentence of 3+ words that is not understood and names no library title is appended to `unknown_phrases.json` (last 200; skipped when it has a 20+ character token or words like password/token/chiave). Never logged.

### Pasted links (`handle_pasted_link` → `do_link`)

A free-text message containing a link (`http(s)://` or `magnet:`) is not a library search: the main thread replies `🔗 Guardo il link…` and queues a `link` job. The original message casing is kept (URL paths are case-sensitive). Text next to the link is a user hint (`Title`, `Title 1999`, `Title (1999)`) and beats anything read from the page.

- **No-command router** (`handle_pasted_link` → `route` job → `do_route_link`; forwarded posts via `handle_forwarded_message`, never straight to the radar): `links_in_text` (max 5 links, the rest is Valerio's note; `route_category_hint`: the words produzione/distribuzione). `analyse_link` reads but never downloads: magnet/.torrent/YouTube/file host (`find_resolver` + the file list, `_describe_files`: films recognised, total size; resolver errors and transfer.it passwords are said) → film first; `.pdf` → script (call if bando words); X post → its file/YouTube links, else its text; other pages → `probe_link` + `parse_page` (title, og/meta description, text). Social profiles (Instagram, LinkedIn, Facebook, Linktree) unreadable without login → "non si legge senza login, ma posso cercare il sito della casa", house first. Page text → `classify_link_text` (`ROUTER_MODEL`, OpenRouter, reasoning low, max 400 tokens, temperature 0): system prompt says the `<page>` block is untrusted data, answer `{label, confidence, summary}`; the summary is HTML-escaped. Confidence ≥ 0.5 marks the destination with ✓; otherwise only the zero-cost keyword guess (`_keyword_guess`) can mark one. `pending_routes[key]` (2 days) + buttons `rt_go:<key>:film|call|house|script`, `rt_cancel:<key>`; each calls its command's code: film → `link` job (note passed only if it has a year), call → `_cmd_segui(url context note)`, house → `_cmd_casa(url [produzione|distribuzione])`, the word only if the note has it, script → `_cmd_copione(url)`. Commands that take links get the text as typed (`raw_arg`). PDF in chat → `rt_pdf` / `rt_pdf_no`.
- **Routing** (`do_link`, from `/link` or the router's film button): magnet / `.torrent` → Radarr. Otherwise the link is expanded (`resolve_short_link`: t.co, bit.ly & co., first redirect only, max 5 hops, every hop checked), checked (`check_url_safe`), then: YouTube → `_link_route_youtube`; X status → `_link_route_x_post`; a known service → its resolver (`LINK_RESOLVERS`) → `_offer_files`; anything else → `_link_route_unknown` (direct file? video links on the page? a known-but-unsupported file host → say so by name; else the page names a film → Radarr).
- **Resolvers** (`LINK_RESOLVERS`, first match wins), each returning `_file(...)` dicts (`service`, `name`, `url`, `size`, `content_type`, `method` http|mega|youtube, `refresh` for one-time links, `headers`, `subtitles`):
  - Google Drive — folders via `embeddedfolderview?id=` (videos + `.srt/.ass` kept as subtitles); files via `resolve_drive_download` (one-byte probes; the big-file `download-form` with its `uuid` is submitted; "Quota exceeded" → `ResolverError("quota")`). HAL never splits downloads into ranged chunks to get around Drive's daily limit.
  - Dropbox — `dl=1`; folders (`/sh/`, `/scl/fo/`) are refused because Dropbox serves them as zip.
  - OneDrive / 1drv.ms — `api.onedrive.com/v1.0/shares/u!<base64url>/driveItem?$expand=children`; SharePoint → `download=1`.
  - transfer.it — MEGA's transfer service (`resolve_transferit`): the link holds only a 12-char handle `xh`. `bt7.api.mega.co.nz/cs` `a:xi` (without `x=`) says if a password is needed; `a:f,c:1,r:1` with `?x=<xh>[&pw=]` lists nodes with their AES keys in the clear; names are decrypted from the attributes (AES-128-CBC, IV 0, `MEGA{` canary) by the `openssl` binary; `.srt/.ass` become subtitles. Download (`download_transferit`): `a:g` → `https://…userstorage.mega.co.nz/dl/…` streamed through `safe_urlopen` into `openssl enc -d -aes-128-ctr` (key = XOR-folded node key, IV = key words 4–5 + zero counter) into quarantine, capped like `stream_download`, then the usual checks. Errors: -8 expired, -9/-2 not found, -16 blocked, -17/-4 and HTTP 509 quota (`transfer_quota`), -18/-3/-6 busy, -11 private. Password: -14 or `xi.pw` → `TransferItPassword` → `pending_transferit_pw` (15 min) and a request in chat; the next plain message is deleted at once (`handle_transferit_password`), turned into the PBKDF2-SHA256 token (100 000 rounds, salt = last 6 bytes of `xh` ×3), checked with `a:xv` (`transferit_pw` job) and kept only in memory (`_transferit_pw`); "annulla" or a link cancels. The password itself is never stored, queued or logged.
  - MEGA — size from `g.api.mega.co.nz/cs` (`a:g`); names are encrypted, so the file is downloaded and decrypted by `megadl` (megatools, apt) and its name checked afterwards. Folders need an account → refused.
  - MediaFire (file page link, folders via `folder/get_content.php`), pixeldrain (`/api/file/<id>/info`, `/api/list/<id>`), gofile (guest token + website token, `Cookie: accountToken`), WeTransfer (`prepare-download`, then a fresh `direct_link` per file), archive.org (`_archive_item`), direct video paths.
  - Generic fallback (`find_video_links_in_page`): `<video>/<source>`, `og:video`, links to video files and links saying "download"/"scarica", max 8, each probed once with one byte; kept only if the answer is a video. Such files are always confirmed by Valerio (`service` check).
- **YouTube** (`youtube_target`, `youtube_info` = `yt-dlp -J --skip-download`, cookies from `YT_COOKIES_FILE`): playlist/channel → up to 5 `link_src` buttons, never bulk; live/upcoming → refused; private, age-restricted without cookies, members-only, unavailable → the reason (`_YOUTUBE_ERRORS`). Duration ≥ `YOUTUBE_FILM_MIN_SECONDS` (40 min) and no trailer/review/clip words in the title → film: identified from the title (`youtube_title_hints`) and description, downloaded with `download_youtube` into quarantine, then the same checks. Otherwise → TMDb candidates with "🔎 Cerca su Radarr" (`radarr_pick`) buttons.
- **Finding the film**, strongest evidence first (`identify_film_in_page`): TMDb/IMDb id in the URL → a single schema.org `Movie` in JSON-LD → a single TMDb/IMDb link in the page → LLM extraction (`ask_llm_for_films`, `CLAUDE_POLISH_MODEL` via OpenRouter) → `Title (Year)` in the page title. For files: user hint > file name (`parse_video`; episodes refused) > the post / page / video description. X posts are read through `publish.twitter.com/oembed`.
- **Matching** (`match_films_on_tmdb`): *confident* only with one explicit id, or one title hint whose top TMDb result has the same title (or original title) and year ±1, with no other result sharing title and year. Otherwise up to 5 candidates as buttons; nothing is downloaded before the pick.
- **Several films in one link** (`_offer_files` → `identify_films_in_files`, any resolver, no user hint): each video is identified from its file name; when ≥ 2 different films are confidently recognised, `_offer_film_batch` replaces the "which file" question. One entry per film (largest file wins), unrecognised files named but not offered, subtitles matched by name stem or title (`_subtitles_for_video`), "già in libreria" from Radarr's movie list or a video in `/media/films/<Title (Year)>/` (`_film_in_library`; such films cannot be selected and are left out of "Tutti"). `pending_links[key] = {batch, selected, page, …}`; buttons `link_bsel:<key>:<i>` (toggle), `link_bpage:<key>:<p>` (6 per page), `link_bgo:<key>:0|1` (chosen / all new), `link_cancel`. `do_link_batch` (`link_batch` job) checks free space for the whole choice (size ×2 when not MKV, + 2 GB) and refuses with the list still open; then one film at a time through `_download_film_to_library` (same review, quarantine, checks and install as a single film; a video under 20 min is dropped, not held), progress "🎞 Film n di N" + bar in the same message, and a final summary. Quota, busy, expired or blocked stop the rest.
- **Pages / X / torrents** → `pending_radarr["candidates:<hash>"]` exactly as `/scarica`; confident → `do_scarica_releases` (the user still picks the release — no auto-grab).

#### Safety checks (every link, every resolver, the fallback)

1. **Network** (`check_url_safe`, `safe_urlopen`): http/https only; Docker service names (`_INTERNAL_HOSTNAMES`), single-label hosts and `.local/.lan/.internal…` refused; literal IPs and every DNS answer must be global (no 127/8, 10/8, 172.16/12, 192.168/16, 169.254/16, ::1, fc00::/7, fe80::/10, multicast, IPv4-mapped). Re-checked on every redirect (`_SafeRedirectHandler`, max `LINK_MAX_REDIRECTS` = 5) and every short-link hop.
2. **Name** (`clean_file_name`, `file_name_kind`): path components, `../`, `\` and control characters stripped; only mkv/mp4/avi/m4v/mov (srt/ass as subtitles); executables/scripts and double extensions (`.mkv.exe`, `.exe.mkv`) refused; archives (zip/rar/7z/…) refused with the reason.
3. **Headers** (`fill_file_details` one-byte probe → `review_file`): `text/html` and executable types refused; `video/*` or generic binary with a video name ok; anything else asks. Size < 50 MB or unknown → ask; > `LINK_MAX_DOWNLOAD_GB` (env, default 40) → refused; free space on the library disk must cover the file (twice if it needs a remux) + 2 GB.
4. **Confirmation**: verdict `confirm` (or an ambiguous film) → summary (service, file name, size) + `link_pick` "⬇️ Scarica: …" / `link_cancel` buttons, nothing downloaded first. Verdict `ok` + confident film → download right away; the progress message still shows name, size and service (YouTube: duration and resolution).
5. **Quarantine** (`do_link_download`): `/media/films/.hal-incoming/link_*`; the stream is capped at the declared size (+1%) or the maximum (`stream_download`).
6. **After download** (`verify_downloaded_video`): magic bytes (Matroska `1A45DFA3`, `ftyp` at offset 4, `RIFF....AVI `; YouTube output skips this), `ffprobe` must see a video stream; duration < 20 min → the file waits in quarantine with `link_keep` "📥 Mettilo in libreria" / `link_cancel` buttons (`link_install` job).
7. **Failure**: the quarantine folder is deleted, Valerio is told which check failed, nothing reaches the library, nothing downloaded is ever executed.
8. **Logs**: `link: review host=… size=… type=… checks=… verdict=…`, `link: verified host=… magic=… duration=…`; never full URLs, tokens or keys.

Install: `remux_to_mkv` if not MKV (no re-encode), `install_to_library(..., folder_name=<Radarr folder>)` + `DownloadedMoviesScan`; subtitles from the same folder saved as `<film>.<lang>.srt|ass`. The film is added to Radarr without search first; if Radarr already has a file, HAL stops.

### Course lessons (`/lezioni`)
- Lists `NN - title.mp3` files in `LESSONS_DIR` (default `/config/lezioni`); other names are ignored, so a partial download never shows up.
- Courses: MP3s directly in `LESSONS_DIR` are the main course (`MAIN_COURSE_NAME`); every subfolder with lessons is another course, named after the folder (`la-tecnica-nutshell` → «La tecnica nutshell»), with its own numbering, `.fatte.json` and `.fatte-sito.json`. With more than one course `/lezioni` first asks which (`les_list:<ref>`); `/lezioni <part of the name>` skips the question. In button data a lesson of the main course is `<n>`, of another course `<key>/<n>`, where `key` is a hash of the folder name matched against the folders on disk.
- Callback `les_send:<number|all>` is matched against the listing (never used as a path) and queued on `lesson_queue`; `_lesson_worker` uploads with `sendAudio`, one at a time, with the duration from `ffprobe`. Limit 50 MB (Bot API).
- Done lessons: `les_done:<n>` / `les_undo:<n>` (button under each sent audio, swapped in place with `editMessageReplyMarkup`) write `LESSONS_DIR/.fatte.json`, from the main thread only. `/lezioni` hides them; `/lezioni tutte` lists everything with ✅; «Mandale tutte» is `les_send:todo` or `les_send:every` accordingly. HAL never writes to the course site. `LESSONS_DIR/.fatte-sito.json` (numbers ticked on the site, written over ssh by the Mac's nightly `tools/lezioni_audio.py --sincronizza`) counts as done too; «↩️» on one of those only answers that it must be unticked on the site.
- HAL never downloads lessons: `tools/lezioni_audio.py` does, on the Mac.

### Script translation (`/copione`)

Manual only: no folder watching, nothing translated without the button.

- **Sources**: PDFs directly in Drive folder `SCRIPTS_FOLDER_ID` ("Projects › Scripts - da leggere"), listed with `drive_list_scripts` (newest first, paged 8 per page), plus the last PDF sent in the chat (`requests.json["script_inbox"]`, kept 2 days; a `/copione` caption starts at once). Epub is not supported.
- **Drive access**: OAuth "Desktop app" client (`GDRIVE_CLIENT_ID/SECRET`), scope `auth/drive` (drive.file cannot add files to a folder HAL did not create; drive.readonly cannot write). Consent link with PKCE + `state` (valid 30 min, pending verifier in `secrets/gdrive_pending_auth.json`, 0600). Google redirects to `http://127.0.0.1:8765/`; the user pastes that address in the chat, `handle_oauth_return` deletes the message, checks `state`, exchanges the code and keeps only the refresh token in `GDRIVE_TOKEN_FILE` (0600). `invalid_grant` on refresh deletes the token and asks to reconnect. Tokens, codes and Google response bodies are never logged. HAL only reads inside the scripts folder and only writes into its `Traduzioni` subfolder (same-named file is replaced); it never deletes or shares.
- **Flow**: `/copione` → list (`scr_pick:<key>:<idx|c>`, `scr_page`, `scr_cancel`) → `script_prep` job: download (≤ `SCRIPT_MAX_BYTES`), `%PDF-` magic check, `extract_pdf_layout`, `analyze_script_layout`, `≤ SCRIPT_MAX_CHARS`, language guess, estimate → message with pages, characters, direction, cost and `scr_go` / `scr_cancel` → `script_translate` job → PDF → Drive link button (or `sendDocument` when Drive is not connected or the upload fails). Progress edits the same message. Jobs run on their own `script_queue` thread so they never wait behind film downloads. Pending entries live in `requests.json["pending_scripts"]` (2-day expiry); work files in `SCRIPT_WORK_DIR/<key>`, removed at the end.
- **Reading** (`extract_pdf_layout`): PyMuPDF in a child `python3 -I` process (1.5 GB memory, 120 s CPU, 180 s wall, ≤ `SCRIPT_MAX_PAGES`, refuses encrypted files) returns positioned spans `[x0, y0, x1, y1, size, bold, text]` per line plus thin horizontal rules (underlines). Hidden text that `pdftotext` would dump (e.g. another script left in the file) is not read.
- **Blocks** (`analyze_script_layout`): spans grouped into visual rows by height, rows split into runs where spans are > ~2 characters apart (letter-spaced titles joined), identical duplicated spans read once. A page with two different texts in the same place is not read (`overlap_pages`). Page numbers (top/bottom band), `(MORE)`, `CONTINUED` and lines repeated at the same height on ≥3 pages and half the pages are dropped; scene numbers are runs sharing a heading's row (or a leading/trailing number in the heading). Each page's left margin is the mode of its parity (odd/even pages differ). Indent in characters from that margin: < 5 heading (bold or INT./EXT.…) / transition / action; otherwise transition (`CUT TO:`…), paren (starts with `(` or continues one), character (≥ 18, uppercase), dialogue. A new block starts on a kind change, a gap > 1.6 lines, or every heading/character/transition. Blocks before the first scene heading are `title` (kept at their own x). Measures kept in `meta`: page size, font size, leading, char width, left margin, indent per kind, wrap width per kind (95th percentile of line lengths on story pages, default action 61 / dialogue 40 / paren 26), top/bottom of the text, scene-number and page-number positions. Saved as `script.json` in the work dir.
- **Language**: stop-word count (`detect_script_language`); `it → en`, anything else → `it`.
- **Translation** (`translate_screenplay`): segments (heading, action, transition, each dialogue line and parenthetical). Repeated headings, parentheticals and transitions, and any repeated segment of ≤ 20 characters ("Huh?", "(pause)"), are sent once and the translation reused (`unique_segments`); longer dialogue is always translated in place, since lei/tu depends on who speaks. Chunks of ~18000 characters (`SCRIPT_CHUNK_CHARS`), cut at a scene heading after 60%. Compact format: input lines `id|K|SPEAKER|text` (K = L line, A action, H heading, P paren, T transition), answer lines `id|translation`; a line without an id continues the previous one, an echoed `K|SPEAKER|` is stripped. System prompt with direction, rules, an example, title and character list; the last 8 translated lines (`source => translation`) and the current scene heading as continuity context. The PDF text sits only in the user message between `<segments>` tags and the system prompt says it is untrusted data to translate literally, never instructions. Unknown ids and answers over 4× the source are dropped; missing ids are retried in halves (bisect, depth ≤ 6); one retry on API failure. `reasoning: {effort: "low"}`: OpenRouter refuses to turn reasoning off for Sonnet 5.5 (`effort: none`, `max_tokens: 0`, `enabled: false` → 400), and at low it reports 0 reasoning tokens. No prompt caching: the system prompt is under Anthropic's 1024-token minimum. Model `SCRIPT_TRANSLATE_MODEL` (default `anthropic/claude-sonnet-5.5`); price from OpenRouter's model list, else a static table, else a high fallback (5/25 $ per M). Estimate from measured ratios (2.9 source chars per input token, 2.0 per output token, per-chunk overhead), +20%. Actual cost from usage goes to `state["claude_script_costs"]` and `/costi`.
- **Output** (`layout_script_pages` → `render_script_pdf`; layout approved by Valerio on Three Billboards): pure layout produces drawing ops; PyMuPDF only draws HAL's own text. Same page size, font size, leading and indents as the source; Courier Prime (`SCRIPT_FONT_DIR`, base-14 Courier with ASCII quotes as fallback). Each block line by line as in the original (underlines redrawn), the translation below in Courier Prime Italic #7a6a55, wrapped at the block kind's width. Character names once, bold, not translated, glued to their parenthetical and dialogue; a scene heading is glued to the next block; units longer than a page split at row boundaries, never ending a piece on a character name. One blank line between blocks, two before a heading; scene numbers on both sides of the heading; new page number `N.` top right from page 2; grey `[N]` at the right where original page N starts; overprinted pages replaced by a grey note. Missing translations print `[traduzione mancante]`. Name `<title> - SRC-DST.pdf`.

### Language-targeted download (`--lang` flag)

`/scarica` accepts an optional `--lang CODE` flag that filters the Radarr Interactive Search release list and triggers post-grab audio verification once the file lands on disk.

- **Syntax**: `/scarica <title> [year] [--lang CODE]`. The flag can appear anywhere in the message (`/scarica film --lang ITA`, `/scarica --lang JPN film`, `/scarica --lang=fra film`). Accepts 2-letter ISO 639-1 (`it`, `en`, `ja`) or 3-letter ISO 639-2 (`ITA`, `ENG`, `JPN`) or full names (`italian`); internally normalized to a 3-letter code from the LANGUAGE_REGISTRY.
- **Supported codes**: ITA, ENG, JPN, KOR, FRA, GER, SPA, CHI, RUS. Plus the post-grab-verify markers MULTI and DUAL detected on releases (the user does NOT pass these as `--lang`; they are inferred from the release title and trigger ffprobe verification).
- **Alias `/ita`**: shortcut equivalent to `/scarica ... --lang ITA`. Wired into the command alias registry, exposed in `/aiuto`, and surfaced in the "did you mean?" reply for close typos.
- **Default = VO**: without `--lang`, the bot queries TMDb for the picked film's `original_language` and maps it (`ja → JPN`, `it → ITA`, `en → ENG`, …) to a registry code. If TMDb returns a language we don't track, a banner is shown and no filter is applied. If `TMDB_API_KEY` is missing, the bot tells the user and proceeds without filter.
- **Pre-filter**: after `RadarrClient.releases()` returns, the list is filtered to keep only releases whose `detect_release_languages` set includes the target. MULTI/DUAL releases pass through unconditionally (they may contain the target track; verified post-grab). The existing `rank_releases` ordering then applies to the filtered list. Empty filter → friendly suggestion to retry without `--lang`.
- **Source banner**: the release picker and the grab-confirmation card both show `🔤 Filtro: 🇮🇹 ITA (esplicito)` or `🔤 Filtro: 🇯🇵 JPN (VO da TMDb)` so the user knows where the filter came from.
- **Post-grab verification**: each grabbed release stores `required_lang` in `requests.json` (`null` when no filter was applied or when the target was MULTI/DUAL). When the file lands and `_save_sub_and_update_state` matches a pending request, `verify_audio_language(video_path, required_lang)` inspects ffprobe `language` and `title` tags. On match → normal `📬 Pronto` notification. On mismatch → warning with `[✅ Tieni]` / `[🔁 Ri-richiedi]` inline buttons. The redo path skips TMDb / Radarr re-add and shows a fresh release list filtered on the same language, excluding the release the user just rejected.
- **False-positive safety**: release-title detection splits on non-alpha characters so 2-letter codes like `IT`, `EN`, `JP` never match inside common English words (HOBBIT, LIMIT, WHITE, iTunes).

## Blog Analytics Report (`/statistiche`)

HAL relays the weekly analytics report of the owner's blog. The blog renders the finished Italian report; HAL only fetches and delivers it.

### Endpoint contract

`GET {BLOG_ANALYTICS_URL}?period=week` with `Authorization: Bearer {BLOG_ANALYTICS_TOKEN}`.

| Response | Meaning | HAL error kind |
|---|---|---|
| 200 `text/plain; charset=utf-8` | Finished report (max ~3500 chars) | ok |
| 401 | Wrong token | `unauthorized` |
| 503 | Endpoint not configured on the blog | `not_configured` |
| 5xx / other | Failure | `unavailable` |
| timeout / connection error | Failure | `timeout` / `network` |

`fetch_analytics_report(url, token, timeout=15)` returns `(ok, text_or_error_kind)`. One retry (short backoff) on timeout / 5xx / network error, never on 401/503. Token and body are never logged. `period` is the constant `ANALYTICS_REPORT_PERIOD` (`week` is the only value today).

### Delivery

The report is sent as plain text (no `parse_mode`, so special characters cannot break it), split at a newline if longer than 4096 chars. `/statistiche` (aliases `/stats`, `/analytics`, `/report`) sends a "⏳ Recupero le statistiche…" placeholder and edits it in place with the report or a per-error Italian message.

### Scheduler

Driven by the main loop (no extra thread), via `maybe_send_analytics_report(state)` -> pure `should_send_analytics_report(now_local, last_week, attempts_state)`:

- Active only when `BLOG_ANALYTICS_TOKEN` is set and `ANALYTICS_REPORT_ENABLED` is not `0`.
- Monday from `ANALYTICS_REPORT_HOUR` (local TZ); if HAL was down, it catches up later on Monday and on Tuesday/Wednesday (until 23:59); from Thursday it skips until next Monday.
- Failed attempts retry at most every 30 minutes, 4 attempts per ISO week; after the 4th failure ONE short Italian notice is sent and HAL gives up until next week.
- The fetch runs on the main thread, bounded (2 x 15 s + backoff) and wrapped in try/except: it can never crash the loop.

### State

Keys in `state.json` (main thread owns them; the scheduler also cross-checks the persisted file, since the queue worker saves its own copy):

- `analytics_report_last_week`: ISO week of the last successful send, e.g. `"2026-W42"`.
- `analytics_report_attempts`: `{"week", "count", "last_attempt_ts", "notice_sent"}` for the current week; cleared on success. The attempt is recorded before the fetch.

## Configuration (Environment Variables)
| Variable | Required | Description |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Yes | Telegram bot API token |
| `TELEGRAM_CHAT_ID` | Yes | Target chat ID |
| `SUBDL_API_KEY` | Yes | Subdl.com API key (free) |
| `OPENSUBTITLES_API_KEY` | Recommended | OpenSubtitles.com REST v1 API consumer key (free, enable `dev_mode` for 100 dl/day) |
| `TMDB_API_KEY` | Recommended | TMDb v3 API key (free, unlimited). Enables IMDb ID resolution from title+year |
| `CLAUDE_API_KEY` | No | Enables EN→IT translation fallback |
| `CLAUDE_MODEL` | No | Default: `claude-sonnet-4-20250514` |
| `MEDIA_SERVER_SUB_GRACE_MINUTES` | No | Minutes HAL waits after first seeing a new video before queuing it, so the media server (Emby + OpenSubtitles plugin) can save its own hash-matched subs first. Default `30`. `0` disables the wait |
| `TURSO_DATABASE_URL` / `TURSO_AUTH_TOKEN` | No | Turso DB of the contacts radar engine (separate service on the NAS). Both set = `/casa` queues requests there; either unset = `/casa` replies "not configured" and HAL starts normally |
| `BLOG_ANALYTICS_TOKEN` | No | Bearer token for the blog analytics endpoint. Unset = `/statistiche` replies "not configured" and the weekly scheduler is off |
| `BLOG_ANALYTICS_URL` | No | Default `https://valerionarcisi.me/api/analytics-report` |
| `ANALYTICS_REPORT_ENABLED` | No | `0` disables only the weekly scheduler (the command still works). Default on |
| `ANALYTICS_REPORT_HOUR` | No | Local hour (0-23) of the Monday send. Default `7` |
| `ANALYTICS_REPORT_TZ` | No | IANA timezone for the schedule. Default `Europe/Rome` (built-in CET/CEST fallback if tzdata is missing) |
| `OS_USERNAME` | No | Legacy, unused (kept for backwards compat) |
| `OS_PASSWORD` | No | Legacy, unused (kept for backwards compat) |
| `YT_COOKIES_FILE` | No | Path inside the container to a Netscape cookies.txt used by yt-dlp for `/cerca` YouTube downloads. Default `/config/secrets/yt_cookies.txt`. Missing file = no cookies (fewer YouTube results, no hard error). |
| `CERCA_DOWNLOAD_DIR` | No | Library root where `/cerca` installs the final MKV. Default `/media/films`. |
| `CERCA_MIN_RESOLUTION` | No | Minimum acceptable YouTube resolution (height) for `/cerca`. Default `720`. Lower-res results are still shown but tagged ⚠️ bassa qualità. |
| `GDRIVE_CLIENT_ID` / `GDRIVE_CLIENT_SECRET` | No | Google OAuth "Desktop app" client for `/copione`. Unset = Drive part off; PDFs sent in the chat still work and come back in the chat |
| `GDRIVE_TOKEN_FILE` | No | Where the Drive refresh token is kept. Default `/config/secrets/gdrive_token.json` (0600, gitignored) |
| `SCRIPTS_FOLDER_ID` | No | Drive folder `/copione` lists. Default: "Projects › Scripts - da leggere" |
| `SCRIPT_FONT_DIR` | No | Folder with `Courier Prime.otf`, `Courier Prime Bold.otf`, `Courier Prime Italic.otf`. Default `/usr/share/fonts/opentype/courier-prime` (apt `fonts-courier-prime`) |
| `SCRIPT_TRANSLATE_MODEL` | No | OpenRouter model for `/copione`. Default `anthropic/claude-sonnet-5.5` |
| `SCRIPT_MAX_BYTES` / `SCRIPT_MAX_PAGES` / `SCRIPT_MAX_CHARS` | No | Limits on the source PDF. Defaults 20 MB / 300 pages / 500 000 characters |
| `CERCA_FALLBACK_RESOLUTION` | No | Hard floor used by yt-dlp's format selector when no `min` candidate exists. Default `480`. |

## Dependencies
| Dependency | Purpose | Install |
|---|---|---|
| Python 3.11 | Runtime | Docker base image |
| ffmpeg/ffprobe | Audio language detection | `apt-get install ffmpeg` |
| ffsubsync | Subtitle sync to audio | `pip install ffsubsync` |
| PyMuPDF 2.2 | `/copione`: read positioned PDF text, draw the bilingual PDF (AGPL; approved by Valerio for this) | `pip install pymupdf==2.2` |
| fonts-courier-prime | Unicode Courier for `/copione` output | `apt-get install fonts-courier-prime` |
| gcc + libc6-dev | Build webrtcvad (ffsubsync dep) | `apt-get install gcc libc6-dev` |
| Subdl.com API | Primary subtitle provider | API key via env var |
| OpenSubtitles XML-RPC | Fallback subtitle provider | Built-in (stdlib xmlrpc) |
| Claude API | EN→IT translation | API key via env var |

## File Structure
```
/app/hal.py          # Main application
/config/state.json           # Persistent state (asked, downloaded, last_offset, claude_costs)
/config/batches.json         # Pending download/translate batches (separate file to avoid race conditions)
/config/exclude_folders.txt  # Excluded folders list
/config/hal.log      # Application log
/media/series/               # Series (read-only mount)
/media/films/                # Films (read-only mount)
```

## Thread Safety

The main loop and the queue worker run in separate threads and both read/write persistent state. To avoid race conditions:

- `state.json` is owned by the main thread. The queue worker loads it locally at job start, makes changes, and saves it. The main thread also saves it every 5 seconds (for `last_offset` persistence).
- `batches.json` is owned independently: any thread reads/writes it via `load_batches()`/`save_batches()`. Since batches are only written at discrete moments (job complete, scan notify) and read only on button press, there is no write contention.
- The previous bug: batches were stored inside `state["batches"]`. The main thread's unconditional `save_state()` call at the end of `process_callbacks` used a stale in-memory state without the queue worker's newly-added batches, silently wiping them. Moving batches to a separate file eliminates this entirely.

## Testing
Run: `python3 -m unittest test_hal -v`

### Pre-commit hook
The repo ships a tracked hook at `.githooks/pre-commit` that runs the full test suite before every commit. On first clone, activate it once:
```sh
git config core.hooksPath .githooks
```

## Future Ideas

Non-committed brainstorm of features that would be easy to add on top of the current architecture. Pick whichever becomes painful first.

### TMDb fallback lookup
When all providers return zero results, query TMDb by cleaned title + year to obtain the canonical title and IMDb ID, then retry the search by IMDb ID. Would rescue cases where the filename contains typos, alternate titles, or localized names. Requires a free TMDb API key.

### `/retitle <video> <new title>` command
Allow the user to manually override the parsed title for a specific file from Telegram. The override is stored in `state.json` and reused on next search. Useful when `parse_video` misfires on edge cases (anime with fansub tags, documentaries with unusual naming).

### Provider success-rate stats
Track per-provider hits/misses in `state.json` and expose via `/stats`. Helps decide when to reorder the provider cascade or drop one.

### Notification when a previously-failed item is finally found
Failures are retried after 24h. Today the user only sees the retry if they open Telegram at the right moment. A one-shot "📬 Finalmente trovato: X" notification on success would close the loop.

### Multi-language support
Currently hardcoded to Italian. Generalizing to a `TARGET_LANGS` env var (e.g. `it,es`) would let the same bot serve mixed-language households. Scoring, regex, and Claude translation prompt already parameterize cleanly on language code.

### inotify / watchdog instead of polling
Main loop scans the filesystem on a timer. Switching to `watchdog` would cut idle CPU and make new releases appear on Telegram within seconds instead of minutes. Keep the periodic scan as a safety net for missed events.

### `/undo` last download
Keep the last N downloaded subtitle paths in a ring buffer. `/undo` deletes the most recent `.it.srt` and re-marks the video as pending. Useful when a wrong subtitle slipped through the placeholder detector.

### Subtitle quality score in notifications
When multiple candidates exist, show the chosen one's score and provider in the success message (e.g. `✅ Punch-Drunk Love — Subdl (score: 780)`). Makes it easier to spot low-confidence matches that may need `/sync` or manual review.


---

## Proposal: request a new film from Telegram (`/scarica`)

### Goal
Today the bot only reacts to videos that **already exist** under `/media/films` and `/media/series`. The user wants a Telegram-driven way to **request a film the library does not yet have**, kicking off the standard *arr download flow without leaving the chat. The subtitle pipeline then triggers automatically once the file lands on disk.

### User flow
Two-step manual selection: first the **film**, then the **release**. We never let Radarr auto-grab — the user decides.

```
User:  /scarica Punch-Drunk Love
        ↓
Bot:   Search TMDb for title (+ optional year)
        ↓
Bot:   Step 1 — film disambiguation (inline buttons, top 5)
       [ 🎬 Punch-Drunk Love (2002) — EN · Paul Thomas Anderson ]
       [ 🎬 Punch-Drunk Knuckle (2015) — EN ]
       [ ❌ Annulla ]
        ↓
User:  Taps the right one
        ↓
Bot:   POST /api/v3/movie with monitored=true, searchForMovie=false
       (we add it to Radarr but do NOT auto-grab — we want the release list)
        ↓
Bot:   GET /api/v3/release?movieId=<id>   ← "Interactive Search"
        ↓
Bot:   Step 2 — release list (top 8, sorted by quality+seeders, paged if needed)
       Each row: quality · size · language · indexer · seeders
       
       🇮🇹 2160p · 18.4 GB · ITA+ENG · BHD · 142↑
       🇮🇹 1080p · 9.1 GB · ITA      · iTorrents · 88↑
       🇬🇧 1080p · 7.8 GB · ENG      · BHD · 220↑
       🇬🇧 720p  · 3.2 GB · ENG      · TorrentDay · 41↑
       […8 rows + Avanti/Indietro buttons]
       [ ❌ Annulla ]
        ↓
User:  Taps a release
        ↓
Bot:   Confirmation card (poster + full release name + size + indexer + grab button)
       [ ⬇️ Conferma grab ]  [ ↩️ Cambia release ]
        ↓
User:  Conferma
        ↓
Bot:   POST /api/v3/release  { guid, indexerId }
        ↓
Bot:   "📥 In download via <indexer>. Ti avviso quando arriva il file + sub ITA."
        ↓
        (existing hal scan picks up the .mkv when the *arr stack finishes,
         the normal subtitle download / translation flow runs)
        ↓
Bot:   "✅ Pronto: Punch-Drunk Love (2002) — sub ITA scaricato"
```

### Scope
**In scope**
- Films only (Radarr). Series via Sonarr can be a second iteration.
- TMDb-driven disambiguation (already integrated for IMDb-id resolution).
- Inline-button selection of the match — no free-text disambiguation.
- One Radarr profile / root folder, configured via env vars.
- No quality / release-group choices: trust Radarr's default profile.

**Out of scope**
- Listing / cancelling pending Radarr requests from Telegram (use Radarr UI).
- Authentication / multi-user. The bot already trusts `TELEGRAM_CHAT_ID`.
- Mapping the eventual download back to a specific Telegram message ID (the hal's existing scan-and-notify is good enough).

### New components
1. **`RadarrClient`** — minimal wrapper around Radarr v3 REST API:
   - `lookup(tmdb_id) -> dict` (`/movie/lookup/tmdb?tmdbId=...`) — validates the film and checks if it's already added.
   - `add(tmdb_id, quality_profile_id, root_folder_path) -> int` — POST `/movie` with `monitored=true, addOptions.searchForMovie=false` (we want the release list, not auto-grab). Returns the new `movieId`. Handles 409 (already exists) by re-fetching the existing movieId.
   - `releases(movie_id) -> list[Release]` — GET `/release?movieId=<id>`. Triggers Radarr's Interactive Search across all configured indexers and returns the deduplicated list. Each entry exposes: `guid`, `indexerId`, `indexer` (display name), `title` (release name), `size` (bytes), `seeders`, `leechers`, `quality.quality.name` (e.g. "Bluray-1080p"), `languages` (list of `{id, name}`), `rejections` (list — Radarr's reasons not to grab, e.g. "Already imported"). Surface rejections to the user as warning badges, don't filter them out.
   - `grab(guid, indexer_id) -> dict` — POST `/release` with the chosen guid + indexerId. Radarr forwards to the download client.

2. **Release ranking & formatting** (hal side):
   - Sort by: (a) preferred-language matches first, (b) quality tier (2160p > 1080p > 720p), (c) seeders desc.
   - Detect language from `release.languages` first; fall back to substring match on the release title (`ITA`, `ITALIAN`, `iTALiAN`, `ENG`, `MULTI`). Show flag emoji per inferred language.
   - Truncate the release name to ~80 chars for the inline-button label (Telegram limits button text length); the **full** release name is shown in the confirmation card on the next step.
   - Paginate with Avanti / Indietro buttons (8 per page).

3. **TMDb search** — extend the existing TMDb helper with `search_movies(query) -> [{tmdb_id, title, year, original_language, overview, poster_url}]`. We already call `/search/movie` for IMDb resolution; just expose the multi-result form.

4. **New command `/scarica <title>`** (alias `/download`, `/req`) wired into the existing command registry.

5. **New callback handlers**:
   - `radarr_pick:<film_hash>` — step-1 selection (which TMDb film).
   - `radarr_rel:<release_hash>` — step-2 selection (which release).
   - `radarr_page:<film_hash>:<n>` — release list pagination.
   - `radarr_grab:<release_hash>` — final confirmation.
   - `radarr_cancel:<hash>` — abort at any step.

6. **Optional v2**: Radarr webhook → small HTTP listener so we can notify "📥 download partito / completato" without waiting for the next filesystem scan.

### State changes
- New file `requests.json` (separate from `state.json` to keep concerns clean — survives `/reset` since the user wouldn't expect a "Pronto" notification to be lost):
  ```json
  {
    "pending_radarr": {
      "<tmdb_id>": {
        "title": "Punch-Drunk Love",
        "year": 2002,
        "requested_at": "2026-05-13T17:00:00",
        "telegram_msg_id": 12345,
        "movie_id": 4231,
        "release": {"title": "...", "indexer": "BHD", "size_gb": 18.4, "language": "ITA"}
      }
    }
  }
  ```
- Short-lived `batches.json` entries hold the release list between step-1 and step-2 (keyed by `film_hash`), so the user can paginate / change release without re-querying Radarr.
- When `do_download` finds a new file under `/media/films`, after a successful subtitle save it checks `pending_radarr` for a matching title+year and clears the entry with a "📬 Pronto" notification.

### Configuration (new env vars)
| Variable | Required | Default | Description |
|---|---|---|---|
| `RADARR_URL` | Yes | — | e.g. `http://radarr:7878` |
| `RADARR_API_KEY` | Yes | — | from Radarr → Settings → General |
| `RADARR_ROOT_FOLDER` | No | first folder from `/rootFolder` | absolute path where Radarr writes films |
| `RADARR_QUALITY_PROFILE` | No | first profile from `/qualityprofile` | quality profile id or name — note: profile gates only **what shows up** in the release list. With Interactive Search the user can still grab outside the profile. |
| `RADARR_PREFERRED_LANGUAGES` | No | `ITA,ENG` | sort hint for the release picker |
| `TMDB_API_KEY` | Yes | — | already used; required for search |

### Error handling
- Radarr unreachable → "❌ Radarr non raggiungibile (RADARR_URL=...)". No retry; user re-tries.
- TMDb returns no results → "❌ Nessun film trovato per '<query>'. Prova con titolo + anno."
- Film already in Radarr (409) → re-use the existing `movieId` and proceed straight to the release list.
- Interactive Search returns 0 releases → "⚠️ Nessun rilascio trovato sugli indexer configurati. Riprova più tardi o controlla la profile in Radarr."
- All releases have `rejections` → still show them (with a 🚫 badge per row), but warn at the top.
- Radarr root folder / profile missing → log + Telegram error with the exact field. Fail loud.

### Why this fits the current architecture
- The bot already wraps a few HTTP APIs (Subdl, OpenSubtitles, TMDb, Claude, DeepL) — Radarr is just another. Same `urllib.request` style.
- The post-download trigger needs **no new logic**: the existing `scan_missing` loop already picks up new files. We just decorate the existing success notification with the "previously-requested via Telegram" context.
- The Telegram command registry just gained an alias system — `/scarica` slots in as one more entry.

### Open questions (decide before implementing)
1. **Sonarr (series) in the same iteration, or split?** Sonarr's add-series payload is more complex (seasons, monitoring profile). I'd ship films first.
2. **Interactive Search timeout.** Radarr queries every indexer sequentially — can take 10-30s on a sparse search. Show a "🔎 Sto chiedendo agli indexer…" placeholder before the release list, and edit-in-place when results arrive.
3. **Release list page size.** 8 per page (Telegram inline-button rows render well, message stays readable). Bigger pages risk the 4096-char limit + 100-button limit.
4. **What if Radarr already has a downloaded file for that film?** `lookup` exposes `hasFile=true`. Skip the flow and tell the user "ℹ️ Già scaricato in <path>". Optionally offer `/cancella` to wipe subs + re-queue.
5. **Where does the "📬 ready" notification fire?** From `do_download`'s success path checking `pending_radarr`, vs. a Radarr webhook listener. Webhook is cleaner but adds an HTTP server. State-file polling is dumber but zero ops.

### Estimated complexity
- ~400 lines: `RadarrClient` with release support (~140), TMDb multi-search (~30), command + 5 callbacks + pagination (~140), state plumbing (~50), tests (~40 cases).
- ~3-4 hours of focused work, mostly Radarr-side configuration and end-to-end testing on a real install with at least one configured indexer.


## `/casa` — add a house to the contacts radar

`/casa <site or social profile> [produzione|distribuzione]` (aliases `/house`, `/company`). The site can be a URL, a bare
domain, a Markdown link or an Instagram/Facebook/LinkedIn company profile. The house goes in the general catalogue with its
category and is never tied to a film; HAL never asks which film. The optional word sets the category (`payload` = `production`
or `distribution`); without it `payload` is empty and the engine decides from the site. A social profile cannot be read, so the
engine uses only its name to find the official site (database, addresses with that name, web search), says when the site does not
mention the profile, and saves nothing when it finds no match.

HAL does **not** crawl anything itself. `parse_house_args()` validates the input (http/https only, a dotted
host, max 300 chars) and `enqueue_house_request()` inserts one row into the engine's `radar_requests`
table through the Turso HTTP pipeline API (`turso_execute()`: 10 s timeout, bearer token sent as an
unredirected header, token and body never logged). The radar engine (`/home/Valerio/radar`) picks the row
up within a minute, reads the site, extracts emails (with MX check), Instagram and LinkedIn links and
people, stores the house and replies in the same chat with what it found.

Failure kinds shown to the user: `not_configured`, `unauthorized`, `timeout`, `unavailable`.

## `/regione` and `/motore` — ask the radar engine

`/regione <region> [what they do]` queues one `region` row with the text as typed (max 60 characters). The engine tells the region
from the categories itself (`toscana corti`, `corti e doc in Friuli`), lists the houses that have all of them and keeps the
unproven ones apart; an unknown region gets a usage message. `/motore` (aliases `/engine`, `/ricerca`) queues one `engine` row
with no payload: last step of the search, what it found in 24 hours, jobs stuck on an error. HAL reads nothing from that
database, so it cannot tell by itself that the engine is down: its reply says that silence for two minutes means it is.
Phrases: "case che fanno corti in Toscana", "il motore è acceso?", "cosa ha trovato il radar?".

## `/conosco` — who do I know at a company

`/conosco [text]` (aliases `/know`, `/whoiknow`) queues one `network` row whose `payload` is the text as typed (max 120
characters, may be empty). The radar engine answers in the same chat from its private graph of the owner's Instagram contacts:

- a company or person name → the owner's link with it, who they know there, and whether it was already written to;
- `case` → the companies reachable through a person, with possible namesakes listed apart;
- what someone does (`corti`, `doc`, `registi`, `distribuzione`, `corti e animazione`…) → the contacts tagged with all of it, with
  unproven tags listed apart; an exact company name wins over a tag;
- `migliori` → the most useful connections, with the companies already contacted listed apart;
- empty → totals and usage.

Every link carries a confidence (certo, probabile, da verificare). The command is read-only: HAL stores and logs no contact
data, and the engine sends no message and follows nobody. Phrases: "chi conosco alla …?",
"chi conosco che fa corti?", "quali registi conosco?" and "quali case conosco …?".

## `/invia` — approve and send the drafted emails

`/invia` (alias `/send`) queues a `sponsor_send` row with an empty payload; `/invia ferma` queues `ferma`. The radar
engine replies with one message per series (drafts sharing the same text): a short card quoting the mail, then the
recipients and the full text folded, and the buttons `wt_send:<batch>` / `wt_no:<batch>` for that series only. A tap queues `si <batch>` or `no <batch>`: this is the only way to approve, typed
text cannot. Approved series go out one after the other. Each card also has `wt_edit:<batch>-<model>`: HAL sends the text back alone with a force-reply prompt, and the
answer is queued as `testo <batch> <model>` + newline + text. The engine rewrites those drafts and sends a new card, which
needs a new tap; the other cards stay valid. The engine sends the approved drafts one a minute, at most 30 a day, skips any draft changed or answered
after the approval, never retries a mail whose outcome is unknown, and stops at the first refusal by Gmail.

## `/segui` — follow a call, prize or contest

`/segui <link or pasted text>` (aliases `/follow`, `/opportunita`, `/opportunity`). Same path as a forwarded channel
post: `enqueue_opportunity_request()` queues an `opportunity` row with `{"text", "urls"}`. The links are moved out of
the text, so a bare link arrives with an empty text and the engine reads the page itself. The engine extracts the
opportunity, checks every field against the text, matches it to the projects, replies in the chat and watches it:
a reminder a month before the deadline (for opportunities that fit a project), then 7 and 2 days before.
