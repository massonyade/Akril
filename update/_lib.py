"""
update 拡張用 — utils への互換ラッパー
"""
from __future__ import annotations

from typing import Any

import discord

from utils import (
    SECURITY_DEFAULTS,
    SlidingWindowCounter,
    count_mentions,
    dangerous_attachment,
    extract_urls,
    get_guild_security_settings as _get_settings,
    has_invite,
    has_scam_pattern,
    has_token_leak,
    host_matches_whitelist,
    is_trusted_member,
    is_url_allowed,
    load_security_file as load_security_config,
    normalize_host,
    role_has_dangerous_permissions,
    save_security_file as save_security_config,
    send_security_alert,
    set_guild_security_toggle as _set_toggle,
)

# 後方互換: is_url_safe(advanced=True) → is_url_allowed
def is_url_safe(url: str, whitelist: list[str], advanced: bool = True) -> bool:
    if not advanced:
        return any(d in url.lower() for d in whitelist)
    return is_url_allowed(url, whitelist)


def get_main_module():
    import __main__
    return __main__


def get_guild_security_settings(guild_id: int) -> dict[str, Any]:
    main = get_main_module()
    return _get_settings(
        guild_id,
        data_store=getattr(main, "data_store", None),
        config=getattr(main, "config", None),
    )


def set_guild_security_toggle(guild_id: int, key: str, value: Any) -> dict[str, Any]:
    main = get_main_module()
    return _set_toggle(
        guild_id,
        key,
        value,
        data_store=getattr(main, "data_store", None),
    )


async def resolve_security_log_channel(guild: discord.Guild, settings: dict[str, Any]):
    main = get_main_module()
    fn = getattr(main, "get_guild_data", None)
    if not fn:
        return None
    from utils import resolve_security_log_channel as _resolve
    return await _resolve(guild, settings, fn)
