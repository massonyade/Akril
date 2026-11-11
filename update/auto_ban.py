"""
Akril — 自動BANシステム

入室時に自動BANリストを照合し、対象ユーザーを即時BANする。
BAN実行前にDMで理由を通知し、BAN理由は管理者のみ閲覧可能にする。

通知の流れ:
  1. 対象ユーザーにDMで「自動BAN通知」を送信（理由は非表示）
  2. 1秒待機してDMの配信を確保
  3. BAN実行（Discord監査ログには理由を記録 → 管理者のみ閲覧可）
  4. ゲートキーパーchに管理者向け詳細ログを送信
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from utils import create_embed, read_json_or_bak, write_json_atomic

BAN_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ban_list.json")
JST      = timezone(timedelta(hours=9))


# ── データ読み書き ─────────────────────────────────────────────────
def _load() -> dict:
    return read_json_or_bak(BAN_PATH, {})

def _save(data: dict) -> None:
    write_json_atomic(BAN_PATH, data, indent=4)

def _entries(data: dict, guild_id: int) -> list[dict]:
    return data.setdefault(str(guild_id), {}).setdefault("entries", [])

def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")


# ── 照合ヘルパー ──────────────────────────────────────────────────
def _find_entry(entries: list[dict], member: discord.Member) -> dict | None:
    """IDまたは名前でBANリストを照合する"""
    for e in entries:
        if e.get("id") and e["id"] == member.id:
            return e
        ename = (e.get("name") or "").lower()
        if ename and ename in (
            member.name.lower(),
            member.display_name.lower(),
            (member.global_name or "").lower(),
        ):
            return e
    return None


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class AutoBan(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    # ── 入室時の自動BAN処理 ───────────────────────────────────────
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            return

        data    = _load()
        entries = _entries(data, member.guild.id)
        entry   = _find_entry(entries, member)
        if not entry:
            return

        internal_reason = entry.get("reason") or "理由なし"
        guild_name      = member.guild.name

        # ── Step 1: DM通知（ユーザー向け・理由は非表示）────────
        dm_embed = discord.Embed(
            title="🔨 自動Banのお知らせ",
            description=(
                f"あなたは **{guild_name}** から自動BanによりBanされました\n\n"
                f"**{guild_name}** はAkrilの自動Banリストに含まれていました\n"
                f"このサーバーには入れません"
            ),
            color=discord.Color.dark_red(),
        )
        dm_embed.set_footer(text=_now() + " JST  |  Akril 自動BAN")

        dm_sent = False
        try:
            await member.send(embed=dm_embed)
            dm_sent = True
        except (discord.Forbidden, discord.HTTPException):
            pass   # DMが拒否されている場合は無視してBANを続行

        # DM配信を確保するため少し待機
        if dm_sent:
            await asyncio.sleep(1)

        # ── Step 2: BAN実行（監査ログ用理由は管理者のみ閲覧可）─
        # Discord の監査ログは manage_guild 権限を持つ管理者のみが閲覧可能
        # → 一般ユーザーには見えないため、ここに実際の理由を記録してよい
        audit_reason = f"[Akril 自動BAN] {internal_reason}"
        ban_ok = False
        try:
            await member.ban(reason=audit_reason, delete_message_days=0)
            ban_ok = True
        except discord.Forbidden:
            pass
        except discord.HTTPException:
            pass

        # ── Step 3: 管理者向けゲートキーパーログ ────────────────
        from utils import load_json
        data_store = load_json("data.json", {})
        g_data     = data_store.get(str(member.guild.id), {})
        gk_ch_id   = g_data.get("channels", {}).get("gatekeeper")
        if gk_ch_id:
            gk_ch = member.guild.get_channel(int(gk_ch_id))
            if isinstance(gk_ch, discord.TextChannel):
                log_embed = discord.Embed(
                    title="🔨 自動BAN 実行ログ",
                    color=discord.Color.dark_red() if ban_ok else discord.Color.orange(),
                )
                log_embed.add_field(
                    name="対象ユーザー",
                    value=f"{member.mention}\n`{member.name}` / ID: `{member.id}`",
                    inline=True,
                )
                log_embed.add_field(
                    name="BAN結果",
                    value="✅ BAN成功" if ban_ok else "❌ BAN失敗（権限不足）",
                    inline=True,
                )
                log_embed.add_field(
                    name="DM通知",
                    value="✅ 送信成功" if dm_sent else "❌ DM拒否",
                    inline=True,
                )
                log_embed.add_field(
                    name="🔒 BAN理由（管理者のみ閲覧）",
                    value=internal_reason,
                    inline=False,
                )
                log_embed.set_footer(text=_now() + " JST  |  Akril 自動BAN  |  この情報は管理者のみ閲覧できます")
                try:
                    await gk_ch.send(embed=log_embed)
                except (discord.Forbidden, discord.HTTPException):
                    pass

    # ══════════════════════════════════════════════════════════════
    # コマンド群
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="autoban", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def autoban(self, ctx: commands.Context) -> None:
        data    = _load()
        entries = _entries(data, ctx.guild.id)
        await ctx.send(embed=discord.Embed(
            title="🔨 自動BANシステム — ヘルプ",
            description=(
                "メンバー入室時にBANリストを照合し、対象を自動BANします。\n"
                "BANの前にDMで通知し、BAN理由は管理者のみ閲覧可能です。\n\n"
                f"**現在の登録数:** {len(entries)} 件\n\n"
                "**`!autoban add <ID/名前> [理由]`** — BANリストに追加\n"
                "**`!autoban remove <ID/名前>`** — BANリストから削除\n"
                "**`!autoban list`** — 登録一覧を表示"
            ),
            color=discord.Color.dark_red(),
        ))

    # ── add ───────────────────────────────────────────────────────
    @autoban.command(name="add")
    @commands.has_permissions(administrator=True)
    async def autoban_add(
        self, ctx: commands.Context, target: str, *, reason: str = "理由なし"
    ) -> None:
        """BANリストにユーザーを追加する（ID・ユーザー名・表示名に対応）"""
        data    = _load()
        entries = _entries(data, ctx.guild.id)

        # ID として解析できるか試す
        entry: dict = {}
        member: discord.Member | None = None

        if target.isdigit():
            uid    = int(target)
            member = ctx.guild.get_member(uid)
            entry  = {"id": uid, "name": member.name if member else f"ID:{uid}", "reason": reason}
        else:
            # 名前で検索
            tl = target.lower()
            member = discord.utils.find(
                lambda m: m.name.lower() == tl
                or m.display_name.lower() == tl
                or (m.global_name or "").lower() == tl,
                ctx.guild.members,
            )
            entry = {
                "id":     member.id   if member else None,
                "name":   member.name if member else target,
                "reason": reason,
            }

        # 重複チェック
        for e in entries:
            if (entry.get("id") and e.get("id") == entry["id"]) or \
               (e.get("name", "").lower() == entry["name"].lower()):
                await ctx.send(embed=self._e(
                    "⚠️ 既に登録済み",
                    f"`{entry['name']}` はすでにBANリストに登録されています。",
                    discord.Color.orange(),
                ))
                return

        entries.append(entry)
        _save(data)

        # 在籍中のメンバーは即時BAN（DM通知付き）
        if member and member in ctx.guild.members:
            asyncio.ensure_future(self._immediate_ban(ctx.guild, member, reason))
            extra = f"\n\n⚡ **{member.mention} が現在サーバーにいるため即時BANを実行します。**"
        else:
            extra = ""

        embed = discord.Embed(
            title="✅ BANリストに追加しました",
            color=discord.Color.green(),
        )
        embed.add_field(
            name="対象",
            value=f"`{entry['name']}`" + (f" (ID: `{entry['id']}`)" if entry.get("id") else ""),
            inline=True,
        )
        embed.add_field(name="🔒 BAN理由（管理者のみ）", value=reason, inline=False)
        if extra:
            embed.description = extra
        await ctx.send(embed=embed)

    async def _immediate_ban(
        self, guild: discord.Guild, member: discord.Member, reason: str
    ) -> None:
        """即時BANの処理（DM通知 → 待機 → BAN）"""
        # DM通知
        try:
            dm_embed = discord.Embed(
                title="🔨 自動Banのお知らせ",
                description=(
                    f"あなたは **{guild.name}** から自動BanによりBanされました\n\n"
                    f"**{guild.name}** はAkrilの自動Banリストに含まれていました\n"
                    f"このサーバーには入れません"
                ),
                color=discord.Color.dark_red(),
            )
            dm_embed.set_footer(text=_now() + " JST  |  Akril 自動BAN")
            await member.send(embed=dm_embed)
            await asyncio.sleep(1)
        except (discord.Forbidden, discord.HTTPException):
            pass
        # BAN
        try:
            await member.ban(reason=f"[Akril 自動BAN] {reason}", delete_message_days=0)
        except (discord.Forbidden, discord.HTTPException):
            pass

    # ── remove ────────────────────────────────────────────────────
    @autoban.command(name="remove")
    @commands.has_permissions(administrator=True)
    async def autoban_remove(self, ctx: commands.Context, *, target: str) -> None:
        """BANリストからユーザーを削除する"""
        data    = _load()
        entries = _entries(data, ctx.guild.id)
        tl      = target.lower()

        removed = None
        new_entries = []
        for e in entries:
            match = (
                (target.isdigit() and e.get("id") == int(target)) or
                (e.get("name", "").lower() == tl)
            )
            if match and removed is None:
                removed = e
            else:
                new_entries.append(e)

        if removed is None:
            await ctx.send(embed=self._e(
                "❌ 見つかりません",
                f"`{target}` はBANリストに登録されていません。",
                discord.Color.red(),
            ))
            return

        data[str(ctx.guild.id)]["entries"] = new_entries
        _save(data)
        await ctx.send(embed=self._e(
            "✅ BANリストから削除しました",
            f"`{removed.get('name', target)}` を削除しました。",
            discord.Color.green(),
        ))

    # ── list ──────────────────────────────────────────────────────
    @autoban.command(name="list")
    @commands.has_permissions(administrator=True)
    async def autoban_list(self, ctx: commands.Context) -> None:
        """BANリストの一覧を表示する（管理者のみ）"""
        data    = _load()
        entries = _entries(data, ctx.guild.id)

        if not entries:
            await ctx.send(embed=self._e(
                "📭 BANリストが空です",
                "`!autoban add <ID/名前> [理由]` で追加してください。",
                discord.Color.dark_gray(),
            ))
            return

        embed = discord.Embed(
            title=f"🔨 自動BANリスト — {len(entries)} 件",
            description="🔒 この一覧は管理者のみが閲覧できます。",
            color=discord.Color.dark_red(),
        )
        for i, e in enumerate(entries, 1):
            name   = e.get("name", "不明")
            uid    = e.get("id")
            reason = e.get("reason", "理由なし")
            val    = f"名前: `{name}`"
            if uid:
                val += f"\nID: `{uid}`"
            val += f"\n🔒 理由: {reason}"
            embed.add_field(name=f"#{i}", value=val, inline=True)

        await ctx.send(embed=embed)

    # ── エラーハンドラ ────────────────────────────────────────────
    @autoban.error
    async def autoban_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e(
                "🔒 権限エラー",
                "このコマンドには **管理者** 権限が必要です。",
                discord.Color.red(),
            ))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._e(
                "❌ 引数エラー",
                "使い方: `!autoban add <ID/名前> [理由]`\n`!autoban` でヘルプを確認してください。",
                discord.Color.red(),
            ))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AutoBan(bot))
    print("[AutoBan] 自動BANシステムを読み込みました")