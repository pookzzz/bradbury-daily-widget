#!/usr/bin/env python3
"""
Bradbury Challenge RSS -> Notion Daily Readables Sync
Fetches https://bradburychallenge.org/feed.xml, parses each daily item into
3 structured readables (Poem, Essay, Story), and upserts them into a Notion
database via the Notion REST API (with URL deduplication).

Environment variables (for live Notion sync):
  NOTION_TOKEN        Internal integration secret (ntn_... or secret_...)
  NOTION_DATABASE_ID  Target "Daily Readables" database ID
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime

FEED_URL = "https://bradburychallenge.org/feed.xml"
NOTION_API_VERSION = "2022-06-28"

LI_RE = re.compile(
    r"<li>\s*<strong>(?P<kind>Poem|Essay|Story):</strong>\s*"
    r'<a\s+href="(?P<url>[^"]+)"[^>]*>(?P<title>.*?)</a>'
    r'(?:,\s*by\s+(?P<rest>.*?))?\s*</li>',
    re.IGNORECASE | re.DOTALL,
)
SOURCE_RE = re.compile(r"^(?P<author>.*?)\s*\((?P<source>[^()]+(?:\([^()]+\)[^()]*)?)\)\s*$")


@dataclass
class ReadableEntry:
    date_iso: str
    day_title: str
    day_url: str
    kind: str  # Poem | Essay | Story
    title: str
    author: str
    source: str
    url: str


def strip_tags(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def split_author_source(rest: str) -> tuple[str, str]:
    cleaned = strip_tags(rest)
    if not cleaned:
        return "", ""
    # Match trailing "(Source)" while allowing nested parens like "(University of Toronto)"
    if cleaned.endswith(")"):
        depth = 0
        split_idx = -1
        for i in range(len(cleaned) - 1, -1, -1):
            ch = cleaned[i]
            if ch == ")":
                depth += 1
            elif ch == "(":
                depth -= 1
                if depth == 0:
                    split_idx = i
                    break
        if split_idx > 0:
            author = cleaned[:split_idx].strip().rstrip(",")
            source = cleaned[split_idx + 1 : -1].strip()
            return author, source
    return cleaned, ""


def fetch_feed(feed_url: str = FEED_URL) -> str:
    req = urllib.request.Request(
        feed_url,
        headers={"User-Agent": "LittleBrackets-BradburySync/1.0 (+https://bradburychallenge.org/feed.xml)"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8")


def parse_feed(xml_text: str, limit_days: int | None = None) -> list[ReadableEntry]:
    root = ET.fromstring(xml_text)
    items = root.findall("./channel/item")
    if limit_days is not None:
        items = items[:limit_days]

    entries: list[ReadableEntry] = []
    for item in items:
        day_title = (item.findtext("title") or "").strip()
        day_url = (item.findtext("link") or "").strip()
        pub_date_raw = (item.findtext("pubDate") or "").strip()
        if pub_date_raw:
            dt = parsedate_to_datetime(pub_date_raw)
            date_iso = dt.strftime("%Y-%m-%d")
        else:
            date_iso = datetime.utcnow().strftime("%Y-%m-%d")

        desc = html.unescape(item.findtext("description") or "")
        for match in LI_RE.finditer(desc):
            kind = match.group("kind").capitalize()
            url = html.unescape(match.group("url")).strip()
            title = strip_tags(match.group("title"))
            author, source = split_author_source(match.group("rest") or "")
            entries.append(
                ReadableEntry(
                    date_iso=date_iso,
                    day_title=day_title,
                    day_url=day_url,
                    kind=kind,
                    title=title,
                    author=author,
                    source=source,
                    url=url,
                )
            )
    return entries


def notion_request(method: str, path: str, token: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"https://api.notion.com/v1{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_API_VERSION,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def existing_urls(database_id: str, token: str) -> set[str]:
    urls: set[str] = set()
    cursor: str | None = None
    while True:
        body: dict = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        res = notion_request("POST", f"/databases/{database_id}/query", token, body)
        for page in res.get("results", []):
            url_prop = page.get("properties", {}).get("Link", {})
            if url_prop.get("url"):
                urls.add(url_prop["url"].strip())
        if not res.get("has_more"):
            break
        cursor = res.get("next_cursor")
    return urls


def extract_article_blocks(url: str, max_blocks: int = 40) -> list[dict]:
    """Best-effort stdlib HTML text extractor for clipping into Notion page bodies."""
    from html.parser import HTMLParser

    class _Extractor(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.skip = 0
            self.in_main = False
            self.has_main = False
            self.chunks: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag in ("script", "style", "nav", "header", "footer", "aside", "noscript", "svg"):
                self.skip += 1
            elif tag in ("article", "main"):
                self.in_main = True
                self.has_main = True
            elif tag in ("p", "br", "div", "li", "h1", "h2", "h3", "h4", "blockquote"):
                self.chunks.append("\n")

        def handle_endtag(self, tag: str) -> None:
            if tag in ("script", "style", "nav", "header", "footer", "aside", "noscript", "svg"):
                self.skip = max(0, self.skip - 1)
            elif tag in ("article", "main"):
                self.in_main = False
            elif tag in ("p", "div", "li", "h1", "h2", "h3", "h4", "blockquote"):
                self.chunks.append("\n")

        def handle_data(self, data: str) -> None:
            if self.skip == 0 and (self.in_main or not self.has_main):
                self.chunks.append(data)

    blocks: list[dict] = [
        {
            "object": "block",
            "type": "callout",
            "callout": {
                "rich_text": [
                    {"type": "text", "text": {"content": "Original source: "}},
                    {"type": "text", "text": {"content": url, "link": {"url": url}}},
                ],
                "icon": {"type": "emoji", "emoji": "🔗"},
                "color": "gray_background",
            },
        }
    ]
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore")
        parser = _Extractor()
        parser.feed(raw)
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in html.unescape("".join(parser.chunks)).splitlines()]
        paragraphs = [ln for ln in lines if ln]
        if len("\n".join(paragraphs)) < 120:
            blocks.append(
                {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {
                                "type": "text",
                                "text": {
                                    "content": "This source renders dynamically in a browser—open the Original source link above (or clip with Notion Web Clipper)."
                                },
                            }
                        ]
                    },
                }
            )
            return blocks
        for para in paragraphs[:max_blocks]:
            blocks.append(
                {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {"rich_text": [{"type": "text", "text": {"content": para[:1900]}}]},
                }
            )
    except Exception as exc:
        blocks.append(
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"type": "text", "text": {"content": f"Could not auto-clip ({exc}). Read at the link above."}}]},
            }
        )
    return blocks


def create_readable_page(database_id: str, token: str, entry: ReadableEntry, clip_body: bool = False) -> dict:
    payload: dict = {
        "parent": {"database_id": database_id},
        "properties": {
            "Title": {"title": [{"text": {"content": entry.title[:200]}}]},
            "Type": {"select": {"name": entry.kind}},
            "Date": {"date": {"start": entry.date_iso}},
            "Author": {"rich_text": [{"text": {"content": entry.author[:200]}}]},
            "Source": {"rich_text": [{"text": {"content": entry.source[:200]}}]},
            "Link": {"url": entry.url},
            "DayURL": {"url": entry.day_url},
            "Done": {"checkbox": False},
        },
    }
    if clip_body:
        payload["children"] = extract_article_blocks(entry.url)
    return notion_request("POST", "/pages", token, payload)


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Bradbury Challenge RSS to Notion.")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and parse RSS without writing to Notion.")
    parser.add_argument("--write-json", type=str, default="", help="Write grouped daily trios JSON to the given file path.")
    parser.add_argument("--clip", action="store_true", help="Also clip readable page text into each Notion page body (for personal workspace use).")
    parser.add_argument("--days", type=int, default=1, help="Number of recent days to process (default: 1; 0 = all).")
    args = parser.parse_args()

    xml_text = fetch_feed()
    limit = None if args.days == 0 else args.days
    entries = parse_feed(xml_text, limit_days=limit)

    if args.write_json:
        from collections import OrderedDict
        from datetime import timezone
        from pathlib import Path

        days_map: OrderedDict[str, dict] = OrderedDict()
        for e in entries:
            if e.date_iso not in days_map:
                days_map[e.date_iso] = {
                    "date": e.date_iso,
                    "day_title": e.day_title,
                    "day_url": e.day_url,
                    "readings": [],
                }
            days_map[e.date_iso]["readings"].append(
                {
                    "kind": e.kind,
                    "title": e.title,
                    "author": e.author,
                    "source": e.source,
                    "url": e.url,
                }
            )
        out_payload = {
            "source": FEED_URL,
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "days": list(days_map.values()),
        }
        out_path = Path(args.write_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(out_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Wrote {len(out_payload['days'])} days ({len(entries)} readables) to {out_path}")
        return 0

    if args.dry_run:
        print(json.dumps([asdict(e) for e in entries], indent=2, ensure_ascii=False))
        print(f"\nParsed {len(entries)} readables.", file=sys.stderr)
        return 0

    token = os.environ.get("NOTION_TOKEN", "").strip()
    database_id = os.environ.get("NOTION_DATABASE_ID", "").strip()
    if not token or not database_id:
        print("Error: set NOTION_TOKEN and NOTION_DATABASE_ID (or run with --dry-run).", file=sys.stderr)
        return 2

    seen = existing_urls(database_id, token)
    created = 0
    skipped = 0
    for entry in entries:
        if entry.url in seen:
            skipped += 1
            continue
        create_readable_page(database_id, token, entry, clip_body=args.clip)
        seen.add(entry.url)
        created += 1

    print(f"Sync complete: created={created}, skipped={skipped}, total_parsed={len(entries)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
