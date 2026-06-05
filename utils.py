"""
Akril 共通ユーティリティ（設定・データ・セキュリティ検証）
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict
from typing import Any
from urllib.parse import urlparse

import discord

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SECURITY_CONFIG_PATH = os.path.join(BASE_DIR, "update", "security_config.json")

CONFIG_DEFAULTS: dict[str, Any] = {
    "token": "",
    "vt_api_key": "",
    "prefix": "!",
    "owner_ids": [],
    "dm_report_cooldown_sec": 120,
    "dm_report_mode": "all",
}

SECURITY_DEFAULTS: dict[str, Any] = {
    "invite_block": True,
    "mention_limit": 5,
    "everyone_ping_block": True,
    "scam_filter": True,
    "token_leak_block": True,
    "dangerous_files": True,
    "advanced_url": True,
    "dm_report_limit": True,
    "command_rate_limit": True,
    "command_burst": 6,
    "command_window_sec": 8.0,
    "restore_requires_manage_messages": True,
    "dangerous_role_alert": True,
    "webhook_alert": True,
    "channel_nuke_alert": True,
    "channel_nuke_threshold": 3,
    "channel_nuke_window_sec": 12.0,
    "new_account_days_warn": 7,
    "max_message_length": 2000,
    "honeypot_enabled": False,
    "honeypot_channel_id": None,
    "security_log_channel_id": None,
    "immune_role_ids": [],
    "trusted_role_ids": [],
}

URL_RE = re.compile(
    r"(?i)(?:https?://|www\.)[^\s<>\[\](){}\"']+"
    r"|(?:https?://)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}(?:/[^\s]*)?"
)
INVITE_RE = re.compile(
    r"(?i)(?:https?://)?(?:www\.)?"
    r"(?:discord\.(?:gg|io|me|li|com/invite|com/events)|discordapp\.com/invite)"
    r"/[a-z0-9-]+"
)
TOKEN_RE = re.compile(
    r"\b(?:mfa\.[A-Za-z0-9_-]{20,}|[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{27,})\b"
)
MENTION_RE = re.compile(r"<@!?\d+>|<@&\d+>")

DANGEROUS_EXTENSIONS = frozenset({
    ".exe", ".bat", ".cmd", ".com", ".scr", ".pif", ".msi", ".msp",
    ".jar", ".vbs", ".js", ".jse", ".wsf", ".wsh", ".ps1", ".psm1",
    ".reg", ".hta", ".cpl", ".dll", ".dmg", ".pkg", ".deb", ".rpm",
    ".apk", ".iso", ".lnk", ".inf",
})

SCAM_PATTERNS = re.compile(
    r"(?i)(?:"
    r"free\s*nitro|nitro\s*giveaway|discord\s*nitro\s*gift|"
    r"steam\s*community\s*gift|airdrop|claim\s*your\s*reward|"
    r"verify\s*your\s*account|login\s*to\s*claim|"
    r"公式\s*配布|無料\s*ニトロ|ニトロ\s*配布|"
    r"認証\s*してください|アカウント\s*確認|"
    r"discord\s*app\s*com\s*gift|discordgift"
    r")"
)

SUSPICIOUS_TLDS = frozenset({
    "zip", "mov", "top", "xyz", "click", "link", "gq", "tk", "ml", "cf", "ga",
})

DANGEROUS_PERMISSIONS = discord.Permissions(
    administrator=True,
    manage_guild=True,
    manage_roles=True,
    manage_channels=True,
    ban_members=True,
    kick_members=True,
    manage_webhooks=True,
    mention_everyone=True,
)


def load_json(filename: str, default: Any) -> Any:
    path = filename if os.path.isabs(filename) else os.path.join(BASE_DIR, filename)
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(default, f, indent=4, ensure_ascii=False)
        return default
    with open(path, "r", encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return default


def save_json(filename: str, data: Any) -> None:
    path = filename if os.path.isabs(filename) else os.path.join(BASE_DIR, filename)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)


def load_config() -> dict[str, Any]:
    """config.json を読み込み、欠けているキーのみ補完。環境変数で上書き可能。"""
    cfg = load_json("config.json", dict(CONFIG_DEFAULTS))
    for key, value in CONFIG_DEFAULTS.items():
        cfg.setdefault(key, value)

    env_token = os.environ.get("DISCORD_TOKEN", "").strip()
    if env_token:
        cfg["token"] = env_token

    env_vt = os.environ.get("VT_API_KEY", "").strip()
    if env_vt:
        cfg["vt_api_key"] = env_vt

    return cfg


def create_embed(title: str, description: str, color=discord.Color.blue()) -> discord.Embed:
    return discord.Embed(title=title, description=description, color=color)


def load_security_file() -> dict[str, Any]:
    if not os.path.exists(SECURITY_CONFIG_PATH):
        return {"defaults": dict(SECURITY_DEFAULTS), "guilds": {}}
    with open(SECURITY_CONFIG_PATH, "r", encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return {"defaults": dict(SECURITY_DEFAULTS), "guilds": {}}


def save_security_file(data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(SECURITY_CONFIG_PATH), exist_ok=True)
    with open(SECURITY_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)


def get_guild_security_settings(
    guild_id: int,
    *,
    data_store: dict | None = None,
    config: dict | None = None,
) -> dict[str, Any]:
    merged = dict(SECURITY_DEFAULTS)
    file_cfg = load_security_file()
    merged.update(file_cfg.get("defaults", {}))

    if config:
        if config.get("dm_report_cooldown_sec") is not None:
            merged["dm_report_cooldown_sec"] = config["dm_report_cooldown_sec"]

    if data_store is not None and guild_id:
        g = data_store.get(str(guild_id), {})
        merged.update(g.get("security", {}))

    merged.update(file_cfg.get("guilds", {}).get(str(guild_id), {}))
    return merged


def set_guild_security_toggle(
    guild_id: int,
    key: str,
    value: Any,
    *,
    data_store: dict | None = None,
) -> dict[str, Any]:
    file_cfg = load_security_file()
    gid = str(guild_id)
    file_cfg.setdefault("guilds", {})
    file_cfg["guilds"].setdefault(gid, {})
    file_cfg["guilds"][gid][key] = value
    save_security_file(file_cfg)

    if data_store is not None:
        data_store.setdefault(gid, {})
        data_store[gid].setdefault("security", {})
        data_store[gid]["security"][key] = value
        save_json("data.json", data_store)

    return get_guild_security_settings(guild_id, data_store=data_store)


def is_trusted_member(member: discord.Member, settings: dict[str, Any]) -> bool:
    if member.guild_permissions.administrator:
        return True
    immune = {int(r) for r in settings.get("immune_role_ids", []) if r}
    role_ids = {r.id for r in member.roles}
    return bool(immune & role_ids)


def count_mentions(content: str) -> int:
    return len(MENTION_RE.findall(content))


def extract_urls(content: str) -> list[str]:
    return URL_RE.findall(content)


def normalize_host(url: str) -> str | None:
    raw = url if "://" in url else f"http://{url}"
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        return host or None
    except ValueError:
        return None


def host_matches_whitelist(host: str, whitelist: list[str]) -> bool:
    host = host.lower()
    for entry in whitelist:
        domain = entry.lower().strip().lstrip(".")
        if not domain:
            continue
        if host == domain or host.endswith("." + domain):
            return True
    return False


def is_url_allowed(url: str, whitelist: list[str]) -> bool:
    host = normalize_host(url)
    if not host:
        return False
    if host_matches_whitelist(host, whitelist):
        return True
    if re.match(r"^\d{1,3}(\.\d{1,3}){3}$", host):
        return False
    tld = host.rsplit(".", 1)[-1] if "." in host else ""
    if tld in SUSPICIOUS_TLDS:
        return False
    try:
        host.encode("ascii")
    except UnicodeEncodeError:
        return False
    if host != host.encode("ascii", "ignore").decode("ascii"):
        return False
    return False


def has_invite(content: str) -> bool:
    return bool(INVITE_RE.search(content))


def has_scam_pattern(content: str) -> bool:
    return bool(SCAM_PATTERNS.search(content))


def has_token_leak(content: str) -> bool:
    return bool(TOKEN_RE.search(content))


def dangerous_attachment(filename: str) -> bool:
    lower = filename.lower()
    return any(lower.endswith(ext) for ext in DANGEROUS_EXTENSIONS)


def role_has_dangerous_permissions(role: discord.Role) -> bool:
    return bool(role.permissions.value & DANGEROUS_PERMISSIONS.value)


def bot_can_manage_role(guild: discord.Guild, role: discord.Role) -> bool:
    me = guild.me
    if not me:
        return False
    return me.top_role > role and not role.managed


class SlidingWindowCounter:
    def __init__(self) -> None:
        self._events: dict[Any, list[float]] = defaultdict(list)

    def hit(self, key: Any, window: float, limit: int) -> bool:
        now = time.time()
        bucket = self._events[key]
        bucket.append(now)
        self._events[key] = [t for t in bucket if now - t <= window]
        return len(self._events[key]) >= limit

    def clear(self, key: Any) -> None:
        self._events.pop(key, None)


async def resolve_security_log_channel(
    guild: discord.Guild,
    settings: dict[str, Any],
    get_guild_data_fn,
) -> discord.TextChannel | None:
    log_id = settings.get("security_log_channel_id")
    if log_id:
        ch = guild.get_channel(int(log_id))
        if isinstance(ch, discord.TextChannel):
            return ch
    g_data = get_guild_data_fn(guild.id)
    for feature in ("gatekeeper", "report", "url_log", "tracer"):
        cid = g_data.get("channels", {}).get(feature)
        if cid:
            ch = guild.get_channel(cid)
            if isinstance(ch, discord.TextChannel):
                return ch
    return None


async def send_security_alert(
    guild: discord.Guild,
    settings: dict[str, Any],
    title: str,
    description: str,
    get_guild_data_fn,
    *,
    color: discord.Color = discord.Color.dark_red(),
) -> None:
    channel = await resolve_security_log_channel(guild, settings, get_guild_data_fn)
    if not channel:
        return
    try:
        await channel.send(embed=create_embed(title, description, color))
    except discord.HTTPException:
        pass
