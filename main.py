"""
SevenMaya Guard — single-file Discord protection bot.

Stack: discord.py 2.x, Flask (Render keepalive), aiohttp (self-ping).
Entry: python main.py
Storage: warnings.json next to this file (auto-migrated from the v2 schema).

Environment:
    DISCORD              bot token (required)
    PREFIX               command prefix (default "!")
    ALLOWED_CHANNEL_ID   channel allowed to post links globally (default 1403040565137899733)
    GLOBAL_LOG_CHANNEL_ID optional channel for owner alerts
    SELF_PING_URL        keepalive target (default https://sevenmaya-bot.onrender.com/health)
    PORT                 Flask port (default 10000)
    DATA_FILE            override path for warnings.json
"""

import asyncio
import io
import json
import logging
import os
import re
import shutil
import threading
import time
import traceback
import unicodedata
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

try:
    from datetime import UTC
except ImportError:  # Python < 3.11
    UTC = timezone.utc

import aiohttp
import discord
from discord.ext import commands, tasks
from discord.utils import MISSING, utcnow
from flask import Flask, jsonify

# =========================================================
# CONFIG
# =========================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv():
    path = os.path.join(BASE_DIR, ".env")
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key, value = key.strip(), value.strip().strip('"').strip("'")
                if key:
                    os.environ.setdefault(key, value)
    except Exception as exc:
        print("[CONFIG] .env read error:", exc)


_load_dotenv()

VERSION = "3.0.0"
TOKEN = os.environ.get("DISCORD") or os.environ.get("DISCORD_TOKEN") or ""
PREFIX = os.environ.get("PREFIX", "!")

DEFAULT_ALLOWED_CHANNEL_ID = int(
    os.environ.get("ALLOWED_CHANNEL_ID", "1403040565137899733") or 0
)
GLOBAL_LOG_CHANNEL_ID = int(os.environ.get("GLOBAL_LOG_CHANNEL_ID", "0") or 0)
SELF_PING_URL = os.environ.get(
    "SELF_PING_URL", "https://sevenmaya-bot.onrender.com"
)
SELF_PING_MINUTES = int(os.environ.get("SELF_PING_MINUTES", "5") or 5)
PORT = int(os.environ.get("PORT", "10000") or 10000)
DATA_FILE = os.environ.get("DATA_FILE") or os.path.join(BASE_DIR, "warnings.json")

MAX_TIMEOUT = timedelta(days=28)
DEFAULT_TIMEOUT = timedelta(hours=1)
MAX_PURGE = 1000
WARN_HISTORY_CAP = 50
COOLDOWN_RETENTION = timedelta(days=7)
STRIKE_RETENTION = timedelta(days=7)

COLORS = {
    "ok": 0x2ECC71,
    "err": 0xE74C3C,
    "warn": 0xF1C40F,
    "info": 0x3498DB,
    "security": 0x992D22,
    "accent": 0x5865F2,
}

# Extensions that are dangerous as attachments.
DANGEROUS_EXTENSIONS = {
    "exe", "scr", "com", "pif", "bat", "cmd", "ps1", "psm1", "vbs", "vbe",
    "js", "jse", "wsf", "wsh", "hta", "jar", "msi", "msp", "lnk", "reg",
    "iso", "img", "vhd", "vhdx", "apk", "appx", "msix", "dll", "cpl",
}

# Extensions that look like TLDs but are harmless file names.
FILE_EXTENSION_NOISE = {
    "py", "md", "js", "ts", "jsx", "tsx", "rs", "go", "rb", "cs", "jl", "kt",
    "sh", "txt", "jpg", "jpeg", "png", "gif", "webp", "bmp", "svg", "pdf",
    "zip", "rar", "7z", "gz", "tar", "tgz", "mp3", "mp4", "mkv", "avi", "mov",
    "webm", "wav", "flac", "ogg", "json", "yml", "yaml", "toml", "ini", "cfg",
    "conf", "log", "bak", "tmp", "csv", "tsv", "xml", "html", "htm", "css",
    "scss", "sass", "less", "php", "java", "swift", "dart", "lua", "pl", "sql",
    "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "rtf", "so",
    "dylib", "o", "obj", "lib", "pyc", "lock", "map", "min",
}

# Every 2-letter label is treated as a ccTLD automatically.
COMMON_TLDS = {
    "com", "net", "org", "info", "biz", "name", "pro", "mobi", "asia", "tel",
    "travel", "jobs", "cat", "museum", "aero", "coop", "post", "xxx",
    "app", "dev", "page", "site", "online", "store", "shop", "tech", "xyz",
    "top", "club", "live", "fun", "space", "website", "icu", "buzz", "cyou",
    "rest", "vip", "work", "wiki", "blog", "cloud", "host", "press", "link",
    "click", "download", "stream", "gdn", "win", "bid", "loan", "men",
    "review", "date", "party", "trade", "webcam", "science", "racing",
    "accountant", "cricket", "faith", "ren", "mom", "lol", "wtf", "sucks",
    "monster", "quest", "bar", "cafe", "pizza", "beer", "fan", "digital",
    "agency", "solutions", "services", "company", "center", "support", "help",
    "care", "money", "finance", "capital", "exchange", "market", "deals",
    "sale", "discount", "coupon", "promo", "gift", "free", "chat", "forum",
    "games", "game", "video", "tube", "photo", "art", "design", "studio",
    "email", "social", "network", "group", "team", "world", "zone", "life",
    "style", "fashion", "beauty", "health", "fitness", "coffee", "pizza",
}

SHORTENERS = {
    "bit.ly", "bitly.com", "tinyurl.com", "t.co", "goo.gl", "is.gd", "v.gd",
    "cutt.ly", "rebrand.ly", "shorturl.at", "tiny.one", "bl.ink", "s.id",
    "t.ly", "rb.gy", "shorte.st", "adf.ly", "ouo.io", "shrinkme.io",
    "clck.ru", "vk.cc", "u.to", "gg.gg", "1url.com", "2.gy", "x.co",
    "ow.ly", "buff.ly", "lnkd.in", "db.tt", "qr.ae", "cur.lv", "ity.im",
    "q.gs", "po.st", "bc.vc", "j.mp", "tr.im", "vzturl.com", "short.link",
    "urlz.fr", "shrtco.de", "9qr.de", "migre.me", "surl.li", "trib.al",
}

INVITE_REGEX = re.compile(
    r"(?:https?://)?(?:www\.)?"
    r"(?:discord(?:app)?\.(?:gg|com/invite|me)|dsc\.gg|dis\.gd|invite\.gg|"
    r"discord\.link|discordservers\.com|top\.gg/servers)"
    r"/[A-Za-z0-9\-_]{2,}",
    re.IGNORECASE,
)

INVISIBLE_CHARS = (
    "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
    "\u2060\u2061\u2062\u2063\u2064\ufeff\u00ad\u180e\u061c"
)
INVISIBLE_RE = re.compile("[" + re.escape(INVISIBLE_CHARS) + "]")

URL_SCHEME_RE = re.compile(
    r"(?:https?://|hxxps?://|ftp://|ftps://|www\.)[^\s<>\"'`\)\]\}]+",
    re.IGNORECASE,
)
MARKDOWN_LINK_RE = re.compile(r"\[[^\]]*\]\(\s*<?([^)\s>]+)>?\s*\)")
DOMAIN_RE = re.compile(
    r"(?<![\w@.\-])"
    r"(?:(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?)\.)+"
    r"(?:[a-z]{2,24}|xn\-\-[a-z0-9\-]{2,})"
    r"(?![\w\-])",
    re.IGNORECASE,
)
IP_REGEX = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?(?![\d.])")

DISCORD_EPOCH = 1420070400000

log = logging.getLogger("guard")


def _now():
    return datetime.now(UTC)


def _iso(dt):
    return dt.isoformat()


def _parse_iso(value):
    try:
        return datetime.fromisoformat(value)
    except Exception:
        return None


# =========================================================
# EMBED HELPERS
# =========================================================

def clip(text, limit):
    if text is None:
        return ""
    text = str(text)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


def make_embed(title=None, description=None, color=None, *, footer=None,
               thumbnail=None, author=None, author_icon=None, timestamp=True):
    embed = discord.Embed(
        title=clip(title, 256) if title else None,
        description=clip(description, 4096) if description else None,
        color=color if color is not None else COLORS["info"],
    )
    if timestamp:
        embed.timestamp = utcnow()
    if author:
        embed.set_author(
            name=clip(author, 256),
            icon_url=author_icon if author_icon else MISSING,
        )
    if footer:
        embed.set_footer(text=clip(footer, 2048))
    if thumbnail:
        embed.set_thumbnail(url=thumbnail)
    return embed


def add_fields(embed, fields):
    for item in fields or []:
        if len(item) == 3:
            name, value, inline = item
        else:
            name, value = item
            inline = True
        embed.add_field(
            name=clip(name, 256) or "\u200b",
            value=clip(value, 1024) or "\u200b",
            inline=inline,
        )
    return embed


def ok_embed(title, description=None, **kw):
    return make_embed(title, description, COLORS["ok"], **kw)


def err_embed(title, description=None, **kw):
    return make_embed(title, description, COLORS["err"], **kw)


def warn_embed(title, description=None, **kw):
    return make_embed(title, description, COLORS["warn"], **kw)


def info_embed(title, description=None, **kw):
    return make_embed(title, description, COLORS["info"], **kw)


def sec_embed(title, description=None, **kw):
    return make_embed(title, description, COLORS["security"], **kw)


# =========================================================
# DURATION HELPERS
# =========================================================

_DURATION_TOKEN = re.compile(r"(\d+)\s*(d|h|m|s)", re.IGNORECASE)
_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def parse_duration(text):
    """`1h30m` / `90m` / `2d` / `45` (seconds) -> timedelta or None."""
    if not text:
        return None
    text = str(text).strip().lower()
    if not text:
        return None

    if text.isdigit():
        seconds = int(text)
        return timedelta(seconds=seconds) if seconds > 0 else None

    total = 0
    found = False
    for value, unit in _DURATION_TOKEN.findall(text):
        found = True
        total += int(value) * _UNIT_SECONDS[unit]

    if not found or total <= 0:
        return None
    return timedelta(seconds=total)


def clamp_timeout(delta):
    if delta is None:
        return None
    return MAX_TIMEOUT if delta > MAX_TIMEOUT else delta


def format_duration(delta):
    if delta is None:
        return "0s"
    total = int(delta.total_seconds())
    if total <= 0:
        return "0s"
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        value, total = divmod(total, size)
        if value:
            parts.append(f"{value}{unit}")
    return " ".join(parts[:3]) or "0s"


# =========================================================
# STORE  (warnings.json)
# =========================================================

SCHEMA_VERSION = 2

DEFAULT_WHITELIST = [
    "spotify.com",
    "spotify.link",
    "tenor.com",
    "giphy.com",
    "youtu.be",
    "youtube.com",
]

DEFAULT_GUILD = {
    "log_channel": None,
    "allowed_channels": [],
    "denied_channels": [],
    "whitelist": list(DEFAULT_WHITELIST),
    "mute_users": [],
    "automod": {
        "links": True,
        "invites": True,
        "spam": True,
        "mentions": True,
        "everyone": True,
        "caps": False,
        "zalgo": True,
        "raid": True,
        "nuke": True,
        "staff_bypass": True,
    },
    "escalation": {
        "window_minutes": 1440,
        "timeouts": [10, 60, 360, 1440],
        "warn_first": True,
    },
    "spam": {"count": 6, "seconds": 5, "timeout_minutes": 5},
    "mentions": {"limit": 6},
    "raid": {"joins": 8, "seconds": 60, "min_account_age_days": 7},
    "nuke": {"actions": 5, "seconds": 10},
}


def _deep_merge(defaults, override):
    out = json.loads(json.dumps(defaults))
    if not isinstance(override, dict):
        return out
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


class Store:
    """Thread-safe JSON store with atomic writes, backup, and v2 migration."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self.data = {
            "version": SCHEMA_VERSION,
            "guilds": {},
            "warns": {},
            "strikes": {},
            "cooldowns": {},
            "stats": {},
        }
        self.load()

    # ---------- persistence ----------

    def load(self):
        if not os.path.isfile(self.path):
            print(f"[STORE] new file will be created: {self.path}")
            self.save()
            return

        raw = None
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception as exc:
            print("[STORE] load error:", exc)
            backup = self.path + ".bak"
            if os.path.isfile(backup):
                try:
                    with open(backup, "r", encoding="utf-8") as fh:
                        raw = json.load(fh)
                    print("[STORE] recovered from backup")
                except Exception as exc2:
                    print("[STORE] backup recovery failed:", exc2)
            if raw is None:
                return

        try:
            self._migrate(raw)
            print(f"[STORE] loaded: {self.path} (guilds={len(self.data['guilds'])})")
        except Exception as exc:
            print("[STORE] migration error:", exc)
            traceback.print_exc()

    def save(self):
        with self._lock:
            try:
                self.data["version"] = SCHEMA_VERSION
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(self.data, fh, ensure_ascii=False, indent=2)
                if os.path.isfile(self.path):
                    try:
                        shutil.copyfile(self.path, self.path + ".bak")
                    except Exception:
                        pass
                os.replace(tmp, self.path)
            except Exception as exc:
                print("[STORE] save error:", exc)

    def _migrate(self, saved):
        if not isinstance(saved, dict):
            return

        version = int(saved.get("version", 1) or 1)

        # --- guilds ---
        new_guilds = {}
        for gid, cfg in (saved.get("guilds") or {}).items():
            if not isinstance(cfg, dict):
                continue
            merged = _deep_merge(DEFAULT_GUILD, cfg) if version >= 2 else _deep_merge(
                DEFAULT_GUILD,
                {
                    "log_channel": cfg.get("log_channel"),
                    "allowed_channels": cfg.get("allowed_channels", []),
                },
            )
            merged["log_channel"] = _maybe_int(merged.get("log_channel"))
            for list_key in ("allowed_channels", "denied_channels", "mute_users"):
                cleaned = []
                for item in merged.get(list_key) or []:
                    num = _maybe_int(item)
                    if num is not None and num not in cleaned:
                        cleaned.append(num)
                merged[list_key] = cleaned
            if not merged.get("whitelist"):
                merged["whitelist"] = list(DEFAULT_WHITELIST)
            new_guilds[str(gid)] = merged
        self.data["guilds"] = new_guilds

        # --- warnings ---
        new_warns = {}
        warns = saved.get("warns") or {}
        if version < 2:
            for uid, entry in warns.items():
                if not isinstance(entry, dict):
                    continue
                history = entry.get("history")
                if not isinstance(history, list):
                    history = []
                for item in history:
                    if not isinstance(item, dict):
                        continue
                    gid = str(item.get("guild") or "global")
                    key = f"{gid}:{uid}"
                    slot = new_warns.setdefault(key, {"count": 0, "history": []})
                    slot["count"] += 1
                    slot["history"].append(item)
                if not history and int(entry.get("count", 0) or 0) > 0:
                    key = f"global:{uid}"
                    slot = new_warns.setdefault(key, {"count": 0, "history": []})
                    slot["count"] = int(entry.get("count", 0) or 0)
        else:
            for key, entry in warns.items():
                if not isinstance(entry, dict):
                    continue
                new_warns[str(key)] = {
                    "count": int(entry.get("count", 0) or 0),
                    "history": list(entry.get("history") or [])[-WARN_HISTORY_CAP:],
                }
        self.data["warns"] = new_warns

        # --- strikes / cooldowns / stats ---
        self.data["strikes"] = {
            str(k): list(v) for k, v in (saved.get("strikes") or {}).items()
            if isinstance(v, list)
        }
        self.data["cooldowns"] = {
            str(k): v for k, v in (saved.get("cooldowns") or {}).items()
            if isinstance(v, str)
        }
        self.data["stats"] = {
            str(k): v for k, v in (saved.get("stats") or {}).items()
            if isinstance(v, dict)
        }
        self.data["version"] = SCHEMA_VERSION
        self.save()

    def snapshot(self):
        with self._lock:
            return json.loads(json.dumps(self.data))

    # ---------- guild config ----------

    def guild(self, guild_id):
        key = str(guild_id)
        cfg = self.data["guilds"].get(key)
        if cfg is None:
            cfg = _deep_merge(DEFAULT_GUILD, {})
            self.data["guilds"][key] = cfg
        return cfg

    def guild_ids(self):
        return list(self.data["guilds"].keys())

    # ---------- log channel ----------

    def log_channel(self, guild_id):
        if guild_id is None:
            return None
        return self.guild(guild_id).get("log_channel")

    def set_log_channel(self, guild_id, channel_id):
        self.guild(guild_id)["log_channel"] = int(channel_id)
        self.save()

    # ---------- link channels ----------

    def allowed_channels(self, guild_id):
        if guild_id is None:
            return []
        return self.guild(guild_id)["allowed_channels"]

    def allow_channel(self, guild_id, channel_id):
        cfg = self.guild(guild_id)
        channel_id = int(channel_id)
        if channel_id in cfg["denied_channels"]:
            cfg["denied_channels"].remove(channel_id)
        if channel_id not in cfg["allowed_channels"]:
            cfg["allowed_channels"].append(channel_id)
            self.save()
            return True
        return False

    def deny_channel(self, guild_id, channel_id):
        cfg = self.guild(guild_id)
        channel_id = int(channel_id)
        removed = False
        if channel_id in cfg["allowed_channels"]:
            cfg["allowed_channels"].remove(channel_id)
            removed = True
        if channel_id not in cfg["denied_channels"]:
            cfg["denied_channels"].append(channel_id)
            removed = True
        if removed:
            self.save()
        return removed

    def reset_channels(self, guild_id):
        cfg = self.guild(guild_id)
        had = bool(cfg["allowed_channels"] or cfg["denied_channels"])
        cfg["allowed_channels"] = []
        cfg["denied_channels"] = []
        self.save()
        return had

    def is_allowed_channel(self, guild_id, channel_id):
        channel_id = int(channel_id)
        cfg = self.guild(guild_id)
        if channel_id in cfg["denied_channels"]:
            return False
        if DEFAULT_ALLOWED_CHANNEL_ID and channel_id == DEFAULT_ALLOWED_CHANNEL_ID:
            return True
        return channel_id in cfg["allowed_channels"]

    def is_denied_channel(self, guild_id, channel_id):
        return int(channel_id) in self.guild(guild_id)["denied_channels"]

    # ---------- whitelist ----------

    def whitelist(self, guild_id):
        if guild_id is None:
            return list(DEFAULT_WHITELIST)
        return self.guild(guild_id)["whitelist"]

    def add_whitelist(self, guild_id, domain):
        domain = domain.lower().strip().lstrip(".")
        if not domain:
            return False
        wl = self.guild(guild_id)["whitelist"]
        if domain in wl:
            return False
        wl.append(domain)
        self.save()
        return True

    def remove_whitelist(self, guild_id, domain):
        domain = domain.lower().strip().lstrip(".")
        wl = self.guild(guild_id)["whitelist"]
        if domain in wl:
            wl.remove(domain)
            self.save()
            return True
        return False

    # ---------- mute staff ----------

    def mute_users(self, guild_id):
        if guild_id is None:
            return []
        return self.guild(guild_id)["mute_users"]

    def add_mute_user(self, guild_id, user_id):
        users = self.guild(guild_id)["mute_users"]
        user_id = int(user_id)
        if user_id in users:
            return False
        users.append(user_id)
        self.save()
        return True

    def remove_mute_user(self, guild_id, user_id):
        users = self.guild(guild_id)["mute_users"]
        user_id = int(user_id)
        if user_id in users:
            users.remove(user_id)
            self.save()
            return True
        return False

    def is_mute_user(self, guild_id, user_id):
        if guild_id is None:
            return False
        return int(user_id) in self.guild(guild_id)["mute_users"]

    # ---------- automod config ----------

    def automod(self, guild_id):
        return self.guild(guild_id)["automod"]

    def set_automod(self, guild_id, key, value):
        cfg = self.automod(guild_id)
        if key not in DEFAULT_GUILD["automod"]:
            return False
        cfg[key] = value
        self.save()
        return True

    # ---------- warnings ----------

    def _warn_key(self, guild_id, user_id):
        return f"{int(guild_id)}:{int(user_id)}"

    def add_warn(self, guild_id, user_id, reason, moderator_id):
        key = self._warn_key(guild_id, user_id)
        entry = self.data["warns"].setdefault(key, {"count": 0, "history": []})
        entry["count"] = int(entry.get("count", 0)) + 1
        history = entry.setdefault("history", [])
        history.append({
            "guild": str(guild_id),
            "reason": str(reason),
            "moderator": str(moderator_id),
            "at": _iso(_now()),
        })
        if len(history) > WARN_HISTORY_CAP:
            del history[:-WARN_HISTORY_CAP]
        self.save()
        return entry["count"]

    def warn_count(self, guild_id, user_id):
        return int(self.data["warns"].get(self._warn_key(guild_id, user_id), {}).get("count", 0))

    def warn_history(self, guild_id, user_id):
        return list(self.data["warns"].get(self._warn_key(guild_id, user_id), {}).get("history", []))

    def delete_warn(self, guild_id, user_id, index):
        key = self._warn_key(guild_id, user_id)
        entry = self.data["warns"].get(key)
        if not entry:
            return None
        history = entry.get("history", [])
        if index < 0 or index >= len(history):
            return None
        removed = history.pop(index)
        entry["count"] = max(0, int(entry.get("count", 0)) - 1)
        if entry["count"] == 0 and not history:
            self.data["warns"].pop(key, None)
        self.save()
        return removed

    def clear_warns(self, guild_id, user_id):
        key = self._warn_key(guild_id, user_id)
        entry = self.data["warns"].pop(key, None)
        if entry:
            self.save()
            return int(entry.get("count", 0))
        return 0

    # ---------- strikes (link escalation) ----------

    def add_strike(self, guild_id, user_id, window_minutes):
        key = self._warn_key(guild_id, user_id)
        now = _now()
        cutoff = now - timedelta(minutes=int(window_minutes))
        existing = self.data["strikes"].setdefault(key, [])
        fresh = []
        for stamp in existing:
            parsed = _parse_iso(stamp)
            if parsed and parsed > cutoff:
                fresh.append(stamp)
        fresh.append(_iso(now))
        self.data["strikes"][key] = fresh
        self.save()
        return len(fresh)

    def strike_count(self, guild_id, user_id, window_minutes=1440):
        key = self._warn_key(guild_id, user_id)
        cutoff = _now() - timedelta(minutes=int(window_minutes))
        count = 0
        for stamp in self.data["strikes"].get(key, []):
            parsed = _parse_iso(stamp)
            if parsed and parsed > cutoff:
                count += 1
        return count

    def clear_strikes(self, guild_id, user_id):
        return self.data["strikes"].pop(self._warn_key(guild_id, user_id), None) is not None

    # ---------- cooldowns ----------

    def last_action(self, guild_id, user_id, name="link"):
        stamp = self.data["cooldowns"].get(f"{name}:{guild_id}:{user_id}")
        return _parse_iso(stamp) if stamp else None

    def set_action(self, guild_id, user_id, name="link", when=None):
        when = when or _now()
        self.data["cooldowns"][f"{name}:{guild_id}:{user_id}"] = _iso(when)
        self.save()

    # ---------- stats ----------

    def bump(self, guild_id, key, amount=1):
        bucket = self.data["stats"].setdefault(str(guild_id), {})
        bucket[key] = int(bucket.get(key, 0)) + amount

    def counter(self, guild_id, key):
        return int(self.data["stats"].get(str(guild_id), {}).get(key, 0))

    def total_counter(self, key):
        return sum(int(v.get(key, 0)) for v in self.data["stats"].values())

    # ---------- maintenance ----------

    def prune(self):
        now = _now()
        changed = False

        # cooldowns
        for key, stamp in list(self.data["cooldowns"].items()):
            parsed = _parse_iso(stamp)
            if not parsed or now - parsed > COOLDOWN_RETENTION:
                self.data["cooldowns"].pop(key, None)
                changed = True

        # strikes
        for key, stamps in list(self.data["strikes"].items()):
            fresh = []
            for stamp in stamps:
                parsed = _parse_iso(stamp)
                if parsed and now - parsed <= STRIKE_RETENTION:
                    fresh.append(stamp)
            if fresh:
                self.data["strikes"][key] = fresh
            else:
                self.data["strikes"].pop(key, None)
                changed = True

        # warn history cap
        for key, entry in list(self.data["warns"].items()):
            history = entry.get("history", [])
            if len(history) > WARN_HISTORY_CAP:
                entry["history"] = history[-WARN_HISTORY_CAP:]
                changed = True

        if changed:
            self.save()
        return changed


def _maybe_int(value):
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# =========================================================
# LINK SCANNER
# =========================================================

@dataclass
class Verdict:
    hit: bool = False
    kinds: set = field(default_factory=set)
    urls: list = field(default_factory=list)
    reasons: list = field(default_factory=list)

    def add(self, url, kind, reason):
        self.hit = True
        if url and url not in self.urls:
            self.urls.append(url)
        if kind:
            self.kinds.add(kind)
        if reason and reason not in self.reasons:
            self.reasons.append(reason)


class LinkScanner:
    """Detects plain, obfuscated, markdown, embed, and attachment links."""

    # leet / symbol substitutions used to hide domains
    LEET = {
        "@": "a", "4": "a", "$": "s", "5": "s", "0": "o", "1": "i", "!": "i",
        "|": "i", "3": "e", "7": "t", "+": "t", "8": "b", "9": "g",
    }

    def deobfuscate(self, text):
        out = INVISIBLE_RE.sub("", text or "")
        out = unicodedata.normalize("NFKC", out)
        low = out.lower()

        # [.] (.) {.} [dot] (dot) dot-separated
        low = re.sub(r"\[\s*\.\s*\]|\(\s*\.\s*\)|\{\s*\.\s*\}", ".", low)
        low = re.sub(r"\[\s*(?:dot)\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\}", ".", low)
        low = re.sub(r"\s+dot\s+", ".", low)
        # spaced protocols
        low = re.sub(r"h\s*x\s*x\s*p\s*s?", "http", low)
        low = re.sub(r"\s*:\s*/\s*/\s*", "://", low)
        low = re.sub(r"\s*\.\s*", ".", low)
        low = low.replace("(dot)", ".").replace("[dot]", ".")

        for old, new in self.LEET.items():
            low = low.replace(old, new)

        low = re.sub(r"(.)\1{2,}", r"\1", low)
        return low

    def host_of(self, candidate):
        value = (candidate or "").strip().strip("<>()[]{}\"'`,.;!")
        if not value:
            return ""
        if "://" in value:
            value = value.split("://", 1)[1]
        value = value.split("/", 1)[0]
        value = value.split("?", 1)[0].split("#", 1)[0]
        if "@" in value:
            value = value.split("@")[-1]
        if value.count(":") == 1:
            value = value.split(":", 1)[0]
        value = value.rstrip(".").lower()
        if value.startswith("www."):
            value = value[4:]
        return value

    def looks_like_domain(self, candidate):
        parts = candidate.split(".")
        if len(parts) < 2:
            return False
        tld = parts[-1].lower()
        if tld in FILE_EXTENSION_NOISE:
            return False
        if tld.startswith("xn--"):
            return True
        if len(tld) == 2 and tld.isalpha():
            return True
        if tld in COMMON_TLDS:
            return True
        return False

    def is_whitelisted(self, host, whitelist):
        if not host:
            return False
        for domain in whitelist or []:
            domain = str(domain).lower().lstrip(".")
            if not domain:
                continue
            if host == domain or host.endswith("." + domain):
                return True
        return False

    def scan_text(self, text, whitelist, *, check_invites=True,
                  attachments=None, extra_text=None):
        verdict = Verdict()
        raw_parts = [text or ""]
        if extra_text:
            raw_parts.extend(extra_text)
        raw = "\n".join(part for part in raw_parts if part)
        if not raw.strip():
            return verdict

        cleaned = INVISIBLE_RE.sub("", raw)
        cleaned = unicodedata.normalize("NFKC", cleaned)
        low = cleaned.lower()

        candidates = []  # (url, kind, reason)

        # 1) markdown links [text](url)
        for match in MARKDOWN_LINK_RE.finditer(cleaned):
            url = match.group(1).strip()
            if url and not url.lower().startswith(("mailto:", "tel:")):
                candidates.append((url, "link", "markdown link"))

        # 2) explicit urls / www
        for match in URL_SCHEME_RE.finditer(low):
            candidates.append((match.group(0), "link", "url"))

        # 3) invites (raw + deobfuscated)
        if check_invites:
            for match in INVITE_REGEX.finditer(low):
                candidates.append((match.group(0), "invite", "discord invite"))

        deob = self.deobfuscate(raw)

        if check_invites:
            for match in INVITE_REGEX.finditer(deob):
                candidates.append((match.group(0), "invite", "obfuscated invite"))

        # 4) bare domains on the deobfuscated text
        for match in DOMAIN_RE.finditer(deob):
            domain = match.group(0)
            if not self.looks_like_domain(domain):
                continue
            candidates.append((domain, "domain", "bare domain"))

        # 5) raw IP addresses
        for match in IP_REGEX.finditer(low):
            candidates.append((match.group(0), "ip", "ip address"))

        # 6) attachments
        for filename in attachments or []:
            lowered = (filename or "").lower()
            if not lowered:
                continue
            ext = lowered.rsplit(".", 1)[-1] if "." in lowered else ""
            if ext in DANGEROUS_EXTENSIONS:
                candidates.append((filename, "file", "dangerous attachment"))
                continue
            if re.search(r"\.[a-z0-9]{1,5}\.(exe|scr|bat|cmd|ps1|vbs|js|jse|wsf|hta|jar|msi|lnk)$", lowered):
                candidates.append((filename, "file", "double-extension attachment"))
                continue
            embedded = re.search(URL_SCHEME_RE, lowered)
            if embedded:
                candidates.append((embedded.group(0), "link", "link in filename"))

        for url, kind, reason in candidates:
            host = self.host_of(url)

            if kind == "invite":
                verdict.add(url, "invite", reason)
                continue

            if kind == "file":
                verdict.add(url, "file", reason)
                continue

            if not host:
                continue

            if self.is_whitelisted(host, whitelist):
                continue

            if kind == "ip":
                verdict.add(url, "ip", reason)
                continue

            if self.is_shortener(host):
                verdict.add(url, "shortener", "url shortener")
                continue

            verdict.add(url, kind, reason)

        return verdict

    def is_shortener(self, host):
        for shortener in SHORTENERS:
            if host == shortener or host.endswith("." + shortener):
                return True
        return False

    def scan_message(self, message, whitelist, *, check_invites=True, check_files=True):
        extra = []
        for embed in message.embeds or []:
            if embed.url:
                extra.append(embed.url)
            if embed.title:
                extra.append(embed.title)
            if embed.description:
                extra.append(embed.description)
            if embed.author and embed.author.url:
                extra.append(embed.author.url)
            if embed.footer and embed.footer.text:
                extra.append(embed.footer.text)
            for fld in embed.fields or []:
                if fld.name:
                    extra.append(fld.name)
                if fld.value:
                    extra.append(fld.value)

        attachments = []
        if check_files:
            for att in message.attachments or []:
                attachments.append(att.filename)
                if att.url:
                    # attachment CDN urls are always discordapp — skip host check
                    pass

        return self.scan_text(
            message.content or "",
            whitelist,
            check_invites=check_invites,
            attachments=attachments,
            extra_text=extra,
        )


# =========================================================
# PERMISSION / HIERARCHY HELPERS
# =========================================================

def is_staff(member):
    if not isinstance(member, discord.Member):
        return False
    perms = member.guild_permissions
    return (
        member.id == member.guild.owner_id
        or perms.administrator
        or perms.manage_messages
        or perms.manage_guild
    )


def is_admin(member):
    return isinstance(member, discord.Member) and (
        member.id == member.guild.owner_id or member.guild_permissions.administrator
    )


def hierarchy_error(guild, author, target):
    """Returns a reason string if `author` may not act on `target`."""
    if author.id == guild.owner_id:
        pass
    elif target.id == guild.owner_id:
        return "You cannot act on the server owner."
    elif getattr(target, "top_role", None) and target.top_role >= author.top_role:
        return "Target has an equal or higher role than you."

    me = guild.me
    if me is None:
        return "I am not a member of this server."
    if target.id == me.id:
        return "You cannot target me."
    if getattr(target, "top_role", None) and target.top_role >= me.top_role:
        return "My role is not above the target's role."
    return None


async def safe_delete(message):
    try:
        await message.delete()
        return True
    except Exception:
        return False


def bot_missing_perm(guild, **perms):
    me = guild.me
    if me is None:
        return ["bot not in guild"]
    missing = [name for name, value in perms.items() if value and not getattr(me.guild_permissions, name, False)]
    return missing


# =========================================================
# KEEPALIVE (Flask)
# =========================================================

flask_app = Flask(__name__)
_bot_ref = None


def set_bot_ref(bot):
    global _bot_ref
    _bot_ref = bot


@flask_app.route("/")
def flask_home():
    return "Bot is alive!"


@flask_app.route("/health")
def flask_health():
    bot = _bot_ref
    if bot is None or bot.user is None:
        return jsonify({"status": "starting", "version": VERSION}), 200
    uptime = utcnow() - bot.started_at if getattr(bot, "started_at", None) else timedelta(0)
    return jsonify({
        "status": "online",
        "version": VERSION,
        "guilds": len(bot.guilds),
        "latency_ms": round(bot.latency * 1000),
        "uptime_seconds": int(uptime.total_seconds()),
        "commands": len(bot.commands),
    }), 200


@flask_app.route("/stats")
def flask_stats():
    bot = _bot_ref
    if bot is None:
        return jsonify({"status": "starting"}), 200
    return jsonify({
        "guilds": len(bot.guilds),
        "links_deleted": bot.store.total_counter("links_deleted"),
        "timeouts": bot.store.total_counter("timeouts"),
        "warns": bot.store.total_counter("warns"),
        "version": VERSION,
    }), 200


def run_flask():
    flask_app.run(
        host="0.0.0.0",
        port=PORT,
        debug=False,
        use_reloader=False,
        threaded=True,
    )


# =========================================================
# BOT
# =========================================================

class GuardBot(commands.Bot):

    def __init__(self):
        intents = discord.Intents.default()
        intents.guilds = True
        intents.members = True
        intents.messages = True
        intents.message_content = True
        intents.moderation = True  # audit log events

        super().__init__(
            command_prefix=commands.when_mentioned_or(PREFIX),
            intents=intents,
            help_command=None,
            case_insensitive=True,
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, users=True, replied_user=True
            ),
        )

        self.version = VERSION
        self.started_at = utcnow()
        self.scanner = LinkScanner()
        self.store = Store(DATA_FILE)

        # anti-spam buckets: (guild_id, user_id) -> deque[monotonic]
        self._spam_buckets = defaultdict(lambda: deque(maxlen=20))
        self._last_spam_punish = {}
        # raid trackers: guild_id -> deque[monotonic]
        self._join_buckets = defaultdict(lambda: deque(maxlen=64))
        self._raid_alerted = {}
        # nuke trackers: (guild_id, user_id) -> deque[monotonic]
        self._audit_buckets = defaultdict(lambda: deque(maxlen=32))
        self._nuke_alerted = {}

    # =====================================================
    # LIFECYCLE
    # =====================================================

    async def setup_hook(self):
        # register the slash-command error handler
        self.tree.on_error = self.on_tree_error

        self.update_status.start()
        self.self_ping.start()
        self.maintenance.start()

        try:
            synced = await self.tree.sync()
            print(f"[SYNC] slash commands synced: {len(synced)}")
        except Exception as exc:
            print("[SYNC] error:", exc)

    async def on_ready(self):
        print("=" * 56)
        print(f"  {self.user}  |  v{self.version}")
        print(f"  ID      : {self.user.id}")
        print(f"  Guilds  : {len(self.guilds)}")
        print(f"  Commands: {len(self.commands)}")
        print("=" * 56)

    async def on_resumed(self):
        print("[GATEWAY] resumed session")

    async def on_disconnect(self):
        print("[GATEWAY] disconnected — will retry")

    # =====================================================
    # BACKGROUND TASKS
    # =====================================================

    @tasks.loop(minutes=10)
    async def update_status(self):
        try:
            await self.change_presence(
                status=discord.Status.online,
                activity=discord.Activity(
                    type=discord.ActivityType.watching,
                    name=f"{len(self.guilds)} servers | {PREFIX}help",
                ),
            )
        except Exception as exc:
            print("[STATUS] error:", exc)

    @update_status.before_loop
    async def _before_status(self):
        await self.wait_until_ready()

    @tasks.loop(minutes=SELF_PING_MINUTES)
    async def self_ping(self):
        if not SELF_PING_URL:
            return
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(SELF_PING_URL) as resp:
                    print(f"[SELF PING] {resp.status}")
        except Exception as exc:
            print("[SELF PING] error:", exc)

    @self_ping.before_loop
    async def _before_ping(self):
        await self.wait_until_ready()

    @tasks.loop(hours=6)
    async def maintenance(self):
        try:
            self.store.prune()

            now = time.monotonic()

            # drop stale spam buckets
            for key, bucket in list(self._spam_buckets.items()):
                if not bucket or now - bucket[-1] > 600:
                    self._spam_buckets.pop(key, None)
            for key, stamp in list(self._last_spam_punish.items()):
                if now - stamp > 3600:
                    self._last_spam_punish.pop(key, None)

            # drop stale raid buckets
            for gid, bucket in list(self._join_buckets.items()):
                if not bucket or now - bucket[-1] > 600:
                    self._join_buckets.pop(gid, None)
            for gid, stamp in list(self._raid_alerted.items()):
                if now - stamp > 3600:
                    self._raid_alerted.pop(gid, None)

            # drop stale audit buckets
            for key, bucket in list(self._audit_buckets.items()):
                if not bucket or now - bucket[-1] > 3600:
                    self._audit_buckets.pop(key, None)
            for key, stamp in list(self._nuke_alerted.items()):
                if now - stamp > 3600:
                    self._nuke_alerted.pop(key, None)

            print("[MAINT] cleanup done")
        except Exception as exc:
            print("[MAINT] error:", exc)

    @maintenance.before_loop
    async def _before_maint(self):
        await self.wait_until_ready()

    # =====================================================
    # LOGGING
    # =====================================================

    async def get_log_channel(self, guild):
        if guild is None:
            return None
        channel_id = self.store.log_channel(guild.id)
        if not channel_id:
            return None
        channel = guild.get_channel(channel_id)
        if channel is not None:
            return channel
        try:
            return await self.fetch_channel(channel_id)
        except Exception:
            return None

    async def send_log(self, guild, title, description, color=None, fields=None):
        channel = await self.get_log_channel(guild)
        if channel is None:
            return
        embed = make_embed(title, description, color if color is not None else COLORS["info"])
        add_fields(embed, fields)
        embed.set_footer(text=f"Guard v{self.version} | {guild.name}")
        try:
            await channel.send(embed=embed)
        except Exception as exc:
            print("[LOG] send error:", exc)

    async def log_action(self, guild, action, detail, ok=True, fields=None):
        await self.send_log(
            guild,
            ("DONE | " if ok else "FAILED | ") + action,
            detail,
            COLORS["ok"] if ok else COLORS["err"],
            fields,
        )

    async def log_security(self, guild, title, detail, fields=None):
        await self.send_log(guild, title, detail, COLORS["security"], fields)

    async def notify_global(self, title, detail):
        if not GLOBAL_LOG_CHANNEL_ID:
            return
        channel = self.get_channel(GLOBAL_LOG_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.fetch_channel(GLOBAL_LOG_CHANNEL_ID)
            except Exception:
                return
        embed = make_embed(title, detail, COLORS["err"])
        embed.set_footer(text=f"Guard v{self.version}")
        try:
            await channel.send(embed=embed)
        except Exception:
            pass

    # =====================================================
    # MODERATION ACTIONS
    # =====================================================

    async def apply_timeout(self, member, delta, reason):
        """Returns (ok, error_text)."""
        if not isinstance(member, discord.Member):
            return False, "Target is not a server member."
        guild = member.guild
        if guild.owner_id == member.id:
            return False, "Cannot timeout the server owner."
        me = guild.me
        if me is None or member.top_role >= me.top_role:
            return False, "My role is not above the target's role."
        if not me.guild_permissions.moderate_members:
            return False, "Missing permission: Timeout Members."

        delta = clamp_timeout(delta or DEFAULT_TIMEOUT)
        try:
            await member.timeout(utcnow() + delta, reason=reason)
            self.store.bump(guild.id, "timeouts")
            return True, None
        except discord.Forbidden:
            return False, "Discord refused the timeout (permissions/hierarchy)."
        except Exception as exc:
            return False, str(exc)

    # =====================================================
    # MESSAGE HANDLING
    # =====================================================

    async def on_message(self, message):
        if message.author.bot:
            return
        if message.guild is None:
            return

        try:
            if await self.inspect_links(message):
                return
            if await self.inspect_automod(message):
                return
        except Exception:
            traceback.print_exc()

        await self.process_commands(message)

    async def on_message_edit(self, before, after):
        if after.author.bot or after.guild is None:
            return
        if (before.content or "") == (after.content or ""):
            return
        try:
            await self.inspect_links(after)
        except Exception:
            traceback.print_exc()

    # ---------- link guard ----------

    async def inspect_links(self, message):
        guild = message.guild
        author = message.author
        cfg = self.store.guild(guild.id)
        automod = cfg["automod"]

        if automod.get("staff_bypass", True) and is_staff(author):
            return False

        whitelist = cfg.get("whitelist", DEFAULT_WHITELIST)
        verdict = self.scanner.scan_message(
            message,
            whitelist,
            check_invites=automod.get("invites", True),
            check_files=True,
        )

        if not verdict.hit:
            return False

        # allowed channel: delete after 5s, no punishment
        if self.store.is_allowed_channel(guild.id, message.channel.id):
            await self._delete_later(message, 5)
            self.store.bump(guild.id, "links_deleted")
            await self.log_action(
                guild,
                "Link Removed (allowed channel)",
                f"{author.mention} posted a link in {message.channel.mention} — deleted after 5s, no punishment.",
                True,
                [
                    ("Member", f"{author} (`{author.id}`)"),
                    ("Channel", message.channel.mention),
                    ("Action", "Deleted only"),
                ],
            )
            return True

        links_on = automod.get("links", True)
        invites_on = automod.get("invites", True)

        if not links_on:
            # only invites can still be enforced
            if not (invites_on and "invite" in verdict.kinds):
                return False

        # delete immediately
        deleted = await safe_delete(message)
        if not deleted:
            await self.log_action(
                guild,
                "Delete Failed",
                f"Could not delete a link from {author.mention} in {message.channel.mention}.",
                False,
                [
                    ("Member", f"{author} (`{author.id}`)"),
                    ("Channel", message.channel.mention),
                ],
            )

        self.store.bump(guild.id, "links_deleted")

        # escalation
        esc = cfg["escalation"]
        level = self.store.add_strike(guild.id, author.id, esc.get("window_minutes", 1440))
        timeouts = esc.get("timeouts") or [10, 60, 360, 1440]
        warn_first = bool(esc.get("warn_first", True))

        punish_minutes = 0
        if warn_first and level == 1:
            punish_minutes = 0
        else:
            index = (level - 2) if warn_first else (level - 1)
            index = max(0, min(index, len(timeouts) - 1))
            punish_minutes = int(timeouts[index])

        reason_bits = ", ".join(verdict.reasons[:4]) or "link detected"
        sample = (message.content or "").replace("\n", " ")[:200] or ", ".join(verdict.urls[:3])

        fields = [
            ("Member", f"{author} (`{author.id}`)"),
            ("Channel", message.channel.mention),
            ("Strike", f"{level} (window {esc.get('window_minutes', 1440)}m)"),
            ("Detected", clip(reason_bits, 200)),
            ("Evidence", clip(sample, 300)),
        ]

        if punish_minutes <= 0:
            await self._warn_message(
                message.channel,
                "Link Warning",
                f"{author.mention}, posting links is not allowed here. "
                f"Repeated links will result in a timeout.",
            )
            await self.log_action(
                guild,
                "Link Deleted / Warning",
                f"{author.mention} posted a link in {message.channel.mention} (strike {level}).",
                True,
                fields,
            )
        else:
            ok, error = await self.apply_timeout(
                author, timedelta(minutes=punish_minutes), f"Link spam ({reason_bits})"
            )
            if ok:
                await self._warn_message(
                    message.channel,
                    "Timed Out",
                    f"{author.mention} was timed out for {format_duration(timedelta(minutes=punish_minutes))} "
                    f"due to repeated links.",
                    color=COLORS["err"],
                )
                fields.append(("Action", f"Timeout {punish_minutes}m"))
                await self.log_action(
                    guild,
                    "Link Deleted / Timeout",
                    f"{author.mention} was timed out in {message.channel.mention} (strike {level}).",
                    True,
                    fields,
                )
            else:
                fields.append(("Action", f"Timeout failed: {error}"))
                await self.log_action(
                    guild,
                    "Link Deleted / Timeout Failed",
                    f"Could not timeout {author.mention} — {error}",
                    False,
                    fields,
                )

        await self._dm_user(
            author,
            sec_embed(
                "Message removed",
                f"Your message in **{guild.name}** was removed for containing a link.\n"
                f"Reason: {clip(reason_bits, 300)}\n"
                f"Repeated offenses lead to longer timeouts.",
            ),
        )
        return True

    async def _delete_later(self, message, delay):
        async def _worker():
            await asyncio.sleep(delay)
            await safe_delete(message)

        asyncio.create_task(_worker())

    async def _warn_message(self, channel, title, description, color=None, delete_after=12):
        try:
            embed = make_embed(title, description, color if color is not None else COLORS["warn"])
            await channel.send(embed=embed, delete_after=delete_after)
        except Exception as exc:
            print("[WARN MSG] error:", exc)

    async def _dm_user(self, user, embed):
        try:
            await user.send(embed=embed)
        except Exception:
            pass

    # ---------- automod ----------

    async def inspect_automod(self, message):
        guild = message.guild
        author = message.author
        cfg = self.store.guild(guild.id)
        automod = cfg["automod"]

        if automod.get("staff_bypass", True) and is_staff(author):
            return False

        content = message.content or ""

        # @everyone / @here
        if automod.get("everyone", True) and message.mention_everyone:
            perms = getattr(author, "guild_permissions", None)
            if not (perms and perms.mention_everyone):
                await safe_delete(message)
                self.store.bump(guild.id, "everyone_blocked")
                await self._warn_message(
                    channel=message.channel,
                    title="Unauthorized Mention",
                    description=f"{author.mention}, you cannot mention everyone here.",
                )
                await self.log_security(
                    guild,
                    "Everyone Mention Blocked",
                    f"{author.mention} tried to mention everyone in {message.channel.mention}.",
                    [("Member", f"{author} (`{author.id}`)"), ("Channel", message.channel.mention)],
                )
                return True

        # mention spam
        if automod.get("mentions", True):
            limit = int(cfg["mentions"].get("limit", 6))
            total_mentions = len(message.mentions) + len(message.role_mentions)
            if total_mentions > limit:
                await safe_delete(message)
                self.store.bump(guild.id, "mentions_blocked")
                ok, error = await self.apply_timeout(
                    author, timedelta(minutes=5), "Mass mentions"
                )
                await self._warn_message(
                    message.channel,
                    "Mass Mentions Blocked",
                    f"{author.mention}, mention spam is not allowed "
                    f"({total_mentions} mentions).",
                    color=COLORS["err"],
                )
                await self.log_security(
                    guild,
                    "Mention Spam Blocked",
                    f"{author.mention} mentioned {total_mentions} targets in {message.channel.mention}."
                    + ("" if ok else f" Timeout failed: {error}"),
                    [
                        ("Member", f"{author} (`{author.id}`)"),
                        ("Channel", message.channel.mention),
                        ("Mentions", str(total_mentions)),
                        ("Action", "5m timeout" if ok else "None"),
                    ],
                )
                return True

        # zalgo / combining marks
        if automod.get("zalgo", True) and content:
            combining = sum(1 for ch in content if unicodedata.combining(ch))
            if combining >= 15:
                await safe_delete(message)
                self.store.bump(guild.id, "zalgo_blocked")
                await self._warn_message(
                    message.channel,
                    "Garbled Text Removed",
                    f"{author.mention}, please avoid zalgo / corrupted text.",
                )
                await self.log_security(
                    guild,
                    "Zalgo Blocked",
                    f"{author.mention} used {combining} combining marks in {message.channel.mention}.",
                    [("Member", f"{author} (`{author.id}`)"), ("Channel", message.channel.mention)],
                )
                return True

        # excessive caps (opt-in per guild)
        if automod.get("caps", False) and content:
            letters = [ch for ch in content if ch.isalpha()]
            if len(letters) >= 12:
                upper = sum(1 for ch in letters if ch.isupper())
                if upper / len(letters) >= 0.7:
                    await safe_delete(message)
                    self.store.bump(guild.id, "caps_blocked")
                    await self._warn_message(
                        message.channel,
                        "Too Many Caps",
                        f"{author.mention}, please avoid excessive caps.",
                    )
                    await self.log_security(
                        guild,
                        "Caps Spam Blocked",
                        f"{author.mention} sent a mostly-uppercase message in {message.channel.mention}.",
                        [("Member", f"{author} (`{author.id}`)"), ("Channel", message.channel.mention)],
                    )
                    return True

        # spam burst
        if automod.get("spam", True):
            spam_cfg = cfg["spam"]
            window = float(spam_cfg.get("seconds", 5))
            limit = int(spam_cfg.get("count", 6))
            key = (guild.id, author.id)
            now = time.monotonic()
            bucket = self._spam_buckets[key]
            bucket.append(now)
            while bucket and now - bucket[0] > window:
                bucket.popleft()

            if len(bucket) >= limit:
                last = self._last_spam_punish.get(key, 0)
                if now - last > 30:
                    self._last_spam_punish[key] = now
                    bucket.clear()

                    minutes = int(spam_cfg.get("timeout_minutes", 5))
                    ok, error = await self.apply_timeout(
                        author, timedelta(minutes=minutes), "Message spam"
                    )
                    self.store.bump(guild.id, "spam_blocked")

                    # clean up the recent burst
                    try:
                        await message.channel.purge(
                            limit=25,
                            check=lambda m: m.author.id == author.id,
                            after=utcnow() - timedelta(seconds=30),
                        )
                    except Exception:
                        await safe_delete(message)

                    await self._warn_message(
                        message.channel,
                        "Spam Detected",
                        f"{author.mention} was timed out for {minutes} minutes due to spam.",
                        color=COLORS["err"],
                    )
                    await self.log_security(
                        guild,
                        "Spam Burst Blocked",
                        f"{author.mention} sent {limit} messages within {window:.0f}s in "
                        f"{message.channel.mention}."
                        + ("" if ok else f" Timeout failed: {error}"),
                        [
                            ("Member", f"{author} (`{author.id}`)"),
                            ("Channel", message.channel.mention),
                            ("Action", f"{minutes}m timeout" if ok else "None"),
                        ],
                    )
                    return True

        return False

    # =====================================================
    # MEMBER JOIN / RAID
    # =====================================================

    async def on_member_join(self, member):
        guild = member.guild
        cfg = self.store.guild(guild.id)
        automod = cfg["automod"]
        raid_cfg = cfg["raid"]

        account_age = utcnow() - member.created_at
        min_days = int(raid_cfg.get("min_account_age_days", 7))

        # young account alert
        if account_age < timedelta(days=min_days):
            await self.log_security(
                guild,
                "New Account Joined",
                f"{member.mention} joined — account is only "
                f"{format_duration(account_age)} old.",
                [
                    ("Member", f"{member} (`{member.id}`)"),
                    ("Created", discord.utils.format_dt(member.created_at, "R")),
                ],
            )

        # raid detection
        if not automod.get("raid", True):
            return

        window = float(raid_cfg.get("seconds", 60))
        limit = int(raid_cfg.get("joins", 8))
        now = time.monotonic()
        bucket = self._join_buckets[guild.id]
        bucket.append(now)
        while bucket and now - bucket[0] > window:
            bucket.popleft()

        if len(bucket) >= limit:
            last = self._raid_alerted.get(guild.id, 0)
            if now - last > 300:
                self._raid_alerted[guild.id] = now
                await self.log_security(
                    guild,
                    "Possible Raid Detected",
                    f"{len(bucket)} members joined within {window:.0f}s. "
                    f"Consider enabling verification level or raid mode.",
                    [("Guild", guild.name), ("Joins", str(len(bucket)))],
                )

    # =====================================================
    # ANTI-NUKE (audit log)
    # =====================================================

    async def on_audit_log_entry_create(self, entry):
        try:
            guild = entry.guild
            if guild is None:
                return

            cfg = self.store.guild(guild.id)
            if not cfg["automod"].get("nuke", True):
                return

            dangerous = {
                discord.AuditLogAction.ban,
                discord.AuditLogAction.kick,
                discord.AuditLogAction.member_prune,
                discord.AuditLogAction.channel_delete,
                discord.AuditLogAction.role_delete,
                discord.AuditLogAction.webhook_create,
                discord.AuditLogAction.emoji_delete,
            }
            if entry.action not in dangerous:
                return

            actor = entry.user
            if actor is None or actor.bot:
                return

            nuke_cfg = cfg["nuke"]
            window = float(nuke_cfg.get("seconds", 10))
            limit = int(nuke_cfg.get("actions", 5))

            key = (guild.id, actor.id)
            now = time.monotonic()
            bucket = self._audit_buckets[key]
            bucket.append(now)
            while bucket and now - bucket[0] > window:
                bucket.popleft()

            if len(bucket) >= limit:
                last = self._nuke_alerted.get(key, 0)
                if now - last > 300:
                    self._nuke_alerted[key] = now
                    await self.log_security(
                        guild,
                        "Possible Nuke Attempt",
                        f"{actor.mention} performed {len(bucket)} destructive actions "
                        f"within {window:.0f}s.",
                        [
                            ("Actor", f"{actor} (`{actor.id}`)"),
                            ("Actions", str(len(bucket))),
                            ("Last Action", str(entry.action.name)),
                        ],
                    )
                    await self.notify_global(
                        "Nuke Alert",
                        f"{guild.name} (`{guild.id}`) — {actor} (`{actor.id}`) "
                        f"performed {len(bucket)} destructive actions.",
                    )
        except Exception as exc:
            print("[AUDIT] error:", exc)

    # =====================================================
    # ERROR HANDLERS
    # =====================================================

    async def on_command_error(self, ctx, error):
        if isinstance(error, commands.CommandNotFound):
            return
        if isinstance(error, commands.CommandInvokeError):
            error = error.original

        await self._handle_error(ctx, error, ctx.guild, ctx.author, ctx.command, ctx.channel)

    async def _handle_error(self, ctx, error, guild, author, command, channel):
        command_name = command.qualified_name if command else "unknown"

        if isinstance(error, commands.MissingPermissions):
            return await self._reply_error(
                ctx, "Missing Permissions", "You do not have permission to use this command."
            )
        if isinstance(error, commands.BotMissingPermissions):
            missing = ", ".join(error.missing_permissions)
            return await self._reply_error(
                ctx, "Bot Missing Permissions", f"I need: `{missing}`"
            )
        if isinstance(error, commands.MemberNotFound):
            return await self._reply_error(
                ctx, "Member Not Found", "Mention the member correctly."
            )
        if isinstance(error, commands.MissingRequiredArgument):
            usage = f"{PREFIX}{command_name} {command.signature}" if command else ""
            return await self._reply_error(
                ctx, "Missing Argument", f"Usage: `{clip(usage, 400)}`"
            )
        if isinstance(error, commands.BadArgument):
            return await self._reply_error(
                ctx, "Invalid Value", "Check the mention or the channel."
            )
        if isinstance(error, commands.CommandOnCooldown):
            return await self._reply_error(
                ctx, "Cooldown", f"Wait {error.retry_after:.1f} seconds."
            )
        if isinstance(error, commands.NoPrivateMessage):
            return await self._reply_error(
                ctx, "Server Only", "This command only works inside a server."
            )
        if isinstance(error, commands.CheckFailure):
            return await self._reply_error(
                ctx, "Not Allowed", "You cannot use this command here."
            )
        if isinstance(error, discord.Forbidden):
            return await self._reply_error(
                ctx, "Permission Error", "Discord refused the action (role or permission issue)."
            )

        print("[COMMAND ERROR]", command_name, type(error).__name__, error)
        traceback.print_exception(type(error), error, error.__traceback__)

        if guild:
            await self.log_action(
                guild,
                "Command Failed",
                f"{getattr(author, 'mention', author)} used `{PREFIX}{command_name}` — "
                f"`{type(error).__name__}`: {clip(str(error), 200)}",
                False,
                [("Command", f"`{PREFIX}{command_name}`")],
            )

    async def _reply_error(self, ctx, title, description):
        embed = err_embed(title, description)
        try:
            if ctx.interaction is not None:
                if ctx.interaction.response.is_done():
                    await ctx.interaction.followup.send(embed=embed, ephemeral=True)
                else:
                    await ctx.interaction.response.send_message(embed=embed, ephemeral=True)
            else:
                await ctx.send(embed=embed, delete_after=8)
        except Exception:
            pass
        try:
            if ctx.interaction is None and ctx.message:
                await ctx.message.delete()
        except Exception:
            pass

    async def on_tree_error(self, interaction, error):
        if isinstance(error, commands.CommandInvokeError):
            error = error.original

        command_name = interaction.command.qualified_name if interaction.command else "unknown"

        if isinstance(error, commands.MissingPermissions):
            message, color = "You do not have permission.", COLORS["err"]
        elif isinstance(error, commands.BotMissingPermissions):
            message, color = f"I need: `{', '.join(error.missing_permissions)}`", COLORS["err"]
        elif isinstance(error, commands.MemberNotFound):
            message, color = "Member not found.", COLORS["warn"]
        elif isinstance(error, commands.BadArgument):
            message, color = "Invalid value — check the mention or channel.", COLORS["warn"]
        elif isinstance(error, commands.CommandOnCooldown):
            message, color = f"Wait {error.retry_after:.1f} seconds.", COLORS["warn"]
        elif isinstance(error, commands.CheckFailure):
            message, color = "You cannot use this command here.", COLORS["err"]
        elif isinstance(error, discord.Forbidden):
            message, color = "Discord refused the action.", COLORS["err"]
        else:
            print("[SLASH ERROR]", command_name, type(error).__name__, error)
            message, color = "Something went wrong.", COLORS["err"]

        if interaction.guild:
            await self.log_action(
                interaction.guild,
                "Slash Command Failed",
                f"{interaction.user.mention} used `/{command_name}` — "
                f"`{type(error).__name__}`: {clip(str(error), 200)}",
                False,
                [("Command", f"`/{command_name}`")],
            )

        embed = make_embed("Error", message, color)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except Exception:
            pass


# =========================================================
# BOT INSTANCE
# =========================================================

bot = GuardBot()


# =========================================================
# PERMISSION DECORATORS / HELPERS
# =========================================================

def can_use_mute(ctx):
    if ctx.guild is None:
        return False
    author = ctx.author
    if author.id == ctx.guild.owner_id:
        return True
    if author.guild_permissions.administrator:
        return True
    return bot.store.is_mute_user(ctx.guild.id, author.id)


async def require_mute_permission(ctx):
    if can_use_mute(ctx):
        return True
    try:
        await ctx.message.delete()
    except Exception:
        pass
    await ctx.send(
        embed=err_embed("Permission Denied", "You do not have permission to use mute commands."),
        delete_after=6,
    )
    return False


async def require_owner(ctx):
    if ctx.guild and ctx.author.id == ctx.guild.owner_id:
        return True
    try:
        await ctx.message.delete()
    except Exception:
        pass
    await ctx.send(
        embed=err_embed("Owner Only", "Only the server owner can use this command."),
        delete_after=6,
    )
    return False


# =========================================================
# SECURITY COMMANDS
# =========================================================

@bot.hybrid_command(
    name="allowchannel",
    description="Allow links in a channel (auto-deleted after 5s, no punishment)",
    help="Allow links in a channel (auto-deleted after 5s, no punishment).",
    extras={"category": "Security"},
)
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def allowchannel_command(ctx, channel: discord.TextChannel = None):
    channel = channel or ctx.channel
    added = bot.store.allow_channel(ctx.guild.id, channel.id)
    embed = ok_embed(
        "Channel Allowed",
        f"{channel.mention} now allows links — messages are deleted after 5s with no punishment."
        if added else f"{channel.mention} was already allowed.",
    )
    await ctx.send(embed=embed)
    await bot.send_log(
        ctx.guild,
        "Channel Allowed for Links",
        f"{ctx.author.mention} allowed links in {channel.mention}.",
        COLORS["ok"],
        [("By", f"{ctx.author} (`{ctx.author.id}`)"), ("Channel", channel.mention)],
    )


@bot.hybrid_command(
    name="denychannel",
    description="Re-enforce the link filter in a channel (undo allowchannel)",
    help="Re-enforce the link filter in a channel.",
    extras={"category": "Security"},
)
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def denychannel_command(ctx, channel: discord.TextChannel = None):
    channel = channel or ctx.channel
    changed = bot.store.deny_channel(ctx.guild.id, channel.id)
    embed = ok_embed(
        "Channel Locked",
        f"{channel.mention} now enforces the link filter."
        if changed else f"{channel.mention} was already enforcing it.",
    )
    await ctx.send(embed=embed)
    await bot.send_log(
        ctx.guild,
        "Channel Link Filter Enforced",
        f"{ctx.author.mention} enforced the link filter in {channel.mention}.",
        COLORS["info"],
        [("By", f"{ctx.author} (`{ctx.author.id}`)"), ("Channel", channel.mention)],
    )


@bot.hybrid_command(
    name="linkchannels",
    description="List channels where links are allowed",
    help="List channels where links are allowed.",
    extras={"category": "Security"},
)
@commands.guild_only()
async def linkchannels_command(ctx):
    allowed = bot.store.allowed_channels(ctx.guild.id)
    denied = bot.store.guild(ctx.guild.id)["denied_channels"]

    def render(ids):
        if not ids:
            return "None"
        lines = []
        for cid in ids[:30]:
            ch = ctx.guild.get_channel(cid)
            lines.append(ch.mention if ch else f"`{cid}` (deleted)")
        return "\n".join(lines)

    embed = info_embed("Link Channels", footer=f"Guild: {ctx.guild.name}")
    add_fields(embed, [
        ("Allowed (delete only)", render(allowed), False),
        ("Forced filter", render(denied), False),
    ])
    if DEFAULT_ALLOWED_CHANNEL_ID:
        embed.add_field(
            name="Global allowed channel",
            value=f"<#{DEFAULT_ALLOWED_CHANNEL_ID}>",
            inline=False,
        )
    await ctx.send(embed=embed)


@bot.hybrid_command(
    name="whitelist",
    description="Manage whitelisted domains (add / remove / list)",
    help="Usage: whitelist add <domain> | remove <domain> | list",
    extras={"category": "Security"},
)
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def whitelist_command(ctx, action: str = "list", domain: str = None):
    action = (action or "list").lower()

    if action == "list":
        domains = bot.store.whitelist(ctx.guild.id)
        body = "\n".join(f"`{d}`" for d in domains) or "None"
        return await ctx.send(embed=info_embed("Link Whitelist", body))

    if action not in ("add", "remove", "del", "delete"):
        return await ctx.send(embed=err_embed("Invalid Action", "Use: add | remove | list"))

    if not domain:
        return await ctx.send(embed=err_embed("Missing Domain", "Example: `!whitelist add spotify.com`"))

    domain = domain.lower().strip().lstrip(".")
    if not re.fullmatch(r"[a-z0-9.\-]{2,253}", domain):
        return await ctx.send(embed=err_embed("Invalid Domain", "Use a plain domain like `example.com`."))

    if action == "add":
        added = bot.store.add_whitelist(ctx.guild.id, domain)
        embed = ok_embed("Domain Whitelisted" if added else "Already Whitelisted", f"`{domain}`")
    else:
        removed = bot.store.remove_whitelist(ctx.guild.id, domain)
        embed = ok_embed("Domain Removed" if removed else "Not In Whitelist", f"`{domain}`")

    await ctx.send(embed=embed)
    await bot.send_log(
        ctx.guild,
        "Whitelist Updated",
        f"{ctx.author.mention} used `whitelist {action}` on `{domain}`.",
        COLORS["info"],
        [("By", f"{ctx.author} (`{ctx.author.id}`)")],
    )


@bot.hybrid_command(
    name="automod",
    description="View or toggle automod features",
    help="Usage: automod [feature on|off] — features: "
         "links invites spam mentions everyone caps zalgo raid nuke staff_bypass",
    extras={"category": "Security"},
)
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def automod_command(ctx, feature: str = None, state: str = None):
    if feature is None:
        cfg = bot.store.automod(ctx.guild.id)
        lines = [f"`{name}`: {'ON' if value else 'OFF'}" for name, value in cfg.items()]
        embed = info_embed("AutoMod Settings", "\n".join(lines), footer=f"Guild: {ctx.guild.name}")
        return await ctx.send(embed=embed)

    feature = feature.lower()
    if feature not in DEFAULT_GUILD["automod"]:
        valid = ", ".join(f"`{k}`" for k in DEFAULT_GUILD["automod"])
        return await ctx.send(embed=err_embed("Unknown Feature", f"Valid: {valid}"))

    if state is None or state.lower() not in ("on", "off", "enable", "disable", "true", "false"):
        current = bot.store.automod(ctx.guild.id).get(feature)
        return await ctx.send(
            embed=err_embed(
                "Missing State",
                f"`{feature}` is currently {'ON' if current else 'OFF'}. Use `on` or `off`.",
            )
        )

    enabled = state.lower() in ("on", "enable", "true")
    bot.store.set_automod(ctx.guild.id, feature, enabled)
    await ctx.send(embed=ok_embed("AutoMod Updated", f"`{feature}` is now **{'ON' if enabled else 'OFF'}**."))
    await bot.send_log(
        ctx.guild,
        "AutoMod Toggled",
        f"{ctx.author.mention} set `{feature}` to {'ON' if enabled else 'OFF'}.",
        COLORS["info"],
        [("By", f"{ctx.author} (`{ctx.author.id}`)")],
    )


@bot.hybrid_command(
    name="linktest",
    description="Dry-run the link scanner on some text",
    help="Test what the scanner would detect without punishing anyone.",
    extras={"category": "Security"},
)
@commands.guild_only()
async def linktest_command(ctx, *, text: str):
    whitelist = bot.store.whitelist(ctx.guild.id)
    verdict = bot.scanner.scan_text(text, whitelist, check_invites=True)
    if not verdict.hit:
        return await ctx.send(embed=ok_embed("Scanner Result", "No violation detected."))

    embed = warn_embed("Scanner Result", "This text would be flagged.")
    add_fields(embed, [
        ("Kinds", ", ".join(sorted(verdict.kinds)), False),
        ("Reasons", ", ".join(verdict.reasons) or "—", False),
        ("Matches", "\n".join(f"`{u}`" for u in verdict.urls[:10]) or "—", False),
    ])
    await ctx.send(embed=embed)


# =========================================================
# WARNINGS
# =========================================================

@bot.hybrid_command(
    name="warn",
    description="Warn a member",
    help="Warn a member and log it. Requires Manage Messages.",
    extras={"category": "Warnings"},
)
@commands.guild_only()
@commands.has_permissions(manage_messages=True)
async def warn_command(ctx, member: discord.Member, *, reason="No reason provided"):
    if member.bot:
        return await ctx.send(embed=err_embed("Invalid Target", "You cannot warn a bot."))
    if member.id == ctx.author.id:
        return await ctx.send(embed=err_embed("Invalid Target", "You cannot warn yourself."))

    reason = (reason or "No reason provided").strip()
    count = bot.store.add_warn(ctx.guild.id, member.id, reason, ctx.author.id)
    bot.store.bump(ctx.guild.id, "warns")

    embed = warn_embed(
        "Warning Issued",
        f"{member.mention} was warned by {ctx.author.mention}.",
    )
    add_fields(embed, [
        ("Reason", reason, False),
        ("Total Warnings", str(count), True),
        ("Member", f"{member} (`{member.id}`)", True),
    ])
    await ctx.send(embed=embed)

    await bot.send_log(
        ctx.guild,
        "Member Warned",
        f"{member.mention} was warned by {ctx.author.mention}.",
        COLORS["warn"],
        [
            ("Member", f"{member} (`{member.id}`)"),
            ("By", f"{ctx.author} (`{ctx.author.id}`)"),
            ("Reason", reason),
            ("Total", str(count)),
        ],
    )

    await bot._dm_user(
        member,
        warn_embed(
            f"You were warned in {ctx.guild.name}",
            f"Reason: {reason}\nTotal warnings: {count}",
        ),
    )


@bot.hybrid_command(
    name="warns",
    description="Show a member's warning history",
    help="Show a member's warnings with reasons and timestamps.",
    extras={"category": "Warnings"},
)
@commands.guild_only()
async def warns_command(ctx, member: discord.Member = None):
    member = member or ctx.author
    count = bot.store.warn_count(ctx.guild.id, member.id)
    history = bot.store.warn_history(ctx.guild.id, member.id)

    embed = info_embed(
        "Warning History",
        f"{member.mention} has **{count}** warning(s) in this server.",
    )

    if history:
        lines = []
        for index, item in enumerate(history[-10:], start=1):
            when = item.get("at", "")
            parsed = _parse_iso(when)
            stamp = discord.utils.format_dt(parsed, "R") if parsed else "unknown"
            lines.append(
                f"**{index}.** {stamp} — {clip(item.get('reason', '—'), 120)} "
                f"(<@{item.get('moderator', '0')}>)"
            )
        embed.add_field(name="Recent warnings", value=clip("\n".join(lines), 1024), inline=False)

    await ctx.send(embed=embed)


@bot.hybrid_command(
    name="delwarn",
    description="Remove a single warning by index",
    help="Remove one warning from a member's history. Requires Manage Messages.",
    extras={"category": "Warnings"},
)
@commands.guild_only()
@commands.has_permissions(manage_messages=True)
async def delwarn_command(ctx, member: discord.Member, index: int):
    removed = bot.store.delete_warn(ctx.guild.id, member.id, index - 1)
    if removed is None:
        return await ctx.send(
            embed=err_embed("Not Found", f"No warning with index `{index}` for {member.mention}.")
        )
    count = bot.store.warn_count(ctx.guild.id, member.id)
    await ctx.send(
        embed=ok_embed(
            "Warning Removed",
            f"Removed warning `{index}` from {member.mention}. Remaining: **{count}**.",
        )
    )
    await bot.log_action(
        ctx.guild,
        "Warning Removed",
        f"{ctx.author.mention} removed warning `{index}` from {member.mention}.",
        True,
        [
            ("Member", f"{member} (`{member.id}`)"),
            ("By", f"{ctx.author} (`{ctx.author.id}`)"),
            ("Removed", clip(removed.get("reason", "—"), 200)),
        ],
    )


@bot.hybrid_command(
    name="clearwarns",
    description="Clear all warnings for a member",
    help="Clear every warning for a member. Requires Manage Messages.",
    extras={"category": "Warnings"},
)
@commands.guild_only()
@commands.has_permissions(manage_messages=True)
async def clearwarns_command(ctx, member: discord.Member):
    removed = bot.store.clear_warns(ctx.guild.id, member.id)
    await ctx.send(
        embed=ok_embed(
            "Warnings Cleared",
            f"Cleared **{removed}** warning(s) for {member.mention}."
            if removed else f"{member.mention} had no warnings.",
        )
    )
    if removed:
        await bot.log_action(
            ctx.guild,
            "Warnings Cleared",
            f"{ctx.author.mention} cleared {removed} warning(s) for {member.mention}.",
            True,
            [
                ("Member", f"{member} (`{member.id}`)"),
                ("By", f"{ctx.author} (`{ctx.author.id}`)"),
                ("Total", str(removed)),
            ],
        )


# =========================================================
# MUTE / TIMEOUT
# =========================================================

async def _apply_mute(ctx, member, duration, reason):
    if not await require_mute_permission(ctx):
        return

    if member.id == ctx.author.id:
        return await ctx.send(embed=err_embed("Invalid Action", "You cannot mute yourself."), delete_after=6)

    if member.id == bot.user.id:
        return await ctx.send(embed=err_embed("Invalid Target", "You cannot mute me."), delete_after=6)

    if member.id == ctx.guild.owner_id and ctx.author.id != ctx.guild.owner_id:
        return await ctx.send(embed=err_embed("Invalid Target", "You cannot mute the server owner."), delete_after=6)

    if member.top_role >= ctx.guild.me.top_role:
        return await ctx.send(
            embed=err_embed("Bot Role Error", "My role is not above the target's role."),
            delete_after=6,
        )

    author = ctx.author
    if author.id != ctx.guild.owner_id and member.top_role >= author.top_role:
        return await ctx.send(
            embed=err_embed("Role Error", "You cannot mute someone with an equal or higher role."),
            delete_after=6,
        )

    delta = parse_duration(duration)
    if delta is None:
        return await ctx.send(
            embed=err_embed("Invalid Duration", "Examples: `10m`, `1h`, `2d`, `30s`, `1h30m`."),
            delete_after=6,
        )

    reason = (reason or "No reason provided").strip()
    ok, error = await bot.apply_timeout(member, delta, f"{reason} (by {author})")

    if ctx.interaction is None and ctx.message is not None:
        await safe_delete(ctx.message)

    if not ok:
        await ctx.send(embed=err_embed("Timeout Failed", error), delete_after=6)
        await bot.log_action(
            ctx.guild,
            "Timeout Failed",
            f"{author.mention} could not timeout {member.mention} — `{error}`",
            False,
            [
                ("Target", f"{member} (`{member.id}`)"),
                ("By", f"{author} (`{author.id}`)"),
                ("Duration", f"`{duration}`"),
            ],
        )
        return

    actual = clamp_timeout(delta)
    embed = warn_embed(
        "Member Timed Out",
        f"{member.mention} was timed out by {author.mention}.",
    )
    add_fields(embed, [
        ("Duration", format_duration(actual), True),
        ("Member", f"{member} (`{member.id}`)", True),
        ("Reason", reason, False),
    ])
    await ctx.send(embed=embed)

    await bot.send_log(
        ctx.guild,
        "Member Timed Out",
        f"{member.mention} was muted for `{format_duration(actual)}` by {author.mention}.",
        COLORS["warn"],
        [
            ("Member", f"{member} (`{member.id}`)"),
            ("By", f"{author} (`{author.id}`)"),
            ("Duration", format_duration(actual)),
            ("Reason", reason),
        ],
    )
    await bot._dm_user(
        member,
        warn_embed(
            f"You were timed out in {ctx.guild.name}",
            f"Duration: {format_duration(actual)}\nReason: {reason}",
        ),
    )


@bot.hybrid_command(
    name="mute",
    description="Timeout a member: mute @user 1h [reason]",
    help="Timeout a member. Requires Admin or mute permission.",
    extras={"category": "Moderation"},
)
@commands.guild_only()
async def mute_command(ctx, member: discord.Member, duration: str = "1h", *, reason="No reason provided"):
    await _apply_mute(ctx, member, duration, reason)


@bot.hybrid_command(
    name="timeout",
    description="Alias for mute",
    help="Alias for `mute`.",
    extras={"category": "Moderation"},
)
@commands.guild_only()
async def timeout_command(ctx, member: discord.Member, duration: str = "1h", *, reason="No reason provided"):
    await _apply_mute(ctx, member, duration, reason)


@bot.hybrid_command(
    name="unmute",
    description="Remove a timeout from a member",
    help="Remove a member's timeout. Requires Admin or mute permission.",
    extras={"category": "Moderation"},
)
@commands.guild_only()
async def unmute_command(ctx, member: discord.Member):
    if not await require_mute_permission(ctx):
        return

    author = ctx.author
    if author.id != ctx.guild.owner_id and member.top_role >= author.top_role:
        return await ctx.send(
            embed=err_embed("Role Error", "You cannot unmute someone with an equal or higher role."),
            delete_after=6,
        )
    if member.top_role >= ctx.guild.me.top_role:
        return await ctx.send(
            embed=err_embed("Bot Role Error", "My role is not above the target's role."),
            delete_after=6,
        )

    try:
        await member.timeout(None, reason=f"Unmuted by {author}")
    except discord.Forbidden:
        await ctx.send(
            embed=err_embed("Permission Error", "Discord refused the action (role or permission issue)."),
            delete_after=6,
        )
        await bot.log_action(
            ctx.guild,
            "Unmute Failed",
            f"Could not unmute {member.mention} — Discord refused.",
            False,
            [("Target", f"{member} (`{member.id}`)")],
        )
        return
    except Exception as exc:
        await ctx.send(embed=err_embed("Unmute Failed", clip(str(exc), 400)), delete_after=6)
        return

    await ctx.send(
        embed=ok_embed("Member Unmuted", f"{member.mention} has been unmuted.")
    )
    await bot.send_log(
        ctx.guild,
        "Member Unmuted",
        f"{member.mention} was unmuted by {author.mention}.",
        COLORS["ok"],
        [
            ("Member", f"{member} (`{member.id}`)"),
            ("By", f"{author} (`{author.id}`)"),
        ],
    )


# =========================================================
# STAFF MUTE PERMISSIONS
# =========================================================

@bot.hybrid_command(
    name="addmute",
    description="Let a member use mute commands (server owner only)",
    help="Grant mute permission in this server. Server owner only.",
    extras={"category": "Staff"},
)
@commands.guild_only()
async def addmute_command(ctx, member: discord.Member):
    if not await require_owner(ctx):
        return

    if ctx.interaction is None and ctx.message is not None:
        await safe_delete(ctx.message)

    if member.bot:
        return await ctx.send(embed=err_embed("Invalid Target", "You cannot grant this to a bot."), delete_after=6)

    added = bot.store.add_mute_user(ctx.guild.id, member.id)
    if not added:
        return await ctx.send(
            embed=warn_embed("Already Added", f"{member.mention} already has mute permissions."),
            delete_after=6,
        )

    await ctx.send(
        embed=ok_embed("Permission Added", f"{member.mention} can now use mute commands."),
        delete_after=8,
    )
    await bot.log_action(
        ctx.guild,
        "Mute Permission Added",
        f"{member.mention} can now use mute commands.",
        True,
        [
            ("By", f"{ctx.author} (`{ctx.author.id}`)"),
            ("Target", f"{member} (`{member.id}`)"),
        ],
    )


@bot.hybrid_command(
    name="removemute",
    description="Revoke mute permissions from a member (server owner only)",
    help="Revoke mute permission in this server. Server owner only.",
    extras={"category": "Staff"},
)
@commands.guild_only()
async def removemute_command(ctx, member: discord.Member):
    if not await require_owner(ctx):
        return

    if ctx.interaction is None and ctx.message is not None:
        await safe_delete(ctx.message)

    removed = bot.store.remove_mute_user(ctx.guild.id, member.id)
    if not removed:
        return await ctx.send(
            embed=err_embed("Not Found", f"{member.mention} does not have mute permissions."),
            delete_after=6,
        )

    await ctx.send(
        embed=ok_embed("Permission Removed", f"{member.mention} can no longer use mute commands."),
        delete_after=8,
    )
    await bot.log_action(
        ctx.guild,
        "Mute Permission Removed",
        f"{member.mention} can no longer use mute commands.",
        True,
        [
            ("By", f"{ctx.author} (`{ctx.author.id}`)"),
            ("Target", f"{member} (`{member.id}`)"),
        ],
    )


@bot.hybrid_command(
    name="mutelist",
    description="List members who can use mute commands",
    help="List members with mute permission in this server.",
    extras={"category": "Staff"},
)
@commands.guild_only()
async def mutelist_command(ctx):
    users = bot.store.mute_users(ctx.guild.id)
    if not users:
        return await ctx.send(embed=info_embed("Mute Staff", "No extra mute staff configured."))
    lines = []
    for uid in users[:40]:
        member = ctx.guild.get_member(uid)
        lines.append(f"<@{uid}>" if member else f"`{uid}` (left server)")
    await ctx.send(embed=info_embed("Mute Staff", "\n".join(lines)))


# =========================================================
# KICK / BAN / SOFTBAN / UNBAN
# =========================================================

@bot.hybrid_command(
    name="kick",
    description="Kick a member",
    help="Kick a member. Requires Kick Members.",
    extras={"category": "Moderation"},
)
@commands.guild_only()
@commands.has_permissions(kick_members=True)
async def kick_command(ctx, member: discord.Member, *, reason="No reason provided"):
    reason = (reason or "No reason provided").strip()
    error = hierarchy_error(ctx.guild, ctx.author, member)
    if error:
        return await ctx.send(embed=err_embed("Cannot Kick", error), delete_after=6)

    try:
        await member.kick(reason=f"{reason} (by {ctx.author})")
    except discord.Forbidden:
        return await ctx.send(embed=err_embed("Permission Error", "Discord refused the kick."), delete_after=6)
    except Exception as exc:
        return await ctx.send(embed=err_embed("Kick Failed", clip(str(exc), 400)), delete_after=6)

    bot.store.bump(ctx.guild.id, "kicks")
    await ctx.send(embed=ok_embed("Member Kicked", f"{member.mention} was kicked."))
    await bot.log_action(
        ctx.guild,
        "Member Kicked",
        f"{member.mention} was kicked by {ctx.author.mention}.",
        True,
        [
            ("Member", f"{member} (`{member.id}`)"),
            ("By", f"{ctx.author} (`{ctx.author.id}`)"),
            ("Reason", reason),
        ],
    )


@bot.hybrid_command(
    name="ban",
    description="Ban a member",
    help="Ban a member. Requires Ban Members.",
    extras={"category": "Moderation"},
)
@commands.guild_only()
@commands.has_permissions(ban_members=True)
async def ban_command(ctx, member: discord.User, *, reason="No reason provided"):
    reason = (reason or "No reason provided").strip()
    target = ctx.guild.get_member(member.id) or member

    if isinstance(target, discord.Member):
        error = hierarchy_error(ctx.guild, ctx.author, target)
        if error:
            return await ctx.send(embed=err_embed("Cannot Ban", error), delete_after=6)

    try:
        await ctx.guild.ban(target, reason=f"{reason} (by {ctx.author})", delete_message_seconds=0)
    except discord.Forbidden:
        return await ctx.send(embed=err_embed("Permission Error", "Discord refused the ban."), delete_after=6)
    except Exception as exc:
        return await ctx.send(embed=err_embed("Ban Failed", clip(str(exc), 400)), delete_after=6)

    bot.store.bump(ctx.guild.id, "bans")
    await ctx.send(embed=ok_embed("Member Banned", f"{member.mention} was banned."))
    await bot.log_action(
        ctx.guild,
        "Member Banned",
        f"{member.mention} was banned by {ctx.author.mention}.",
        True,
        [
            ("Member", f"{member} (`{member.id}`)"),
            ("By", f"{ctx.author} (`{ctx.author.id}`)"),
            ("Reason", reason),
        ],
    )


@bot.hybrid_command(
    name="softban",
    description="Ban then immediately unban a member (deletes recent messages)",
    help="Softban: ban + unban, wiping the last 7 days of messages.",
    extras={"category": "Moderation"},
)
@commands.guild_only()
@commands.has_permissions(ban_members=True)
async def softban_command(ctx, member: discord.Member, *, reason="No reason provided"):
    reason = (reason or "No reason provided").strip()
    error = hierarchy_error(ctx.guild, ctx.author, member)
    if error:
        return await ctx.send(embed=err_embed("Cannot Softban", error), delete_after=6)

    try:
        await ctx.guild.ban(member, reason=f"Softban: {reason} (by {ctx.author})", delete_message_seconds=604800)
        await ctx.guild.unban(member, reason="Softban release")
    except discord.Forbidden:
        return await ctx.send(embed=err_embed("Permission Error", "Discord refused the softban."), delete_after=6)
    except Exception as exc:
        return await ctx.send(embed=err_embed("Softban Failed", clip(str(exc), 400)), delete_after=6)

    bot.store.bump(ctx.guild.id, "bans")
    await ctx.send(embed=ok_embed("Member Softbanned", f"{member.mention} was softbanned."))
    await bot.log_action(
        ctx.guild,
        "Member Softbanned",
        f"{member.mention} was softbanned by {ctx.author.mention}.",
        True,
        [
            ("Member", f"{member} (`{member.id}`)"),
            ("By", f"{ctx.author} (`{ctx.author.id}`)"),
            ("Reason", reason),
        ],
    )


@bot.hybrid_command(
    name="unban",
    description="Unban a user by ID",
    help="Unban a user by their ID. Requires Ban Members.",
    extras={"category": "Moderation"},
)
@commands.guild_only()
@commands.has_permissions(ban_members=True)
async def unban_command(ctx, user_id: str, *, reason="No reason provided"):
    cleaned = re.sub(r"[^0-9]", "", user_id or "")
    if not cleaned:
        return await ctx.send(embed=err_embed("Invalid ID", "Provide a numeric user ID."), delete_after=6)

    user = discord.Object(id=int(cleaned))
    try:
        await ctx.guild.unban(user, reason=f"{reason} (by {ctx.author})")
    except discord.NotFound:
        return await ctx.send(embed=err_embed("Not Banned", "That user is not banned here."), delete_after=6)
    except discord.Forbidden:
        return await ctx.send(embed=err_embed("Permission Error", "Discord refused the unban."), delete_after=6)
    except Exception as exc:
        return await ctx.send(embed=err_embed("Unban Failed", clip(str(exc), 400)), delete_after=6)

    await ctx.send(embed=ok_embed("User Unbanned", f"<@{cleaned}> was unbanned."))
    await bot.log_action(
        ctx.guild,
        "User Unbanned",
        f"<@{cleaned}> was unbanned by {ctx.author.mention}.",
        True,
        [
            ("User ID", cleaned),
            ("By", f"{ctx.author} (`{ctx.author.id}`)"),
            ("Reason", reason),
        ],
    )


# =========================================================
# CHANNEL MODERATION
# =========================================================

async def _do_clear(ctx, amount, member):
    amount = max(1, min(int(amount), MAX_PURGE))

    def check(msg):
        if msg.pinned:
            return False
        if member is not None and msg.author.id != member.id:
            return False
        return True

    try:
        deleted = await ctx.channel.purge(limit=amount + 1, check=check, bulk=True)
    except discord.Forbidden:
        return await ctx.send(
            embed=err_embed("Purge Failed", "I need the **Manage Messages** permission."),
            delete_after=6,
        )
    except Exception as exc:
        print("[PURGE] error:", exc)
        return await ctx.send(
            embed=err_embed("Purge Failed", clip(str(exc), 400)),
            delete_after=6,
        )

    real = len(deleted)
    bot.store.bump(ctx.guild.id, "clears")
    embed = ok_embed(
        "Messages Cleared",
        f"Deleted **{real}** message(s)"
        + (f" by {member.mention}" if member else "")
        + ".",
    )
    message = await ctx.send(embed=embed)
    await bot.send_log(
        ctx.guild,
        "Messages Cleared",
        f"{ctx.author.mention} deleted **{real}** message(s) in {ctx.channel.mention}.",
        COLORS["ok"],
        [
            ("By", f"{ctx.author} (`{ctx.author.id}`)"),
            ("Channel", ctx.channel.mention),
            ("Total", str(real)),
            ("Filter", f"{member}" if member else "all"),
        ],
    )
    try:
        await asyncio.sleep(4)
        await message.delete()
    except Exception:
        pass


@bot.command(
    name="clear",
    help="Delete messages: clear 50 [@member] — Manage Messages",
    extras={"category": "Moderation"},
)
@commands.guild_only()
@commands.has_permissions(manage_messages=True)
async def clear_command(ctx, amount: int = 10, member: discord.Member = None):
    await _do_clear(ctx, amount, member)


@bot.command(
    name="purge",
    help="Alias for clear: purge 50 [@member]",
    extras={"category": "Moderation"},
)
@commands.guild_only()
@commands.has_permissions(manage_messages=True)
async def purge_command(ctx, amount: int = 10, member: discord.Member = None):
    await _do_clear(ctx, amount, member)


@bot.hybrid_command(
    name="slowmode",
    description="Set channel slowmode (e.g. 5s, 1m, off)",
    help="Set channel slowmode. Use `0` or `off` to disable. Requires Manage Channels.",
    extras={"category": "Moderation"},
)
@commands.guild_only()
@commands.has_permissions(manage_channels=True)
async def slowmode_command(ctx, value: str = "0"):
    if value.lower() in ("off", "0", "none"):
        seconds = 0
    else:
        delta = parse_duration(value)
        if delta is None:
            return await ctx.send(
                embed=err_embed("Invalid Value", "Use `5s`, `1m`, `1h` or `off`."),
                delete_after=6,
            )
        seconds = int(delta.total_seconds())

    seconds = max(0, min(seconds, 21600))
    try:
        await ctx.channel.edit(slowmode_delay=seconds, reason=f"Slowmode by {ctx.author}")
    except discord.Forbidden:
        return await ctx.send(embed=err_embed("Permission Error", "I need **Manage Channels**."), delete_after=6)
    except Exception as exc:
        return await ctx.send(embed=err_embed("Slowmode Failed", clip(str(exc), 400)), delete_after=6)

    text = "disabled" if seconds == 0 else f"set to **{format_duration(timedelta(seconds=seconds))}**"
    await ctx.send(embed=ok_embed("Slowmode Updated", f"Slowmode in {ctx.channel.mention} is {text}."))


@bot.hybrid_command(
    name="lock",
    description="Lock a channel (prevent @everyone from sending messages)",
    help="Lock a channel. Requires Manage Channels.",
    extras={"category": "Moderation"},
)
@commands.guild_only()
@commands.has_permissions(manage_channels=True)
async def lock_command(ctx, channel: discord.TextChannel = None):
    channel = channel or ctx.channel
    role = ctx.guild.default_role
    try:
        overwrite = channel.overwrites_for(role)
        overwrite.send_messages = False
        await channel.set_permissions(role, overwrite=overwrite, reason=f"Locked by {ctx.author}")
    except discord.Forbidden:
        return await ctx.send(embed=err_embed("Permission Error", "I need **Manage Channels**."), delete_after=6)
    except Exception as exc:
        return await ctx.send(embed=err_embed("Lock Failed", clip(str(exc), 400)), delete_after=6)

    await ctx.send(embed=ok_embed("Channel Locked", f"{channel.mention} is now locked."))
    await bot.send_log(
        ctx.guild,
        "Channel Locked",
        f"{ctx.author.mention} locked {channel.mention}.",
        COLORS["warn"],
        [("By", f"{ctx.author} (`{ctx.author.id}`)"), ("Channel", channel.mention)],
    )


@bot.hybrid_command(
    name="unlock",
    description="Unlock a channel",
    help="Unlock a channel. Requires Manage Channels.",
    extras={"category": "Moderation"},
)
@commands.guild_only()
@commands.has_permissions(manage_channels=True)
async def unlock_command(ctx, channel: discord.TextChannel = None):
    channel = channel or ctx.channel
    role = ctx.guild.default_role
    try:
        overwrite = channel.overwrites_for(role)
        overwrite.send_messages = None
        await channel.set_permissions(role, overwrite=overwrite, reason=f"Unlocked by {ctx.author}")
    except discord.Forbidden:
        return await ctx.send(embed=err_embed("Permission Error", "I need **Manage Channels**."), delete_after=6)
    except Exception as exc:
        return await ctx.send(embed=err_embed("Unlock Failed", clip(str(exc), 400)), delete_after=6)

    await ctx.send(embed=ok_embed("Channel Unlocked", f"{channel.mention} is now unlocked."))
    await bot.send_log(
        ctx.guild,
        "Channel Unlocked",
        f"{ctx.author.mention} unlocked {channel.mention}.",
        COLORS["ok"],
        [("By", f"{ctx.author} (`{ctx.author.id}`)"), ("Channel", channel.mention)],
    )


# =========================================================
# CONFIG
# =========================================================

@bot.command(
    name="setchannellogs",
    help="Set the logs channel: setchannellogs #logs — Administrator",
    extras={"category": "Config"},
)
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setchannellogs_command(ctx, channel: discord.TextChannel = None):
    channel = channel or ctx.channel
    bot.store.set_log_channel(ctx.guild.id, channel.id)
    await ctx.send(
        embed=ok_embed("Logs Channel Set", f"{channel.mention} is now the logs channel for this server.")
    )
    await bot.send_log(
        ctx.guild,
        "Logging Enabled",
        f"This channel now receives all protection events.\nSet by {ctx.author.mention}.",
        COLORS["info"],
        [
            ("Server", ctx.guild.name),
            ("By", f"{ctx.author} (`{ctx.author.id}`)"),
        ],
    )


@bot.command(
    name="logs",
    help="Show the configured logs channel",
    extras={"category": "Config"},
)
@commands.guild_only()
async def logs_command(ctx):
    channel_id = bot.store.log_channel(ctx.guild.id)
    channel = ctx.guild.get_channel(channel_id) if channel_id else None
    await ctx.send(
        embed=info_embed(
            "Logs Channel",
            f"{channel.mention}" if channel else "Not configured. Use `setchannellogs #channel`.",
        )
    )


# =========================================================
# UTILITY
# =========================================================

@bot.command(name="ping", help="Bot latency", extras={"category": "Utility"})
async def ping_command(ctx):
    latency = round(bot.latency * 1000)
    await ctx.send(embed=ok_embed("Pong", f"Latency: `{latency}ms`"), delete_after=8)


@bot.command(name="uptime", help="Bot uptime", extras={"category": "Utility"})
async def uptime_command(ctx):
    delta = utcnow() - bot.started_at
    await ctx.send(embed=info_embed("Uptime", f"Running for **{format_duration(delta)}**."))


@bot.command(name="servers", help="Number of servers the bot is in — Administrator", extras={"category": "Utility"})
@commands.has_permissions(administrator=True)
async def servers_command(ctx):
    embed = info_embed("Servers", f"Connected to `{len(bot.guilds)}` servers.")
    await ctx.send(embed=embed, delete_after=8)


@bot.command(name="stats", help="Bot statistics for this server", extras={"category": "Utility"})
@commands.guild_only()
async def stats_command(ctx):
    s = bot.store
    gid = ctx.guild.id
    embed = info_embed("Statistics", footer=f"Guard v{bot.version}")
    add_fields(embed, [
        ("Links deleted", str(s.counter(gid, "links_deleted")), True),
        ("Timeouts", str(s.counter(gid, "timeouts")), True),
        ("Warnings", str(s.counter(gid, "warns")), True),
        ("Spam blocked", str(s.counter(gid, "spam_blocked")), True),
        ("Mentions blocked", str(s.counter(gid, "mentions_blocked")), True),
        ("Everyone blocked", str(s.counter(gid, "everyone_blocked")), True),
        ("Kicks", str(s.counter(gid, "kicks")), True),
        ("Bans", str(s.counter(gid, "bans")), True),
        ("Clears", str(s.counter(gid, "clears")), True),
    ])
    await ctx.send(embed=embed)


@bot.hybrid_command(
    name="userinfo",
    description="Show information about a member",
    help="Show member information: joined, created, roles, warnings.",
    extras={"category": "Utility"},
)
@commands.guild_only()
async def userinfo_command(ctx, member: discord.Member = None):
    member = member or ctx.author
    if not isinstance(member, discord.Member):
        member = ctx.guild.get_member(member.id) or member

    warns = bot.store.warn_count(ctx.guild.id, member.id)
    strikes = bot.store.strike_count(
        ctx.guild.id, member.id, bot.store.guild(ctx.guild.id)["escalation"].get("window_minutes", 1440)
    )

    embed = info_embed(
        str(member),
        footer=f"ID: {member.id}",
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    add_fields(embed, [
        ("Created", discord.utils.format_dt(member.created_at, "R"), True),
        ("Joined", discord.utils.format_dt(member.joined_at, "R") if getattr(member, "joined_at", None) else "—", True),
        ("Warnings", str(warns), True),
        ("Active strikes", str(strikes), True),
        ("Timed out", "yes" if getattr(member, "timed_out", False) else "no", True),
        ("Top role", member.top_role.mention if getattr(member, "top_role", None) else "—", True),
        ("Roles", str(max(0, len(member.roles) - 1)), True),
    ])
    await ctx.send(embed=embed)


@bot.hybrid_command(
    name="serverinfo",
    description="Show server information",
    help="Show server information: members, channels, roles, boosts.",
    extras={"category": "Utility"},
)
@commands.guild_only()
async def serverinfo_command(ctx):
    g = ctx.guild
    embed = info_embed(g.name, footer=f"ID: {g.id}")
    if g.icon:
        embed.set_thumbnail(url=g.icon.url)
    add_fields(embed, [
        ("Owner", f"<@{g.owner_id}>", True),
        ("Created", discord.utils.format_dt(g.created_at, "R"), True),
        ("Members", str(g.member_count), True),
        ("Channels", str(len(g.channels)), True),
        ("Roles", str(len(g.roles)), True),
        ("Boosts", str(g.premium_subscription_count), True),
        ("Verification", str(g.verification_level), True),
    ])
    await ctx.send(embed=embed)


@bot.command(name="say", help="Send an announcement embed: say <text> — Administrator", extras={"category": "Utility"})
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def say_command(ctx, *, text):
    text = (text or "").strip()
    if not text:
        return await ctx.send(embed=err_embed("Empty Text", "Provide a message."), delete_after=6)

    embed = make_embed(None, text, COLORS["info"])
    embed.set_author(name=ctx.author.display_name, icon_url=ctx.author.display_avatar.url)
    embed.set_footer(text=ctx.guild.name)

    everyone = bool(getattr(ctx.author.guild_permissions, "mention_everyone", False))
    content = "@everyone" if everyone else None

    if ctx.message is not None:
        await safe_delete(ctx.message)
    await ctx.send(
        content=content,
        embed=embed,
        allowed_mentions=discord.AllowedMentions(everyone=everyone, roles=False, users=[]),
    )
    await bot.log_action(
        ctx.guild,
        "Announcement Sent",
        f"{ctx.author.mention} sent an announcement in {ctx.channel.mention}.",
        True,
        [
            ("By", f"{ctx.author} (`{ctx.author.id}`)"),
            ("Channel", ctx.channel.mention),
            ("Everyone", "yes" if everyone else "no"),
            ("Text", clip(text, 300)),
        ],
    )


@bot.command(name="backup", help="Export this server's config as JSON — Administrator", extras={"category": "Utility"})
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def backup_command(ctx):
    snapshot = {
        "guild_id": ctx.guild.id,
        "guild_name": ctx.guild.name,
        "version": bot.version,
        "exported_at": _iso(_now()),
        "guild": bot.store.guild(ctx.guild.id),
        "warns": {
            k: v for k, v in bot.store.data["warns"].items()
            if k.startswith(f"{ctx.guild.id}:")
        },
        "stats": bot.store.data["stats"].get(str(ctx.guild.id), {}),
    }
    payload = json.dumps(snapshot, ensure_ascii=False, indent=2).encode("utf-8")
    file = discord.File(io.BytesIO(payload), filename=f"guard-config-{ctx.guild.id}.json")
    await ctx.send(embed=info_embed("Backup Ready", "Server configuration export."), file=file)


# =========================================================
# HELP (paginated)
# =========================================================

class HelpView(discord.ui.View):

    def __init__(self, pages, author_id):
        super().__init__(timeout=180)
        self.pages = pages
        self.index = 0
        self.author_id = author_id
        self._sync()

    def _sync(self):
        self.prev_button.disabled = self.index <= 0
        self.next_button.disabled = self.index >= len(self.pages) - 1
        self.counter.label = f"{self.index + 1}/{len(self.pages)}"

    async def interaction_check(self, interaction):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                embed=err_embed("Not Yours", "This menu belongs to someone else."),
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="<", style=discord.ButtonStyle.secondary, row=0)
    async def prev_button(self, interaction, button):
        if self.index > 0:
            self.index -= 1
            self._sync()
            await interaction.response.edit_message(embed=self.pages[self.index], view=self)

    @discord.ui.button(label="1/1", style=discord.ButtonStyle.blurple, disabled=True, row=0)
    async def counter(self, interaction, button):
        pass

    @discord.ui.button(label=">", style=discord.ButtonStyle.secondary, row=0)
    async def next_button(self, interaction, button):
        if self.index < len(self.pages) - 1:
            self.index += 1
            self._sync()
            await interaction.response.edit_message(embed=self.pages[self.index], view=self)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.red, row=0)
    async def close_button(self, interaction, button):
        await interaction.response.edit_message(embed=self.pages[self.index], view=None)
        self.stop()


def _build_help_pages(prefix):
    categories = defaultdict(list)
    for command in sorted(bot.commands, key=lambda c: c.name):
        if command.hidden:
            continue
        category = command.extras.get("category", "Other") if command.extras else "Other"
        categories[category].append(command)

    pages = []
    fields = []

    order = ["Security", "Warnings", "Moderation", "Staff", "Config", "Utility", "Other"]
    for category in order + [c for c in categories if c not in order]:
        commands_in = categories.get(category)
        if not commands_in:
            continue

        # keep pages under 20 fields
        if len(fields) >= 18:
            pages.append(fields)
            fields = []

        for command in commands_in:
            signature = f"{prefix}{command.name}"
            if command.signature:
                signature += f" {command.signature}"
            description = command.help or "—"
            fields.append((category if len(fields) == 0 else "\u200b", f"`{clip(signature, 180)}`\n{clip(description, 300)}"))

            if len(fields) >= 20:
                pages.append(fields)
                fields = []

    if fields:
        pages.append(fields)

    embeds = []
    total = len(pages)
    for index, page_fields in enumerate(pages, start=1):
        embed = make_embed(
            "Commands",
            f"Prefix: `{prefix}` — page {index}/{total}",
            COLORS["accent"],
        )
        add_fields(embed, [(name, value, False) for name, value in page_fields])
        embed.set_footer(text=f"Guard v{VERSION} | {len(bot.commands)} commands")
        embeds.append(embed)

    return embeds


@bot.command(name="help", help="Show every command", extras={"category": "Utility"})
async def help_command(ctx, *, query: str = None):
    if query:
        command = bot.get_command(query.lower().strip())
        if command is None:
            all_commands = ", ".join(sorted(f"`{c.name}`" for c in bot.commands if not c.hidden))
            return await ctx.send(
                embed=err_embed("Unknown Command", f"Available: {clip(all_commands, 1500)}")
            )
        signature = f"{ctx.prefix}{command.name}"
        if command.signature:
            signature += f" {command.signature}"
        embed = info_embed(f"{ctx.prefix}{command.name}", f"`{clip(signature, 400)}`\n\n{command.help or '—'}")
        return await ctx.send(embed=embed)

    pages = _build_help_pages(ctx.prefix)
    if not pages:
        return await ctx.send(embed=info_embed("Commands", "No commands registered."))

    view = HelpView(pages, ctx.author.id)
    await ctx.send(embed=pages[0], view=view)


# =========================================================
# MAIN
# =========================================================

def main():
    if not TOKEN:
        raise SystemExit("Missing DISCORD token (set the DISCORD environment variable)")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    threading.Thread(target=run_flask, daemon=True, name="flask").start()
    set_bot_ref(bot)

    try:
        bot.run(TOKEN, log_handler=None)
    except KeyboardInterrupt:
        print("[SHUTDOWN] interrupted")
    except Exception:
        traceback.print_exc()


if __name__ == "__main__":
    main()
