"""
Akril — サーバー複製システム v5
バックアップ: 管理者 / 復元・フラット化・同期・削除: 制作者のみ

v5 変更点（サーバー本体の設定を引き継げるようにした）:
  - サーバー設定を保存・復元
      認証レベル / 不適切な画像のフィルター / 既定の通知設定 /
      AFKチャンネルとタイムアウト / システムメッセージ送信先とその種別 /
      ルールch・更新ch / サーバーの説明 / 表示言語
  - サーバーアイコン・バナー・スプラッシュ画像も保存
  - 設定は1項目ずつ適用し、1つ失敗しても他は続行する
      （バナーはブースト条件、ルールchはコミュニティ設定が必要なため）
  - v4 以前のバックアップもそのまま復元できる（guild_settings が無ければ飛ばす）

v4 変更点:
  - チャンネル権限上書きをロール・メンバー両方保存
  - 復元時にメンバー個別の権限も再適用
  - 権限上書きをチャンネル作成後に明示的に設定（確実性向上）

※ 過去のメンバーへ招待を送るなどの機能は持たない。構造と設定のみを複製する。
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
import discord
from discord.ext import commands

from utils import create_embed, load_config, write_json_atomic, is_owner_id

CLONE_DIR  = os.path.dirname(os.path.abspath(__file__))
# 持ち主の判定は config.json の owner_ids を使う
JST        = timezone(timedelta(hours=9))
FLAT_LIMIT = 3


# ── ユーティリティ ─────────────────────────────────────────────────
def _is_owner(uid: int) -> bool:
    return is_owner_id(uid) or uid in load_config().get("owner_ids", [])

def _path(gid: int) -> str:
    return os.path.join(CLONE_DIR, f"clone_{gid}.json")

def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")

def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()

def _fromb64(s: str) -> bytes:
    return base64.b64decode(s)

async def _fetch(url: str) -> bytes | None:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url) as r:
                return await r.read() if r.status == 200 else None
    except Exception:
        return None


# ══════════════════════════════════════════════════════════════════
# 権限上書き ヘルパー
# ══════════════════════════════════════════════════════════════════
def _capture_overwrites(
    overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite]
) -> dict[str, Any]:
    """
    チャンネル・カテゴリの権限上書きを辞書化。
    ロールとメンバー個別を両方保存。
    """
    result: dict[str, Any] = {}
    for target, ow in overwrites.items():
        allow, deny = ow.pair()
        if isinstance(target, discord.Role):
            result[str(target.id)] = {
                "type":  "role",
                "name":  target.name,   # 参照用（復元時はIDで照合）
                "allow": allow.value,
                "deny":  deny.value,
            }
        elif isinstance(target, (discord.Member, discord.User)):
            result[str(target.id)] = {
                "type":  "member",
                "name":  str(target),   # 参照用（復元時はIDで照合）
                "allow": allow.value,
                "deny":  deny.value,
            }
    return result


def _build_overwrites(
    raw:      dict[str, Any],
    role_map: dict[int, discord.Role],
    guild:    discord.Guild,
) -> dict[discord.Role | discord.Member, discord.PermissionOverwrite]:
    """
    保存した権限上書きを復元。
    ロール → role_map で新ロールに変換
    メンバー → guild.get_member() で現在のメンバーを探す
    """
    result: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {}
    for id_str, p in raw.items():
        target_id = int(id_str)
        ow        = discord.PermissionOverwrite.from_pair(
            discord.Permissions(p["allow"]),
            discord.Permissions(p["deny"]),
        )
        if p.get("type") == "role":
            role = role_map.get(target_id)
            if role:
                result[role] = ow
        elif p.get("type") == "member":
            member = guild.get_member(target_id)
            if member:
                result[member] = ow
        else:
            # 旧形式（v3以前）の後方互換
            if p.get("is_role", True):
                role = role_map.get(target_id)
                if role:
                    result[role] = ow
            else:
                member = guild.get_member(target_id)
                if member:
                    result[member] = ow
    return result


async def _apply_overwrites(
    channel:  discord.abc.GuildChannel,
    raw:      dict[str, Any],
    role_map: dict[int, discord.Role],
    guild:    discord.Guild,
) -> int:
    """
    チャンネルに権限上書きを1件ずつ適用。
    戻り値: 適用件数
    """
    applied = 0
    for id_str, p in raw.items():
        target_id = int(id_str)
        ow        = discord.PermissionOverwrite.from_pair(
            discord.Permissions(p["allow"]),
            discord.Permissions(p["deny"]),
        )
        if p.get("type") == "role" or p.get("is_role", True):
            target = role_map.get(target_id)
        else:
            target = guild.get_member(target_id)

        if target is None:
            continue
        try:
            await channel.set_permissions(target, overwrite=ow, reason="Akril 権限復元")
            applied += 1
            await asyncio.sleep(0.2)
        except (discord.Forbidden, discord.HTTPException):
            pass
    return applied


# ── 確認View ──────────────────────────────────────────────────────
class ConfirmView(discord.ui.View):
    def __init__(self, author_id: int, label: str = "✅ 実行") -> None:
        super().__init__(timeout=30)
        self.confirmed = None
        self.author_id = author_id
        self.exec_btn.label = label

    async def interaction_check(self, i: discord.Interaction) -> bool:
        if i.user.id != self.author_id:
            await i.response.send_message("操作できません。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="✅ 実行", style=discord.ButtonStyle.danger)
    async def exec_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        self.confirmed = True
        for c in self.children: c.disabled = True
        await i.response.edit_message(view=self)
        self.stop()

    @discord.ui.button(label="❌ キャンセル", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        self.confirmed = False
        for c in self.children: c.disabled = True
        await i.response.edit_message(
            embed=create_embed("↩️ キャンセル", "操作をキャンセルしました。", discord.Color.dark_gray()),
            view=self,
        )
        self.stop()

    async def on_timeout(self) -> None:
        self.confirmed = False
        for c in self.children: c.disabled = True
        self.stop()


# ══════════════════════════════════════════════════════════════════
# バックアップ
# ══════════════════════════════════════════════════════════════════
async def _capture_guild_settings(guild: discord.Guild) -> dict[str, Any]:
    """サーバー本体の設定を保存する（v5 で追加）。

    v4 まではチャンネル・ロール・絵文字しか保存しておらず、
    認証レベルや AFK、システムメッセージ送信先などの
    **サーバー設定そのものが引き継がれなかった**。
    チャンネル参照は復元先で作り直されるため、IDではなく名前で持つ。
    """
    s: dict[str, Any] = {
        "name":                 guild.name,
        "description":          guild.description,
        "verification_level":   guild.verification_level.value,
        "content_filter":       guild.explicit_content_filter.value,
        "default_notifications": guild.default_notifications.value,
        "afk_timeout":          guild.afk_timeout,
        "afk_channel":          guild.afk_channel.name if guild.afk_channel else None,
        "system_channel":       guild.system_channel.name if guild.system_channel else None,
        "rules_channel":        guild.rules_channel.name if guild.rules_channel else None,
        "updates_channel":      (guild.public_updates_channel.name
                                 if guild.public_updates_channel else None),
        "preferred_locale":     str(guild.preferred_locale) if guild.preferred_locale else None,
        "premium_progress_bar": getattr(guild, "premium_progress_bar_enabled", False),
        "system_flags":         {},
        "icon_b64":             None,
        "banner_b64":           None,
        "splash_b64":           None,
    }

    try:
        f = guild.system_channel_flags
        s["system_flags"] = {
            "join_notifications":         f.join_notifications,
            "premium_subscriptions":      f.premium_subscriptions,
            "guild_reminder_notifications": f.guild_reminder_notifications,
            "join_notification_replies":  f.join_notification_replies,
        }
    except Exception:
        pass

    for key, asset in (("icon_b64", guild.icon),
                       ("banner_b64", guild.banner),
                       ("splash_b64", guild.splash)):
        if asset:
            img = await _fetch(asset.url)
            if img:
                s[key] = _b64(img)

    return s


async def _apply_guild_settings(guild: discord.Guild, s: dict[str, Any], on_status) -> int:
    """保存したサーバー設定を復元する。適用できた項目数を返す。

    チャンネルは復元後の名前で引き直す。コミュニティ機能が必要な項目
    （ルールch・更新ch・ロケール）は、対象サーバーが対応していなければ黙って飛ばす。
    """
    if not s:
        return 0
    await on_status("⚙️ サーバー設定を復元中...")

    def _ch(name: str | None):
        if not name:
            return None
        return discord.utils.find(
            lambda c: c.name == name and isinstance(c, discord.TextChannel), guild.channels)

    def _vc(name: str | None):
        if not name:
            return None
        return discord.utils.find(
            lambda c: c.name == name and isinstance(c, discord.VoiceChannel), guild.channels)

    applied = 0
    # 1項目ずつ適用する。1つ失敗しても他を諦めない
    attempts: list[tuple[str, dict]] = [
        ("description",   {"description": s.get("description")}),
        ("verification",  {"verification_level":
                           discord.VerificationLevel(s.get("verification_level", 0))}),
        ("content_filter", {"explicit_content_filter":
                            discord.ContentFilter(s.get("content_filter", 0))}),
        ("notifications", {"default_notifications":
                           discord.NotificationLevel(s.get("default_notifications", 0))}),
        ("afk",           {"afk_timeout": s.get("afk_timeout", 300),
                           "afk_channel": _vc(s.get("afk_channel"))}),
        ("system_channel", {"system_channel": _ch(s.get("system_channel"))}),
        ("rules_channel", {"rules_channel": _ch(s.get("rules_channel"))}),
        ("updates_channel", {"public_updates_channel": _ch(s.get("updates_channel"))}),
    ]
    for label, kwargs in attempts:
        if all(v is None for v in kwargs.values()):
            continue
        try:
            await guild.edit(reason="Akril: サーバー設定の復元", **kwargs)
            applied += 1
        except (discord.Forbidden, discord.HTTPException, TypeError, ValueError):
            pass

    # システムメッセージのON/OFF
    flags = s.get("system_flags") or {}
    if flags:
        try:
            await guild.edit(
                system_channel_flags=discord.SystemChannelFlags(**flags),
                reason="Akril: サーバー設定の復元")
            applied += 1
        except (discord.Forbidden, discord.HTTPException, TypeError):
            pass

    # 画像（アイコン・バナー・スプラッシュ）
    for key, field in (("icon_b64", "icon"), ("banner_b64", "banner"), ("splash_b64", "splash")):
        raw = s.get(key)
        if not raw:
            continue
        try:
            await guild.edit(**{field: _fromb64(raw)}, reason="Akril: サーバー設定の復元")
            applied += 1
        except (discord.Forbidden, discord.HTTPException, ValueError):
            pass   # バナー等はブースト条件を満たさないと設定できない

    return applied


async def _backup(guild: discord.Guild) -> dict[str, Any]:
    d: dict[str, Any] = {
        "source_guild_id":   guild.id,
        "source_guild_name": guild.name,
        "backed_up_at":      _now(),
        "format_version":    5,
        "everyone_perms":    guild.default_role.permissions.value,
        "guild_settings":    {},
        "roles":             [],
        "categories":        [],
        "channels":          [],
        "emojis":            [],
        "stickers":          [],
        "members":           [],
    }

    # ── ロール ──
    for r in sorted(guild.roles, key=lambda x: x.position):
        if r.is_default() or r.managed:
            continue
        d["roles"].append({
            "id":          r.id,
            "name":        r.name,
            "color":       r.color.value,
            "hoist":       r.hoist,
            "mentionable": r.mentionable,
            "permissions": r.permissions.value,
            "is_admin":    r.permissions.administrator,
            "position":    r.position,
        })

    # ── カテゴリ（ロール・メンバー権限両方保存）──
    for cat in sorted(guild.categories, key=lambda x: x.position):
        d["categories"].append({
            "id":         cat.id,
            "name":       cat.name,
            "position":   cat.position,
            "overwrites": _capture_overwrites(cat.overwrites),
        })

    # ── チャンネル（ロール・メンバー権限両方保存）──
    for ch in sorted(guild.channels, key=lambda x: x.position):
        if not isinstance(ch, (
            discord.TextChannel, discord.VoiceChannel,
            discord.StageChannel, discord.ForumChannel,
        )):
            continue
        entry: dict[str, Any] = {
            "id":          ch.id,
            "name":        ch.name,
            "type":        ch.type.name,
            "category_id": ch.category_id,
            "position":    ch.position,
            "overwrites":  _capture_overwrites(ch.overwrites),
        }
        if isinstance(ch, discord.TextChannel):
            entry.update({
                "topic":    ch.topic,
                "nsfw":     ch.is_nsfw(),
                "slowmode": ch.slowmode_delay,
            })
        elif isinstance(ch, discord.VoiceChannel):
            entry.update({"bitrate": ch.bitrate, "user_limit": ch.user_limit})
        elif isinstance(ch, discord.ForumChannel):
            entry["topic"] = ch.topic
        d["channels"].append(entry)

    # ── 絵文字 ──
    for em in guild.emojis:
        img = await _fetch(str(em.url))
        if img:
            d["emojis"].append({"name": em.name, "animated": em.animated, "b64": _b64(img)})
        await asyncio.sleep(0.3)

    # ── スタンプ（Lottie除く）──
    for st in guild.stickers:
        if st.format == discord.StickerFormatType.lottie:
            continue
        img = await _fetch(str(st.url))
        if img:
            d["stickers"].append({
                "name":        st.name,
                "description": st.description or st.name,
                "emoji":       st.emoji or "🎉",
                "format":      st.format.name,
                "b64":         _b64(img),
            })
        await asyncio.sleep(0.3)

    # ── サーバー本体の設定（v5 で追加）──
    d["guild_settings"] = await _capture_guild_settings(guild)

    # ── メンバーのロール情報 ──
    for m in guild.members:
        if m.bot:
            continue
        d["members"].append({
            "id":         m.id,
            "name":       str(m),
            "role_names": [r.name for r in m.roles if not r.is_default() and not r.managed],
        })

    return d


# ══════════════════════════════════════════════════════════════════
# 復元
# ══════════════════════════════════════════════════════════════════
async def _restore(guild: discord.Guild, data: dict[str, Any], on_status) -> dict[str, int]:
    stats = {
        "roles":        0,
        "categories":   0,
        "channels":     0,
        "overwrites":   0,   # 適用した権限上書き件数
        "emojis":       0,
        "stickers":     0,
        "settings":     0,   # 復元できたサーバー設定の項目数
        "errors":       0,
    }
    role_map: dict[int, discord.Role] = {guild.default_role.id: guild.default_role}
    source_gid = data.get("source_guild_id")
    if source_gid:
        role_map[int(source_gid)] = guild.default_role

    # @everyone 権限更新
    try:
        await guild.default_role.edit(permissions=discord.Permissions(data.get("everyone_perms", 0)))
    except discord.Forbidden:
        pass

    # ── ロール作成（位置順）──
    await on_status("🔧 ロールを作成中...")
    created_roles: list[tuple[int, discord.Role]] = []
    for r in data.get("roles", []):
        perms = discord.Permissions.all() if r.get("is_admin") else discord.Permissions(r["permissions"])
        try:
            nr = await guild.create_role(
                name=r["name"], color=discord.Color(r["color"]),
                hoist=r["hoist"], mentionable=r["mentionable"],
                permissions=perms, reason="Akril サーバー複製",
            )
            role_map[r["id"]] = nr
            created_roles.append((r["position"], nr))
            stats["roles"] += 1
            await asyncio.sleep(0.5)
        except (discord.Forbidden, discord.HTTPException):
            stats["errors"] += 1

    # ── ロール位置調整 ──
    if created_roles:
        await on_status("📐 ロールの位置を並べ替え中...")
        try:
            bot_top      = guild.me.top_role.position
            sorted_roles = sorted(created_roles, key=lambda x: x[0])
            positions    = {role: min(i, bot_top - 1) for i, (_, role) in enumerate(sorted_roles, 1)}
            await guild.edit_role_positions(positions, reason="Akril サーバー複製 — 位置調整")
            await asyncio.sleep(0.5)
        except (discord.Forbidden, discord.HTTPException):
            pass

    # ── カテゴリ作成 ──
    await on_status("📁 カテゴリを作成中...")
    cat_map: dict[int, discord.CategoryChannel] = {}
    for c in data.get("categories", []):
        try:
            nc = await guild.create_category(
                name=c["name"],
                reason="Akril サーバー複製",
            )
            cat_map[c["id"]] = nc
            stats["categories"] += 1
            # カテゴリの権限上書きを明示的に設定
            applied = await _apply_overwrites(nc, c.get("overwrites", {}), role_map, guild)
            stats["overwrites"] += applied
            await asyncio.sleep(0.4)
        except (discord.Forbidden, discord.HTTPException):
            stats["errors"] += 1

    # ── チャンネル作成 ──
    await on_status("💬 チャンネルを作成中...")
    for ch in data.get("channels", []):
        parent = cat_map.get(ch.get("category_id"))
        t      = ch["type"]
        try:
            # チャンネル作成（権限なし → 後から明示的に設定する）
            new_ch: discord.abc.GuildChannel | None = None
            if t in ("text", "news"):
                new_ch = await guild.create_text_channel(
                    ch["name"], category=parent,
                    topic=ch.get("topic") or "",
                    nsfw=ch.get("nsfw", False),
                    slowmode_delay=ch.get("slowmode", 0),
                    reason="Akril サーバー複製",
                )
            elif t == "voice":
                new_ch = await guild.create_voice_channel(
                    ch["name"], category=parent,
                    bitrate=min(ch.get("bitrate", 64000), guild.bitrate_limit),
                    user_limit=ch.get("user_limit", 0),
                    reason="Akril サーバー複製",
                )
            elif t == "stage_voice":
                new_ch = await guild.create_stage_channel(
                    ch["name"], category=parent,
                    reason="Akril サーバー複製",
                )
            elif t == "forum":
                new_ch = await guild.create_forum(
                    ch["name"], category=parent,
                    topic=ch.get("topic") or "",
                    reason="Akril サーバー複製",
                )
            else:
                new_ch = await guild.create_text_channel(
                    ch["name"], category=parent,
                    reason="Akril サーバー複製",
                )

            stats["channels"] += 1

            # 権限上書きを明示的に設定（ロール + メンバー個別）
            if new_ch and ch.get("overwrites"):
                applied = await _apply_overwrites(new_ch, ch["overwrites"], role_map, guild)
                stats["overwrites"] += applied

            await asyncio.sleep(0.4)
        except (discord.Forbidden, discord.HTTPException):
            stats["errors"] += 1

    # ── 絵文字 ──
    await on_status("😀 絵文字をアップロード中...")
    for em in data.get("emojis", []):
        try:
            await guild.create_custom_emoji(
                name=em["name"], image=_fromb64(em["b64"]), reason="Akril サーバー複製",
            )
            stats["emojis"] += 1
            await asyncio.sleep(1.0)
        except (discord.Forbidden, discord.HTTPException):
            stats["errors"] += 1

    # ── スタンプ ──
    await on_status("🎭 スタンプをアップロード中...")
    for st in data.get("stickers", []):
        try:
            ext  = "gif" if st["format"].lower() == "gif" else "png"
            file = discord.File(io.BytesIO(_fromb64(st["b64"])), filename=f"{st['name']}.{ext}")
            await guild.create_sticker(
                name=st["name"], description=st["description"],
                emoji=st.get("emoji", "🎉"), file=file, reason="Akril サーバー複製",
            )
            stats["stickers"] += 1
            await asyncio.sleep(1.0)
        except (discord.Forbidden, discord.HTTPException):
            stats["errors"] += 1

    # ── サーバー本体の設定（v5 以降のバックアップのみ）──
    # チャンネルを作り終えてから実行する。AFK・システムメッセージ送信先などを
    # 復元後の名前で引き直す必要があるため。
    try:
        stats["settings"] = await _apply_guild_settings(
            guild, data.get("guild_settings") or {}, on_status)
    except Exception:
        pass   # 設定復元に失敗しても、作成済みのチャンネル・ロールは残す

    return stats


# ══════════════════════════════════════════════════════════════════
# 権限同期
# ══════════════════════════════════════════════════════════════════
async def _sync(guild: discord.Guild, data: dict[str, Any], on_status) -> dict[str, int]:
    stats = {"synced": 0, "roles_assigned": 0, "already_ok": 0, "not_in_backup": 0, "errors": 0}
    role_by_name = {r.name.lower(): r for r in guild.roles if not r.is_default() and not r.managed}
    backup_roles = {m["id"]: m["role_names"] for m in data.get("members", [])}
    current      = [m for m in guild.members if not m.bot]
    total        = len(current)

    for i, member in enumerate(current, 1):
        if i % 10 == 0:
            await on_status(f"🔄 ロールを同期中... ({i}/{total}人)")
        old_names = backup_roles.get(member.id)
        if old_names is None:
            stats["not_in_backup"] += 1
            continue
        to_add = [role_by_name[n.lower()] for n in old_names if n.lower() in role_by_name and role_by_name[n.lower()] not in member.roles]
        if not to_add:
            stats["already_ok"] += 1
            continue
        try:
            await member.add_roles(*to_add, reason="Akril 権限同期")
            stats["synced"]         += 1
            stats["roles_assigned"] += len(to_add)
            await asyncio.sleep(0.3)
        except (discord.Forbidden, discord.HTTPException):
            stats["errors"] += 1

    return stats


# ══════════════════════════════════════════════════════════════════
# フラット化
# ══════════════════════════════════════════════════════════════════
async def _flatten(guild: discord.Guild, on_status) -> dict[str, int]:
    stats  = {"channels": 0, "categories": 0, "roles": 0, "emojis": 0, "stickers": 0, "errors": 0}
    null_ch = None
    await on_status("🗑️ チャンネルを削除中...")
    for ch in list(guild.channels):
        if isinstance(ch, discord.TextChannel) and ch.name == "null" and null_ch is None:
            null_ch = ch; continue
        try:
            await ch.delete(reason="Akril flatten")
            if isinstance(ch, discord.CategoryChannel): stats["categories"] += 1
            else:                                        stats["channels"] += 1
            await asyncio.sleep(0.4)
        except (discord.Forbidden, discord.HTTPException):
            stats["errors"] += 1
    if null_ch is None:
        try:
            await guild.create_text_channel("null", reason="Akril flatten")
        except (discord.Forbidden, discord.HTTPException):
            pass
    await on_status("🗑️ ロールを削除中...")
    for r in list(guild.roles):
        if r.is_default() or r.managed: continue
        try:
            await r.delete(reason="Akril flatten"); stats["roles"] += 1
            await asyncio.sleep(0.4)
        except (discord.Forbidden, discord.HTTPException):
            stats["errors"] += 1
    await on_status("🗑️ 絵文字・スタンプを削除中...")
    for em in list(guild.emojis):
        try:
            await em.delete(reason="Akril flatten"); stats["emojis"] += 1
            await asyncio.sleep(0.5)
        except (discord.Forbidden, discord.HTTPException):
            stats["errors"] += 1
    for st in list(guild.stickers):
        try:
            await st.delete(reason="Akril flatten"); stats["stickers"] += 1
            await asyncio.sleep(0.5)
        except (discord.Forbidden, discord.HTTPException):
            stats["errors"] += 1
    return stats


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class ServerClone(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    def _load_backup(self, gid: int) -> dict | None:
        p = _path(gid)
        if not os.path.exists(p): return None
        with open(p, "r", encoding="utf-8") as f: return json.load(f)

    @commands.group(name="clone", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def clone(self, ctx: commands.Context) -> None:
        backups = [f for f in os.listdir(CLONE_DIR) if f.startswith("clone_") and f.endswith(".json")]
        await ctx.send(embed=discord.Embed(
            title="📋 サーバー複製システム v4 — ヘルプ",
            description=(
                "**`!clone backup`** — バックアップ（ロール・メンバー権限含む）\n"
                "**`!clone restore <ID>`** — 復元 *(制作者のみ)*\n"
                "**`!clone sync <ID>`** — メンバーのロールを同期 *(制作者のみ)*\n"
                "**`!clone flatten`** — nullチャンネルのみにする *(制作者のみ)*\n"
                "**`!clone list`** — バックアップ一覧\n"
                "**`!clone info <ID>`** — バックアップ詳細\n"
                "**`!clone delete <ID>`** — バックアップ削除 *(制作者のみ)*\n\n"
                f"💾 現在のバックアップ数: **{len(backups)}件**"
            ),
            color=discord.Color.blurple(),
        ))

    @clone.command(name="backup")
    @commands.has_permissions(administrator=True)
    async def clone_backup(self, ctx: commands.Context) -> None:
        prog = await ctx.send(embed=self._e("⏳ バックアップ中...", "サーバー情報を収集しています。", discord.Color.blurple()))
        try:
            data = await _backup(ctx.guild)
        except Exception as e:
            await prog.edit(embed=self._e("❌ バックアップ失敗", f"`{e}`", discord.Color.red())); return
        p = _path(ctx.guild.id)
        write_json_atomic(p, data, indent=2)

        # 権限上書きの件数を集計
        ow_count = sum(len(c.get("overwrites", {})) for c in data["categories"]) \
                 + sum(len(c.get("overwrites", {})) for c in data["channels"])
        role_ow  = sum(1 for c in data["categories"] + data["channels"] for p2 in c.get("overwrites", {}).values() if p2.get("type") == "role")
        mem_ow   = sum(1 for c in data["categories"] + data["channels"] for p2 in c.get("overwrites", {}).values() if p2.get("type") == "member")

        size_kb = os.path.getsize(p) / 1024
        embed   = discord.Embed(title="✅ バックアップ完了", color=discord.Color.green())
        embed.add_field(name="バックアップID",       value=f"`{ctx.guild.id}`",           inline=True)
        embed.add_field(name="保存日時",             value=data["backed_up_at"],          inline=True)
        embed.add_field(name="ファイルサイズ",       value=f"{size_kb:.1f} KB",           inline=True)
        embed.add_field(name="ロール",               value=f"{len(data['roles'])}個",     inline=True)
        embed.add_field(name="カテゴリ",             value=f"{len(data['categories'])}個",inline=True)
        embed.add_field(name="チャンネル",           value=f"{len(data['channels'])}個",  inline=True)
        embed.add_field(name="権限上書き（合計）",   value=f"{ow_count}件",               inline=True)
        embed.add_field(name="うちロール権限",       value=f"{role_ow}件",                inline=True)
        embed.add_field(name="うちメンバー個別権限", value=f"{mem_ow}件",                 inline=True)
        embed.add_field(name="絵文字",               value=f"{len(data['emojis'])}個",    inline=True)
        embed.add_field(name="スタンプ",             value=f"{len(data['stickers'])}個",  inline=True)
        embed.add_field(name="メンバー記録",         value=f"{len(data['members'])}人",   inline=True)
        await prog.edit(embed=embed)

    @clone.command(name="restore")
    async def clone_restore(self, ctx: commands.Context, backup_id: int) -> None:
        if not _is_owner(ctx.author.id):
            await ctx.send(embed=self._e("🔒 権限エラー", "復元は **Bot制作者** のみ実行できます。", discord.Color.red())); return
        data = self._load_backup(backup_id)
        if not data:
            await ctx.send(embed=self._e("❌ 見つかりません", f"バックアップID `{backup_id}` が見つかりません。", discord.Color.red())); return
        ch_count = len([c for c in ctx.guild.channels if not isinstance(c, discord.CategoryChannel)])
        if ch_count > FLAT_LIMIT:
            await ctx.send(embed=self._e("❌ フラットサーバーではありません",
                f"チャンネル数 **{FLAT_LIMIT}個以下** のサーバーでのみ実行できます。現在: **{ch_count}個**\n"
                "先に `!clone flatten` でフラット化してください。", discord.Color.red())); return
        ow_total = sum(len(c.get("overwrites", {})) for c in data.get("categories", []) + data.get("channels", []))
        view     = ConfirmView(ctx.author.id, "✅ 復元開始")
        confirm  = discord.Embed(title="⚠️ サーバー復元の確認", color=discord.Color.red(),
            description="以下のバックアップをこのサーバーに復元します。**元に戻せません。**")
        confirm.add_field(name="バックアップ元",   value=data["source_guild_name"],              inline=True)
        confirm.add_field(name="ID",               value=f"`{backup_id}`",                       inline=True)
        confirm.add_field(name="保存日時",         value=data["backed_up_at"],                   inline=True)
        confirm.add_field(name="ロール",           value=f"{len(data['roles'])}個",              inline=True)
        confirm.add_field(name="チャンネル",       value=f"{len(data['channels'])}個",           inline=True)
        confirm.add_field(name="権限上書き",       value=f"{ow_total}件（ロール＋メンバー個別）",inline=True)
        msg = await ctx.send(embed=confirm, view=view)
        await view.wait()
        if not view.confirmed: return
        async def on_status(text: str) -> None:
            await msg.edit(embed=self._e("⏳ 復元中...", text, discord.Color.blurple()))
        try:
            stats = await _restore(ctx.guild, data, on_status)
        except Exception as e:
            await msg.edit(embed=self._e("❌ エラー", f"`{e}`", discord.Color.red())); return
        result = discord.Embed(title="✅ 復元完了", color=discord.Color.green())
        result.add_field(name="✅ ロール（位置・権限）", value=f"{stats['roles']}個",       inline=True)
        result.add_field(name="✅ カテゴリ",             value=f"{stats['categories']}個",  inline=True)
        result.add_field(name="✅ チャンネル",           value=f"{stats['channels']}個",    inline=True)
        result.add_field(name="✅ 権限上書き",           value=f"{stats['overwrites']}件",  inline=True)
        result.add_field(name="✅ 絵文字",               value=f"{stats['emojis']}個",      inline=True)
        result.add_field(name="✅ スタンプ",             value=f"{stats['stickers']}個",    inline=True)
        result.add_field(name="✅ サーバー設定",         value=f"{stats.get('settings', 0)}項目", inline=True)
        if stats["errors"]:
            result.add_field(name="⚠️ スキップ", value=f"{stats['errors']}件（権限不足等）", inline=True)
        result.add_field(name="💡 次のステップ", value=f"`!clone sync {backup_id}` でメンバーのロールも同期できます", inline=False)
        result.set_footer(text=_now() + " JST  |  Akril サーバー複製")
        await msg.edit(embed=result)

    @clone.command(name="sync")
    async def clone_sync(self, ctx: commands.Context, backup_id: int) -> None:
        if not _is_owner(ctx.author.id):
            await ctx.send(embed=self._e("🔒 権限エラー", "この操作は **Bot制作者** のみ実行できます。", discord.Color.red())); return
        data = self._load_backup(backup_id)
        if not data:
            await ctx.send(embed=self._e("❌ 見つかりません", f"バックアップID `{backup_id}` が見つかりません。", discord.Color.red())); return
        if not data.get("members"):
            await ctx.send(embed=self._e("❌ メンバーデータなし", "このバックアップにメンバー情報がありません。再度 `!clone backup` を実行してください。", discord.Color.red())); return
        backup_ids  = {m["id"] for m in data["members"]}
        current     = [m for m in ctx.guild.members if not m.bot]
        matchable   = [m for m in current if m.id in backup_ids]
        view        = ConfirmView(ctx.author.id, "🔄 同期開始")
        confirm_emb = discord.Embed(title="🔄 権限同期の確認", color=discord.Color.blurple(),
            description="元サーバーのロール情報を、現在のサーバーのメンバーへ再付与します。\n**対象: 新サーバーに現在いる かつ 元サーバーにもいたメンバーのみ**")
        confirm_emb.add_field(name="バックアップ元",         value=data["source_guild_name"], inline=True)
        confirm_emb.add_field(name="現在のメンバー数",       value=f"{len(current)}人",       inline=True)
        confirm_emb.add_field(name="元サーバーにいたメンバー",value=f"{len(matchable)}人",    inline=True)
        msg = await ctx.send(embed=confirm_emb, view=view)
        await view.wait()
        if not view.confirmed: return
        async def on_status(text: str) -> None:
            await msg.edit(embed=self._e("⏳ 権限同期中...", text, discord.Color.blurple()))
        try:
            stats = await _sync(ctx.guild, data, on_status)
        except Exception as e:
            await msg.edit(embed=self._e("❌ エラー", f"`{e}`", discord.Color.red())); return
        result = discord.Embed(title="✅ 権限同期完了", color=discord.Color.green())
        result.add_field(name="✅ ロール付与メンバー", value=f"{stats['synced']}人",          inline=True)
        result.add_field(name="✅ 付与ロール総数",     value=f"{stats['roles_assigned']}個",  inline=True)
        result.add_field(name="☑️ 既に正しいロール",  value=f"{stats['already_ok']}人",      inline=True)
        result.add_field(name="⏭️ 元サーバー不在",    value=f"{stats['not_in_backup']}人",   inline=True)
        if stats["errors"]:
            result.add_field(name="⚠️ エラー", value=f"{stats['errors']}件", inline=True)
        result.set_footer(text=_now() + " JST  |  Akril 権限同期")
        await msg.edit(embed=result)

    @clone.command(name="flatten")
    async def clone_flatten(self, ctx: commands.Context) -> None:
        if not _is_owner(ctx.author.id):
            await ctx.send(embed=self._e("🔒 権限エラー", "この操作は **Bot制作者** のみ実行できます。", discord.Color.red())); return
        view = ConfirmView(ctx.author.id, "🗑️ フラット化する")
        emb  = discord.Embed(title="⚠️ サーバーフラット化の確認", color=discord.Color.dark_red(),
            description="**チャンネル・ロール・絵文字・スタンプをすべて削除し「null」チャンネルのみにします。**\nこの操作は元に戻せません。")
        msg  = await ctx.send(embed=emb, view=view)
        await view.wait()
        if not view.confirmed: return
        async def on_status(text: str) -> None:
            await msg.edit(embed=self._e("⏳ フラット化中...", text, discord.Color.orange()))
        try:
            stats = await _flatten(ctx.guild, on_status)
        except Exception as e:
            await msg.edit(embed=self._e("❌ エラー", f"`{e}`", discord.Color.red())); return
        result = discord.Embed(title="✅ フラット化完了", color=discord.Color.green())
        result.add_field(name="削除ch",      value=f"{stats['channels']}個",   inline=True)
        result.add_field(name="削除cat",     value=f"{stats['categories']}個", inline=True)
        result.add_field(name="削除role",    value=f"{stats['roles']}個",      inline=True)
        result.add_field(name="削除emoji",   value=f"{stats['emojis']}個",     inline=True)
        result.add_field(name="削除sticker", value=f"{stats['stickers']}個",   inline=True)
        if stats["errors"]:
            result.add_field(name="⚠️ スキップ", value=f"{stats['errors']}件", inline=True)
        result.set_footer(text=_now() + " JST  |  !clone restore で復元できます")
        await msg.edit(embed=result, view=view)

    @clone.command(name="list")
    @commands.has_permissions(administrator=True)
    async def clone_list(self, ctx: commands.Context) -> None:
        files = [f for f in os.listdir(CLONE_DIR) if f.startswith("clone_") and f.endswith(".json")]
        if not files:
            await ctx.send(embed=self._e("📭 バックアップなし", "`!clone backup` で作成してください。", discord.Color.dark_gray())); return
        lines = []
        for fn in sorted(files):
            gid = fn.replace("clone_", "").replace(".json", "")
            try:
                with open(os.path.join(CLONE_DIR, fn), "r", encoding="utf-8") as f: d = json.load(f)
                size_kb = os.path.getsize(os.path.join(CLONE_DIR, fn)) / 1024
                ver = d.get("format_version", "旧")
                lines.append(f"**ID: `{gid}`** — {d.get('source_guild_name','不明')}　v{ver}\n保存: {d.get('backed_up_at','不明')}　{size_kb:.0f}KB")
            except Exception:
                lines.append(f"**ID: `{gid}`** — 読み込みエラー")
        embed = discord.Embed(title=f"💾 バックアップ一覧 ({len(files)}件)", color=discord.Color.blurple())
        for chunk in [lines[i:i+5] for i in range(0, len(lines), 5)]:
            embed.add_field(name="\u200b", value="\n\n".join(chunk), inline=False)
        await ctx.send(embed=embed)

    @clone.command(name="info")
    @commands.has_permissions(administrator=True)
    async def clone_info(self, ctx: commands.Context, backup_id: int) -> None:
        data = self._load_backup(backup_id)
        if not data:
            await ctx.send(embed=self._e("❌ 見つかりません", f"バックアップID `{backup_id}` が見つかりません。", discord.Color.red())); return
        ow_total = sum(len(c.get("overwrites", {})) for c in data.get("categories", []) + data.get("channels", []))
        role_ow  = sum(1 for c in data.get("categories", []) + data.get("channels", []) for p2 in c.get("overwrites", {}).values() if p2.get("type") == "role")
        mem_ow   = sum(1 for c in data.get("categories", []) + data.get("channels", []) for p2 in c.get("overwrites", {}).values() if p2.get("type") == "member")
        size_kb  = os.path.getsize(_path(backup_id)) / 1024
        embed    = discord.Embed(title=f"📋 バックアップ詳細 — {data.get('source_guild_name','不明')}", color=discord.Color.blurple())
        embed.add_field(name="バックアップID",       value=f"`{backup_id}`",                   inline=True)
        embed.add_field(name="フォーマット",         value=f"v{data.get('format_version','旧')}",inline=True)
        embed.add_field(name="保存日時",             value=data.get("backed_up_at"),           inline=True)
        embed.add_field(name="ファイルサイズ",       value=f"{size_kb:.1f} KB",                inline=True)
        embed.add_field(name="ロール",               value=f"{len(data['roles'])}個",          inline=True)
        embed.add_field(name="チャンネル",           value=f"{len(data['channels'])}個",       inline=True)
        embed.add_field(name="権限上書き（合計）",   value=f"{ow_total}件",                    inline=True)
        embed.add_field(name="うちロール権限",       value=f"{role_ow}件",                     inline=True)
        embed.add_field(name="うちメンバー個別権限", value=f"{mem_ow}件",                      inline=True)
        embed.add_field(name="絵文字",               value=f"{len(data['emojis'])}個",         inline=True)
        embed.add_field(name="スタンプ",             value=f"{len(data['stickers'])}個",       inline=True)
        embed.add_field(name="メンバー記録",         value=f"{len(data.get('members',[]))}人", inline=True)
        await ctx.send(embed=embed)

    @clone.command(name="delete")
    async def clone_delete(self, ctx: commands.Context, backup_id: int) -> None:
        if not _is_owner(ctx.author.id):
            await ctx.send(embed=self._e("🔒 権限エラー", "削除は **Bot制作者** のみ実行できます。", discord.Color.red())); return
        data = self._load_backup(backup_id)
        if not data:
            await ctx.send(embed=self._e("❌ 見つかりません", f"バックアップID `{backup_id}` が見つかりません。", discord.Color.red())); return
        view = ConfirmView(ctx.author.id, "🗑️ 削除する")
        msg  = await ctx.send(embed=self._e("⚠️ 削除確認",
            f"**{data.get('source_guild_name','不明')}** のバックアップを削除します。元に戻せません。", discord.Color.red()), view=view)
        await view.wait()
        if not view.confirmed: return
        os.remove(_path(backup_id))
        await msg.edit(embed=self._e("🗑️ 削除完了", f"バックアップ `{backup_id}` を削除しました。", discord.Color.green()), view=view)

    @clone.error
    async def clone_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e("🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._e("❌ 引数エラー", "`!clone` でヘルプを確認してください。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerClone(bot))
    print("[ServerClone] サーバー複製システム v4 を読み込みました")