# RSS Reader

A small, self-hosted RSS reader inspired by [ssddanbrown/rss](https://github.com/ssddanbrown/rss).
Feeds live in a single `feeds.yaml`, editable in-browser. Built with Flask.

## Run it

    python -m venv venv && source venv/bin/activate   # or venv\Scripts\activate on Windows
    pip install -r requirements.txt
    python app.py

Then open <http://127.0.0.1:5000/>.

## Run with Docker

The bundled image runs the app under gunicorn as a non-root user.

**Quick start with docker compose** (recommended — persists `feeds.yaml` on the host):

    # one-time: make sure feeds.yaml exists on the host so the volume mount works
    cp feeds.yaml feeds.yaml.bak   # optional backup of the sample
    docker compose up --build -d

Open <http://127.0.0.1:5000/>. Edits made via the `/edit` page write through
to `./feeds.yaml` on the host.

**Plain docker:**

    docker build -t rss-reader .
    docker run -d --name rss-reader \
      -p 5000:5000 \
      -v "$(pwd)/feeds.yaml:/app/feeds.yaml" \
      -e FLASK_SECRET_KEY="$(openssl rand -hex 32)" \
      rss-reader

If you mount a fresh empty file the container will seed it from the bundled
default on first start.

To stop / update:

    docker compose down
    docker compose up --build -d

## How it works

- **`feeds.yaml`** is the single source of truth. Edit it directly on disk
  or via the `/edit` page.
- **Categories** are top-level groups. Each gets its own `/category/<name>` page.
- **Feeds** are fetched in parallel on each page load. For production you'd
  cache, but for a personal tool this stays simple.
- **Quirks** are per-feed flags that opt into workarounds for non-compliant feeds.

## Quirks

Add a `quirks:` list under any feed to enable workarounds:

```yaml
- name: PAP MediaRoom
  url: https://pap-mediaroom.pl/rss.xml
  quirks:
    - dedupe_by_link
    - polish_dates
```

| Quirk            | What it fixes                                                       |
|------------------|---------------------------------------------------------------------|
| `dedupe_by_link` | Feed gives identical/garbage `<guid>` to every item — dedupe on `<link>` instead. |
| `polish_dates`   | `<pubDate>` formatted like `śr., 05/20/2026 - 13:16` — preprocesses Polish day names and reshapes into RFC 822 before parsing. |

The PAP MediaRoom feed you flagged needed both. The XML you pasted has every
`<guid>` set to the same long string of URL-encoded spaces — without
`dedupe_by_link`, every item collapses into one. The Polish `pubDate` format
is also unparseable by stock `feedparser`, hence the second quirk.

Adding a new quirk is a few lines in `app.py` — see `fetch_feed()` and
`normalize_polish_dates()` for the pattern.

## Twitter / X

Twitter no longer has free RSS or API access. The realistic options:

1. **Nitter** — a self-hostable Twitter front-end with `/<handle>/rss`
   endpoints. Public instances exist but are heavily rate-limited or blocked
   by X; expect breakage. Self-hosting is the only reliable path.
2. **RSSHub** — more reliable, supports many sources beyond Twitter.
   Self-host or use a community instance.

Configure under `twitter_accounts:` in `feeds.yaml`:

```yaml
twitter_accounts:
  - handle: someuser
    nitter_instance: nitter.mydomain.tld   # whatever you trust
```

These get fetched as regular RSS and shown under a "Twitter" category.

## Files

    app.py              # Flask app + parsing + quirks
    feeds.yaml          # Your feed config
    templates/          # Jinja templates
    static/style.css    # Styling
    requirements.txt
