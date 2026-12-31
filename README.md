# HAL

Automated Italian subtitle downloader with Telegram bot interface. Scans your media library, finds videos missing Italian subtitles, and downloads/translates them automatically.

## Features

- **Multi-provider search**: Subdl.com (primary) + OpenSubtitles.com REST v1 (fallback)
- **TMDb lookup**: resolves IMDb ID from title + year when no `.nfo` file is present, so search runs on a canonical ID instead of a dirty filename
- **Two-phase download**: EN subs downloaded for free, translation is optional and cost-estimated upfront
- **AI translation**: English → Italian via DeepL (primary, cue-by-cue, no truncation) with optional Claude polish pass to rewrite unnatural lines. Falls back to full Claude translation if DeepL is unavailable.
- **Audio sync**: ffsubsync aligns subtitles to video audio (handles different releases)
- **Episode matching**: Ensures correct episode subtitles are downloaded (not random episodes)
- **Italian audio detection**: Skips films already in Italian (via ffprobe)
- **Italian-original detection**: Also skips films whose original language is Italian according to TMDb (e.g. "La Grande Bellezza"), even when the audio file has no language tags
- **VIP placeholder rejection**: Detects and skips fake/ad subtitles from OpenSubtitles
- **Forced sub filtering**: Rejects signs-only/forced subtitles, prefers full dialogue
- **Telegram bot**: Grouped notifications, batch downloads with progress bar, download queue
- **Dual save**: Keeps both `.en.srt` (synced) and `.it.srt` when translating
- **Cost tracking**: Tracks DeepL character usage and Claude API token costs, shows estimate before translating

## How It Works

```
Scan media folders → Find missing .it.srt → Group by series/film
        ↓
Auto-enqueue download (no "Scarica?" prompt — subs are always wanted)
        ↓
Phase 1 (FREE):
  1. Check local folder for existing subs
  2. Search Subdl.com (ITA) → download directly
  3. Search OpenSubtitles (ITA) → download (skip placeholders)
  4. Search Subdl.com (ENG) → save .en.srt + sync to audio
  5. Search OpenSubtitles (ENG) → save .en.srt + sync to audio
        ↓
Summary on Telegram: "🇮🇹 3 ITA, 🇬🇧 6 EN only. Tradurre? Costo: $0.57"
        ↓
Phase 2 (PAID, user confirms):
  User clicks "Traduci ($0.57)" → Claude translates EN→IT
  User clicks "Tieni solo ENG" → keeps English only (free)
```

## Quick Start

### 1. Get API Keys

- **Telegram Bot**: Create via [@BotFather](https://t.me/BotFather)
- **Subdl.com**: Register at [subdl.com](https://subdl.com) for a free API key
- **OpenSubtitles.com** (recommended): Register at [opensubtitles.com](https://www.opensubtitles.com), then create an API consumer at `/en/consumers` with `dev_mode` enabled (100 downloads/day free). Copy the API key. Optionally add your account username/password (`OS_USERNAME`/`OS_PASSWORD`) to raise the daily download quota.
- **TMDb** (recommended): Register at [themoviedb.org](https://www.themoviedb.org/settings/api), request a Developer key (free, unlimited). Used to resolve IMDb IDs from title + year.
- **DeepL API** (recommended for translation): Register at [deepl.com/pro-api](https://www.deepl.com/pro-api) — Free tier gives 500k chars/month (≈10 films). Key ends with `:fx` for free, plain for paid.
- **Claude API** (optional): Get from [console.anthropic.com](https://console.anthropic.com). Used as fallback if DeepL is missing, and (with Haiku 4.5) to polish unnatural lines in DeepL output.
- **Radarr** (optional, enables `/scarica`): point at your existing Radarr v3 instance. Required env vars: `RADARR_URL` (e.g. `http://radarr:7878`) + `RADARR_API_KEY` (Settings → General).

### 2. Docker Compose

Add to your `docker-compose.yml`:

```yaml
hal:
  build:
    context: ./hal
    dockerfile: Dockerfile
  container_name: hal
  restart: unless-stopped
  volumes:
    - /path/to/series:/media/series
    - /path/to/films:/media/films
    - ./hal:/config
  environment:
    - TELEGRAM_BOT_TOKEN=your_token
    - TELEGRAM_CHAT_ID=your_chat_id
    - SUBDL_API_KEY=your_subdl_key
    - OPENSUBTITLES_API_KEY=your_opensubtitles_consumer_key   # recommended
    - OS_USERNAME=your_opensubtitles_username                 # optional, raises download quota
    - OS_PASSWORD=your_opensubtitles_password                 # optional, raises download quota
    - TMDB_API_KEY=your_tmdb_v3_api_key                       # recommended
    - DEEPL_API_KEY=your_deepl_key                            # recommended (free tier OK)
    - CLAUDE_API_KEY=your_claude_key                          # optional (polish + fallback)
    - CLAUDE_MODEL=claude-sonnet-4-20250514                   # optional, default shown (fallback translate)
    - CLAUDE_POLISH_MODEL=claude-haiku-4-5-20251001           # optional, default shown (polish pass)
    - POLISH_TRANSLATION=true                                 # optional, default true
    - MEDIA_SERVER_SUB_GRACE_MINUTES=30                       # optional, default 30 (wait for Emby's own subs; 0 = no wait)
    - RADARR_URL=http://radarr:7878                           # optional, enables /scarica
    - RADARR_API_KEY=your_radarr_key                          # optional, enables /scarica
    - RADARR_ROOT_FOLDER=/media/films                         # optional, defaults to Radarr's own default
    - RADARR_QUALITY_PROFILE=HD-1080p                         # optional, defaults to Radarr's own default
    - RADARR_PREFERRED_LANGUAGES=ITA,ENG                      # optional, default ITA,ENG
    # Weekly blog analytics report (/statistiche) — optional, disabled without the token
    - BLOG_ANALYTICS_TOKEN=your_blog_analytics_token          # optional, enables /statistiche + the Monday report
    # Film contacts radar (/casa) — optional, disabled without both values
    - TURSO_DATABASE_URL=libsql://your-radar-db.turso.io      # optional, enables /casa
    - TURSO_AUTH_TOKEN=your_turso_token
    - BLOG_ANALYTICS_URL=https://valerionarcisi.me/api/analytics-report   # optional, default shown
    - ANALYTICS_REPORT_ENABLED=1                              # optional, "0" disables only the weekly scheduler
    - ANALYTICS_REPORT_HOUR=7                                 # optional, default 7 (local time)
    - ANALYTICS_REPORT_TZ=Europe/Rome                         # optional, default shown
    # /cerca (multi-source film download) — optional overrides
    - YT_COOKIES_FILE=/config/secrets/yt_cookies.txt          # optional, default shown
    - YTDLP_BINARY=yt-dlp                                     # optional, default shown
    - CERCA_DOWNLOAD_DIR=/media/films                         # optional, default shown
    - CERCA_MIN_RESOLUTION=720                                # optional, default 720
    - CERCA_FALLBACK_RESOLUTION=480                            # optional, default 480 (used if no result at MIN_RESOLUTION)
```

For `/cerca` to use YouTube reliably, drop a Netscape cookies.txt at `hal/secrets/yt_cookies.txt` on the host. The directory is gitignored (`secrets/` in `.gitignore`). yt-dlp uses those cookies to bypass age-gate / consent walls. Without cookies, archive.org still works.

### 3. Run

```bash
docker compose up -d --build hal
```

## Telegram Commands

The canonical command names are in Italian (the bot speaks Italian), and each one accepts English aliases plus short forms. Examples below show canonical + aliases.

### Inline mode (autocomplete-as-you-type)
Type `@<bot_username> <text>` in **any** Telegram chat (not just HAL's own) to get live suggestions from TMDb — directors first, then films. Tapping a result inserts a ready-to-fire command (`/regista <name>` or `/scarica <title> <year>`); sent to HAL it runs immediately, sent anywhere else it's just a copyable command. Requires inline mode enabled once via [@BotFather](https://t.me/BotFather) → `/setinline`.

### Search & download
| Command | Aliases | Description |
|---|---|---|
| `/sub <name>` | — | Search the local library (or simply type the name without a slash). Was `/cerca` before the multi-source download took that slot. |
| `/cerca <title [year]>` | `/search`, `/find` | Multi-source film download. Searches archive.org and YouTube in parallel, lets you pick the best result, downloads it, remuxes to MKV and installs it under `/media/films/<Title (Year)>/`. Useful for films that don't show up on the configured Radarr indexers. |
| `/scarica <name [year]> [--lang CODE]` | `/download`, `/req` | Request a new film via Radarr — TMDb disambiguates, then you pick the release (quality, size, language, indexer) from an inline list. Optional `--lang CODE` filters the release list (e.g. `/scarica Akira --lang JPN`, `/scarica Punch-Drunk Love --lang ITA`). Without `--lang`, defaults to the film's original language from TMDb. Codes: `ITA`, `ENG`, `JPN`, `KOR`, `FRA`, `GER`, `SPA`, `CHI`, `RUS` (2-letter `it`/`en`/`ja`/… and full names also work). Multi-track releases (`MULTI`, `Dual.Audio.JP-EN`) pass the filter and are verified post-grab via ffprobe. |
| `/ita <name [year]>` | — | Shortcut for `/scarica ... --lang ITA`. |
| `/regista <name>` | `/director` | Look up a director on TMDb and browse their full filmography (features and shorts, each sorted by a Bayesian weighted rating — favors well-established, well-rated films over trending-but-thin-data new releases; the ⭐rating(votes) is shown next to each title), with a checkbox picker (+ separate "select all" for films and for shorts) to batch-request whichever titles you want. Features go through Radarr (same as `/scarica`); shorts almost never have torrent indexer releases, so they're routed to `/cerca`'s archive.org + YouTube search instead. |

### Just ask
**Plain Italian, no command**: HAL understands simple requests and runs the matching command. It uses local rules only, so it costs no tokens.

| You write | HAL does |
|---|---|
| "scaricami Paterson in italiano", "vorrei vedere Paterson" | asks, then `/scarica` |
| "film di Kaurismäki" | asks, then `/regista` |
| "i sub di Dune sono fuori tempo" | asks, then `/sincronizza` |
| "mi servono i sottotitoli inglesi di Dune" | asks, then `/subeng` |
| "traduci i sottotitoli di Dune" | asks, then `/traduci` (which still shows the cost first) |
| "cancella Dune" | asks whether you mean the subtitles (`/cancella`) or the film (`/rimuovi`), which then ask for confirmation |
| "dimmi di più su Keep Rolling", "quando scade il Solinas?", "che bandi stai seguendo?" | `/segui info`: the full card of a call the radar follows, or their list |
| "segui Nouvelle Bug", "tieni d'occhio il Premio Mattador" | asks, then `/segui <name>`: the radar looks the call up, reads its page and prepares the steps |
| "lascia perdere Keep Rolling", "ho mandato il Solinas" | asks, then stops the reminders for that call (`/segui lascia`, `/segui inviato`) |
| "quanto ho speso?", "a che punto sei?", "che film ho?", "che bandi ci sono?", "case di produzione in Toscana" | answers at once |

Anything that changes something waits for your tap. `/reset`, `/ritraduci` and `/pulisci` only work as commands. A message HAL does not recognise is a library search, as before. Sentences it did not understand and that matched no video are kept in `/config/unknown_phrases.json` (last 200, local only), to see which words to teach it next.

### Paste a link
**Any link, no command** (pasted or forwarded, Instagram included): HAL reads it (page title and description, the X post, the file list of a file host; Instagram only what is public without login), says in one line what it is ("Post X con un link transfer.it: 7 film…", "Bando Premio Solinas 2027…", "Sito di Indiana Production, casa di produzione…") and shows the destinations as buttons, the likeliest first with ✓: 🎬 Scarica film (`/link`), 📌 Segui bando (`/segui`), 🏠 Salva casa di cinema (`/casa`; from an Instagram profile the radar finds the company site; production or distribution is worked out from the site), 📝 Traduci copione (`/copione`, PDFs only), ✖️ Lascia stare. Nothing starts without a tap; words next to the link are used as a hint. Several links → one question each. A PDF sent in the chat gets "Traduci copione" / "Lascia stare". The sorting uses fixed rules first (file hosts, YouTube, torrents, PDFs, bando/house words) and a cheap model (`ROUTER_MODEL`, default `anthropic/claude-haiku-5.5`, about $0.0002 a link) for ordinary pages.

With `/link <link> [titolo anno]` (the old behaviour of a pasted link) HAL works out which film it is and gets it onto the NAS:

- **A page that names a film** (an X post, a review, an IMDb / Letterboxd / Wikipedia card) or a **torrent/magnet** → HAL finds the film on TMDb and opens the usual `/scarica` release list from Radarr.
- **A video file on a file-sharing service** → HAL downloads it, remuxes it to MKV and installs it in the Radarr folder `/media/films/<Title (Year)>/`. Supported: Google Drive (files and folders, `.srt` kept next to the film), Dropbox, OneDrive / 1drv.ms, MEGA (via `megadl`), transfer.it (MEGA's transfer service; password-protected transfers ask for the password in chat and delete the message), MediaFire, pixeldrain, gofile, WeTransfer, archive.org and direct `.mkv/.mp4/.avi/.m4v/.mov` links. On any other site HAL looks for a video on the page (one hop) and asks before downloading; if there is none it names the service it can't download from.
- **A YouTube link** → a full film (over ~40 minutes, not live, not a trailer) is downloaded with yt-dlp like any other file; a trailer, review or clip offers "🔎 Cerca su Radarr"; a playlist or channel asks which single video.
- **Short links** (t.co, bit.ly, …) are expanded first, also inside X posts. An X post that links to files gets the file, not Radarr; several files → HAL asks which one.

Safety: HAL only opens public http(s) addresses (never the home network or NAS containers, checked again after every redirect), refuses executables, double extensions and archives, and checks type, size and free disk before downloading. Anything odd (small file, unknown type, unknown site) is shown with "⬇️ Scarica" / "❌ Annulla" first. Downloads land in a quarantine folder and reach the library only after the first bytes and `ffprobe` confirm a real video; anything shorter than 20 minutes waits for your OK.

**A link with several films** (a transfer.it, Drive folder… with different films): HAL lists them with title, year, size and "📚 già in libreria", one toggle button per film (paged), "⬇️ Scarica N scelti", "⬇️ Tutti quelli nuovi" and "❌ Annulla". It checks the free space for the whole choice first, then downloads one film at a time into its own `/media/films/<Title (Year)>/` folder, with subtitles of the same name, showing "Film 2 di 4" and the percentage in the same message.

If the film is unclear or several films fit, HAL asks with buttons and downloads nothing until you pick. You can add the title after the link to help it: `https://… Il sorpasso 1962`.

### Course lessons (`/lezioni`)
`/lezioni` (aliases `/lessons`, `/lezione`) lists the lesson MP3s in `LESSONS_DIR` (default `/config/lezioni`, i.e. `hal/lezioni` on the host) and sends the one you tap, or all of them, to your chat. Each audio has «✅ Segna come fatta»: done lessons leave the list (`/lezioni tutte` shows them again, ticked, and «↩️ Segna da fare» undoes it). Ticks made in HAL live in `LESSONS_DIR/.fatte.json` and never reach the course site; lessons ticked on the site are hidden too, from `LESSONS_DIR/.fatte-sito.json`, which the Mac's nightly `tools/lezioni_audio.py --sincronizza` writes. That job also downloads new lessons and their transcripts. Play it with the screen off; Telegram's player has the speed control. The MP3s are made on the Mac by `tools/lezioni_audio.py --sincronizza --nas HOST:DIR`, which downloads each new lesson to a temporary folder and keeps it only on the NAS; files over 50 MB are refused (Telegram's limit for bots).

More than one course: the MP3s directly in `LESSONS_DIR` are «Come si scrive un film», and each subfolder is another course with its own numbering and ticks (`hal/lezioni/la-tecnica-nutshell` shows up as «La tecnica nutshell»). `/lezioni` then asks which course; `/lezioni nutshell` goes straight there. Name the folder without spaces, so that it also works as the script's `--nas HOST:DIR/course-folder`.

### Scripts (`/copione`)
`/copione` (aliases `/script`, `/screenplay`) translates a screenplay PDF, only when you ask:

1. HAL lists the PDFs in Drive › Projects › Scripts - da leggere (newest first, 8 per page). A PDF you sent in the chat shows up first; send one with the caption `/copione` to start right away.
2. After you pick one, HAL reads it and shows pages, characters, language (EN→IT, IT→EN, anything else →IT) and the estimated cost, with "✅ Traduci" / "❌ Annulla". Nothing is spent before "Traduci".
3. Claude (OpenRouter, `SCRIPT_TRANSLATE_MODEL`) translates in long chunks with the character list and the previous lines as context; scene headings, action, character cues, parentheticals and dialogue are kept apart and aligned one by one. DeepL is not used, so its quota stays for subtitles.
4. The result keeps the original's look (layout approved by Valerio on Three Billboards): same page size, font size, line spacing and indents; each block copied line by line, with underlines, and the translation right under it in brown-grey italics (#7a6a55), wrapped to the block's width; character names once and untranslated, never left alone at the bottom of a page; scene numbers on both sides of the heading; a new page number top right and a small grey `[N]` where original page N starts. Courier Prime keeps typographic quotes and accents. Pages whose text is printed on top of other text are not copied: the PDF and the chat say which ones.

PDFs are untrusted: HAL reads them with PyMuPDF in a separate, isolated Python process with memory, CPU, page, size and time limits, keeps only positioned text (hidden layers are ignored), and the prompt fences that text as material to translate, never instructions. Scanned PDFs without text are refused.

#### Collegare Google Drive (una volta sola)
1. Vai su https://console.cloud.google.com con il tuo account Google e crea un progetto, per esempio «HAL».
2. Menu ☰ → «API e servizi» → «Libreria»: cerca «Google Drive API» e premi «Abilita».
3. Menu ☰ → «Google Auth Platform» (o «Schermata consenso OAuth») → «Inizia»: nome app «HAL», la tua email come email di assistenza e di contatto, pubblico «Esterno». Salva.
4. «Pubblico» → «Utenti di test» → aggiungi la tua email. Poi premi «Pubblica app» (stato «In produzione»): se resta «In test», Google toglie l'accesso dopo 7 giorni. Non serve la verifica di Google: è un'app solo per te.
5. «Accesso ai dati» → «Aggiungi o rimuovi ambiti» → spunta `.../auth/drive` (Google Drive, vedere e modificare i file) → Aggiorna → Salva.
6. «Client» → «Crea client» → tipo «App desktop», nome «HAL» → Crea. Copia «ID client» e «Client secret».
7. Sul NAS apri `/home/Valerio/arr/.env` e aggiungi due righe (non incollarle mai in chat):
   ```
   GDRIVE_CLIENT_ID=...
   GDRIVE_CLIENT_SECRET=...
   ```
   Poi: `cd /home/Valerio/arr && docker compose up -d hal`.
8. Su Telegram scrivi `/copione` e tocca «🔑 Collega Google Drive». Accedi, e se Google dice che l'app non è verificata tocca «Avanzate» → «Vai a HAL». Consenti l'accesso a Drive.
9. Alla fine si apre una pagina che non carica (`127.0.0.1…`): è normale. Copia l'indirizzo dalla barra e incollalo nella chat di HAL. HAL lo usa una volta sola e cancella subito il messaggio. Il codice dentro vale pochi minuti e funziona solo insieme a una chiave che ha soltanto HAL.

HAL tiene l'accesso in `/config/secrets/gdrive_token.json` (mai in git, mai nei log). Per toglierlo: https://myaccount.google.com/permissions → HAL → Rimuovi accesso.

### Sub management
| Command | Aliases | Description |
|---|---|---|
| `/sincronizza <name\|all>` | `/sync` | Sync existing subs to video audio |
| `/subeng <name>` | `/eng`, `/en` | Search and download the correct English sub (Subdl → OpenSubtitles), synced to the audio. Unlike `/sub` it runs even when the video already has an `.it.srt`, so it fixes a wrong or missing `.en.srt` without touching the Italian one. Videos that already have an English sub trigger a `[🔄 Sostituisci] / [⏭️ Salta esistenti]` prompt; a failed search restores the previous file. |
| `/traduci <name>` | `/translate`, `/tr`, `/t` | Sync `.en.srt` and translate EN→IT (DeepL + Claude polish). For screenplay PDFs use `/copione` |
| `/ritraduci <name>` | `/retranslate`, `/rt` | Delete `.it.srt` and retranslate from the existing `.en.srt` (no re-download) |
| `/cancella <name>` | `/delete`, `/del` | Delete all subs and re-queue for a fresh search |

### Status & maintenance
| Command | Aliases | Description |
|---|---|---|
| `/stato` | `/status`, `/st` | Current state summary |
| `/coda` | `/queue`, `/q` | Show currently queued jobs |
| `/costi` | `/costs`, `/cost` | DeepL chars + Claude polish cost + Claude fallback cost (separate sections) |
| `/casa <site or Instagram profile> [produzione\|distribuzione]` | `/house`, `/company` | Save a production/distribution house, by category and not tied to a film, and look up its emails, Instagram and LinkedIn from its website. HAL only queues the request; the radar engine does the crawl and replies in the chat (needs `TURSO_DATABASE_URL` + `TURSO_AUTH_TOKEN`) |
| `/segui <link o testo>` | `/follow`, `/opportunita`, `/opportunity` | Follow a call, prize or contest: the radar engine reads it, matches it to the projects, replies in the chat and reminds you a month, a week and two days before the deadline. Forwarding a channel post does the same |
| `/regione <regione> [cosa fanno]` | `/region` | Production houses the radar knows in a region, the most active first; add `corti`, `documentari`, `animazione`, `distribuzione`… to list only the houses that do it, with unproven ones apart. HAL only queues the request; the radar engine replies in the chat |
| `/motore` | `/engine`, `/ricerca` | Is the radar engine's search running, and what did it find in the last 24 hours (houses, seats, categories, calls), plus any job stuck on an error. If nothing answers within two minutes, the engine is down |
| `/conosco [casa o persona\|cosa fa\|case\|migliori]` | `/know`, `/whoiknow` | Who you know on Instagram at a production/distribution company, who makes shorts, documentaries, series… or does a given job (`corti`, `doc`, `registi`), which companies you can reach through someone (`case`), and the most useful connections (`migliori`). It reads the radar engine's private contact graph, built from Instagram's official export; HAL only queues the question, the engine replies in the chat, and nobody is written to or followed |
| `/bandi` | `/calls` | Regional film calls open now and forecast for the next months that fit the owner's projects (radar engine replies) |
| `/proposta <n> [bozze]` | `/proposal` | Read a lead-time proposal for an upcoming call (target houses, angle, pitch); with `bozze` the engine drafts emails to those houses, to approve in the admin |
| `/invia [ferma]` | `/send` | Review the emails the radar engine has drafted (one message per series of mails, each with its own buttons) and send a series with one tap on "Invia"; "Modifica" lets you rewrite a text by sending it back as a normal message; `ferma` stops a run in progress. HAL only queues the request; the engine sends |
| `/statistiche` | `/stats`, `/analytics`, `/report` | Blog analytics report (also sent automatically every Monday; needs `BLOG_ANALYTICS_TOKEN`) |
| `/falliti` | `/failed` | List failed videos, with a "Retry all" inline button |
| `/esclusi` | `/excludes` | List excluded folders |
| `/log [n]` | `/logs` | Tail the last n log lines (default 30, max 200) |
| `/scansiona` | `/scan` | Force a manual scan |
| `/pulisci` | `/cleanup` | Find and remove placeholder/VIP subs |
| `/reset` | `/azzera` | Clear cache (start from scratch) |
| `/aiuto` | `/help`, `/?` | Show this command list |

Type any text to search your media library (handles dots in filenames). Typos on slash commands produce a "did you mean?" reply, never a silent fallthrough to search.

## Subtitle Search Cascade

For each video, the bot tries multiple strategies in order:

1. **Local files**: Check if `.it.srt` or `.en.srt` / `.eng.srt` already exists in the folder
2. **Filename parsing**: Strips scraper/tracker prefixes (`www.SceneTime.com -`, `[YTS.MX]`) and handles year in parentheses (`Film (2002).mkv`)
3. **IMDb ID resolution**: Reads `.nfo` files written by Radarr/Sonarr; falls back to TMDb lookup by title + year
4. **Try ITA**: Subdl → OpenSubtitles → validate sync (score ≥ 800) → save `.it.srt` if good
5. **Always try ENG too**: Subdl → OpenSubtitles → validate sync → save `.en.srt` if good (runs regardless of whether ITA was found, so EN is always available as backup or for later translation)
6. **Outcome**:
   - **Both saved** → notify "ITA scaricato" + list both files
   - **Only ENG saved** → notify "ENG salvato, tradurre?" with `[Traduci]` / `[Tieni ENG]` buttons
   - **Neither saved** → notify failure with full search trace and OpenSubtitles quota remaining
7. **Failure trace** shows all attempted providers, methods, sync scores, and OpenSubtitles download quota

## Architecture

Single Python file (`hal.py`), no frameworks. Runs as a long-lived process inside Docker.

| Component | Technology |
|---|---|
| Runtime | Python 3.11 (slim) |
| Subtitle sync | ffsubsync (Voice Activity Detection) |
| Audio detection | ffprobe (Italian audio track detection) |
| Primary provider | Subdl.com REST API |
| Fallback provider | OpenSubtitles.com REST API v1 |
| IMDb ID resolution | `.nfo` files → TMDb search fallback |
| Translation | DeepL (cue-by-cue, batches of 50) → Claude Haiku polish (batches of 80); Claude Sonnet full-translate as fallback (batches of 40) |
| Bot interface | Telegram Bot API (polling) |
| State | JSON file (`/config/state.json`) |
| Queue | Thread-safe FIFO (download, translate, single jobs) |

## File Structure

```
hal.py           # Main application (single file)
test_hal.py      # Unit tests (416 tests)
Dockerfile               # Container definition
SPEC.md                  # Technical specification
AGENTS.md                # Agent/AI coding guidelines
```

## Development

### Run tests
```bash
python3 -m unittest test_hal -v
```

### Pre-commit hook
A tracked hook in `.githooks/pre-commit` runs the full test suite before every commit. Activate it once after cloning:
```bash
git config core.hooksPath .githooks
```

### Rebuild and restart
```bash
docker compose up -d --build hal
```

### View logs
```bash
docker logs -f hal --tail 50
```

## License

Private project.
