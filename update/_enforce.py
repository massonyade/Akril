"""
Akril — 自動処罰の共通ライブラリ

`_` 始まりのため bot.py の setup_hook では Cog としてロードされない。

なぜ共通化したか:
  security_suite / anti_raid_strict / join_guard がそれぞれ
  「保護対象の判定」「タイムアウト」「BAN」「台帳への記録」を書くと、
  保護対象の抜けや記録漏れがモジュールごとにバラつく。
  処罰の入口をここ1本にして、必ず awl.py へ記録が残るようにする。

提供するもの:
  is_protected()   — 絶対に処罰してはいけない相手か
  apply_timeout()  — タイムアウト（DM通知つき）
  apply_kick()     — キック
  apply_ban()      — BAN
  find_actor()     — 監査ログから実行者を特定
  fmt_td()         — timedelta を日本語に
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import discord

from update.awl import (
    ACT_BAN,
    ACT_FAILED,
    ACT_KICK,
    ACT_TIMEOUT,
    record_action,
)
from utils import create_embed, is_owner_id

# 持ち主の判定は config.json の owner_ids を使う

# 監査ログに実行者が書き込まれるまでの待ち時間
AUDIT_SETTLE = 1.6

# Discord のタイムアウト上限
MAX_TIMEOUT = timedelta(days=28)


def fmt_td(td: timedelta) -> str:
    total = int(td.total_seconds())
    d, r = divmod(total, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    parts = []
    if d:
        parts.append(f"{d}日")
    if h:
        parts.append(f"{h}時間")
    if m:
        parts.append(f"{m}分")
    if s and not parts:
        parts.append(f"{s}秒")
    return "".join(parts) or "0秒"


def is_protected(bot: Any, member: Any) -> bool:
    """処罰してはいけない相手。

    サーバー所有者・制作者・Akril自身・Bot・自分より上位のロール持ちは触らない。
    ここを緩めると管理者同士の事故や自爆が起きるため、判定は保守的にする。
    """
    if member is None:
        return True
    if is_owner_id(getattr(member, "id", None)):
        return True
    if getattr(bot, "user", None) and member.id == bot.user.id:
        return True
    if getattr(member, "bot", False):
        return True
    guild = getattr(member, "guild", None)
    if guild is None:
        return False
    if member.id == guild.owner_id:
        return True
    me = guild.me
    if me and isinstance(member, discord.Member):
        if me.top_role <= member.top_role:
            return True
    return False


async def _dm(member: Any, title: str, body: str, color: discord.Color) -> bool:
    try:
        await member.send(embed=create_embed(title, body, color))
        return True
    except (discord.Forbidden, discord.HTTPException, AttributeError):
        return False


async def apply_timeout(
    bot: Any,
    member: discord.Member,
    duration: timedelta,
    *,
    reason: str,
    source: str,
    detail: str = "",
) -> tuple[bool, str]:
    """タイムアウトを適用し、awl に記録する。(成功したか, 表示用テキスト) を返す。"""
    if is_protected(bot, member):
        return False, "対象が保護対象（所有者・制作者・上位ロール等）のため見送りました"

    span = min(duration, MAX_TIMEOUT)
    label = fmt_td(span)
    await _dm(
        member,
        "🔇 タイムアウトされました",
        f"**サーバー:** {member.guild.name}\n"
        f"**期間:** {label}\n"
        f"**理由:** {reason}\n\n"
        "心当たりがない場合はサーバーの管理者にご連絡ください。",
        discord.Color.orange(),
    )
    try:
        await member.timeout(span, reason=f"[Akril] {reason}")
    except (discord.Forbidden, discord.HTTPException) as e:
        record_action(member.guild.id, member, ACT_FAILED,
                      reason=reason, detail=f"タイムアウト失敗: {e}", source=source)
        return False, f"タイムアウトに失敗しました（{type(e).__name__}）"

    n = record_action(member.guild.id, member, ACT_TIMEOUT,
                      reason=reason, detail=detail, source=source, duration=label)
    return True, f"**{label}** のタイムアウトを適用しました（通算 {n} 回目）"


async def apply_kick(
    bot: Any,
    member: discord.Member,
    *,
    reason: str,
    source: str,
    detail: str = "",
) -> tuple[bool, str]:
    if is_protected(bot, member):
        return False, "対象が保護対象のためキックを見送りました"

    await _dm(
        member,
        "👢 サーバーから退出させられました",
        f"**サーバー:** {member.guild.name}\n"
        f"**理由:** {reason}\n\n"
        "招待リンクがあれば再参加は可能です。",
        discord.Color.orange(),
    )
    try:
        await member.kick(reason=f"[Akril] {reason}")
    except (discord.Forbidden, discord.HTTPException) as e:
        record_action(member.guild.id, member, ACT_FAILED,
                      reason=reason, detail=f"キック失敗: {e}", source=source)
        return False, f"キックに失敗しました（{type(e).__name__}）"

    n = record_action(member.guild.id, member, ACT_KICK,
                      reason=reason, detail=detail, source=source)
    return True, f"サーバーからキックしました（通算 {n} 回目）"


async def apply_ban(
    bot: Any,
    member: discord.Member,
    *,
    reason: str,
    source: str,
    detail: str = "",
    delete_days: int = 1,
) -> tuple[bool, str]:
    if is_protected(bot, member):
        return False, "対象が保護対象のため BAN を見送りました"

    await _dm(
        member,
        "⛔ BAN されました",
        f"**サーバー:** {member.guild.name}\n"
        f"**理由:** {reason}\n\n"
        "解除はサーバーの管理者のみが行えます。",
        discord.Color.dark_red(),
    )
    try:
        await member.ban(reason=f"[Akril] {reason}", delete_message_days=delete_days)
    except (discord.Forbidden, discord.HTTPException) as e:
        record_action(member.guild.id, member, ACT_FAILED,
                      reason=reason, detail=f"BAN失敗: {e}", source=source)
        return False, f"BAN に失敗しました（{type(e).__name__}）"

    n = record_action(member.guild.id, member, ACT_BAN,
                      reason=reason, detail=detail, source=source)
    return True, f"**BAN** しました（通算 {n} 回目）"


async def find_actor(
    guild: discord.Guild,
    action: discord.AuditLogAction,
    *,
    target_id: int | None = None,
    limit: int = 10,
    settle: bool = True,
) -> discord.Member | None:
    """監査ログから実行者を引く。見つからなければ None。

    監査ログはイベントより少し遅れて書き込まれるため、既定で待ってから読む。
    """
    if settle:
        await asyncio.sleep(AUDIT_SETTLE)
    try:
        async for entry in guild.audit_logs(limit=limit, action=action):
            if target_id is not None:
                tid = getattr(entry.target, "id", None)
                if tid != target_id:
                    continue
            if not entry.user:
                continue
            member = guild.get_member(entry.user.id)
            return member or None
    except (discord.Forbidden, discord.HTTPException):
        return None
    return None
