# kidshelf

Lets a young kid search for and borrow library ebooks (mostly graphic novels)
directly from a jailbroken Kindle running KOReader. No tablet or computer, and
no asking a parent.

```
Kindle: KOReader's built-in OPDS catalog browser
   │  browse / search / tap "Borrow"
   ▼
kidshelf server (home machine, LAN)
   ├─ merged catalog over every library you have a card for (public search:
   │  BorrowBox, and OverDrive for Libby libraries)
   ├─ providers: BorrowBox (each card signs in with number + PIN);
   │  Libby (manual: a grown-up borrows in Libby and sends kidshelf the .acsm)
   ├─ picks which card to borrow on (kid cards first, then priority)
   ├─ rules, across all providers: audience filter, loan/hold caps, notifications
   ▼
.acsm file → KOReader → acsm.koplugin → EPUB/PDF
```

## Setup

### 1. Server

```bash
uv sync
cp config.example.toml config.toml && chmod 600 config.toml
```

Edit `config.toml`. Each provider takes an **array** of cards: add one
`[[borrowbox.cards]]` block per card, as many as you like, at one library or
many. Each needs `label`, `library` (the BorrowBox subdomain: `yourlibrary` for
`yourlibrary.borrowbox.com`), `card_number`, `pin` (or `pin_env`) and `owner`. See
`config.example.toml` for every option.

```bash
uv run kidshelf link        # signs in to each BorrowBox card, shows loans/reservations
uv run kidshelf bb-fields   # once: prints field names (no values) of a loan, to check parsing
uv run kidshelf status      # cards, his loans and holds
uv run kidshelf serve       # prints the URL to put in KOReader
```

Sessions are kept in memory only: the server signs in again when it restarts
or when a session expires. The state file (`.state/kidshelf.json`, gitignored,
mode 600) only records which loans and holds kidshelf made, so it can tell his
books from yours on shared cards.

### Libby: a grown-up borrows, kidshelf delivers

Libby won't let kidshelf borrow (see "Libby account access: blocked" below), so
Libby cards default to `mode = "manual"`:

1. He finds a book in kidshelf's catalog (Libby libraries are searched through
   OverDrive's public catalog) and taps **Ask a grown-up**.
2. The card's `contact` gets a message with a link to the book at the library
   and a link back to kidshelf.
3. You borrow it in Libby (or place a hold), then **Shelf → Manage Loan → Read
   With… → Other Options → EPUB**. That downloads an `.acsm` file.
4. Send it to kidshelf: open the link from the message and upload the file, or
   drop it in the `[delivery] folder`. It shows up in his **My books**.

Libby is only ever used by you, in the real app, so kidshelf never touches the
Libby account.

- **Matching:** Libby names the file after the title id (`GameOn_1113161.acsm`),
  so uploads match their request exactly. Otherwise kidshelf matches by title,
  and a book you send without a request is just added to his shelf.
- **Expiry:** an `.acsm` expires a few hours after download. If he opens it too
  late, kidshelf asks you to send it again.
- **Returning:** when he returns a book, kidshelf asks you to return it in Libby.
  A book leaves his shelf by itself after the card's `lending_days`.
- **Pluggable:** who gets messaged (`[contacts]`: ntfy, webhook, email) and how
  files arrive (upload page, watched folder) are both pluggable. See `notify.py`
  and `intake.py`. Manual delivery for another service needs a `Service` adapter
  in `manual.py`.

```bash
uv run kidshelf notify-test      # check every contact gets a message
uv run kidshelf deliver-link     # the upload page (keep it to grown-ups)
```

The upload page's link contains a secret token, so it works without the server's
basic-auth password, which keeps it easy to open on a phone. Anyone with the link
can put books on his shelf, but nothing else.

### Running it on a home server

```bash
scripts/deploy.sh my-docker-host     # any SSH host with Docker
```

This copies the code and `config.toml` (mode 600) over SSH with `tar`, so the
host needs only Docker. It then builds the image and (re)starts a `kidshelf`
container on port 8765 with `--restart unless-stopped`. `config.toml` is mounted
read-only, never built into the image. `.state/` is copied on the first deploy
only: after that, the server's copy is the live one. Rerun the script after any
change. Logs: `ssh my-docker-host docker logs -f kidshelf`.

The startup message there shows the container's internal address. Use the
host's address in KOReader instead (e.g. `http://192.168.1.20:8765/opds`).

**Or run a released image** (amd64 and arm64), with `config.toml` in the current folder:

```bash
mkdir -p .state && docker run -d --name kidshelf --restart unless-stopped \
  --user $(id -u):$(id -g) -p 8765:8765 -e TZ=Etc/UTC \
  -v $PWD/config.toml:/app/config.toml:ro -v $PWD/.state:/app/.state \
  ghcr.io/eskibars/kidshelf:latest
```

### 2. Kindle

1. KOReader: **Search (magnifier) → OPDS catalog → +**, name it "Library", URL
   `http://<server-ip>:8765/opds`. If you set `[server] username/password`,
   enter them there too.
2. Optional: set the catalog's download folder to something like
   `/mnt/us/documents/Library Loans`.
3. Tap a book → **Borrow ⬇** → **Read now**. acsm.koplugin turns the
   `.acsm` into the book.

### 3. One-tap search (optional, made for Zen UI)

`kindle/kidshelf.koplugin` adds a **Library search** action: tap, type, see results.
It uses the catalog you added in step 2, so there's nothing else to configure. Back
goes to the library's home page, then out.

1. Download `kidshelf.koplugin-<version>.zip` from the newest `plugin-v…` release and
   unzip it into `koreader/plugins/` on the Kindle (or copy `kindle/kidshelf.koplugin`
   there). Restart KOReader.
2. Zen UI: **Library settings → Navbar → Tabs → Add → Action**, pick **Library search**
   (under File browser), then give the tab a label and icon. Turn off Zen's own
   **Search** tab, which only searches books already on the Kindle.
3. Zen UI: long-press the library in the OPDS catalog list → **Set as default**, so the
   OPDS button skips the list too.

Without Zen UI, the same action works from a gesture or the search menu.

What he sees:

- **My books**: his loans (tap to re-open), waiting list, "Return a book"
  (early return), "Leave a waiting list".
- **Popular / New comics you can borrow now**, **Popular books you can borrow now**.
- **Search** (magnifier): matches from all libraries, in relevance order.
  Books with a waiting list open a "Join the waiting list?" confirm page.

Every action that changes something (hold, return, cancel) has a confirm page,
because KOReader follows every tap with a plain GET.

### Speed

KOReader gives up on a page after 10 seconds without an answer. So kidshelf:

- shows whatever the libraries returned within 6 seconds (`DEADLINE` in `catalog.py`),
  with a "Tap to look again" entry if one was slower. Its late answer is kept for the retry;
- never waits for a library sign-in while showing results. "You have this book" and the
  Borrow buttons use the last known loans, and borrowing itself always checks the real ones;
- answers KOReader's HEAD requests without doing any work.

The log has a line per search with how many libraries answered and how long it took.

## Rules (server-side, can't be bypassed from the Kindle)

- `maturity`: audiences he can see (default `juvenile` only).
- Only titles in a format KOReader can open are ever shown: Adobe EPUB/PDF (on
  BorrowBox, `downloadProtection: encryptedAcs` eBooks), or DRM-free on Libby.
- `max_loans` / `max_holds`: count his books across all providers, meaning anything
  kidshelf borrowed plus everything on `owner = "kid"` cards. At the cap, Borrow
  buttons disappear and he's told to return one first.
- Parents' own loans on shared cards are invisible to him and can't be returned by him.
- `notify`: a `[contacts]` name that hears about each borrow, hold and return
  (`notify_url` is the old one-line form: an [ntfy](https://ntfy.sh) topic).

## Code

| file | what |
|---|---|
| `config.py` | TOML config; arrays of cards per provider (`libby`, `borrowbox`) |
| `service.py` | `Shelf`: borrow/hold/return with the rules applied, over any providers |
| `catalog.py` | parallel search across every library of every provider, merged and de-duplicated |
| `borrowbox.py` | BorrowBox web API client: search, sign-in, loans, checkout, return, `.acsm` |
| `bbprovider.py` | BorrowBox cards as a provider (card choice, reservations) and catalog source |
| `overdrive.py` | OverDrive public catalog API: search, availability, library lookup |
| `manual.py` | manual delivery: requests, `.acsm` uploads, Libby as a `Service` |
| `notify.py`, `intake.py` | pluggable notification channels; pluggable ways `.acsm` files arrive |
| `libby.py`, `accounts.py`, `libbyprovider.py` | private Libby API (`mode = "auto"`, blocked), OverDrive catalog source |
| `model.py`, `errors.py` | shared `Library`/`Loan`/`Hold` and errors |
| `opds.py`, `server.py` | OPDS feeds for KOReader |
| `cli.py` | `kidshelf` command |
| `kindle/kidshelf.koplugin` | KOReader plugin: one-tap library search |
| `spike.py` | `kidshelf-spike`: public-API survey tools from the feasibility work |

All the APIs are undocumented. BorrowBox's was mapped from its web app's own
JavaScript. Libby's follows
[libby-calibre-plugin](https://github.com/ping/libby-calibre-plugin) (host now
`sentry.libbyapp.com`).

```bash
uv run pytest     # fakes only, never touches real accounts
```

## Releasing

The server and the Kindle plugin have separate versions. On GitHub: **Releases → Draft a
new release**, create a tag on `main`, then **Publish release**. The tag picks what is
published (`.github/workflows/release.yml`):

| Tag | Publishes |
|---|---|
| `server-v1.2.3` | Docker image `ghcr.io/eskibars/kidshelf:1.2.3` and `:latest`, after the tests pass |
| `plugin-v1.2.3` | `kidshelf.koplugin-1.2.3.zip`, attached to the release |

Tick **Set as a pre-release** to leave `:latest` where it is. The version comes from the
tag, so no file needs changing first. To build the zip yourself:
`scripts/build-plugin-zip.sh 1.2.3`.

- **If a run fails:** for a temporary problem, use **Re-run failed jobs** in the Actions tab.
  That reruns the same code, so if the code or the tag was wrong, fix it on `main` and
  publish a new version.
- **After the first server release:** check that the package is public (GitHub → Packages →
  kidshelf → Package settings). Otherwise `docker run` needs a login to download it.

## Findings (2026-12-06)

A survey of a few public libraries' catalogs (one US and three Australian
library services), using the public search APIs.

| Library | Libby | Kids' comics | Openable in KOReader |
|---|---|---|---|
| US library A | yes | 1543 | 219 (14%), 133 available now |
| AU library B | yes | 68 | 3 |
| AU library C | yes, but **magazines only** (no ebooks) | 0 | 0 |
| AU library D | site in "Preview", no catalog | 0 | 0 |

- The big series (Dog Man, Bluey, Baby-Sitters Club graphic novels, most
  Scholastic/Graphix) are Libby-reader / Kindle / Kobo only on Libby. **No ACSM.**
- Openable in KOReader: Big Nate, Garfield, Peanuts, Phoebe and Her Unicorn,
  Lumberjanes, Timmy Failure, Tea Dragon, Dork Diaries, some Wings of Fire and
  Warriors graphic novels.
- 949 of library A's kids' comics come in Kindle format. Kindle delivery is
  US-library-only and needs a click on Amazon's site per book: a possible
  "parent approves on phone" path into the Kindle's built-in reader.
- The Australian libraries' ebooks are on BorrowBox (below).

### BorrowBox (public search, no login)

Every children's eBook at all three BorrowBox libraries surveyed is
`encryptedAcs` (Adobe ACSM), so all of them open in KOReader:

| Library | Kids' comics (genre 1330) | All children's eBooks |
|---|---|---|
| BorrowBox library 1 | 69 (46 available now) | 1592 |
| BorrowBox library 2 | 255 (195 available) | 4186 |
| BorrowBox library 3 | 93 (47 available) | 1412 |

- Series found in children's eBooks: Bluey, Captain Underpants, Diary of a Wimpy
  Kid, The Bad Guys, Big Nate, Wings of Fire, Amulet, Cat Kid. Not found: Dog
  Man, Baby-Sitters Club.
- Loans moved from `/api/v1/loans` to `/api/v3/loans` between 2026-12-06 and
  2026-12-21 (the old address answers 404). `GET /api/v3/loans/buckets` lists loans and
  reservations, `POST /api/v3/loans?loanType=loan|reserve&productId=..` borrows. If "My
  books" goes empty again, check the log for BorrowBox warnings first.
- Early return is `DELETE /api/v3/loans/{id}` (the same call cancels a
  reservation). The web app also has error messages for a return refused after
  Adobe fulfilment (`err.loan.return.failed.fulfilled_by_ade`) and for
  daily/weekly/monthly early-return limits. kidshelf passes these on to him in
  plain words if they ever come up.
- Reservations are borrowed automatically when it's his turn, and then show up
  as his loan.
- Search: `POST /api/v1/search/products?siteId=..&offset=..&limit=..` with
  `{"searchOperation":"DISJUNCTION","searchTerm":{TITLE,SERIES,AUTHOR,...: q} (or {} to browse),
  "fuzzy":false,"filters":{"genre":["1330"],"ageCategory":["Children"],"loanFormat":["eBooks"]}}`,
  plus headers `app-siteId`, `app-language` and `X-XSRF-TOKEN` (taken from the cookie set by `GET /`).
  `sortBy`: `RELEVANCE` or `MOST_POPULAR`; `availableOnly=true`. An old browser
  User-Agent is redirected to `/outdated.html`.

### Libby account access: blocked

Pairing works up to the last step: the code is accepted and the blessing is issued.
Then `POST chip/clone` returns 403 `missing_chip`. The Libby web app signs every
request with obfuscated code (`obf/shib.js`), and kidshelf won't reverse-engineer
that. The public catalog search still works.

A headless browser driving the real libbyapp.com doesn't get around this either
(`scripts/libby_browser_spike.py`, tested 2026-12-06). The saved session
signs in, and the app's own account sync and book data load. The clicks through
Manage Loan → Read With → EPUB work. But the `.acsm` request itself returns 403
with OverDrive's private-API notice. OverDrive blocks automated browsers at the
download step, and kidshelf won't try to hide that it's automated. What's left
for Libby is manual: a parent downloads the `.acsm` in the real app and kidshelf
delivers it.

### End-to-end test: passed

*Game On!* was borrowed on libbyapp.com and fulfilled as
`ebook-epub-adobe`. acsm.koplugin v0.0.16 on KOReader v2026.07.1 opened it.
An `.acsm` token's `<expiration>` was about 6 h after download, so the server
fetches a fresh one on every download rather than storing them.

## Status / next steps

- [x] Merged catalog, OPDS feeds, borrow/hold/return, rules: tested with fakes
      and against the live public catalogs.
- [x] BorrowBox feasibility: all kids' eBooks are Adobe ACSM at the three
      libraries surveyed.
- [x] BorrowBox provider: sign-in, search, borrow, `.acsm`, early return,
      reservations. Tested with fakes; public search tested live.
- [x] First real BorrowBox sign-in and borrow (2026-12-06): *Big Shot*
      borrowed through kidshelf, loan JSON matched the parser (`loanType: "loan"`,
      `endDate` in epoch ms), `.acsm` fetched from `acs-fulfillment.borrowbox.com`.
- [x] BorrowBox `.acsm` opened by acsm.koplugin v0.0.16 on the Kindle (*Big Shot*,
      2026-12-06): Bolinda's ACS server works as well as OverDrive's.
- [x] Running on a home server (Docker), reachable on the LAN.
- [x] Kindle through the home server (2026-12-06): catalog, My books, opening a
      loan (fresh `.acsm` over Wi-Fi) and search all work.
- [ ] BorrowBox's new loans API (2026-12-21): sign-in and listing checked live on two
      cards with no loans. Borrow, open and return still need one real try.
- [ ] `kidshelf.koplugin` on the Kindle: tested against KOReader's own OPDS code on a
      computer, not yet on the device.
- [ ] A first new borrow, an early return and a waiting list, done from the Kindle.
- [x] Libby account access via a headless browser: tried, blocked at the `.acsm` step (see above).
- [x] Libby manual delivery: requests, contacts (ntfy/webhook/email), upload page and
      watched folder. Tested with fakes, plus an end-to-end run against the live public
      catalog with a real Libby `.acsm`.
- [ ] Manual delivery on the Kindle: a real request, upload from a phone, open.
