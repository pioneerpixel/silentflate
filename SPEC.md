# silentflate: specification

Status: v1.4, 2026-12-25. Scope: the core pipeline; the rule files are in `extractors/`. v1.1, 2026-12-20, adds, after the
second review: extractor updates re-derive the baseline (§6.2), `close_timeline` (§6.3), a delivery pass that stops on
the first failure (§12.1), and deadlines kept after a vendor tidies (§12.3). After the third review, a version bump
can accept renamed keys despite the mass-removal guard (§6.2 step 3). After the ninth review, labels compare against
the timeline in force, and rule 3a also covers early ends and tidies that change later dates (§10.2). After the
eleventh review, exports and schedule messages say when a page can no longer be read (§12.1, §12.3), a long DEGRADED
page exits 1 (§13), and public copies are looked up, requested without an account and checked by value (§12.2).
v1.2, 2026-12-21, adds feeds: blogs whose posts are found through a list (§7.5). v1.3, 2026-12-22, adds sources that are
paused or awaiting permission (§14), the postponement in rule 3a (§10.2), the credits of a page (§12.3) and alerts by
GitHub issues (§12.3). v1.4, 2026-12-25, adds `status.json`, which says when each page was last read (§12.3).

silentflate watches a small set of vendor pages and detects changes in specific values: prices, limits and dates. For each
change it keeps a verifiable before/after record and sends a notification. It also exports static JSON files for a static
deadline site.

Requirement words: MUST, MUST NOT and SHOULD carry their RFC 2119 meaning.

---

## 1. Scope

In scope:
- the generic core: fetch, store raw, extract, canonicalize, hash, diff, confirm, store, notify, archive, export;
- one extractor rule file per page;
- a CLI;
- systemd units for the Linux box;
- tests against saved HTML fixtures, using one throwaway extractor.

First pages:

| page_id | vendor | URL |
|---|---|---|
| `openai-pricing` | openai | https://developers.openai.com/api/docs/pricing |
| `google-pricing` | google | https://aistudio.google.com/docs/pricing |

Two blogs follow, as feeds (§7.5):

| feed id | vendor | list |
|---|---|---|
| `workspace-updates` | google-workspace | https://workspaceupdates.googleblog.com/feeds/posts/default?redirect=false |
| `exchange-blog` | microsoft | https://techcommunity.microsoft.com/category/exchange/blog/exchange |

At most six sources are watched. The last two are the pricing page of Anthropic, and of xAI the pricing page and the
release notes (dated model retirements), which count as one source. They have no rule file yet.

Each source has a state (§14), and only an active one is read. Since 2026-12-22 `openai-pricing` and `exchange-blog` are paused and the last
two sources are awaiting permission, each until its vendor agrees in writing or terms are found that clearly allow
automated access.

Out of scope: browser rendering, screenshots, LLM summaries, subscribers and billing,
Slack and CRM, a browser extension and email.

## 2. Principles

1. **Deterministic first.** The pipeline hashes extracted values, never whole pages. The same input bytes, extractor
   version and clock MUST give the same records, hashes and exports.
2. **Local snapshots are the source of truth.** Every fetched body of a page or post is stored raw, with its timestamp and
   SHA-256; that of a feed's list only when it has news (§7.5). Any record can be re-derived from those raw bodies
   (`silentflate verify`).
3. **Fetched page text is data, never instructions.** Nothing from a page is executed, evaluated, used as a template or
   followed as a link. One exception: the addresses of a feed's posts, after the checks of §7.5. It is never put into a commit message or a shell command. It appears only as escaped data in
   JSON, SQLite and webhook payloads.
4. **Polite and honest fetching.** The pipeline respects robots.txt by intent and identifies itself honestly. It makes
   one fetch per page per run, with one confirmation re-fetch allowed only when the page changed or can no longer be read
   (§7.4). It uses a conditional GET where the server supports it. It MUST NOT reach a disallowed URL by any side route,
   such as mirrors, caches, archive copies or alternative hosts. The same goes for a source that is not active (§14).
5. **Standard library first.** Python 3.12+. Dependencies MUST be justified in this file: an industry standard, not
   worth re-implementing, and low overhead. Current list:
   - `protego` (pinned in `requirements.txt`): Scrapy's pure-Python robots.txt parser, which implements RFC 9309 parsing
     and matching (longest match, `*` and `$`). Hand-rolled matchers get the edge cases wrong (CPython releases
     differ: older `urllib.robotparser` versions are first-match). It has no dependencies of its own.
   - The `git` CLI, used by the export step (§12.3). It is the standard tool for the job and is already on the box.

   Install with `python -m venv .venv && .venv/bin/pip install -r requirements.txt`. `.venv/` is git-ignored.
6. **Generic core, page-specific rule files.** No page-specific logic lives in `silentflate/`. Everything that knows
   about one page lives in `extractors/<page_id>.py`.
7. **Functional core, imperative shell.** Parsing, canonicalization, hashing, diffing, labelling and export rendering are
   pure functions. Network, filesystem, database, clock and `git` sit behind small interfaces (§15), so tests use fakes
   and a later move to Cloudflare can swap the adapters.

## 3. Layout

```
silentflate/            core package (python -m silentflate)
  __main__.py, cli.py   CLI entry (§13)
  config.py             TOML config via tomllib (§14)
  model.py              dataclasses: RawValue, Value, Segment, Snapshot, Change, Incident, FetchResult
  clock.py              Clock interface + system clock
  robots.py             robots.txt fetch, status rules and cache; matching via protego (§7.2)
  fetch.py              Fetcher interface + urllib implementation (§7)
  rawstore.py           content-addressed raw body store (§9.1)
  helpers.py            generic extraction helpers for rule files (§6.3)
  extract.py            loads and runs a rule file, validates its output (§6)
  canon.py              canonicalization (§5)
  merkle.py             leaf, node and root hashes (§8)
  diff.py               leaf diff, labels, schedule evaluation (§10)
  db.py                 SQLite adapter, schema, D1-safe batch writes (§9.2)
  pipeline.py           per-page run, guards, confirmation, commit (§11)
  feeds.py, posts.py    runs of feeds; which posts are known, due and exported (§7.5)
  notify.py             Standard Webhooks signing, outbox delivery (§12.1)
  archive.py            Internet Archive captures (§12.2)
  export.py             deterministic JSON export + git publish (§12.3)
extractors/             one rule file per page or feed; blog.py is shared by the blogs
tests/                  unittest suites; fixtures/ holds small synthetic HTML (§16)
deploy/                 silentflate.service, silentflate.timer, silentflate-watch.timer
silentflate.example.toml
```

Runtime data lives in `data/` (database and raw bodies) and `export/`. Both are git-ignored.

## 4. Data model

### 4.1 Keys

A value key is a path of segments joined by `/`. Each segment matches `[a-z0-9][a-z0-9._-]*`. Example:
`gemini-3.8-flash/standard/paid/input`. Every segment but the last names a section, which is used by the Merkle tree
(§8). Keys MUST be unique within one extraction. A duplicate key is an extractor error (§11.3).

### 4.2 Values and timelines

Every watched value is a **timeline**: one or more segments, each holding a value and the dates it applies on.

```
Segment = { value: str, from: "YYYY-MM-DD" | null, until: "YYYY-MM-DD" | null }   # both bounds inclusive
Value   = { key, kind, unit, currency, tz, timeline: [Segment, ...], label }
```

- `kind` is one of `price`, `limit`, `date`, `text`.
- `unit` is free text from a small vocabulary chosen by the extractor (e.g. `per_1m_tokens`), or null. `currency` is an
  ISO 4217 code or null.
- `tz` is the IANA time zone the page states for its dates (e.g. "(Pacific time)" gives `America/Los_Angeles`), or null
  when the page states none. The pipeline MUST NOT guess a time zone. Null is recorded as null.
- `label` is a human-readable name for exports (e.g. "Gemini 3.8 Flash, input, paid tier"). It is not hashed.
- A value with no dates has one segment, `{value, from: null, until: null}`.
- Segments are sorted by `from` (null first) and MUST NOT overlap. Overlap is an extractor error.

Example from today's Google page:
`$0.75 through December 31, 2026. / $1.50 starting January 1, 2027.` becomes
`[{value:"0.75", from:null, until:"2026-12-31"}, {value:"1.5", from:"2027-01-01", until:null}]`.

**Effective value.** At instant *t*, the effective value is the segment whose date range contains the calendar date of
*t* in the value's `tz`, or in UTC when `tz` is null. When `tz` is null, records and exports carry `tz: null` and
`boundary_basis: "UTC"`, so the assumption stays visible.

### 4.3 Records

- **Snapshot**: one confirmed extraction of one page. It holds the page id, fetch id, raw SHA-256, extractor version,
  root hash, value count and all values.
- **Change**: one changed key. It holds the vendor, page, key, label (§10.2), cause (`page_edit` or `schedule`),
  detected_at, effective_at, the before and after Values (null when absent), both snapshot ids, both raw SHA-256s and
  the archive URL. `change_id` = first 32 hex characters of
  SHA-256(`page_id|key|before_leaf|after_leaf|cause|effective_at`), so re-running the same input never duplicates a
  record.
- **Incident**: a page-level event that is not a value change: `EXTRACTOR_BROKEN`, `SOURCE_DEGRADED`,
  `SOURCE_RECOVERED`, `POSSIBLE_AB`, `BLOCKED_BY_ROBOTS`, `EXTRACTOR_UPDATED`.

All timestamps are ISO-8601 UTC text, `YYYY-MM-DDTHH:MM:SSZ`. All prices and numbers are decimal strings, never floats.

## 5. Canonicalization

`canon.py` applies these steps, in order, to every text field of a RawValue before it becomes a Value:

1. Unicode NFKC.
2. Map curly single and double quotes to `'` and `"`, map the dashes U+2010–U+2015 and U+2212 to `-`, and map NBSP and
   other `Zs` spaces to U+0020.
3. Collapse whitespace runs to one space and strip the ends.
4. `price` and `limit` values: strip the currency symbol and thousands separators, parse with `decimal.Decimal`, and
   render the normalized form in fixed-point notation (`"0.750"` becomes `"0.75"`, `"1,000,000"` becomes `"1000000"`,
   `"2.50"` becomes `"2.5"`). A value that does not parse is kept as text, and its kind becomes `text`. The kind is
   recorded, and the change is never silently dropped.
5. Dates are rendered as `YYYY-MM-DD`.
6. **Masking.** A rule file MAY declare `VOLATILE_KEYS`, regexes matched against keys. Matching values are stored but
   left out of hashing and diffing, for things like "last updated" stamps and build ids. The mechanism is in the core;
   the patterns live in the rule file. Neither first page has such a stamp today.

The canonical string of a Value is its JSON with sorted keys, no insignificant whitespace and `ensure_ascii=False`,
over `{currency, kind, timeline, tz, unit}`; `label` is excluded. Every scalar is a string or null, so this output is
the same as RFC 8785 (JCS) for these objects without implementing JCS's number rules.

## 6. Extractor rule files

### 6.1 Contract

`extractors/<page_id>.py` is trusted code in this repository and is loaded by module name from the config. It defines:

```python
EXTRACTOR_VERSION: str            # bump on any change in output
MIN_VALUES: int                   # fewer values than this = broken (§11.3)
VOLATILE_KEYS: list[str] = []     # optional masking regexes (§5)
def extract(body: str) -> list[RawValue]: ...
CREDITS: str                      # optional: link to the credit the page's licence asks for (§12.3)
```

`extract` MUST be pure: no network, files or clock. It receives the decoded body and returns RawValues: key, kind,
unit, currency, tz, label, plus either `text` (to be parsed with `helpers.parse_timeline`) or `timeline`. It MUST raise,
not return partial output, when the page structure it expects is missing.

The rule file of a feed (§7.5) also defines the following. Its `extract` reads a post, and `MIN_VALUES` is usually 0.

```python
MIN_POSTS: int                    # fewer posts on the list than this = broken
POST_URL: str                     # regex that every post address must match in full
def posts(body: str) -> list[Post]: ...     # Post(id, url, revision); revision changes with an edit
```

### 6.2 Extractor version changes

When `EXTRACTOR_VERSION` differs from the baseline's, the pipeline separates the rule-file edit from vendor edits:

1. It re-extracts the **baseline's own raw body** with the new rule file. If that succeeds, it writes a `rebaseline`
   snapshot from it: same `raw_sha256` and `fetch_id` as the old baseline, the new extractor version, the new root. It
   logs an `EXTRACTOR_UPDATED` incident listing the keys that appeared, disappeared or changed between the two
   extractions of that same body. No change records are written for it, since the vendor changed nothing. It also
   drops the stored validators (§7.1). They may come from a later body that the old rule file read as unchanged but
   the new one reads differently, and a 304 to them would stand for that body. Until a body is accepted again,
   requests are unconditional.
2. The current fetch is then compared with that re-derived baseline exactly as in §11.1 steps 5–8: the mass-removal
   guard (with the exception in step 3), the confirmation re-fetch and `page_edit` change records all apply. A vendor
   edit made while the page was
   BROKEN, or in the same hour as the rule-file edit, is therefore still recorded and alerted.
3. Guard exception: the re-derived baseline still has the old keys. When the vendor renamed more than half of them
   (keys come from anchors and wording), the mass-removal guard would trip on every run, and a version bump, the way
   to accept a redesign, could not end BROKEN. So in a run where step 1 succeeded, a current body that extracts
   cleanly (at least `MIN_VALUES` values, valid keys, no duplicates or overlaps) and is not shrunk (§11.2), but trips
   the mass-removal guard against the re-derived baseline, is not BROKEN. It is confirmed by the normal re-fetch
   (§7.4), even when the page is already BROKEN:
   - Confirmed: the step 4 fallback. A `rebaseline` snapshot of the current body, with the current fetch's
     `fetch_id`; no change records. A second `EXTRACTOR_UPDATED` incident lists the keys that appeared, disappeared or
     changed against the re-derived baseline, with `"guard_tripped": true` and the guard's `reason`. Vendor value
     edits may be hidden among them, as in step 4. Coming back from an alerted BROKEN state sends `source.recovered`
     once (§11.4).
   - Not confirmed: the usual `POSSIBLE_AB` rules of §7.4. The re-derived baseline stays. A page that was BROKEN
     stays BROKEN, with no `source.recovered`, because mixed evidence is not a recovery; a later bump retries once the
     vendor serves one page steadily. A page that was not BROKEN is handled like any candidate.

   Runs without a version change keep the guard unchanged. A rule file that changes its own key scheme does not
   trip the guard, since step 1 gives the baseline the new keys too.
4. Fallback: if the new rule file cannot read the old baseline body (for example, the fix is for a redesign), the
   pipeline re-baselines on the current body and writes no change records, as before. The `EXTRACTOR_UPDATED` incident
   then carries `"baseline_reextracted": false` and lists the differences against the old baseline, because vendor
   changes may be hidden among them. Its `reason` gives the failure as `"<exception type>: <message>"` (at most 300
   characters), so that a storage fault (an unreadable raw body, a missing fetch row) or a rule-file bug is not
   mistaken for the expected case, where the new rules cannot read the old layout.

`verify` (§13) checks every snapshot's `raw_sha256` and root against its fetch row, `rebaseline` snapshots included.
The one exception is a snapshot re-derived in step 1. It shares an older fetch, whose row keeps the root that the old
extractor produced at fetch time. For it, `verify` requires another snapshot of the same fetch whose root matches the
row (the one first made from that fetch). The re-derived root itself is proven only by re-extraction, while its
extractor version is current.

### 6.3 Generic helpers (`helpers.py`)

These are pure functions with no page knowledge, written for the structures the research found:
- `html_text(body, selector)`: text of the elements matching a small tag, id or class selector, using `html.parser`.
- `text_blocks(markup, selector=None)`: `(tag, text)` for every paragraph, list item, heading and so on. Struck-out
  text (`<del>`, `<s>`, `<strike>`, a line-through style) is left out: the author has replaced it.
- `pre_blocks(body)`: unescaped text of `<pre>` elements.
- `tables(markup)`: parse `<table>` markup into rows of cell text, keeping header cells. Works on the unescaped
  `<pre>` content (a two-pass parse).
- `markdown_sections(text)`: split Markdown into `(heading, anchor, body)` from `## Title {#anchor}` headings.
- `astro_props(body, component_pattern)`: find `<astro-island>` elements whose `component-url` matches, HTML-unescape
  `props` and decode Astro's `[tag, value]` serialization (tag 0 is a plain value, tag 1 an array; anything else raises).
  `astro_islands(body, component_pattern, wrapper)` does the same and also returns each island's enclosing `wrapper`
  attribute. With `exact=True`, JSON numbers with a fraction or exponent are decoded as `Decimal`, so that a rule
  file can write them in fixed point (§5): a float's `repr` gives `5e-05`, which is not a number there.
- `parse_timeline(text)`: parse English dated-value phrases (`X through <Month D, YYYY>.`,
  `X starting <Month D, YYYY>.`, `X until …`, `X from …`, and an undated `X`) into Segments. The month may be
  abbreviated (`Jan 1, 2027`, `Sept. 30, 2027`). Unknown dated phrasing (something date-shaped outside those forms)
  raises; a bare number such as `2000` or a keyword without a date is a plain value. One undated value may sit next
  to a dated one, separated by ` / ` before a currency amount: `$0.30 / $0.50 starting March 1, 2027.` or
  `$0.50 through February 28, 2027. / $0.30`. `close_timeline` then closes it (0.30 until 2027-02-28). Other
  slashes belong to a value (`$1 / 1M tokens`). With two or more undated values nothing is closed, so validation
  reports the overlap.
- `DATE` and `parse_date(text)`: the date pattern of those phrases (full or abbreviated month) and its ISO date,
  with month names matched by the helper rather than by locale-dependent `strptime`. Rule files that read their own
  date phrases use them, so that both accept the same dates.
- `DATEISH_RE`: the "date-shaped" test that `parse_timeline` uses: a month name or abbreviation next to a number,
  ISO or slash dates, or a date word (starting, effective, by, …) before a month or year. A rule file that reads its
  own date phrases MUST raise when it matches what is left of a value after the recognised phrases are removed, so
  that unknown dated wording breaks the page instead of becoming an undated value.
- `close_timeline(segments)`: close the one open-ended undated segment of a value against its dated neighbours. With
  one undated segment `X` and dated segments that only start (`Y starting D`), `X` becomes `until D−1`. With dated
  segments that only end (`Y through D`), `X` becomes `from D+1`. Anything else is returned unchanged, so a real
  overlap still fails validation (§4.2). Vendors often announce a new price next to an undated current one
  ("$0.30" / "$0.50 starting March 1, 2027"). Without this, the announcement itself would mark the page BROKEN.
- `slug(text)`: build a key segment from text.

## 7. Fetching

### 7.1 Requests

- `urllib.request` over HTTPS only. The User-Agent is `silentflate/<version> (+https://github.com/pioneerpixel/silentflate)`.
  No other identity is sent.
- Headers: `Accept: text/html`, `Accept-Encoding: gzip` (decompressed with `gzip`). On a normal fetch, also
  `If-None-Match` and `If-Modified-Since` from the last accepted 200 response (one the baseline stands for; see also
  §6.2 step 1), each only when that response carried it. Per
  RFC 9110 §13.1.3 the server ignores `If-Modified-Since` when `If-None-Match` is present, so sending both is harmless.
  Validators are echoed byte for byte. Weak ETags are fine, since `If-None-Match` uses weak comparison (§13.1.2).
- Timeout 30 s for each wait on the server, and 60 s for the whole request, checked while the body comes in: a server
  that sends a byte now and then would otherwise use up the run. The time spent on the headers counts, but is only
  checked once the body starts. Maximum decoded body 5 MiB. Both are errors.
- Up to 5 redirects. Each target MUST be HTTPS and MUST pass the robots check. A redirect to a different host is
  recorded in the fetch row. `If-None-Match` and `If-Modified-Since` go only to the requested URL, never to a
  redirect target, since they describe the requested URL's last body.
- Body decoding: the charset from Content-Type, else UTF-8 with `errors="replace"`. The raw bytes are stored before
  decoding.
- **304**: no new raw body. The fetch row points at the previous raw SHA-256, and the previous snapshot stands.
  Extraction is skipped; the schedule evaluation (§10.3) still runs.

What the sources support (checked 2026-12-22): OpenAI (paused) sends a weak ETag and Last-Modified and has answered 304.
The Workspace Updates feed sends both and mostly answers 304. Google's pricing page sends neither and returns
`Cache-Control: no-store`, so every run of it is a full fetch of about 27 KB.

### 7.2 robots.txt (RFC 9309)

- Fetch `https://<host>/robots.txt` at most once per 24 h per host, and cache the result in the database.
- Group selection: the group whose product token matches `silentflate` case-insensitively, else the `*` group.
- Matching: **longest match wins; on equal length, `Allow` wins**, with `*` and `$` supported. This is done by
  `protego` (§2.5), not by `urllib.robotparser`, which applies the first match in file order on older CPython releases. A test MUST show protego
  choosing the longest match on a file where first-match gives the opposite answer. The status rules and the cache
  below are silentflate's own code.
- Status handling: 2xx is parsed (up to 500 KiB). 4xx means everything is allowed, except 429: rate limiting says
  nothing about the rules, so it counts as unavailable. 5xx, 429 or unreachable means everything
  is disallowed, unless a good copy (a 2xx or other 4xx result) under 30 days old is cached, in which case that copy is used
  (RFC 9309 §2.4). A failed fetch is not cached and does not replace the good copy; the next run tries again. Up to 5
  redirects are followed.
- A disallowed page gets a `BLOCKED_BY_ROBOTS` incident and is not fetched. No alternative route is tried (§2.4).
- Status on 2026-12-20: OpenAI allows everything. Google's `*` group disallows `/app`, `/prompts/`, `/billing` and
  others, with nothing matching `/docs/pricing`.

### 7.3 Schedule

- `deploy/silentflate.timer` runs `silentflate run` with `OnCalendar=*-*-* *:17:00`, `RandomizedDelaySec=5m` and
  `Persistent=true`. That is hourly, 24 fetches per active page per day, without the watch windows and confirmations.
- `deploy/silentflate-watch.timer` runs `silentflate run --watch-only` every 15 minutes. It fetches only pages inside a
  **watch window**, 4 fetches per page and hour. For the others it only evaluates the dates (§10.3); what follows the
  pages in a run (§11.1) is done as usual. Windows are:
  - derived automatically: for each future segment boundary date *D* on a page (early tidies included, §10.3),
    00:00–09:00 UTC on *D*, which covers midnight UTC and midnight Pacific;
  - plus any manual windows in the config, which count for every active page. The example has one that starts at 20:00 UTC on
    December 31, 2026: a postponement published after the last hourly fetch of that day would otherwise be read only
    after the increases of January 1 are recorded.
- Runs never overlap: an exclusive lock on `data/run.lock` (`fcntl.flock` on POSIX, with an `msvcrt` fallback so the
  tests also run on Windows), and a second run exits 0 with a warning. If the run that holds the lock started more
  than 1 h ago, it has hung: the second run logs an error and exits 1, since otherwise every later run would exit 0
  without fetching anything.

### 7.4 Confirmation re-fetch

When a fetch yields a root hash that differs from the baseline, or the same root with another label, the pipeline waits
`confirm_delay` (default 120 s; at most 30 s for a post, §7.5) and fetches once more, sending the first fetch's validators.
A page that turns BROKEN is confirmed in the same way (§11.3); while it stays BROKEN there is no second fetch, unless only
the mass-removal guard trips after a rule-file update (§6.2 step 3).
- If the second extraction root equals the first (or the response is 304), the change is **confirmed**.
- If the second root equals the baseline, it records a `POSSIBLE_AB` incident (the page flipped back), keeps the
  baseline, and sends no change alert.
- If the second root is a third different value, it records a `POSSIBLE_AB` incident and keeps the baseline. The next
  run decides afresh.

These are the only cases where a page is fetched twice in one run.

### 7.5 Feeds

A blog states a date in one of many posts, and may edit that post later. A `[[feed]]` in the config names the page that
lists the posts. The list is read on every full run, only to find posts and their revisions. Each post is then a page of
its own, with the id `<feed id>.<post id>` and its own baseline, raw bodies, changes, public copy and `verify`.

**Which posts are fetched.** At most 3 per feed and run, with 5 s before each:
1. first, a post that is new, whose revision on the list changed, or that was read with another `EXTRACTOR_VERSION`;
2. then, a post that states a coming date and was not read for 24 h, also after it has left the list.

A post whose fetch failed waits 6 h. When a post is DEGRADED, the feed's other posts wait for the next run. When the
list cannot be read, no post is fetched, but the dates already known still take effect (§10.3). A watch run fetches
neither lists nor posts. It only evaluates dates.

**Addresses.** An address from the list is fetched only if it is HTTPS, on the exact host of the feed's own URL,
at most 500 characters long and matches `POST_URL` in full. One bad entry makes the whole list unreadable (BROKEN).
The robots check (§7.2) applies to every post. A list holds at most 100 posts.

**What is a change.**
- The posts of a feed's first list are its starting point: baselines without change records, as for any page.
- A post found later is news. Each coming date it states is a `VALUE_ADDED` change (cause `page_edit`) without a before
  side: `before` and the before snapshot are null. A new post without a coming date gives no message.
- An edit of a post is a change like on any page, confirmed by a second fetch after 30 s (or `confirm_delay_s` if that
  is less). The mass-removal guard (§11.3) does not apply, since a post has few values and one edit can change them all.
- A post that leaves the list was not removed. Nothing is recorded.

**What is stored.** The body of a list is kept only when the list has news or cannot be read; it differs on every fetch
and would add megabytes a day.

**What the two rule files read.**
- Workspace Updates: the lines under "Rollout", per release track. The weekly recaps are skipped, since they repeat
  other posts. The list is the blog's Atom feed; with `?redirect=false`, because without it the server redirects to
  another host over plain HTTP.
- Exchange: every sentence that names a time still to come on the day the post was published. The entries of a post's
  own list of updates ("December 9, 2026: Added…") are left out. The list is the blog's category page. No RSS path is
  used.

In both, only a full date (month, day, year) becomes a boundary. "Toward the end of January 2027" stays text: an edit of
it is a change, but it fires no schedule change. The key of a sentence leaves its dates out, so moving a date changes
the value under the same key; rewriting the sentence gives one removed and one added value.

## 8. Merkle hashing

All hashes are SHA-256, written as lowercase hex. Prefixes separate the domains.

- Leaf: `H("LEAF:" + key + ":" + canonical_value)`.
- Section node: `H("NODE:" + section_path + ":" + "\n".join(sorted(child_hashes)))`, where children are the leaves and
  subsections directly under that path.
- Root: `H("ROOT:" + page_id + ":" + "\n".join(sorted(top_level_child_hashes)))`.
- Masked values (§5) are excluded.

Uses:
- If the roots are equal, nothing has changed, with no per-key work.
- If the roots differ, walking the differing section nodes narrows the diff.
- The root is stored per snapshot and fetch, so `verify` can prove a record against its raw body.

## 9. Storage

### 9.1 Raw bodies

Each raw body is stored gzip-compressed at `data/raw/<sha[0:2]>/<sha>.gz`, where `sha` is the SHA-256 of the
uncompressed bytes. Storage is content-addressed, so identical bodies are stored once. Response headers and metadata go
in the `fetches` table. Raw bodies are kept indefinitely: about 2.4 MB a day before compression.

### 9.2 SQLite (D1-compatible where free)

- Stdlib `sqlite3`, with `STRICT` tables, `PRAGMA foreign_keys=ON` and WAL mode.
- **D1 compatibility rules:**
  - SQL text never contains `BEGIN`, `COMMIT`, `ROLLBACK` or `SAVEPOINT`.
  - All writes of one page commit go through `db.batch(statements)`. The local adapter runs the batch in one
    transaction; a D1 adapter would map it to `batch()`.
  - At most 100 bound parameters per statement, and statements under 100 KB.
  - No custom SQL functions.

Tables (columns abridged; the full DDL goes in `silentflate/schema.sql`):

| table | purpose |
|---|---|
| `runs` | run_id, kind (`full`/`watch`/`replay`), started_at, finished_at, exit_code |
| `pages` | page_id, vendor, url, extractor |
| `page_state` | page_id, status (`OK`/`DEGRADED`/`BROKEN`/`BLOCKED`), baseline_snapshot_id, consecutive_degraded, alerted_status, retry_after, etag, last_modified, last_raw_sha256, last_evaluated_at |
| `fetches` | fetch_id, run_id, page_id, attempt (1 or 2), requested_at, status_code, final_url, etag, last_modified, headers_json, raw_sha256, bytes, root_hash, outcome |
| `snapshots` | snapshot_id, page_id, fetch_id, raw_sha256, extractor_version, root_hash, value_count, created_at, reason (`baseline`/`change`/`rebaseline`) |
| `snapshot_values` | snapshot_id, key, kind, label, canonical, leaf_hash; PK (snapshot_id, key) |
| `changes` | change_id, page_id, vendor, key, label, cause, detected_at, effective_at, before_json, after_json, before_snapshot_id, after_snapshot_id, before_raw_sha256, after_raw_sha256, archive_url |
| `changes_fts` | FTS5 over vendor, page_id, key, value label, change label, before text, after text; written in the same batch as `changes` |
| `incidents` | incident_id, page_id, kind, at, detail_json, fetch_id |
| `outbox` | msg_id, event_type, payload, created_at, attempts, next_attempt_at, last_status, state (`HELD`/`PENDING`/`DELIVERED`/`DEAD`) |
| `captures` | snapshot_id, page_id, state (`WAITING`/`LINKED`/`COVERED`/`GAVE_UP`), attempts, saves, next_attempt_at, checked_at, error, rejected_json, archive_url, captured_at, content_type, raw_sha256, differs_json |
| `posts` | page_id, feed_id, revision, read_revision, listed, announce, first_seen, last_date (§7.5) |
| `robots_cache` | host, fetched_at, status, body |
| `meta` | key, value; holds `schema_version` |

A new snapshot (with its values) is written only when the root changes. Unchanged runs add one `fetches` row per page,
which keeps row writes small (and inside D1's free-plan budget, should the database move there). Labels are not part
of the leaf hashes (§8), so an edit that only renames labels leaves the root as it is. It is still a candidate:
confirmed by the re-fetch (§7.4), it is stored as a `change` snapshot with no change records and no alert, so that
exports carry the new labels.

Schema versions: `schema.sql` always describes the newest schema, and `meta.schema_version` records the version of a
database. On opening an older database, `db.py` runs each migration step (the statements from version n−1 to n) in
its own transaction, then `schema.sql`, which only adds what is missing. A database made before versions were
recorded counts as version 1. A database newer than the code is refused.

One exception: an `EXTRACTOR_VERSION` change (§6.2). The version is part of the snapshot id, so a bump writes a full
`rebaseline` snapshot (about 900 rows for Google) even when the output, and so the root, is unchanged. Its
`created_at` is the run time, while the body it stands for is older (the fetch row has the body's time, which `status` shows). This is
accepted: bumps are rare, and skipping the write would mean either rewriting a stored snapshot's version, which breaks
the reuse below, or a schema change. The opposite happens when a rule file goes back to an earlier version string: the
earlier snapshot is reused, so the baseline changes but no snapshot is written and its `created_at` stays old.

## 10. Diff, labels and schedules

### 10.1 Diff

The diff compares the baseline Values with the candidate Values by key: added, removed, or changed (leaf hashes differ).

### 10.2 Labels

Labels are deterministic. One label is chosen per change, by the first rule that matches:

| # | condition | label |
|---|---|---|
| 1 | key absent in baseline | `VALUE_ADDED` |
| 2 | key absent in candidate, and not an early end (rule 3a) | `VALUE_REMOVED` |
| 3a | early tidy: the effective value changed, but only because the line that ends before the baseline's next boundary was removed; the candidate gives the value the baseline scheduled, either without a date or from a date still ahead, which is then the boundary (the same one, or one that the edit moved); same kind, unit, currency and tz. Also an early end: the key is absent from the candidate, the baseline value is in effect and ends at its next boundary (nothing is scheduled from it), and the edit adds no value in the key's section (§4.1) | `SCHEDULE_TIDIED`; if the edit also changed what comes after the boundary, rules 6–8 on the timeline it leaves in force |
| 3 | effective value changed, kind `price`, both parse as Decimal, same unit and currency | `PRICE_INCREASE` / `PRICE_DECREASE` |
| 4 | effective value changed, kind `limit`, numeric, same unit | `LIMIT_CHANGE` |
| 5 | effective value, kind, unit or currency changed (any other case) | `VALUE_CHANGED` |
| 6 | effective value unchanged; a future segment appears | `SCHEDULE_ANNOUNCED` |
| 7 | effective value unchanged; a future segment's value or dates change | `SCHEDULE_CHANGED` |
| 8 | effective value unchanged; a future segment disappears | `SCHEDULE_WITHDRAWN` |
| 9 | effective value unchanged; only past segments differ (removed, or back when the vendor serves an older page again) | `SCHEDULE_TIDIED` |

"Effective" here means evaluated at the candidate fetch time. Every record keeps the full before and after timelines,
so nothing is lost when a single label is chosen.

Rule 3a (decided 2026-12-21) covers a vendor that tidies the expiring line before its date: "$0.75 through
December 31 / $1.50 from January 1" becoming "$1.50", or "$1.50 starting January 1", on December 31. The date the vendor
stated wins over the page as it now reads, so this is not a price change at detection. A candidate that gives any
other value now, or another value from the boundary on, is a page edit labelled by rules 3–5 as before. So is a
candidate that dates the new value itself, today or earlier ("$1.50 starting December 30, 2026", read on December 30):
the vendor brought the change forward, and the later stated date replaces the earlier one. When that date is still ahead
("$1.50 starting December 30, 2026", read on December 28, the old line gone), the new date takes the place of the
boundary: the old value stays in force until then, the edit is `SCHEDULE_CHANGED`, and the increase is recorded on the
new day (decided 2026-12-21). A postponement is treated in the same way ("$1.50 starting January 15, 2027", the old line
gone): the old value stays in force until January 14, though the page no longer states it (2026-12-22).

Three refinements (decided 2026-12-21, after the ninth review):
- "Baseline" in this table means the timeline in force (§10.3), not only the page as it last read. After an early tidy,
  a later edit is measured from the old line. A revert to the original page changes nothing in force (rule 9,
  `SCHEDULE_TIDIED`, no price alert). An edit to another price is a price change from the value in force (0.75 to
  1.00 is `PRICE_INCREASE`, though the tidied page said 1.50).
- A tidy that also announces, changes or withdraws something after the boundary still keeps the old line in force,
  but takes the rule 6–8 label of the timeline it leaves (for example `SCHEDULE_ANNOUNCED`), so that the later change
  alerts.
- An early end is the same idea for a value whose line simply ends: a notice removed before the date it ends on stays
  in force until that date, which then fires as a schedule change. A value added in the same section may be the
  same notice reworded or extended (notice keys come from their wording), so the removal then stays
  `VALUE_REMOVED`.

### 10.3 Schedule events (cause `schedule`)

At every run, including 304s and watch runs, the pipeline compares each baseline value's effective value at
`page_state.last_evaluated_at` with its effective value now. When they differ, a Change with `cause: "schedule"` is
written: rules 3–5 of §10.2, `effective_at` = the boundary instant, before and after = the same Value (but see early
tidies below), with the two effective segments named in the record. Then `last_evaluated_at` is set to now.

When several boundaries of a value lie between the two times (a source that was paused, a machine that was off), each
one at which the effective value changes gets its own Change, so a price for one month only is not lost.

This is how the Gemini 3.8 Flash increase on 2027-01-01 alerts at 00:00 UTC even if Google has not edited the page. A
later page edit that removes the old line is then a `SCHEDULE_TIDIED` change.

After an early tidy (rule 3a) the baseline no longer shows the boundary, so the value is evaluated on the timeline the
tidy left in force: the before timeline's segments up to the eve of the boundary, then the candidate's from the boundary
on (none after an early end). When the edit moved the date, the boundary is the new one. It applies while the value still equals what the latest early-tidy page edit of that key
left, or, after an early end, while the key is still absent; a second early tidy of the same value keeps what the first
carried. The schedule Change at the boundary is then the same one an untouched page would give (same label and
`effective_at`, the two segments named). Its before side is the value and snapshot that stated the boundary (the page
before the edit, or, when the edit moved the date, the page after it), and its after side is the current baseline (with no value after an early end). Nothing is stored for this: it is derived from
the page-edit records each run.

A rule-file update (§6.2) that renames such a key, or changes its value's canonical form, ends this: the old and new
keys cannot be matched, so the boundary will not alert. Until that boundary, every run logs a warning, `status` names
the key, and `deploy/dryrun.py` exits 1. Such updates SHOULD wait until the boundary has passed.

A source that is not active is not evaluated either (§14). `last_evaluated_at` stands still, so the dates that pass in the
meantime are recorded in the first run after it is active again, with their own `effective_at`. They are recorded from
the page as it was last read, also when the page read in that same run says otherwise. A rule-file update of such a source
SHOULD wait until it has been active again.

## 11. Per-page pipeline

### 11.1 Steps

1. Robots check (§7.2). Skip the page if a `retry_after` from an earlier 429 or 503 is still in the future.
2. Fetch (§7.1) and store the raw body (§9.1).
3. Classify the fetch (§11.2). If DEGRADED, go to step 9.
4. Extract with the rule file, then validate (§11.3).
5. Canonicalize (§5), build the Merkle tree (§8) and compare roots with the baseline.
6. Equal roots: go to step 9. No baseline yet: write a `baseline` snapshot. There are no change records or alerts for a
   first baseline, but the schedule data is in place from that moment.
7. Different roots: diff (§10.1), apply the mass-removal guard (§11.3), confirm (§7.4).
8. Confirmed: in one batch, write the new snapshot, its values, the change records, the FTS rows, the outbox messages
   and the page state.
9. Schedule evaluation (§10.3), then the incident and state bookkeeping (§11.4).

Feeds come after the pages: the list first, then the posts that are due (§7.5).

After all pages:
1. Archive requests for this run's confirmed `page_edit` changes (§12.2).
2. Outbox delivery (§12.1).
3. Export and publish (§12.3).

A failure in one page or step MUST NOT stop the others.

### 11.2 Degraded guard

A fetch is DEGRADED when any of these holds:
- the response is 403, 429 or 5xx;
- there is a network or TLS error or a timeout;
- the Content-Type is not HTML;
- extraction fails (§11.3) **and** the body is under 50 % of the median size of the last 5 OK fetches. A broken page
  that is also much smaller is most likely an error page or interstitial, not a redesign.

On DEGRADED: keep the baseline, write no changes, and increment `consecutive_degraded`. A `Retry-After` on a 429 or 503
sets `retry_after`, at most 24 h ahead.

### 11.3 Broken extractor

The extractor is BROKEN when the rule file does not load (then nothing is fetched), or when the fetch is fine (not
degraded) and any of these holds:
- the rule file raises;
- it returns fewer than `MIN_VALUES` values;
- keys are duplicated or segments overlap (§4.2);
- **the mass-removal guard trips**: more than 50 % of the baseline's unmasked keys are missing from the candidate.
  Masked keys (§5) are volatile, so losing them is no redesign, and they do not count. One exception:
  in a run where `EXTRACTOR_VERSION` changed and the baseline was re-derived, a clean, not shrunk body that only trips
  the guard is confirmed and re-baselined instead (§6.2 step 3).

On BROKEN: keep the baseline, write no changes, and record an `EXTRACTOR_BROKEN` incident. BROKEN is confirmed by the
same re-fetch as a change (§7.4). Without this rule, a redesign the extractor cannot read would look like "no change", or
like hundreds of `VALUE_REMOVED` records.

### 11.4 Incident alerts

| event | alert |
|---|---|
| BROKEN (confirmed) | `source.broken`, once, on entering the state |
| DEGRADED | `source.degraded` after 3 consecutive degraded runs (about 3 h), once |
| back to OK after an alerted BROKEN, DEGRADED or BLOCKED state | `source.recovered` |
| `POSSIBLE_AB` | recorded; no alert |
| `BLOCKED_BY_ROBOTS` | `source.blocked`, once |
| `EXTRACTOR_UPDATED` | recorded; no alert |

## 12. Outputs

### 12.1 Webhook (Standard Webhooks 1.0)

- One message per confirmed change (`value.changed`) and per alerting incident (`source.broken`, `source.degraded`,
  `source.recovered`, `source.blocked`). The payload is `{"type", "timestamp", "data"}`; `data` is the change or
  incident record, the same shape as in `changes.json`.
- A `cause: schedule` message also carries `page_status` (`OK`, `DEGRADED`, `BROKEN` or `BLOCKED`, after this run's fetch)
  and `last_read_at`, the time of the last fetch that gave the content the baseline stands for. A boundary fires from the
  baseline even while the page cannot be read (§10.3), so a vendor may have moved the date since. These two say what was
  known when the message was queued. They are not part of the stored record and not in `changes.json`.
- A change record carries `tiers`: the tiers the value belongs to, such as `{"service": "batch", "plan": "paid"}`, or
  `{}`. A rule file may define `tiers(key)`; both rule files read the tiers from the key, which comes from the page's
  own structure (Google: `model/service/feature/plan/…`; OpenAI: `section/service/…`). Like `source`, it is metadata:
  not stored with the change, hashed or checked by verify, and a failing `tiers()` gives `{}`. A message carries the
  tiers as of queue time and a replay re-sends it as stored, while `changes.json` always reads the current rule file.
  So the two can differ, and messages queued before the field existed lack it: receivers MUST treat it as optional.
- It also carries `source_url`, the address of the page or post. It is optional for receivers in the same way.
- `msg_id` is `msg_` + change_id (or incident_id). It stays the same across retries and replays, so receivers can
  deduplicate.
- Headers:
  - `webhook-id`;
  - `webhook-timestamp` (Unix seconds);
  - `webhook-signature: v1,<base64(HMAC-SHA256(secret_bytes, msg_id + "." + timestamp + "." + body))>`.

  The secret is `whsec_` + base64 of 24–64 bytes; the decoded bytes are the HMAC key. Signing is done with stdlib
  `hmac`, and a test MUST check it against the spec's published example vector.
- The secret comes from the environment variable `SILENTFLATE_WEBHOOK_SECRET` or a file named in the config (mode 0600).
  It never appears in the config file itself, the repository or logs. On POSIX, a secret file that group or others
  can read is refused (delivery fails, and the messages stay queued); Windows has no such mode bits.

**Outbox and fallbacks.**
- Messages are written to `outbox` in the same batch as the change, so a crash cannot lose them.
- Delivery runs at the end of every run, watch runs included: POST with a 15 s timeout. Any 2xx response means delivered.
- A delivery pass stops at the first network error or timeout. That message gets its retry as usual; the other due
  messages are left untouched (no attempt counted) for the next run. A receiver that is down must not hold the run
  lock for 15 s per message: 2027-01-01 alone produces about 70 messages. An HTTP error status (any non-2xx reply)
  does not stop the pass, since the receiver answered; that message alone gets its retry.
- Retry backoff: 5 m, 30 m, 2 h, 5 h, 10 h, then every 10 h, each ±20 % jitter.
- From 72 h after it was queued (or replayed), a message whose next attempt fails is `DEAD`. Age alone never makes it so:
  it may have aged while nothing could be sent (an unusable secret, or the box was off), and then still gets an attempt.
- **No URL configured (the current state):** messages are `HELD`. They do not age and are never attempted.
  - Once a URL is set, `HELD` messages younger than 72 h become `PENDING`.
  - Older ones need `silentflate replay --since`.
- Visibility and recovery:
  - `silentflate status` shows the held, pending and dead counts.
  - A run exits 1 when any message is `DEAD`.
  - `silentflate replay --since <ISO> | --change <id>` re-sends with the original `msg_id`.

### 12.2 Internet Archive (best effort, never blocking)

`archive_url` is a public copy of the page that states the value, so that a reader need not trust this pipeline.

**What gets a copy.** The unit is the snapshot, since one copy shows all its values. A snapshot needs one while a
`page_edit` change it brought, or a value in it that has dates, has no link yet. When none is left, it is `COVERED`.

**One attempt.** Each run makes at most one per page, and one for each of at most 2 posts (§7.5; the least tried
first), for the newest snapshot that is due, before messages are sent:
1. List the existing captures (`/cdx/search/cdx`) made between the last fetch that still read as before and the next
   snapshot (or now). A page's first fetch has no earlier one; there the list starts 24 h before it.
2. Read up to 3 of them, nearest to the fetch first and later ones before earlier ones, as the archive stored them
   (`/web/<timestamp>id_/<url>`, without the archive's own markup).
3. If none fits, ask for a new one: `GET /save/<url>`. Only when a value changed (never for a first snapshot or a
   deadline alone), only while the page is `OK` and still states the snapshot's values, and at most 3 times per
   snapshot. The reply may name a capture from before the edit, so it is checked like any other.

**Proof.** A link is stored only when the page's own rule file reads, from the capture, the same value (leaf hash, §8)
for every change and deadline that still needs one; a removed value must be absent. The bytes never have to match: a
page built by JavaScript differs on every fetch. A capture that states anything else is not read again. The capture's
body goes to the raw store, and `verify` checks it again. `differs_json` lists the snapshot's other values that it does
not state, and those get no link from it.

**Which link a value gets**: the earliest linked capture that states it.
- A `page_edit` change: only one made after the last fetch that still read as before, so that a value changed back is
  not proven by a copy from before the first change. A removal: only the capture of its own snapshot.
- A `schedule` change: the copy of the page that announced it.
- A deadline: any copy that states its timeline. Once the page no longer states the old value, by an early tidy (§10.3) or
  after the date (§12.3), the copy that showed the old line.

A link found later is added to the record, the exports, and the change's message if no attempt to send it was made.
A message that was sent is never rewritten.

**Limits and failures.**
- No account and no keys. Every request follows the archive's robots.txt and carries the usual User-Agent, with 5 s
  between two requests. A page that its own robots.txt forbids is not read through its copies either (§2.4).
- The first network error, 429 or 5xx ends the requests of the run. An unsuccessful attempt is repeated after 1, 3, 8,
  24, 48 and 96 h (longer if `Retry-After` says so, up to 24 h), and then the snapshot is `GAVE_UP`.
- No failure here fails a run or changes its exit code. `silentflate status` shows the counts.

**Basis.** The archive's Save Page Now document (read in December 2026) says that a capture needs an account, but also
gives limits for anonymous use (3 per minute, 200 per day) and 5 or 10 captures per URL per day. In practice the
documented `POST /save` answers 401 without keys, while a plain `GET /save/<url>` without an account made a capture on
2026-12-21. The design stays far under all of those limits, and existing captures come first because the archive may
close this route.

### 12.3 Export for the static deadline site

After every run, `export.py` renders two files into `export/`, `deadlines.json` and `changes.json`. A file is rewritten only when its bytes change. Each is
UTF-8 JSON with sorted keys, 2-space indent, a trailing newline and a stable order. A third one, `status.json`, moves with
time and is described last. `as_of` is the time of the latest
data change, **not** the run time, so unchanged runs produce byte-identical files. "Data change" means the latest
snapshot `created_at` or change `detected_at`. So a version bump moves `as_of` (and gives the site a commit with
0 new changes) even when no value changed, and going back to an earlier version string does not move it (§9.2).

`deadlines.json`: every value with a segment boundary from 90 days ago onward, sorted by (`effective_date`, `id`).
Items come from two sources, merged by `id`:
1. the boundaries in the current baseline timelines, using the timeline an early tidy left in force (§10.3); the items
   up to the pulled-forward boundary cite, as `evidence`, the snapshot that stated it;
2. `cause: schedule` change records whose effective date (the local date of `effective_at` in the value's `tz`, or
   UTC) is no older than 90 days. `before` and `after` come from the record's two segments, `status` is `in_effect`, and
   `evidence` names the raw body of the record's before side, the page that stated the boundary (§10.3). When an edit both
   moved the date and removed the old line, that page proves the date and the new value only. A record that a later edit
   undid (a price rolled back, or a date postponed after it had passed) is left out. Per key, the steps are followed back
   from the value in force: a record is kept only when it gives the value that the next step starts from. It stays in
   `changes.json`.

When both sources give the same `id`, the baseline wins. If it states no old value (the page kept only "$1.50 starting
January 1, 2027"), `before`, `direction` and `evidence` come from the record, provided it has an old value and both have
the same `after`: today's page never stated the old price. A record whose key the baseline no longer has is left out when
a baseline item has the same date, label, values, unit and currency (a rule-file edit renamed the key). Without source 2,
a deadline disappears from the site the moment a vendor tidies the old line after the date passes (§10.3), which is
exactly when it is in effect.

```json
{
  "schema": "silentflate.deadlines/1",
  "as_of": "2026-12-20T21:32:56Z",
  "items": [{
    "id": "google-pricing:gemini-3.8-flash/standard/paid/input:2027-01-01",
    "vendor": "google", "page_id": "google-pricing",
    "source_url": "https://aistudio.google.com/docs/pricing",
    "key": "gemini-3.8-flash/standard/paid/input",
    "label": "Gemini 3.8 Flash, input, paid tier",
    "kind": "price", "unit": "per_1m_tokens", "currency": "USD",
    "before": "0.75", "after": "1.5", "direction": "increase",
    "effective_date": "2027-01-01", "tz": null, "boundary_basis": "UTC",
    "status": "upcoming",
    "evidence": {"raw_sha256": "…", "fetched_at": "…",
                 "archive_url": "https://web.archive.org/web/20261221101313/https://aistudio.google.com/…"},
    "tiers": {"service": "standard", "plan": "paid"},
    "source": {"url": "https://aistudio.google.com/docs/pricing#gemini-3.8-flash",
               "heading": "Gemini 3.8 Flash, standard",
               "cells": [["Feature", ["Input price"]], ["Free Tier", ["Not available"]],
                         ["Paid Tier, per 1M tokens in USD",
                          ["$0.75 through December 31, 2026.", "$1.50 starting January 1, 2027."]]]}
  }],
  "pages": [{"page_id": "google-pricing", "vendor": "google",
             "source_url": "https://aistudio.google.com/docs/pricing",
             "status": "OK", "last_read_at": null}],
  "credits": {"google-pricing": "https://silentflate.pages.dev/#credits"}
}
```

- `status` is `upcoming` or `in_effect`.
- `direction` is `increase`, `decrease` or null.
- `archive_url` is a public copy that states the value (§12.2), or null while there is none. A copy found later does not
  move `as_of`.
- `pages` says, per configured page and feed, and for each followed post that cannot be read, whether it can still be read, so that a site can warn that the page's items may be
  out of date. `status` is the alerted status (§11.4): `DEGRADED` only after 3 runs, so one failed fetch publishes
  nothing. It is `PAUSED` for a source that is not active (§14); a paused feed stands for its posts. `last_read_at` is as in §12.1, and null while the status is `OK`, since it would otherwise change the file on
  every run. A change of status does not move `as_of`.
- `credits`, in both files, gives per page listed in `pages` the `CREDITS` link of its rule file (§6.1): where the credit
  stands that the page's licence asks for. For a post, that of its feed counts. A page without one, or whose rule file
  does not load, is left out; the credit on the site itself does not depend on it. It is no data change, so it does not
  move `as_of`.
- `tiers` is the same object as in a change record (§12.1).
- `source` says where the value is stated, so the site can preview it and link to it. A rule file may define
  `sources(body)`, which returns `{key prefix: {"anchor", "heading", "cells"}}` for the page; the export runs it on the
  baseline's own raw body, and the longest prefix of the key picks the row. `url` is the page URL plus `#anchor`;
  `cells` are `[column header, [lines]]` pairs as the page states them, without Markdown's line-break marks, or null when
  `evidence` names another body than the baseline's, since they would show today's page under an older date. Without a
  row, a `text` value links with a text fragment (`#:~:text=` and its first words), so the browser highlights the
  notice; anything else links to the page. The fragment stops at a `; ` (rule files put it for a line break) and before
  a quote mark, since those are not on the page as stored. `sources` is display only: it is not part of any Value, hash
  or verify check. If it fails, the item keeps the plain page URL; a malformed row is left out with a warning, and the
  others stand.

`changes.json`: the full change history, `{"schema": "silentflate.changes/1", "as_of", "changes": [...], "credits"}`, sorted by
(`detected_at`, `change_id`). Each entry is a change record, with `before` and `after` as Values and an `evidence`
object.

`status.json`: when each page was last read, so that a quiet week does not look like a box that has stopped:

```json
{
  "schema": "silentflate.status/1",
  "written_at": "2026-12-25T01:20:11Z",
  "pages": [{"page_id": "google-pricing", "vendor": "google",
             "source_url": "https://aistudio.google.com/docs/pricing",
             "status": "OK", "last_read_at": "2026-12-25T01:20:11Z"}]
}
```

- `pages` lists the same pages as in `deadlines.json`, but `last_read_at` is given for each of them, also while the status is `OK`.
- It is written when one of the other two files changes, and else when it is 6 hours old (or missing, damaged or from a
  later time than now). Each time is a commit and a build of the site, so it is not written on every run, and a publish that
  is repeated takes it as it is. It is no data: it moves no `as_of`.
- The site shows the time per vendor. When that of a page with the status `OK` is more than 36 hours old, it warns: about six
  reports are missing then. This covers a box that is off or cannot push, and a page whose confirming fetch never agrees.
- Rollback to a version before v1.4: that version leaves the file as it is, so the warning comes after 36 hours unless the
  site is rolled back as well. It also does not know a commit with this file as its own, so an unpushed one in the clone
  has to be dropped by hand first (`git log @{u}..`, then `git reset --keep @{u}`).

**Publishing (decided: commit to the site repo).** A change to any of the three files is noted in `publish.pending` before the
files are replaced, and the note is removed after the push, so a run that is killed or fails is made up for by the next
one. Config `[export.git]` names a local clone of the deadline site's
repo on the box (`repo_path`), a subdirectory (`target_dir`), a branch, and a commit author. When an export file has
changed:
1. `git -C <repo> fetch`, then `pull --ff-only`. If an earlier push failed and the remote has moved since, the unpushed
   commits are dropped first, but only when every one is the pipeline's own export commit;
2. copy the three files;
3. `git add <the three exact paths>`, never `-A`;
4. `git commit -m "silentflate: update deadlines (<n> new changes)"`. The message holds counts only, never page text.
5. `git push`.

The pipeline never force-pushes, rewrites pushed history or touches other files. On failure it logs, exits 1, and the next run
retries (the export is idempotent). Pushing uses the clone's own credentials: a deploy key with write access to the site's
repository only. The site MUST NOT be a branch of the code repository. A deploy key covers a whole repository, and
GitHub lets it use the ruleset bypass of the owner who added it, so no rule that spares the owner holds the key to one
branch. The site rebuilds through its own push-triggered build.

**Alerts.** The site repository has a GitHub Actions workflow (`.github/workflows/alerts.yml` there, with the script
`.github/alerts.py`). After each push of new data, twice a day and when started by hand, it opens one issue, assigned to the
owner, for the changes in the first two files that no earlier issue lists, and for pages that can no longer be read, or can be
read again, since the last issue. The title says which: the pages with their status, then the number of changes of each
kind. When there is nothing of the sort it opens none. A paused page is neither. What was listed is noted in the issue
itself, so a run that fails or is repeated loses nothing and tells nothing twice. The workflow needs no account or secret
of its own. It adds to the webhook (§12.1), which carries signed records and the reason of a fault, and it sees only what
was pushed.

## 13. CLI

`python -m silentflate <command>`:

| command | does |
|---|---|
| `run [--watch-only] [--page ID] [--no-publish]` | the pipeline (§11); ID is a page or a feed. One that is not active is not read this way either (§14) |
| `status` | per-page and per-feed state, last fetch, baseline age (from the baseline body's fetch time) with the snapshot's reason and time, open incidents, outbox counts, public copies (§12.2) |
| `search <query>` | FTS5 search over changes |
| `replay (--since ISO \| --change ID)` | re-send webhooks |
| `export [--no-publish]` | rebuild the export files, and optionally publish |
| `verify [--page ID]` | re-extract stored raw bodies, re-check every leaf and root hash, and confirm each change's before/after against its snapshots, and each schedule change's segments, `effective_at` and before snapshot against the timeline in force (§10.3), and each public copy and `archive_url` against the values they prove (§12.2) |
| `robots-check <url>` | show the matching group and rule for a URL. Refused for the host of a source that is not active (§14) |

Exit codes:
- 0: OK.
- 1: something needs attention: a page that is BROKEN, BLOCKED, or DEGRADED for 3 runs or more (§11.4), a dead message, a
  failed publish, or a failed verify.
- 2: a usage or config error.

## 14. Configuration

`silentflate.toml` (copy from `silentflate.example.toml`), read with `tomllib`:

```toml
data_dir = "data"
export_dir = "export"
confirm_delay_s = 120

[[page]]
id = "google-pricing"
vendor = "google"
url = "https://aistudio.google.com/docs/pricing"
extractor = "extractors.google_pricing"
state = "active"                  # the default; or "paused", "awaiting permission"

[[feed]]                          # a page that lists posts (§7.5)
id = "exchange-blog"              # no other id may begin with this id and a dot
vendor = "microsoft"
url = "https://techcommunity.microsoft.com/category/exchange/blog/exchange"
extractor = "extractors.exchange_blog"
state = "paused"

[webhook]
url = ""                          # empty = HELD (§12.1)
secret_file = ""                  # or env SILENTFLATE_WEBHOOK_SECRET

[archive]
enabled = true

[export.git]
enabled = false
repo_path = "/home/<user>/deadline-site"
target_dir = "data/silentflate"
branch = "main"
author = "silentflate <silentflate@localhost>"

[[watch_window]]                  # optional manual windows, UTC (§7.3)
start = "2026-12-31T20:00:00Z"
end   = "2027-01-01T09:00:00Z"
```

Secrets are never read from this file.

**`state`** says whether a page or feed is read. Changing this one word pauses a source or takes it up again.
- `active`: read as described above.
- `paused`: a run leaves it out altogether. Nothing is requested for it: no page, post, robots.txt, confirming fetch or
  archive copy, by the timers or by hand. Nothing is recorded or announced for it: no change (also when a date passes that
  it stated, §10.3), no incident, no message. Messages from before that were not delivered wait in the outbox (§12.1).
  It does not affect the exit code, also not through a message that was given up, and `replay` leaves its messages alone. What is stored stays as it is, and
  `verify` and `search` still cover it. The export keeps its items as last read and publishes the status `PAUSED` with
  `last_read_at`, the time of the last fetch that read it. An item still turns from `upcoming` to `in_effect` on its date,
  since the vendor stated that date.
- `awaiting permission`: the same, for a source that was never read. `extractor` may be left out. Nothing is published
  about it.

## 15. Interfaces (portability)

The core depends only on these protocols:
- `Fetcher.get(url, headers) -> FetchResult`;
- `RawStore.put(bytes) -> sha` / `get(sha)`;
- `Database.query(sql, params)` / `batch([(sql, params), ...])`;
- `Clock.now()`;
- `Sleeper.sleep(s)`;
- `Publisher.publish(files)`;
- `Poster.post(url, headers, body)`.

Local implementations use urllib, the filesystem, sqlite3 and git.

A later Cloudflare Python Worker would swap in `workers.fetch`, R2, D1, Cron Triggers and a GitHub API publisher. The
pure modules (`canon`, `merkle`, `diff`, `helpers`, `export` rendering, `robots` matching) move unchanged. Verdict from
the research: partly portable, and only the adapters change. This stage builds nothing for Workers.

## 16. Testing

- Uses `unittest` from the standard library: `python -m unittest discover -s tests`. No network in tests.
- Fakes: a Fetcher with scripted responses (including 304, 403, 429 with Retry-After, timeouts and redirects), a fixed
  Clock, a no-op Sleeper, a recording Poster and a recording Publisher (plus one test against a temporary local git
  repo).
- **Fixtures.** Committed fixtures in `tests/fixtures/` are small synthetic HTML pages written for this project. They
  reproduce the structures that matter:
  - escaped tables inside `<pre>` with dated phrases;
  - Astro island `props`;
  - a redesign;
  - an error page.

  Real vendor pages are not committed to this public repository. Tests that use them read from the folder named by
  the environment variable `SILENTFLATE_REAL_FIXTURES` and skip when it is unset. `SILENTFLATE_ARCHIVE_FIXTURE` does
  the same for a page saved both directly (`local/`) and from the Internet Archive (`captures/`), and
  `SILENTFLATE_BLOG_FIXTURES` for saved lists and posts of the two blogs.
- One throwaway extractor, `tests/demo_extractor.py`, exercises the rule-file contract against the synthetic fixtures.
  The real extractors come later.
- Every requirement has a test that proves it.

## 17. Decisions on the evaluated ideas

| idea | decision |
|---|---|
| Degraded guard | **Adopt**, extended: HTTP 403, 429 and 5xx, network errors, non-HTML, or broken plus shrunk (§11.2); the baseline is kept; alert after 3 runs. |
| Merkle hashing | **Adopt** with domain-separated `LEAF:`/`NODE:`/`ROOT:` prefixes (§8). It is cheap, gives an O(1) unchanged check and makes `verify` possible. |
| Canonicalize and mask | **Adopt**: NFKC, quotes, dashes, whitespace and Decimal normalization in the core; mask patterns per rule file (§5). |
| Confirmation re-fetch | **Adopt**, only on a detected change or breakage, 120 s later, conditional on the first fetch's validators; disagreement gives `POSSIBLE_AB`, not a change (§7.4). |
| Deterministic labels | **Adopt**, extended with schedule labels; `EXTRACTOR_BROKEN` and similar are incidents, not change records, because they have no per-key before/after (§10.2, §4.3). |
| Scheduled values | **New, required by the research**: values are timelines; effective-date crossings produce `cause: schedule` changes (§4.2, §10.3). |
| Missing time zone | Record `tz: null` and evaluate boundaries in UTC, labelled `boundary_basis: "UTC"`; never guess (§4.2). |
| Archive every fetch / own mini Wayback | Ruled out earlier; still ruled out. |
| robots matching | `protego` (the one Python dependency), because `urllib.robotparser` is first-match on older CPython and a hand-rolled matcher is not worth the edge-case risk (§2.5, §7.2). |
| Extractor format | Python module per page with a fixed contract and generic helpers. A declarative format cannot express the two-pass `<pre>` parse or the Astro decoding without becoming a language of its own. |
| Value coverage | **Every price on each page** (user decision); `MIN_VALUES` and the mass-removal guard protect against breakage. |
| Site delivery | **Commit to the site repo** (user decision, §12.3). |
| Alert receiver | **Configurable URL, none yet**; messages stay `HELD` until one is set (user decision, §12.1). |
| Python version | **3.12+** (user decision). |
