# silentflate

A change watcher for specific values (prices, limits, dates) on a small set of pages.
It keeps a verifiable before/after record of each change, sends a Standard Webhooks
notification and exports static JSON files. See `SPEC.md`.

The rule files for the pages and the two blogs are in `extractors/`. On Windows, `pip install tzdata` first: the OpenAI page
states Pacific time, and Windows has no time zone database.

## About this bot

If you found `silentflate` in your server logs, this is what it does. It identifies itself as
`silentflate/<version> (+https://github.com/pioneerpixel/silentflate)` and sends no other identity.

**What it fetches**
- Google's Gemini API pricing page: https://aistudio.google.com/docs/pricing
- On trial: the Google Workspace Updates blog (its feed and posts).

OpenAI's pricing page and Microsoft's Exchange Team blog are paused, and the pricing pages of Anthropic and xAI (and xAI's release notes) are not fetched, until
each vendor gives permission or its terms clearly allow automated access.

**How often**
- A page or a blog's list: once an hour. A pricing page also every 15 minutes from 00:00 to 09:00 UTC on a day when a
  change it announced takes effect.
- A blog post: when it is new or edited, and once a day while it states a date still to come. At most three posts per blog
  in an hour.
- One more request to confirm a detected change.
- It sends conditional requests where the server supports them.

It also asks the Internet Archive for public copies of pages it has read, which can make the Archive fetch a page.

**robots.txt** is read at most once a day per host and obeyed. A disallowed page is not fetched by any other route.

**To stop it:** add this to your robots.txt, which takes effect within a day:

    User-agent: silentflate
    Disallow: /

or write to **[contact: to be filled in]**, or open an issue on this repository.

## Install

Python 3.12 or newer and the `git` CLI.

    python -m venv .venv
    .venv/bin/pip install -r requirements.txt
    cp silentflate.example.toml silentflate.toml    # then: vim silentflate.toml

A `[[page]]` is one page with values. A `[[feed]]` is a page that lists posts, such as a blog:
each post is then watched like a page (SPEC section 7.5). To try a new source next to a live
setup, give it its own config file with another `data_dir` and `export_dir`, and use
`--config <file> run --no-publish`.

Only sources whose `state` is `active` are read. In the example config that is Google's pricing page; OpenAI and the Exchange
blog are paused and the others are awaiting permission (SPEC section 14).

## Run

    .venv/bin/python -m silentflate run
    .venv/bin/python -m silentflate status
    .venv/bin/python -m silentflate --help

To schedule it, copy the units in `deploy/` to `~/.config/systemd/user/`, adjust the
paths, then:

    systemctl --user daemon-reload
    systemctl --user enable --now silentflate.timer silentflate-watch.timer
    loginctl enable-linger "$USER"

Without lingering, user timers stop when you log out.

To see which scheduled changes will fire on future dates, run this after the first live run. It works on a
copy of the database and sends nothing. It prints each change with its label and values, and exits 1
when one differs from what the baseline timelines predict:

    .venv/bin/python deploy/dryrun.py

## Test

    .venv/bin/python -m unittest discover -s tests

On Windows use `.venv\Scripts\python`. The tests use no network. To also run the
optional tests against saved real pages, set `SILENTFLATE_REAL_FIXTURES` to a folder
whose subfolders each hold `body.html`. `SILENTFLATE_ARCHIVE_FIXTURE` does the same for
a page saved both directly and from the Internet Archive, and `SILENTFLATE_BLOG_FIXTURES`
for saved blog posts (SPEC section 16).

## License

Apache 2.0 (see `LICENSE`). It covers this code, not the vendor pages the tool reads.
