"""
Tiny YAML-backed RSS reader.

Inspired by ssddanbrown/rss. Feeds live in feeds.yaml, editable from the portal.
Per-feed `quirks` toggle workarounds for broken feeds (e.g. duplicate GUIDs,
Polish date formats).
"""

import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from itertools import groupby

import feedparser
import requests
import yaml
from collections import Counter
from flask import Flask, abort, flash, redirect, render_template, request, url_for

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "change-me-in-production")

FEEDS_FILE = os.path.join(os.path.dirname(__file__), "feeds.yaml")

# Polish day-of-week abbreviations -> RFC 822 English ones.
# Match the full "abbrev.," cluster so we don't end up with a double comma.
POLISH_DAYS = {
    "pon.,": "Mon,",
    "wt.,": "Tue,",
    "śr.,": "Wed,",
    "czw.,": "Thu,",
    "pt.,": "Fri,",
    "sob.,": "Sat,",
    "niedz.,": "Sun,",
    "ndz.,": "Sun,",
}

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


# --------------------------------------------------------------------------- #
# Config IO
# --------------------------------------------------------------------------- #

def load_feeds() -> dict:
    if not os.path.exists(FEEDS_FILE):
        return {"categories": [], "twitter_accounts": []}
    with open(FEEDS_FILE, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    # A bare `key:` in YAML parses as None; normalise to lists so callers
    # never receive None and templates never blow up on iteration.
    if not isinstance(data.get("categories"), list):
        data["categories"] = []
    if not isinstance(data.get("twitter_accounts"), list):
        data["twitter_accounts"] = []
    return data


def save_feeds(data: dict) -> None:
    with open(FEEDS_FILE, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)


# --------------------------------------------------------------------------- #
# Quirks: per-feed workarounds for non-compliant feeds
# --------------------------------------------------------------------------- #

_IMG_SRC_RE = re.compile(r'<img[^>]+src=["\']([^"\']+)["\']', re.IGNORECASE)


def _extract_image(entry) -> str | None:
    thumbs = getattr(entry, "media_thumbnail", None)
    if thumbs:
        return thumbs[0].get("url")
    contents = getattr(entry, "media_content", None)
    if contents:
        for c in contents:
            if c.get("medium") == "image" or c.get("type", "").startswith("image/"):
                return c.get("url")
    for enc in getattr(entry, "enclosures", []) or []:
        if enc.get("type", "").startswith("image/"):
            return enc.get("href")
    desc = entry.get("description") or entry.get("summary") or ""
    m = _IMG_SRC_RE.search(desc)
    if m:
        return m.group(1)
    return None


PUBDATE_PATTERN = re.compile(
    r"<pubDate>\s*([A-Za-z]+,)\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*-\s*(\d{1,2}):(\d{2})\s*</pubDate>"
)


def normalize_polish_dates(raw_xml: str) -> str:
    """
    Convert feeds whose <pubDate> looks like 'śr., 05/20/2026 - 13:16'
    into a real RFC 822 string before handing off to feedparser.
    """
    for pol, eng in POLISH_DAYS.items():
        raw_xml = raw_xml.replace(pol, eng)

    def _reshape(m):
        wd, mm, dd, yyyy, hh, mi = m.groups()
        mon = MONTHS[int(mm) - 1]
        return (
            f"<pubDate>{wd} {int(dd):02d} {mon} {yyyy} "
            f"{int(hh):02d}:{mi}:00 +0000</pubDate>"
        )

    return PUBDATE_PATTERN.sub(_reshape, raw_xml)


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #

def fetch_feed(feed_def: dict) -> dict:
    """Fetch + parse a single feed. Returns {'error', 'items', 'feed'}."""
    url = feed_def["url"]
    quirks = feed_def.get("quirks") or []

    try:
        resp = requests.get(
            url, timeout=15,
            headers={"User-Agent": "rss-reader/1.0 (+local)"},
        )
        resp.raise_for_status()
        raw = resp.text
    except Exception as e:
        return {"error": str(e), "items": [], "feed": feed_def}

    if "polish_dates" in quirks:
        raw = normalize_polish_dates(raw)

    parsed = feedparser.parse(raw)
    items, seen = [], set()

    for entry in parsed.entries:
        # Pick a dedup key based on quirks
        if "dedupe_by_link" in quirks:
            key = entry.get("link")
        else:
            key = entry.get("id") or entry.get("link")
        if not key or key in seen:
            continue
        seen.add(key)

        published = None
        if entry.get("published_parsed"):
            try:
                published = datetime(*entry.published_parsed[:6])
            except Exception:
                published = None

        items.append({
            "title": (entry.get("title") or "(no title)").strip(),
            "link": entry.get("link", "#"),
            "description": (entry.get("description") or "").strip(),
            "published": published,
            "feed_name": feed_def["name"],
            "category": feed_def.get("_category", ""),
            "subcategory": feed_def.get("_subcategory", ""),
            "image": _extract_image(entry),
        })

    return {"error": None, "items": items, "feed": feed_def}


def _tw_job(tw: dict, category: str, subcategory: str = "") -> dict:
    """Build a feed-job dict from a twitter_accounts entry."""
    instance = (tw.get("nitter_instance") or "nitter.net").rstrip("/")
    return {
        "name": f"@{tw['handle']}",
        "url": f"https://{instance}/{tw['handle']}/rss",
        "_category": category,
        "_subcategory": subcategory,
        "quirks": tw.get("quirks") or [],
    }


def _cat_jobs(cat: dict) -> list[dict]:
    """Expand all feed jobs for one category, including its subcategories."""
    jobs = []
    cat_name = cat["name"]

    for feed in cat.get("feeds", []) or []:
        f = dict(feed)
        f["_category"] = cat_name
        f["_subcategory"] = ""
        jobs.append(f)

    for tw in cat.get("twitter_accounts", []) or []:
        if isinstance(tw, dict) and tw.get("handle"):
            jobs.append(_tw_job(tw, cat_name))

    for sub in cat.get("subcategories", []) or []:
        sub_name = sub["name"]
        for feed in sub.get("feeds", []) or []:
            f = dict(feed)
            f["_category"] = cat_name
            f["_subcategory"] = sub_name
            jobs.append(f)
        for tw in sub.get("twitter_accounts", []) or []:
            if isinstance(tw, dict) and tw.get("handle"):
                jobs.append(_tw_job(tw, cat_name, sub_name))

    return jobs


def _expand_jobs(config: dict) -> list[dict]:
    """Build the flat list of feeds to fetch (all categories + top-level twitter)."""
    jobs = []
    for cat in config.get("categories", []) or []:
        jobs.extend(_cat_jobs(cat))

    # Top-level twitter_accounts — unassigned accounts land in a "Twitter" bucket
    for tw in config.get("twitter_accounts", []) or []:
        if not isinstance(tw, dict):
            continue
        jobs.append(_tw_job(tw, "Twitter"))
    return jobs


def _count_subcats(items: list[dict]) -> dict:
    """Return {category: {subcategory: count}} from a flat item list."""
    counts: dict = {}
    for item in items:
        cat, sub = item.get("category"), item.get("subcategory")
        if cat and sub:
            counts.setdefault(cat, {})
            counts[cat][sub] = counts[cat].get(sub, 0) + 1
    return counts


def fetch_all(config: dict) -> list[dict]:
    jobs = _expand_jobs(config)
    if not jobs:
        return []
    with ThreadPoolExecutor(max_workers=8) as ex:
        return list(ex.map(fetch_feed, jobs))


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _group_by_day(items: list[dict]) -> list[dict]:
    """Return [{label, date, items}] grouped by UTC publication date."""
    today = datetime.utcnow().date()
    yesterday = today - timedelta(days=1)

    dated = [i for i in items if i.get("published")]
    undated = [i for i in items if not i.get("published")]

    groups = []
    for pub_date, group in groupby(dated, key=lambda i: i["published"].date()):
        if pub_date == today:
            label = f"Today — {pub_date.strftime('%d %b %Y')}"
        elif pub_date == yesterday:
            label = f"Yesterday — {pub_date.strftime('%d %b %Y')}"
        else:
            label = pub_date.strftime("%A, %d %b %Y")
        groups.append({"label": label, "date": pub_date, "entries": list(group)})

    if undated:
        groups.append({"label": "Unknown date", "date": None, "entries": undated})
    return groups


# --------------------------------------------------------------------------- #
# Config validation
# --------------------------------------------------------------------------- #

KNOWN_QUIRKS = {"dedupe_by_link", "polish_dates"}


def _validate_feed(feed, path: str) -> list[str]:
    errs = []
    if not isinstance(feed, dict):
        errs.append(f"{path}: must be a mapping, got {type(feed).__name__}.")
        return errs
    if not feed.get("name"):
        errs.append(f"{path}: missing required field `name`.")
    url = feed.get("url")
    if not url:
        errs.append(f"{path}: missing required field `url`.")
    elif not isinstance(url, str) or not url.startswith(("http://", "https://")):
        errs.append(f"{path}.url: must start with http:// or https://.")
    quirks = feed.get("quirks")
    if quirks is not None:
        if not isinstance(quirks, list):
            errs.append(f"{path}.quirks: must be a list.")
        else:
            for q in quirks:
                if q not in KNOWN_QUIRKS:
                    errs.append(
                        f"{path}.quirks: unknown flag `{q}` "
                        f"(known: {', '.join(sorted(KNOWN_QUIRKS))})."
                    )
    return errs


def _validate_twitter_list(twits, path: str) -> list[str]:
    errs = []
    if twits is None:
        return errs
    if not isinstance(twits, list):
        errs.append(f"`{path}` must be a list.")
        return errs
    for i, tw in enumerate(twits):
        tp = f"{path}[{i}]"
        if not isinstance(tw, dict):
            errs.append(f"{tp}: must be a mapping with `handle:`, got {type(tw).__name__}.")
            continue
        if not tw.get("handle"):
            errs.append(f"{tp}: missing required field `handle`.")
    return errs


def validate_config(data: dict) -> list[str]:
    """Return a list of human-readable error strings; empty means valid."""
    errs = []

    # categories
    cats = data.get("categories")
    if cats is not None and not isinstance(cats, list):
        errs.append("`categories` must be a list.")
    elif isinstance(cats, list):
        for i, cat in enumerate(cats):
            cp = f"categories[{i}]"
            if not isinstance(cat, dict):
                errs.append(f"{cp}: must be a mapping, got {type(cat).__name__}.")
                continue
            if not cat.get("name"):
                errs.append(f"{cp}: missing required field `name`.")
            feeds = cat.get("feeds")
            if feeds is not None and not isinstance(feeds, list):
                errs.append(f"{cp}.feeds: must be a list.")
            elif isinstance(feeds, list):
                for j, f in enumerate(feeds):
                    errs.extend(_validate_feed(f, f"{cp}.feeds[{j}]"))
            errs.extend(_validate_twitter_list(cat.get("twitter_accounts"), f"{cp}.twitter_accounts"))
            subs = cat.get("subcategories")
            if subs is not None and not isinstance(subs, list):
                errs.append(f"{cp}.subcategories: must be a list.")
            elif isinstance(subs, list):
                for k, sub in enumerate(subs):
                    sp = f"{cp}.subcategories[{k}]"
                    if not isinstance(sub, dict):
                        errs.append(f"{sp}: must be a mapping, got {type(sub).__name__}.")
                        continue
                    if not sub.get("name"):
                        errs.append(f"{sp}: missing required field `name`.")
                    sub_feeds = sub.get("feeds")
                    if sub_feeds is not None and not isinstance(sub_feeds, list):
                        errs.append(f"{sp}.feeds: must be a list.")
                    elif isinstance(sub_feeds, list):
                        for m, f in enumerate(sub_feeds):
                            errs.extend(_validate_feed(f, f"{sp}.feeds[{m}]"))
                    errs.extend(_validate_twitter_list(sub.get("twitter_accounts"), f"{sp}.twitter_accounts"))

    # top-level twitter_accounts (unassigned)
    errs.extend(_validate_twitter_list(data.get("twitter_accounts"), "twitter_accounts"))

    return errs


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #

@app.route("/")
def index():
    config = load_feeds()
    results = fetch_all(config)

    all_items = []
    for r in results:
        all_items.extend(r["items"])
    all_items.sort(key=lambda i: i["published"] or datetime.min, reverse=True)

    errors = [(r["feed"]["name"], r["error"]) for r in results if r["error"]]
    category_counts = dict(Counter(i["category"] for i in all_items if i.get("category")))
    return render_template(
        "index.html",
        items=all_items,
        day_groups=_group_by_day(all_items),
        categories=config.get("categories", []),
        errors=errors,
        heading="All",
        category_counts=category_counts,
        subcat_counts=_count_subcats(all_items),
    )


@app.route("/category/<name>")
def category(name):
    config = load_feeds()
    cat = next(
        (c for c in (config.get("categories") or []) if c["name"] == name),
        None,
    )
    if not cat:
        abort(404)

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(fetch_feed, _cat_jobs(cat)))

    items = []
    for r in results:
        items.extend(r["items"])
    items.sort(key=lambda i: i["published"] or datetime.min, reverse=True)
    errors = [(r["feed"]["name"], r["error"]) for r in results if r["error"]]
    return render_template(
        "index.html",
        items=items,
        categories=config.get("categories", []),
        errors=errors,
        heading=name,
        category_counts={name: len(items)},
        subcat_counts=_count_subcats(items),
    )


@app.route("/category/<cat_name>/<subcat_name>")
def subcategory(cat_name, subcat_name):
    config = load_feeds()
    cat = next(
        (c for c in (config.get("categories") or []) if c["name"] == cat_name),
        None,
    )
    if not cat:
        abort(404)
    sub = next(
        (s for s in (cat.get("subcategories") or []) if s["name"] == subcat_name),
        None,
    )
    if not sub:
        abort(404)

    feed_defs = []
    for feed in sub.get("feeds", []) or []:
        f = dict(feed)
        f["_category"] = cat_name
        f["_subcategory"] = subcat_name
        feed_defs.append(f)

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(fetch_feed, feed_defs))

    items = []
    for r in results:
        items.extend(r["items"])
    items.sort(key=lambda i: i["published"] or datetime.min, reverse=True)
    errors = [(r["feed"]["name"], r["error"]) for r in results if r["error"]]
    return render_template(
        "index.html",
        items=items,
        categories=config.get("categories", []),
        errors=errors,
        heading=f"{cat_name} / {subcat_name}",
        category_counts={cat_name: len(items)},
        subcat_counts={cat_name: {subcat_name: len(items)}},
    )


@app.route("/edit", methods=["GET", "POST"])
def edit():
    if request.method == "POST":
        raw = request.form.get("yaml", "")

        # ── Step 1: parse ───────────────────────────────────────────────────
        try:
            data = yaml.safe_load(raw)
            if not isinstance(data, dict):
                raise ValueError("Top-level value must be a YAML mapping (key: value pairs).")
        except (yaml.YAMLError, ValueError) as e:
            flash(f"YAML syntax error: {e}", "error")
            return render_template(
                "edit.html",
                yaml_text=raw,
                categories=load_feeds().get("categories") or [],
                category_counts={},
                subcat_counts={},
            )

        # ── Step 2: validate structure ───────────────────────────────────────
        errors = validate_config(data)
        if errors:
            shown = errors[:6]
            for e in shown:
                flash(e, "error")
            if len(errors) > 6:
                flash(f"… and {len(errors) - 6} more problem(s). Fix the above first.", "error")
            return render_template(
                "edit.html",
                yaml_text=raw,
                categories=load_feeds().get("categories") or [],
                category_counts={},
                subcat_counts={},
            )

        # ── Step 3: save ─────────────────────────────────────────────────────
        save_feeds(data)
        flash("Saved.", "success")
        return redirect(url_for("edit"))

    with open(FEEDS_FILE, "r", encoding="utf-8") as f:
        yaml_text = f.read()
    return render_template(
        "edit.html",
        yaml_text=yaml_text,
        categories=load_feeds().get("categories") or [],
        category_counts={},
        subcat_counts={},
    )


if __name__ == "__main__":
    app.run(debug=True, port=5000)
