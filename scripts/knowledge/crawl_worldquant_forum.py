#!/usr/bin/env python3
"""Archive one WorldQuant BRAIN community topic and its comments."""

from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import html
import json
import os
import random
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
import requests

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None


API_BASE = "https://api.worldquantbrain.com"
SUPPORT_BASE = "https://support.worldquantbrain.com"
DEFAULT_TOPIC_ID = 12913416465431
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
)


def require_beautiful_soup() -> Any:
    if BeautifulSoup is None:
        raise RuntimeError(
            "beautifulsoup4 is required; run this script with the cnhkmcp "
            "environment or install scripts/knowledge/requirements.txt"
        )
    return BeautifulSoup


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def strip_html(value: str | None) -> str:
    if not value:
        return ""
    soup = require_beautiful_soup()(value, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    return "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())


def extract_urls(value: str | None) -> list[str]:
    if not value:
        return []
    soup = require_beautiful_soup()(value, "html.parser")
    urls: set[str] = set()
    for tag, attribute in (("a", "href"), ("img", "src"), ("video", "src"), ("source", "src")):
        for node in soup.find_all(tag):
            raw = node.get(attribute)
            if raw:
                urls.add(urljoin(SUPPORT_BASE, html.unescape(raw)))
    for match in re.findall(r"https?://[^\s<>'\"]+", value):
        urls.add(html.unescape(match.rstrip(").,;")))
    return sorted(urls)


def find_default_config() -> Path:
    configured = os.environ.get("MCP_CONFIG_FILE")
    if configured:
        return Path(configured).expanduser()
    candidates = sorted(
        (Path.home() / ".codex" / "cnhkmcp-venv" / "lib").glob(
            "python*/site-packages/cnhkmcp/untracked/user_config.json"
        )
    )
    if not candidates:
        raise FileNotFoundError(
            "Cannot locate cnhkmcp user_config.json; pass --config or set MCP_CONFIG_FILE."
        )
    return candidates[-1]


def load_credentials(path: Path) -> tuple[str, str]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    credentials = payload.get("credentials") or {}
    email = credentials.get("email")
    password = credentials.get("password")
    if not email or not password:
        raise ValueError(f"Credentials are missing from {path}")
    return str(email), str(password)


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


@dataclass(frozen=True)
class CrawlSettings:
    topic_id: int
    output: Path
    concurrency: int
    max_retries: int
    include_comments: bool
    refresh: bool


class ForumClient:
    def __init__(self, email: str, password: str, settings: CrawlSettings) -> None:
        self.email = email
        self.password = password
        self.settings = settings
        self.semaphore = asyncio.Semaphore(settings.concurrency)
        self.client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(60.0),
            trust_env=False,
            headers={
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )

    async def __aenter__(self) -> "ForumClient":
        await self.authenticate()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.client.aclose()

    async def authenticate(self) -> None:
        def bootstrap() -> list[tuple[str, str, str, str]]:
            session = requests.Session()
            session.trust_env = False
            session.headers.update({"User-Agent": USER_AGENT})
            encoded = base64.b64encode(
                f"{self.email}:{self.password}".encode("utf-8")
            ).decode("ascii")
            authentication = session.post(
                f"{API_BASE}/authentication",
                headers={"Authorization": f"Basic {encoded}"},
                timeout=60,
            )
            if authentication.status_code != 201:
                raise RuntimeError(
                    f"BRAIN authentication failed with HTTP {authentication.status_code}"
                )
            exchange = session.get(
                f"{API_BASE}/authentication/support",
                allow_redirects=True,
                timeout=60,
            )
            if exchange.status_code != 200:
                raise RuntimeError(
                    f"Support authentication failed with HTTP {exchange.status_code}"
                )
            support_session = session.get(
                f"{SUPPORT_BASE}/api/v2/help_center/sessions.json",
                timeout=60,
            )
            if support_session.status_code != 200:
                raise RuntimeError(
                    f"Support session failed with HTTP {support_session.status_code}"
                )
            return [
                (
                    str(cookie.name),
                    str(cookie.value or ""),
                    str(cookie.domain or ""),
                    str(cookie.path or "/"),
                )
                for cookie in session.cookies
            ]

        cookies = await asyncio.to_thread(bootstrap)
        for name, value, domain, path in cookies:
            self.client.cookies.set(name, value, domain=domain, path=path)

    async def get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not url.startswith("http"):
            url = urljoin(SUPPORT_BASE, url)
        headers = {
            "Origin": SUPPORT_BASE,
            "Referer": f"{SUPPORT_BASE}/hc/zh-cn/community/topics/{self.settings.topic_id}",
        }
        for attempt in range(self.settings.max_retries + 1):
            try:
                async with self.semaphore:
                    response = await self.client.get(url, params=params, headers=headers)
                if response.status_code == 429:
                    retry_after = float(response.headers.get("Retry-After", "10"))
                    await asyncio.sleep(min(max(retry_after, 1.0), 120.0))
                    continue
                if response.status_code in {500, 502, 503, 504}:
                    raise httpx.HTTPStatusError(
                        f"HTTP {response.status_code}",
                        request=response.request,
                        response=response,
                    )
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, json.JSONDecodeError):
                if attempt >= self.settings.max_retries:
                    raise
                delay = min(2**attempt + random.random(), 30.0)
                await asyncio.sleep(delay)
        raise AssertionError("retry loop terminated unexpectedly")

    async def paginate(
        self,
        path: str,
        item_key: str,
        *,
        page_size: int = 100,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        url: str | None = path
        params: dict[str, Any] | None = {"page[size]": page_size}
        seen_urls: set[str] = set()
        while url:
            absolute_url = urljoin(SUPPORT_BASE, url)
            if absolute_url in seen_urls:
                raise RuntimeError(f"Pagination loop detected at {absolute_url}")
            seen_urls.add(absolute_url)
            payload = await self.get_json(absolute_url, params=params)
            rows.extend(payload.get(item_key) or [])
            url = (payload.get("links") or {}).get("next") or payload.get("next_page")
            params = None
        return rows

    async def list_topic_posts(self) -> list[dict[str, Any]]:
        rows = await self.paginate(
            f"/api/v2/community/topics/{self.settings.topic_id}/posts.json",
            "posts",
        )
        return [row for row in rows if int(row.get("topic_id") or -1) == self.settings.topic_id]

    async def read_comments(self, post_id: int) -> list[dict[str, Any]]:
        if not self.settings.include_comments:
            return []
        return await self.paginate(
            f"/api/v2/community/posts/{post_id}/comments.json",
            "comments",
        )


def normalize_comment(comment: dict[str, Any]) -> dict[str, Any]:
    body_html = comment.get("body") or ""
    return {
        "id": comment.get("id"),
        "author_id": comment.get("author_id"),
        "created_at": comment.get("created_at"),
        "updated_at": comment.get("updated_at"),
        "vote_sum": comment.get("vote_sum"),
        "vote_count": comment.get("vote_count"),
        "official": bool(comment.get("official")),
        "body_html": body_html,
        "body_text": strip_html(body_html),
        "urls": extract_urls(body_html),
    }


def normalize_post(post: dict[str, Any], comments: list[dict[str, Any]]) -> dict[str, Any]:
    details_html = post.get("details") or ""
    normalized_comments = [normalize_comment(comment) for comment in comments]
    return {
        "id": post.get("id"),
        "topic_id": post.get("topic_id"),
        "title": post.get("title"),
        "author_id": post.get("author_id"),
        "created_at": post.get("created_at"),
        "updated_at": post.get("updated_at"),
        "vote_sum": post.get("vote_sum"),
        "vote_count": post.get("vote_count"),
        "comment_count": post.get("comment_count"),
        "follower_count": post.get("follower_count"),
        "featured": bool(post.get("featured")),
        "pinned": bool(post.get("pinned")),
        "closed": bool(post.get("closed")),
        "frozen": bool(post.get("frozen")),
        "status": post.get("status"),
        "html_url": post.get("html_url"),
        "details_html": details_html,
        "details_text": strip_html(details_html),
        "urls": extract_urls(details_html),
        "comments": normalized_comments,
        "retrieved_at": utc_now(),
    }


def can_resume(path: Path, post: dict[str, Any], include_comments: bool) -> bool:
    if not path.exists():
        return False
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if existing.get("updated_at") != post.get("updated_at"):
        return False
    if include_comments and len(existing.get("comments") or []) != int(post.get("comment_count") or 0):
        return False
    return True


async def crawl(settings: CrawlSettings, email: str, password: str) -> dict[str, Any]:
    started_at = utc_now()
    posts_dir = settings.output / "raw" / "posts"
    posts_dir.mkdir(parents=True, exist_ok=True)
    errors: list[dict[str, Any]] = []
    async with ForumClient(email, password, settings) as client:
        posts = await client.list_topic_posts()
        topic_payload = await client.get_json(
            f"/api/v2/community/topics/{settings.topic_id}.json"
        )
        print(f"Discovered {len(posts)} posts in topic {settings.topic_id}", flush=True)

        completed = 0
        progress_lock = asyncio.Lock()

        async def process(post: dict[str, Any]) -> dict[str, Any] | None:
            nonlocal completed
            post_id = int(post["id"])
            path = posts_dir / f"{post_id}.json"
            try:
                if not settings.refresh and can_resume(path, post, settings.include_comments):
                    normalized = json.loads(path.read_text(encoding="utf-8"))
                else:
                    comments = (
                        await client.read_comments(post_id)
                        if int(post.get("comment_count") or 0) > 0
                        else []
                    )
                    normalized = normalize_post(post, comments)
                    write_json(path, normalized)
                return normalized
            except Exception as exc:
                errors.append(
                    {
                        "post_id": post_id,
                        "title": post.get("title"),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                return None
            finally:
                async with progress_lock:
                    completed += 1
                    if completed % 50 == 0 or completed == len(posts):
                        print(f"Processed {completed}/{len(posts)} posts", flush=True)

        records = [
            record
            for record in await asyncio.gather(*(process(post) for post in posts))
            if record is not None
        ]

    records.sort(key=lambda row: (row.get("created_at") or "", int(row.get("id") or 0)))
    inventory = [
        {
            "id": row["id"],
            "title": row["title"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "vote_sum": row["vote_sum"],
            "comment_count": row["comment_count"],
            "follower_count": row["follower_count"],
            "pinned": row["pinned"],
            "featured": row["featured"],
            "closed": row["closed"],
            "html_url": row["html_url"],
            "details_chars": len(row["details_text"]),
            "comment_chars": sum(len(comment["body_text"]) for comment in row["comments"]),
            "archived_file": f"raw/posts/{row['id']}.json",
        }
        for row in records
    ]
    write_json(settings.output / "inventory.json", inventory)
    write_json(settings.output / "errors.json", errors)

    csv_path = settings.output / "inventory.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(inventory[0].keys()) if inventory else [])
        if inventory:
            writer.writeheader()
            writer.writerows(inventory)

    with (settings.output / "posts.ndjson").open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")

    topic = topic_payload.get("topic") or {}
    created_at_values = [
        value
        for record in records
        if isinstance((value := record.get("created_at")), str) and value
    ]
    manifest = {
        "schema_version": 1,
        "source": "WorldQuant BRAIN Support Community",
        "topic_id": settings.topic_id,
        "topic_name": topic.get("name"),
        "topic_description": strip_html(topic.get("description")),
        "topic_url": (
            topic.get("html_url")
            or f"{SUPPORT_BASE}/hc/zh-cn/community/topics/{settings.topic_id}"
        ),
        "crawl_started_at": started_at,
        "crawl_completed_at": utc_now(),
        "include_comments": settings.include_comments,
        "post_count": len(records),
        "failed_post_count": len(errors),
        "comment_count_expected": sum(int(post.get("comment_count") or 0) for post in posts),
        "comment_count_archived": sum(len(record["comments"]) for record in records),
        "vote_sum": sum(int(record.get("vote_sum") or 0) for record in records),
        "created_at_min": min(created_at_values, default=None),
        "created_at_max": max(created_at_values, default=None),
        "exact_topic_filter_enforced": True,
        "files": {
            "inventory_json": "inventory.json",
            "inventory_csv": "inventory.csv",
            "posts_ndjson": "posts.ndjson",
            "errors_json": "errors.json",
            "posts_directory": "raw/posts",
        },
    }
    write_json(settings.output / "manifest.json", manifest)
    return manifest


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topic-id", type=int, default=DEFAULT_TOPIC_ID)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("我的知识库/WorldQuant-BRAIN-个人知识库/_sources/forum"),
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--max-retries", type=int, default=5)
    parser.add_argument("--no-comments", action="store_true")
    parser.add_argument("--refresh", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.concurrency < 1 or args.concurrency > 16:
        raise ValueError("--concurrency must be between 1 and 16")
    config = args.config.expanduser() if args.config else find_default_config()
    email, password = load_credentials(config)
    settings = CrawlSettings(
        topic_id=args.topic_id,
        output=args.output.expanduser().resolve(),
        concurrency=args.concurrency,
        max_retries=args.max_retries,
        include_comments=not args.no_comments,
        refresh=args.refresh,
    )
    manifest = asyncio.run(crawl(settings, email, password))
    json.dump(manifest, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0 if manifest["failed_post_count"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
