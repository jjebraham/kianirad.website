"""Contact-form API for kianirad.website.

Secrets are read from environment variables; never commit them.
Run behind Nginx/Cloudflare and proxy /api/contact to this service.
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from collections import defaultdict, deque
from typing import Deque

import httpx
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator


BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
RATE_LIMIT = int(os.environ.get("CONTACT_RATE_LIMIT", "5"))
RATE_WINDOW_SECONDS = int(os.environ.get("CONTACT_RATE_WINDOW_SECONDS", "600"))
# The owner's private office reads new enquiries from here. Copies are removed after KEEP_DAYS,
# as the privacy page promises.
DB = Path(os.environ.get("CONTACT_DB", str(Path.home() / ".local/state/kianirad-contact/enquiries.db")))
KEEP_DAYS = 30
RETRY_SECONDS = float(os.environ.get("CONTACT_RETRY_SECONDS", "60"))

ALLOWED_ORIGINS = [
    "https://www.kianirad.website",
    "https://kianirad.website",
]

app = FastAPI(title="Kianirad Contact API", docs_url=None, redoc_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["POST"],
    allow_headers=["Content-Type"],
    allow_credentials=False,
)

# Simple per-process limiter. This is sufficient for one small Uvicorn worker.
# If the service is later scaled to multiple workers/hosts, move rate state to Redis.
_hits: dict[str, Deque[float]] = defaultdict(deque)
_hits_lock = asyncio.Lock()


class ContactSubmission(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    contact: str = Field(min_length=2, max_length=200)
    need: str = Field(min_length=1, max_length=160)
    message: str = Field(min_length=5, max_length=5000)
    lang: str = Field(default="en", max_length=5)
    page: str = Field(default="", max_length=500)
    website: str = Field(default="", max_length=200)  # honeypot

    @field_validator("name", "contact", "need", "message", "lang", "page", "website")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("lang")
    @classmethod
    def supported_lang(cls, value: str) -> str:
        return value if value in {"en", "tr", "fa"} else "en"



def client_ip(request: Request) -> str:
    """Return the visitor address.

    Cloudflare's header is preferred because the origin is expected to sit behind
    Cloudflare. Keep the origin firewalled from arbitrary direct traffic so this
    header cannot be spoofed by bypassing Cloudflare.
    """
    cf_ip = request.headers.get("CF-Connecting-IP", "").strip()
    if cf_ip:
        return cf_ip[:80]
    if request.client:
        return request.client.host[:80]
    return "unknown"


async def enforce_rate_limit(ip: str) -> None:
    now = time.monotonic()
    cutoff = now - RATE_WINDOW_SECONDS
    async with _hits_lock:
        q = _hits[ip]
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many submissions",
            )
        q.append(now)



def telegram_texts(data: ContactSubmission) -> list[str]:
    # Plain text on purpose: user input is never interpreted as Telegram HTML/Markdown.
    # The IP address is left out: the privacy page says no address history is kept.
    text = (
        "New kianirad.website enquiry\n\n"
        f"Name: {data.name}\n"
        f"Contact: {data.contact}\n"
        f"Need: {data.need}\n"
        f"Language: {data.lang}\n"
        f"Page: {data.page or '-'}\n\n"
        f"{data.message}"
    )
    # Telegram refuses more than 4096 UTF-16 units; an emoji counts as two.
    return [text[i:i + 2000] for i in range(0, len(text), 2000)]


def source_of(page: str) -> str | None:
    """The name of the short link that brought the visitor (?from=li3), or None."""
    try:
        found = parse_qs(urlsplit(page).query).get("from", [""])[0]
    except ValueError:
        return None
    return found if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,29}", found) else None


def open_db() -> sqlite3.Connection:
    DB.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    DB.touch(mode=0o600)
    con = sqlite3.connect(DB, timeout=10)
    # AUTOINCREMENT: a number is never used twice, also after old rows are removed
    con.execute(
        "CREATE TABLE IF NOT EXISTS enquiries(id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT NOT NULL,"
        " name TEXT NOT NULL, contact TEXT NOT NULL, need TEXT NOT NULL, message TEXT NOT NULL, lang TEXT NOT NULL, source TEXT, page TEXT, alerted INTEGER NOT NULL DEFAULT 1)"
    )
    have = [r[1] for r in con.execute("PRAGMA table_info(enquiries)")]
    # alerted: 0 until the owner's Telegram has the message; older rows were sent before they were saved
    for column in ("page TEXT", "alerted INTEGER NOT NULL DEFAULT 1"):
        if column.split()[0] not in have:
            try:
                con.execute(f"ALTER TABLE enquiries ADD COLUMN {column}")
            except sqlite3.OperationalError as exc:  # another thread added it first
                if "duplicate" not in str(exc):
                    raise
    return con


def clean_up() -> None:
    limit = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat(timespec="seconds")
    with closing(open_db()) as con, con:
        con.execute("DELETE FROM enquiries WHERE created<? AND alerted=1", (limit,))


def keep(data: ContactSubmission) -> None:
    """Save an enquiry before anything else happens. The same message sent twice within an hour is one enquiry."""
    now = datetime.now(timezone.utc)
    with closing(open_db()) as con:
        con.execute("BEGIN IMMEDIATE")
        with con:
            if con.execute(
                "SELECT 1 FROM enquiries WHERE contact=? AND message=? AND name=? AND created>?",
                (data.contact, data.message, data.name, (now - timedelta(hours=1)).isoformat(timespec="seconds")),
            ).fetchone():
                return
            con.execute(
                "INSERT INTO enquiries(created,name,contact,need,message,lang,source,page,alerted) VALUES(?,?,?,?,?,?,?,?,0)",
                (now.isoformat(timespec="seconds"), data.name, data.contact, data.need, data.message, data.lang,
                 source_of(data.page), data.page),
            )


def waiting() -> list[tuple[int, ContactSubmission]]:
    with closing(open_db()) as con:
        rows = con.execute("SELECT id,name,contact,need,message,lang,page FROM enquiries WHERE alerted=0 ORDER BY id LIMIT 20").fetchall()
    return [(r[0], ContactSubmission.model_construct(name=r[1], contact=r[2], need=r[3], message=r[4], lang=r[5], page=r[6] or "", website="")) for r in rows]


def done(number: int) -> None:
    with closing(open_db()) as con, con:
        con.execute("UPDATE enquiries SET alerted=1 WHERE id=?", (number,))


async def alert(data: ContactSubmission) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    async with httpx.AsyncClient(timeout=8.0) as client:
        for text in telegram_texts(data):
            payload = {"chat_id": CHAT_ID, "text": text, "link_preview_options": {"is_disabled": True}}
            response = await client.post(url, json=payload)
            response.raise_for_status()


async def send_alerts(wake: asyncio.Event) -> None:
    """Pass saved enquiries on to Telegram. One that fails stays and is tried again every minute."""
    while True:
        try:
            if BOT_TOKEN and CHAT_ID:
                for number, data in await asyncio.to_thread(waiting):
                    try:
                        await alert(data)
                    except httpx.HTTPError as exc:  # one refused message must not hold up the others
                        print("alert waits:", number, type(exc).__name__, flush=True)  # never the address: it holds the token
                        continue
                    await asyncio.to_thread(done, number)
        except (sqlite3.Error, OSError) as exc:
            print("alerts:", type(exc).__name__, flush=True)
        try:
            await asyncio.wait_for(wake.wait(), RETRY_SECONDS)
        except asyncio.TimeoutError:
            pass
        wake.clear()


async def daily_clean_up() -> None:
    while True:
        try:
            await asyncio.to_thread(clean_up)
        except (sqlite3.Error, OSError) as exc:
            print("clean-up failed:", type(exc).__name__, flush=True)
        await asyncio.sleep(86400)


@app.on_event("startup")
async def start_clean_up() -> None:
    app.state.clean_up = asyncio.create_task(daily_clean_up())
    app.state.wake = asyncio.Event()
    app.state.alerts = asyncio.create_task(send_alerts(app.state.wake))


@app.get("/health")
async def health() -> dict[str, bool]:
    return {"ok": True}


@app.post("/contact")
async def submit_contact(data: ContactSubmission, request: Request) -> dict[str, bool]:
    # Filled honeypots look successful to bots but are intentionally discarded.
    if data.website:
        return {"ok": True}

    ip = client_ip(request)
    await enforce_rate_limit(ip)

    # Saved first, so an outage of Telegram cannot lose an enquiry or show the visitor an error.
    try:
        await asyncio.to_thread(keep, data)
        app.state.wake.set()
        return {"ok": True}
    except (sqlite3.Error, OSError, UnicodeError) as exc:
        print("not saved:", type(exc).__name__, flush=True)

    # The disk did not take it: send it directly, and say so honestly when that fails too.
    if not BOT_TOKEN or not CHAT_ID:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Contact service is not configured")
    try:
        await alert(data)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Message delivery failed") from exc
    return {"ok": True}
