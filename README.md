# silentflate

A change watcher for specific values (prices, limits, dates) on a small set of pages.
It keeps a verifiable before/after record of each change, sends a Standard Webhooks
notification and exports static JSON files. See `SPEC.md`.

The rule files for the pages and the two blogs are in `extractors/`. On Windows, `pip install tzdata` first: the OpenAI page
states Pacific time, and Windows has no time zone database.

## Install

Python 3.12 or newer and the `git` CLI.

    python -m venv .venv
    .venv/bin/pip install -r requirements.txt
    cp silentflate.example.toml silentflate.toml    # then: vim silentflate.toml

A `[[page]]` is one page with values. A `[[feed]]` is a page that lists posts, such as a blog:
each post is then watched like a page (SPEC section 7.5). To try a new source next to a live
setup, give it its own config file with another `data_dir` and `export_dir`, and use
`--config <file> run --no-publish`.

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
