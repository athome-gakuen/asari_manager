"""Minecraft applications. Only the authenticated game service can grant access."""

import asyncio
import json
import re
import sqlite3
import ssl
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import aiohttp


class RequestError(Exception):
    """An English message safe to show to the invoking user."""


class Rejected(RequestError):
    """The service explicitly refused this attempt without applying it."""


class Unavailable(Exception):
    """The service did not confirm the result. Do not infer its state."""


def player_name(edition: str, value: str) -> str:
    name = unicodedata.normalize("NFC", value.strip())
    if edition == "java":
        if not re.fullmatch(r"[A-Za-z0-9_]{3,16}", name):
            raise RequestError("Use your Java profile name (3–16 letters, digits or underscores).")
    elif edition == "bedrock":
        if (
            not 1 <= len(name) <= 32
            or not any(c.isalnum() for c in name)
            or not all(c.isalnum() or c in " _#" for c in name)
        ):
            raise RequestError("Use your Xbox gamertag, including spaces and any numeric suffix.")
    else:
        raise RequestError("Choose Java or Bedrock.")
    return name


@dataclass(frozen=True)
class Application:
    request_id: str
    guild_id: str
    discord_id: str
    edition: str
    player: str
    state: str

    def identity(self) -> dict:
        return {k: v for k, v in vars(self).items() if k != "state"}


# A lost registration response must never make a request locally rejectable again.
NEXT = {
    "apply": ({"submitting"}, "pending"),
    "verify": ({"pending"}, "verified"),
    "approve": ({"verified"}, "approved"),
    "deny": ({"queued", "pending", "verified"}, "denied"),
    "revoke": ({"approved"}, "revoked"),
}
PAGE_SIZE = 8


class Inbox:
    """One local intake queue. Persist neither proof codes nor authenticated UUIDs or XUIDs."""

    def __init__(self, path: Path):
        self.path = path

    def _connect(self):
        self.path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        db = sqlite3.connect(self.path, timeout=4)
        db.row_factory = sqlite3.Row
        return db

    def initialize(self):
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS applications (
                    request_id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, discord_id TEXT NOT NULL,
                    edition TEXT NOT NULL CHECK (edition IN ('java','bedrock')),
                    player TEXT NOT NULL, state TEXT NOT NULL CHECK
                        (state IN ('queued','submitting','pending','verified','approved','denied','revoked')),
                    changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_account_per_edition
                ON applications (guild_id,discord_id,edition) WHERE state NOT IN ('denied','revoked');
                CREATE TABLE IF NOT EXISTS history (
                    request_id TEXT NOT NULL, actor_id TEXT NOT NULL, state TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """)

    @staticmethod
    def _audit(db, key, actor, state):
        db.execute("INSERT INTO history(request_id,actor_id,state) VALUES (?,?,?)", (key, actor, state))

    def submit(self, guild, actor, edition, name):
        name = player_name(edition, name)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """
                SELECT * FROM applications WHERE guild_id=? AND discord_id=? AND edition=?
                AND state NOT IN ('denied','revoked')
            """,
                (guild, actor, edition),
            ).fetchone()
            if row:
                current = self._item(row)
                if current.player != name:
                    raise RequestError("You already have a request for that edition. Check /mc status.")
                return current, False
            item = Application(str(uuid4()), guild, actor, edition, name, "queued")
            db.execute(
                """
                INSERT INTO applications(request_id,guild_id,discord_id,edition,player,state)
                VALUES (:request_id,:guild_id,:discord_id,:edition,:player,:state)
            """,
                vars(item),
            )
            self._audit(db, item.request_id, actor, item.state)
            return item, True

    @staticmethod
    def _item(row):
        return Application(**{key: row[key] for key in Application.__annotations__})

    def find(self, guild, key, *, owner=None):
        try:
            key = str(UUID(key))
        except (ValueError, TypeError, AttributeError):
            raise RequestError("Invalid request ID.") from None
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM applications WHERE guild_id=? AND request_id=?", (guild, key)
            ).fetchone()
            if not row or (owner is not None and owner != row["discord_id"]):
                raise RequestError("Request not found.")
            return self._item(row)

    def mine(self, guild, owner):
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT * FROM applications WHERE guild_id=? AND discord_id=?
                ORDER BY state IN ('denied','revoked'), rowid DESC LIMIT 5
            """,
                (guild, owner),
            )
            return [self._item(row) for row in rows]

    def review_page(self, guild, approved, page):
        condition = "state='approved'" if approved else "state NOT IN ('approved','denied','revoked')"
        with closing(self._connect()) as db:
            rows = db.execute(
                f"SELECT * FROM applications WHERE guild_id=? AND {condition} ORDER BY rowid LIMIT ? OFFSET ?",
                (guild, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE),
            )
            return [self._item(row) for row in rows]

    def move(self, item, state, actor):
        with closing(self._connect()) as db, db:
            changed = db.execute(
                """
                UPDATE applications SET state=?,changed_at=CURRENT_TIMESTAMP
                WHERE guild_id=? AND request_id=? AND state=?
            """,
                (state, item.guild_id, item.request_id, item.state),
            )
            if changed.rowcount != 1:
                raise RequestError("Request changed. Check the current status before retrying.")
            self._audit(db, item.request_id, actor, state)
        return Application(**item.identity(), state=state)


class GameAPI:
    """Fixed operations only. No arbitrary URLs, server commands, redirects or RCON."""

    def __init__(self, url: str, ca: str, cert: str, key: str):
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or parsed.port == 0
        ):
            raise ValueError("Invalid Minecraft service origin")
        self.origin = url.rstrip("/")
        self.tls = ssl.create_default_context(cafile=ca)
        self.tls.load_cert_chain(cert, key, password="")

    async def _call(self, method, path, **kwargs):
        try:
            async with (
                aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as session,
                session.request(
                    method, self.origin + path, ssl=self.tls, allow_redirects=False, **kwargs
                ) as res,
            ):
                if res.status == 429:
                    raise Rejected("Too many attempts. Please try again later.")
                if res.status in (400, 403, 404, 409, 422):
                    raise Rejected(
                        "The game service rejected this request. Check the account, code and status."
                    )
                if res.status not in (200, 201) or res.content_type != "application/json":
                    raise Unavailable
                raw = bytearray()
                async for chunk in res.content.iter_chunked(4096):
                    raw.extend(chunk)
                    if len(raw) > 16384:
                        raise Unavailable
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise Unavailable
                return data
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError, RecursionError):
            raise Unavailable from None

    async def transition(self, item, action, actor, channel, code):
        if action not in NEXT:
            raise RequestError("Invalid action.")
        path = "/v1/applications"
        payload = dict(item.identity(), actor_id=actor, channel_id=str(channel))
        if action != "apply":
            path += f"/{item.request_id}/{action}"
        if action == "verify":
            payload["code"] = code
        return await self._call("POST", path, json=payload)

    async def status(self, guild):
        return await self._call("GET", "/v1/status", params={"guild_id": guild})


class Access:
    """Keep network I/O outside transactions and serialize Discord mutations per process."""

    def __init__(self, store: Inbox, api: GameAPI | None):
        self.store = store
        self.api = api
        self.lock = asyncio.Lock()

    async def _transition(self, item, action, actor, channel, code=None):
        allowed, target = NEXT[action]
        if item.state not in allowed:
            raise RequestError(f"Cannot {action} a request in state {item.state}.")
        if action == "deny" and item.state == "queued":
            return await asyncio.to_thread(self.store.move, item, target, actor)
        if self.api is None:
            raise Unavailable
        reply = await self.api.transition(item, action, actor, channel, code)
        if (
            any(reply.get(k) != v for k, v in item.identity().items())
            or reply.get("state") != target
            or (action in ("approve", "revoke") and reply.get("synced") is not True)
        ):
            raise Unavailable
        return await asyncio.to_thread(self.store.move, item, target, actor)

    async def apply(self, guild, actor, edition, name, channel):
        async with self.lock:
            item, created = await asyncio.to_thread(self.store.submit, guild, actor, edition, name)
            if self.api is None or item.state not in ("queued", "submitting"):
                return item, created
            first_submission = item.state == "queued"
            if first_submission:
                item = await asyncio.to_thread(self.store.move, item, "submitting", actor)
            try:
                return await self._transition(item, "apply", actor, channel), True
            except Rejected:
                # A refusal on retry cannot rule out a successful earlier submission.
                if first_submission:
                    await asyncio.to_thread(self.store.move, item, "queued", actor)
                raise

    async def verify(self, guild, actor, code, channel, key=None):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", code):
            raise RequestError("Invalid verification code format.")
        async with self.lock:
            if key:
                item = await asyncio.to_thread(self.store.find, guild, key, owner=actor)
            else:
                mine = await asyncio.to_thread(self.store.mine, guild, actor)
                pending = [r for r in mine if r.state == "pending"]
                if len(pending) != 1:
                    raise RequestError("Check /mc status and specify the pending request ID.")
                item = pending[0]
            return await self._transition(item, "verify", actor, channel, code)

    async def review(self, guild, actor, channel, key, action):
        if action not in ("approve", "deny", "revoke"):
            raise RequestError("Invalid review action.")
        async with self.lock:
            item = await asyncio.to_thread(self.store.find, guild, key)
            if item.discord_id == actor:
                raise RequestError("You cannot review your own application.")
            return await self._transition(item, action, actor, channel)
