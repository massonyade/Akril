"""
Akril — メンバー人数制限システム
設定した上限人数を超えて参加しようとしたメンバーに
DM送信後にキックを実行する。
設定: 管理者 / 有効・無効: Bot制作者のみ
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from utils import create_embed, load_config, write_json_atomic, is_owner_id

LIMIT_DATA_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "member_limit.json"
)

# 持ち主の判定は config.json の owner_ids を使う
JST      = timezone(timedelta(hours=9))

DEFAULT_MESSAGE = (
    "申し訳ありませんが、現在このサーバーは定員に達しているため参加できません。\n"
    "空きが出た際は改めてご参加ください。"
)


# ── データ読み書き ─────────────────────────────────────────────────
def _load() -> dict:
    if not os.path.exists(LIMIT_DATA_PATH):
        return {}
    with open(LIMIT_DATA_PATH, "r", encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return {}


def _save(data: dict) -> None:
    write_json_atomic(LIMIT_DATA_PATH, data, indent=4)


def _guild_cfg(data: dict, guild_id: int) -> dict:
    gid = str(guild_id)
    data.setdefault(gid, {
        "limit":   None,
        "enabled": False,
        "message": DEFAULT_MESSAGE,
    })
    return data[gid]


def _is_owner(user_id: int) -> bool:
    cfg = load_config()
    return is_owner_id(user_id) or user_id in cfg.get("owner_ids", [])


def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class MemberLimit(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _embed(self, title: str, desc: str, color: discord.Color) -> discord.Embed:
        return create_embed(title, desc, color)

    # ── 入室時チェック ─────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        # bot・管理者・サーバーオーナーは除外
        if member.bot:
            return
        if member.guild_permissions.administrator:
            return
        if member.id == member.guild.owner_id:
            return
        if _is_owner(member.id):
            return

        data = _load()
        cfg  = _guild_cfg(data, member.guild.id)

        if not cfg.get("enabled"):
            return
        limit = cfg.get("limit")
        if not limit:
            return

        # 現在のbot除外メンバー数（参加済みの状態でカウント）
        current = sum(1 for m in member.guild.members if not m.bot)

        if current <= limit:
            return

        # ── DM送信（失敗してもキックは続行）──────────────────────
        dm_sent  = False
        dm_error = False

        dm_embed = discord.Embed(
            title="🚫 参加できませんでした",
            description=cfg.get("message", DEFAULT_MESSAGE),
            color=discord.Color.red(),
        )
        dm_embed.add_field(
            name="サーバー",
            value=member.guild.name,
            inline=True,
        )
        dm_embed.add_field(
            name="現在の人数 / 上限",
            value=f"{current}人 / {limit}人",
            inline=True,
        )
        dm_embed.set_footer(text=f"{_now()} JST  |  Akril")
        if member.guild.icon:
            dm_embed.set_thumbnail(url=member.guild.icon.url)

        try:
            await member.send(embed=dm_embed)
            dm_sent = True
        except (discord.Forbidden, discord.HTTPException):
            dm_error = True

        # ── キック実行 ─────────────────────────────────────────────
        try:
            await member.kick(
                reason=f"[Akril 人数制限] 上限 {limit}人 に達しました (現在 {current}人)"
            )
        except discord.Forbidden:
            print(f"[MemberLimit] キック権限なし: {member} ({member.guild.name})")
            return
        except discord.HTTPException as e:
            print(f"[MemberLimit] キックエラー: {e}")
            return

        # ── ゲートキーパーchにログ ────────────────────────────────
        from update._lib import get_main_module
        main  = get_main_module()
        get_gd = getattr(main, "get_guild_data", None)
        if get_gd:
            g_data   = get_gd(member.guild.id)
            log_ch_id = g_data.get("channels", {}).get("gatekeeper")
            if log_ch_id:
                ch = member.guild.get_channel(log_ch_id)
                if isinstance(ch, discord.TextChannel):
                    log_embed = discord.Embed(
                        title="🚫 人数制限キック",
                        color=discord.Color.red(),
                    )
                    log_embed.add_field(
                        name="対象",
                        value=f"<@{member.id}> (`{member.id}`)\n{member.name}",
                        inline=True,
                    )
                    log_embed.add_field(
                        name="人数",
                        value=f"{current}人 / {limit}人",
                        inline=True,
                    )
                    log_embed.add_field(
                        name="DM通知",
                        value="✅ 送信済み" if dm_sent else "❌ DM拒否（記録済み）",
                        inline=True,
                    )
                    log_embed.set_footer(text=_now() + " JST")
                    try:
                        await ch.send(embed=log_embed)
                    except discord.HTTPException:
                        pass

    # ══════════════════════════════════════════════════════════════
    # コマンド
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="limit", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def limit_cmd(self, ctx: commands.Context) -> None:
        data  = _load()
        cfg   = _guild_cfg(data, ctx.guild.id)
        lim   = cfg.get("limit")
        on    = cfg.get("enabled", False)
        cur   = sum(1 for m in ctx.guild.members if not m.bot)

        embed = discord.Embed(
            title="🔢 人数制限 — ヘルプ",
            description=(
                f"**現在の状態:** {'🟢 有効' if on else '🔴 無効'}\n"
                f"**上限人数:** {f'{lim}人' if lim else '未設定'}\n"
                f"**現在の人数:** {cur}人 (bot除く)\n\n"
                "**`!limit set <人数>`** — 上限人数を設定\n"
                "**`!limit remove`** — 上限を解除\n"
                "**`!limit message <テキスト>`** — キック時のDMメッセージを変更\n"
                "**`!limit status`** — 現在の設定を確認\n"
                "**`!limit on`** — 有効化 *(Bot制作者のみ)*\n"
                "**`!limit off`** — 無効化 *(Bot制作者のみ)*"
            ),
            color=discord.Color.blurple(),
        )
        await ctx.send(embed=embed)

    # ── !limit set ────────────────────────────────────────────────
    @limit_cmd.command(name="set")
    @commands.has_permissions(administrator=True)
    async def limit_set(self, ctx: commands.Context, count: int) -> None:
        """上限人数を設定する（管理者）"""
        if count < 1:
            await ctx.send(embed=self._embed("❌ 無効な値", "1以上の人数を指定してください。", discord.Color.red()))
            return

        cur = sum(1 for m in ctx.guild.members if not m.bot)

        data = _load()
        cfg  = _guild_cfg(data, ctx.guild.id)
        cfg["limit"] = count
        _save(data)

        warn = ""
        if cur > count:
            warn = f"\n\n⚠️ 現在の人数 ({cur}人) がすでに上限を超えています。\n有効化後は新規参加者からキック対象になります。"

        await ctx.send(embed=self._embed(
            "✅ 上限人数を設定しました",
            f"上限人数を **{count}人** に設定しました。\n"
            f"現在の人数: {cur}人 / {count}人{warn}\n\n"
            "有効化は `!limit on`（Bot制作者のみ）で行ってください。",
            discord.Color.green(),
        ))

    # ── !limit remove ─────────────────────────────────────────────
    @limit_cmd.command(name="remove")
    @commands.has_permissions(administrator=True)
    async def limit_remove(self, ctx: commands.Context) -> None:
        """上限人数を解除する（管理者）"""
        data = _load()
        cfg  = _guild_cfg(data, ctx.guild.id)
        cfg["limit"]   = None
        cfg["enabled"] = False
        _save(data)
        await ctx.send(embed=self._embed(
            "✅ 上限を解除しました",
            "人数制限を解除しました。自動的に無効化されました。",
            discord.Color.green(),
        ))

    # ── !limit message ────────────────────────────────────────────
    @limit_cmd.command(name="message")
    @commands.has_permissions(administrator=True)
    async def limit_message(self, ctx: commands.Context, *, message: str) -> None:
        """キック時にDMで送るメッセージを変更する（管理者）"""
        if len(message) > 500:
            await ctx.send(embed=self._embed("❌ テキストが長すぎます", "500文字以内で入力してください。", discord.Color.red()))
            return

        data = _load()
        cfg  = _guild_cfg(data, ctx.guild.id)
        cfg["message"] = message
        _save(data)

        await ctx.send(embed=discord.Embed(
            title="✅ DMメッセージを変更しました",
            description=f"**新しいメッセージ:**\n{message}",
            color=discord.Color.green(),
        ))

    # ── !limit status ─────────────────────────────────────────────
    @limit_cmd.command(name="status")
    @commands.has_permissions(administrator=True)
    async def limit_status(self, ctx: commands.Context) -> None:
        """現在の設定を確認する（管理者）"""
        data = _load()
        cfg  = _guild_cfg(data, ctx.guild.id)
        lim  = cfg.get("limit")
        on   = cfg.get("enabled", False)
        cur  = sum(1 for m in ctx.guild.members if not m.bot)
        msg  = cfg.get("message", DEFAULT_MESSAGE)

        # 人数バー
        if lim:
            ratio  = min(cur / lim, 1.0)
            filled = round(ratio * 10)
            bar    = "█" * filled + "░" * (10 - filled)
            bar_str = f"`[{bar}]` {cur} / {lim}人 ({ratio*100:.1f}%)"
        else:
            bar_str = "上限未設定"

        embed = discord.Embed(
            title="🔢 人数制限 — 現在の設定",
            color=discord.Color.green() if on else discord.Color.dark_gray(),
        )
        embed.add_field(name="状態",         value="🟢 有効" if on else "🔴 無効", inline=True)
        embed.add_field(name="上限人数",     value=f"{lim}人" if lim else "未設定",   inline=True)
        embed.add_field(name="現在の人数",   value=f"{cur}人 (bot除く)",               inline=True)
        embed.add_field(name="充填率",       value=bar_str, inline=False)
        embed.add_field(
            name="キック時DMメッセージ",
            value=f"```\n{msg[:200]}{'...' if len(msg)>200 else ''}\n```",
            inline=False,
        )
        embed.add_field(
            name="免除対象",
            value="管理者 / サーバーオーナー / Bot制作者 / bot",
            inline=False,
        )
        embed.set_footer(text=_now() + " JST")
        await ctx.send(embed=embed)

    # ── !limit on（Bot制作者のみ）────────────────────────────────
    @limit_cmd.command(name="on")
    async def limit_on(self, ctx: commands.Context) -> None:
        """人数制限を有効化する（Bot制作者のみ）"""
        if not _is_owner(ctx.author.id):
            await ctx.send(embed=self._embed("🔒 権限エラー", "有効化は **Bot制作者** のみ実行できます。", discord.Color.red()))
            return

        data = _load()
        cfg  = _guild_cfg(data, ctx.guild.id)

        if not cfg.get("limit"):
            await ctx.send(embed=self._embed(
                "❌ 上限未設定",
                "先に `!limit set <人数>` で上限人数を設定してください。",
                discord.Color.red(),
            ))
            return

        if cfg.get("enabled"):
            await ctx.send(embed=self._embed("⚠️ 既に有効", "人数制限はすでに有効です。", discord.Color.orange()))
            return

        cfg["enabled"] = True
        _save(data)

        cur = sum(1 for m in ctx.guild.members if not m.bot)
        lim = cfg["limit"]

        await ctx.send(embed=self._embed(
            "🟢 人数制限を有効化しました",
            f"上限: **{lim}人**　現在: **{cur}人**\n"
            f"今後 {lim}人 を超えて参加したメンバーはDM送信後にキックされます。",
            discord.Color.green(),
        ))

    # ── !limit off（Bot制作者のみ）───────────────────────────────
    @limit_cmd.command(name="off")
    async def limit_off(self, ctx: commands.Context) -> None:
        """人数制限を無効化する（Bot制作者のみ）"""
        if not _is_owner(ctx.author.id):
            await ctx.send(embed=self._embed("🔒 権限エラー", "無効化は **Bot制作者** のみ実行できます。", discord.Color.red()))
            return

        data = _load()
        cfg  = _guild_cfg(data, ctx.guild.id)

        if not cfg.get("enabled"):
            await ctx.send(embed=self._embed("⚠️ 既に無効", "人数制限はすでに無効です。", discord.Color.orange()))
            return

        cfg["enabled"] = False
        _save(data)

        await ctx.send(embed=self._embed(
            "🔴 人数制限を無効化しました",
            "人数制限を無効化しました。設定（上限人数・メッセージ）は保持されます。",
            discord.Color.dark_gray(),
        ))

    # ── エラーハンドラ ────────────────────────────────────────────
    @limit_cmd.error
    async def limit_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._embed("🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red()))
        elif isinstance(error, commands.BadArgument):
            await ctx.send(embed=self._embed("❌ 引数エラー", "人数は整数で指定してください。\n例: `!limit set 100`", discord.Color.red()))
        elif isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(embed=self._embed("❌ 引数不足", "使い方: `!limit set <人数>`", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MemberLimit(bot))
    print("[MemberLimit] メンバー人数制限システムを読み込みました")