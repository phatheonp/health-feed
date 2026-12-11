#!/usr/bin/env python3
"""
Health feed aggregator for TV / digital-signage displays.

Fetches the RSS/Atom sources listed in feeds.yaml, cleans every item up for a
big screen (short headline, plain-text summary, one image), removes duplicates
and old stories, and writes:

    public/feed.xml   RSS 2.0 with <enclosure> + <media:content> images
    public/feed.json  JSON Feed 1.1 (for display apps that prefer JSON)

Usage:
    python aggregator.py                      # uses feeds.yaml, writes ./public
    python aggregator.py --config my.yaml --out site/
"""
from __future__ import annotations

import argparse
import calendar
import hashlib
import html
import json
import logging
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from xml.etree import ElementTree as ET

import feedparser
import yaml

log = logging.getLogger("health-feed")

USER_AGENT = "HealthFeedAggregator/1.0 (+https://github.com/)"
FETCH_TIMEOUT = 20
MEDIA_NS = "http://search.yahoo.com/mrss/"
ATOM_NS = "http://www.w3.org/2005/Atom"
IMAGE_EXT = re.compile(r"\.(jpe?g|png|gif|webp)(\?|$)", re.I)
TRACKING_PARAMS = re.compile(r"^(utm_|fbclid|gclid|mc_|ref$|source$)", re.I)


# --------------------------------------------------------------------------- dates
def _parse_slash_date(s: str):
    """NIH publishes dates like 'Fri, 10/23/2026 - 13:00' which feedparser can't read."""
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})(?:\s*-\s*(\d{1,2}):(\d{2}))?", s or "")
    if not m:
        return None
    mo, d, y, hh, mm = m.groups()
    # NIH is US Eastern; treat as UTC-5 (close enough for sorting headlines)
    dt = datetime(int(y), int(mo), int(d), int(hh or 12), int(mm or 0),
                  tzinfo=timezone(timedelta(hours=-5)))
    return dt.astimezone(timezone.utc).timetuple()


feedparser.registerDateHandler(_parse_slash_date)


def entry_date(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        t = entry.get(key)
        if t:
            return datetime.fromtimestamp(calendar.timegm(t), tz=timezone.utc)
    return None


# --------------------------------------------------------------------------- text
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def plain_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|figure|figcaption)[^>]*>.*?</\1>", " ", raw or "")
    text = html.unescape(TAG_RE.sub(" ", raw))
    text = WS_RE.sub(" ", text).strip()
    # common feed boilerplate
    text = re.sub(r"\s*(The post .* appeared first on .*|Continue reading.*|Read more.*)$", "", text, flags=re.I)
    return text


def clamp(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:-–— ")
    return cut + "…"


# --------------------------------------------------------------------------- images
IMG_SRC_RE = re.compile(r"""<img[^>]+src=["']([^"']+)["']""", re.I)


def find_image(entry) -> str | None:
    candidates: list[tuple[int, str]] = []  # (width or 0, url)

    for m in entry.get("media_content", []) or []:
        url = m.get("url")
        if url and (m.get("medium") == "image" or "image" in (m.get("type") or "") or IMAGE_EXT.search(url)):
            candidates.append((int(m.get("width") or 0) or 1, url))
    for m in entry.get("media_thumbnail", []) or []:
        if m.get("url"):
            candidates.append((int(m.get("width") or 0), m["url"]))
    for enc in entry.get("enclosures", []) or []:
        url = enc.get("href") or enc.get("url")
        if url and ("image" in (enc.get("type") or "") or IMAGE_EXT.search(url)):
            candidates.append((1, url))
    if entry.get("image") and isinstance(entry["image"], dict) and entry["image"].get("href"):
        candidates.append((0, entry["image"]["href"]))

    if candidates:
        candidates.sort(key=lambda c: c[0], reverse=True)
        return candidates[0][1]

    # last resort: first <img> inside the body
    bodies = [c.get("value", "") for c in entry.get("content", []) or []]
    bodies.append(entry.get("summary", ""))
    for body in bodies:
        for src in IMG_SRC_RE.findall(body or ""):
            if not re.search(r"(pixel|tracking|feedburner|1x1|spacer|gravatar)", src, re.I):
                return html.unescape(src)
    return None


def image_mime(url: str) -> str:
    m = IMAGE_EXT.search(url or "")
    ext = (m.group(1).lower() if m else "jpeg").replace("jpg", "jpeg")
    return f"image/{ext}"


# --------------------------------------------------------------------------- links
def canonical_link(url: str) -> str:
    parts = urlsplit((url or "").strip())
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if not TRACKING_PARAMS.match(k)])
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"), query, ""))


def title_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", title.lower())[:80]


# --------------------------------------------------------------------------- fetching
def fetch(source: dict) -> tuple[dict, list]:
    req = urllib.request.Request(source["url"], headers={"User-Agent": USER_AGENT,
                                                         "Accept": "application/rss+xml, application/xml, */*"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
        data = resp.read()
    parsed = feedparser.parse(data)
    if parsed.bozo and not parsed.entries:
        raise ValueError(f"could not parse feed: {parsed.bozo_exception}")
    return source, parsed.entries


def normalise(entry, source: dict, cfg: dict) -> dict | None:
    title = plain_text(entry.get("title", ""))
    link = entry.get("link") or ""
    if not title or not link:
        return None
    body = entry.get("summary") or ""
    if not body and entry.get("content"):
        body = entry["content"][0].get("value", "")
    summary = plain_text(body)
    if summary.lower().startswith(title.lower()):
        summary = summary[len(title):].lstrip(" .:-–—")
    image = find_image(entry) or source.get("fallback_image")
    published = entry_date(entry)
    return {
        "id": hashlib.sha1(canonical_link(link).encode()).hexdigest()[:16],
        "title": clamp(title, cfg["title_max_chars"]),
        "summary": clamp(summary, cfg["summary_max_chars"]),
        "link": link,
        "image": image,
        "source": source["name"],
        "source_url": source["url"],
        "published": published.isoformat() if published else None,
    }


# --------------------------------------------------------------------------- cache
def cache_path(cache_dir: Path, source: dict) -> Path:
    return cache_dir / (re.sub(r"[^a-z0-9]+", "-", source["name"].lower()).strip("-") + ".json")


# --------------------------------------------------------------------------- output
def write_rss(items: list[dict], cfg: dict, path: Path) -> None:
    ET.register_namespace("media", MEDIA_NS)
    ET.register_namespace("atom", ATOM_NS)
    rss = ET.Element("rss", {"version": "2.0"})
    ch = ET.SubElement(rss, "channel")
    ET.SubElement(ch, "title").text = cfg["title"]
    ET.SubElement(ch, "link").text = cfg["link"]
    ET.SubElement(ch, "description").text = cfg["description"]
    ET.SubElement(ch, "language").text = "en"
    ET.SubElement(ch, "lastBuildDate").text = format_datetime(datetime.now(timezone.utc))
    ET.SubElement(ch, "ttl").text = "30"
    ET.SubElement(ch, f"{{{ATOM_NS}}}link", {"href": cfg["link"].rstrip("/") + "/feed.xml",
                                             "rel": "self", "type": "application/rss+xml"})
    for it in items:
        el = ET.SubElement(ch, "item")
        ET.SubElement(el, "title").text = it["title"]
        ET.SubElement(el, "link").text = it["link"]
        ET.SubElement(el, "description").text = it["summary"]
        ET.SubElement(el, "guid", {"isPermaLink": "false"}).text = it["id"]
        if it["published"]:
            ET.SubElement(el, "pubDate").text = format_datetime(datetime.fromisoformat(it["published"]))
        ET.SubElement(el, "source", {"url": it["source_url"]}).text = it["source"]
        ET.SubElement(el, "category").text = it["source"]
        if it["image"]:
            mime = image_mime(it["image"])
            # three ways of saying the same thing, because signage apps each read a different one
            ET.SubElement(el, "enclosure", {"url": it["image"], "type": mime, "length": "0"})
            ET.SubElement(el, f"{{{MEDIA_NS}}}content", {"url": it["image"], "medium": "image", "type": mime})
            ET.SubElement(el, f"{{{MEDIA_NS}}}thumbnail", {"url": it["image"]})
    ET.indent(rss)
    path.write_bytes(b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="utf-8"))


def write_json(items: list[dict], cfg: dict, path: Path) -> None:
    feed = {
        "version": "https://jsonfeed.org/version/1.1",
        "title": cfg["title"],
        "home_page_url": cfg["link"],
        "feed_url": cfg["link"].rstrip("/") + "/feed.json",
        "description": cfg["description"],
        "items": [{
            "id": it["id"], "url": it["link"], "title": it["title"],
            "summary": it["summary"], "content_text": it["summary"],
            **({"image": it["image"]} if it["image"] else {}),
            **({"date_published": it["published"]} if it["published"] else {}),
            "authors": [{"name": it["source"]}], "tags": [it["source"]],
        } for it in items],
    }
    path.write_text(json.dumps(feed, indent=2, ensure_ascii=False), encoding="utf-8")


# --------------------------------------------------------------------------- main
def build(config_path: Path, out_dir: Path, cache_dir: Path) -> int:
    conf = yaml.safe_load(config_path.read_text())
    cfg = conf["output"]
    excludes = [k.lower() for k in conf.get("exclude_keywords") or []]
    sources = [s for s in conf["sources"] if s.get("enabled", True)]
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    oldest = now - timedelta(days=cfg["max_age_days"])

    per_source: dict[str, list[dict]] = {}
    ok = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {s["name"]: pool.submit(fetch, s) for s in sources}
        for source in sources:
            cp = cache_path(cache_dir, source)
            try:
                _, entries = futures[source["name"]].result()
                items = [i for i in (normalise(e, source, cfg) for e in entries) if i]
                cp.write_text(json.dumps(items))
                ok += 1
                log.info("%-16s %3d items", source["name"], len(items))
            except Exception as exc:  # keep going: one broken source must not blank the TV
                items = json.loads(cp.read_text()) if cp.exists() else []
                log.warning("%-16s FAILED (%s) – using %d cached items", source["name"], exc, len(items))
            per_source[source["name"]] = items

    if ok == 0 and not any(per_source.values()):
        log.error("No source could be fetched and nothing is cached; leaving existing output untouched.")
        return 1

    seen_links, seen_titles, merged = set(), set(), []
    for name, items in per_source.items():
        kept = []
        for it in sorted(items, key=lambda i: i["published"] or "", reverse=True):
            if it["published"]:
                pub = datetime.fromisoformat(it["published"])
                if pub < oldest or pub > now + timedelta(days=1):  # too old, or bogus future date
                    continue
            if any(k in it["title"].lower() for k in excludes):
                continue
            if cfg.get("require_image") and not it["image"]:
                continue
            lk, tk = canonical_link(it["link"]), title_key(it["title"])
            if lk in seen_links or tk in seen_titles:
                continue
            seen_links.add(lk); seen_titles.add(tk)
            kept.append(it)
            if len(kept) >= cfg["max_per_source"]:
                break
        merged.extend(kept)

    merged.sort(key=lambda i: i["published"] or "", reverse=True)
    merged = merged[: cfg["max_items"]]
    write_rss(merged, cfg, out_dir / "feed.xml")
    write_json(merged, cfg, out_dir / "feed.json")
    with_img = sum(1 for i in merged if i["image"])
    log.info("Wrote %d items (%d with images) from %d/%d sources to %s",
             len(merged), with_img, ok, len(sources), out_dir)
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="feeds.yaml", type=Path)
    ap.add_argument("--out", default="public", type=Path)
    ap.add_argument("--cache", default=".cache", type=Path)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")
    sys.exit(build(args.config, args.out, args.cache))


if __name__ == "__main__":
    main()
