"""
Akril — 警告・制裁システム
!wn コマンドでユーザーへの警告・タイムアウト・BANを管理。
DMで警告通知、DM拒否の場合はエラーを記録して内部処理は続行。
警告レポートを warn_records.json に保存。
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from utils import create_embed, load_config, write_json_atomic

WARN_DATA_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "warn_records.json"
)

JST = timezone(timedelta(hours=9))

# ── デフォルト設定 ─────────────────────────────────────────────────
DEFAULT_SETTINGS: dict = {
    "timeout_at":              3,     # 何回目の警告でタイムアウト
    "ban_at":                  5,     # 何回目の警告でBAN
    "timeout_duration_min":    60,    # 初回タイムアウト時間（分）
    "repeat_timeout_min":      1440,  # 2回目以降のタイムアウト時間（分）
    "log_channel_id":          None,  # 警告ログ送信先ch
}


# ── データ読み書き ─────────────────────────────────────────────────
def _load() -> dict:
    if not os.path.exists(WARN_DATA_PATH):
        return {}
    with open(WARN_DATA_PATH, "r", encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return {}


def _save(data: dict) -> None:
    write_json_atomic(WARN_DATA_PATH, data, indent=4)


def _guild(data: dict, guild_id: int) -> dict:
    gid = str(guild_id)
    data.setdefault(gid, {"settings": dict(DEFAULT_SETTINGS), "users": {}})
    data[gid].setdefault("settings", dict(DEFAULT_SETTINGS))
    data[gid].setdefault("users", {})
    for k, v in DEFAULT_SETTINGS.items():
        data[gid]["settings"].setdefault(k, v)
    return data[gid]


def _user(guild_data: dict, user_id: int) -> dict:
    uid = str(user_id)
    guild_data["users"].setdefault(uid, {"count": 0, "timeout_count": 0, "history": []})
    return guild_data["users"][uid]


def _now_str() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")


# ── 処罰判定 ──────────────────────────────────────────────────────
def _judge_punishment(
    count: int, timeout_count: int, settings: dict
) -> tuple[str, int | None]:
    """
    戻り値: (punishment_label, timeout_minutes or None)
    punishment_label: "警告" | "タイムアウト Xh Ym" | "BAN"
    """
    ban_at     = settings["ban_at"]
    timeout_at = settings["timeout_at"]

    if count >= ban_at:
        return "BAN", None
    if count >= timeout_at:
        # 2回目以降のタイムアウトは長め
        duration = (
            settings["repeat_timeout_min"]
            if timeout_count >= 1
            else settings["timeout_duration_min"]
        )
        h, m = divmod(duration, 60)
        label = f"タイムアウト {h}h" + (f" {m}m" if m else "")
        return label, duration
    return "警告", None


def _remaining_str(count: int, settings: dict) -> str:
    timeout_at = settings["timeout_at"]
    ban_at     = settings["ban_at"]

    if count >= ban_at:
        return "⛔ **BAN済み**"
    if count >= timeout_at:
        remaining_ban = ban_at - count
        return f"あと **{remaining_ban}回** で BAN"
    remaining_to  = timeout_at - count
    remaining_ban = ban_at - count
    return f"あと **{remaining_to}回** でタイムアウト / あと **{remaining_ban}回** で BAN"


# ── Cog ───────────────────────────────────────────────────────────
class WarnSystem(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._owner_ids: set[int] = set(load_config().get("owner_ids", []))

    def _is_owner(self, user_id: int) -> bool:
        return user_id in self._owner_ids

    def _embed(self, title: str, desc: str, color: discord.Color) -> discord.Embed:
        return create_embed(title, desc, color)

    async def _send_log(
        self,
        guild: discord.Guild,
        settings: dict,
        embed: discord.Embed,
    ) -> None:
        """警告ログをログchに送信"""
        log_ch_id = settings.get("log_channel_id")
        if not log_ch_id:
            return
        ch = guild.get_channel(int(log_ch_id))
        if isinstance(ch, discord.TextChannel):
            try:
                await ch.send(embed=embed)
            except discord.HTTPException:
                pass

    # ── !wn メインコマンド ────────────────────────────────────────
    @commands.group(name="wn", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def wn(self, ctx: commands.Context, member: discord.Member, *, reason: str = "理由なし") -> None:
        """ユーザーに警告を発行する"""

        # 管理者への警告はブロック
        if member.guild_permissions.administrator:
            await ctx.send(embed=self._embed("❌ 対象エラー", "管理者に警告を発行することはできません。", discord.Color.red()))
            return
        if member.bot:
            await ctx.send(embed=self._embed("❌ 対象エラー", "botに警告を発行することはできません。", discord.Color.red()))
            return

        data       = _load()
        gd         = _guild(data, ctx.guild.id)
        settings   = gd["settings"]
        ud         = _user(gd, member.id)

        # カウント加算
        ud["count"] += 1
        count = ud["count"]

        # 処罰判定
        punishment, timeout_min = _judge_punishment(
            count, ud.get("timeout_count", 0), settings
        )

        remaining = _remaining_str(count, settings)

        # ── DM送信 ────────────────────────────────────────────────
        dm_sent  = False
        dm_error = False

        dm_embed = discord.Embed(
            title="⚠️ 警告を受けました",
            description=(
                f"**サーバー:** {ctx.guild.name}\n"
                f"**理由:** {reason}\n"
                f"**処罰:** {punishment}\n"
                f"**警告回数:** {count}回目\n"
                f"**次の制裁まで:** {remaining}\n\n"
                "規約・ルールをご確認ください。"
            ),
            color=discord.Color.orange(),
        )
        dm_embed.set_footer(text=f"{_now_str()} JST")

        try:
            await member.send(embed=dm_embed)
            dm_sent = True
        except (discord.Forbidden, discord.HTTPException):
            # DM拒否 or エラー → 記録のみ、処理は続行
            dm_error = True

        # ── 処罰実行 ──────────────────────────────────────────────
        punished  = True
        puni_note = ""

        if punishment == "BAN":
            try:
                await member.ban(reason=f"[Akril WarnSystem] 警告{count}回: {reason}", delete_message_days=0)
            except discord.Forbidden:
                puni_note = "⚠️ BANの権限がありません。"
                punished  = False

        elif timeout_min is not None:
            ud["timeout_count"] = ud.get("timeout_count", 0) + 1
            try:
                await member.timeout(
                    timedelta(minutes=timeout_min),
                    reason=f"[Akril WarnSystem] 警告{count}回: {reason}",
                )
            except discord.Forbidden:
                puni_note = "⚠️ タイムアウトの権限がありません。"
                punished  = False

        # ── レコード保存 ──────────────────────────────────────────
        record = {
            "id":               str(uuid.uuid4())[:8],
            "warned_by_id":     ctx.author.id,
            "warned_by_name":   str(ctx.author),
            "warned_user_id":   member.id,
            "warned_user_name": str(member),
            "reason":           reason,
            "punishment":       punishment,
            "timestamp":        _now_str(),
            "dm_sent":          dm_sent,
            "dm_error":         dm_error,
            "warn_count_at_issue": count,
            "remaining":        remaining,
            "puni_note":        puni_note,
        }
        ud["history"].append(record)
        _save(data)

        # ── チャンネル応答 ────────────────────────────────────────
        color = (
            discord.Color.dark_red()   if punishment == "BAN"
            else discord.Color.red()   if timeout_min
            else discord.Color.orange()
        )

        resp_embed = discord.Embed(
            title=f"⚠️ 警告を発行しました — {punishment}",
            color=color,
        )
        resp_embed.add_field(
            name="対象",
            value=f"{member.mention} (`{member.id}`)",
            inline=True,
        )
        resp_embed.add_field(
            name="発行者",
            value=ctx.author.mention,
            inline=True,
        )
        resp_embed.add_field(
            name="警告回数",
            value=f"**{count}回目**",
            inline=True,
        )
        resp_embed.add_field(name="理由",      value=reason,    inline=False)
        resp_embed.add_field(name="処罰",      value=punishment, inline=True)
        resp_embed.add_field(
            name="DM通知",
            value="✅ 送信済み" if dm_sent else "❌ DM拒否（内部記録済み）",
            inline=True,
        )
        resp_embed.add_field(name="次の制裁まで", value=remaining, inline=False)
        if puni_note:
            resp_embed.add_field(name="⚠️ 注意", value=puni_note, inline=False)
        resp_embed.set_footer(text=f"記録ID: {record['id']}  |  {record['timestamp']} JST")

        await ctx.send(embed=resp_embed)
        await self._send_log(ctx.guild, settings, resp_embed)

    # ── !wn list ─────────────────────────────────────────────────
    @wn.command(name="list")
    @commands.has_permissions(administrator=True)
    async def wn_list(self, ctx: commands.Context, member: discord.Member) -> None:
        """ユーザーの警告履歴を表示"""
        data = _load()
        gd   = _guild(data, ctx.guild.id)
        ud   = gd["users"].get(str(member.id))

        if not ud or not ud["history"]:
            await ctx.send(embed=self._embed(
                "📋 警告履歴",
                f"{member.mention} の警告履歴はありません。",
                discord.Color.green(),
            ))
            return

        settings  = gd["settings"]
        count     = ud["count"]
        remaining = _remaining_str(count, settings)

        embed = discord.Embed(
            title=f"📋 警告履歴 — {member.display_name}",
            description=(
                f"**累計警告回数:** {count}回\n"
                f"**タイムアウト回数:** {ud.get('timeout_count', 0)}回\n"
                f"**次の制裁まで:** {remaining}"
            ),
            color=discord.Color.orange(),
        )
        embed.set_thumbnail(url=member.display_avatar.url)

        # 最新5件を表示
        for rec in reversed(ud["history"][-5:]):
            dm_str  = "✅" if rec.get("dm_sent") else "❌DM拒否"
            embed.add_field(
                name=f"#{rec['id']}  {rec['timestamp']}",
                value=(
                    f"**理由:** {rec['reason']}\n"
                    f"**処罰:** {rec['punishment']}　"
                    f"**発行者:** {rec['warned_by_name']}　"
                    f"**DM:** {dm_str}"
                ),
                inline=False,
            )
        if len(ud["history"]) > 5:
            embed.set_footer(text=f"最新5件を表示 / 全{len(ud['history'])}件")

        await ctx.send(embed=embed)

    # ── !wn remove ────────────────────────────────────────────────
    @wn.command(name="remove")
    @commands.has_permissions(administrator=True)
    async def wn_remove(self, ctx: commands.Context, member: discord.Member, count: int = 1) -> None:
        """ユーザーの警告カウントを指定数減らす"""
        if count < 1:
            await ctx.send(embed=self._embed("❌ 無効", "1以上の回数を指定してください。", discord.Color.red()))
            return

        data = _load()
        gd   = _guild(data, ctx.guild.id)
        ud   = _user(gd, member.id)

        before     = ud["count"]
        ud["count"] = max(0, ud["count"] - count)
        _save(data)

        await ctx.send(embed=self._embed(
            "✅ 警告を削減しました",
            f"{member.mention} の警告回数を **{before}回 → {ud['count']}回** に変更しました。",
            discord.Color.green(),
        ))

    # ── !wn reset ─────────────────────────────────────────────────
    @wn.command(name="reset")
    @commands.has_permissions(administrator=True)
    async def wn_reset(self, ctx: commands.Context, member: discord.Member) -> None:
        """ユーザーの警告カウントを0にリセット（履歴は保持）"""
        data = _load()
        gd   = _guild(data, ctx.guild.id)
        ud   = _user(gd, member.id)

        ud["count"]         = 0
        ud["timeout_count"] = 0
        _save(data)

        await ctx.send(embed=self._embed(
            "✅ カウントをリセットしました",
            f"{member.mention} の警告カウントを **0** にリセットしました。\n"
            "（警告履歴は保持されます）",
            discord.Color.green(),
        ))

    # ── !wn clear（Bot制作者専用）────────────────────────────────
    @wn.command(name="clear")
    async def wn_clear(self, ctx: commands.Context, member: discord.Member) -> None:
        """警告カウント・タイムアウトカウントを完全リセット（Bot制作者専用）"""
        if not self._is_owner(ctx.author.id):
            await ctx.send(embed=self._embed(
                "🔒 権限エラー",
                "このコマンドは **Bot制作者** のみ使用できます。",
                discord.Color.red(),
            ))
            return

        data = _load()
        gd   = _guild(data, ctx.guild.id)
        ud   = _user(gd, member.id)

        before_count   = ud["count"]
        before_timeout = ud.get("timeout_count", 0)
        ud["count"]         = 0
        ud["timeout_count"] = 0
        _save(data)

        await ctx.send(embed=self._embed(
            "🔧 完全リセット完了（Bot制作者権限）",
            f"{member.mention} の全カウントをリセットしました。\n\n"
            f"警告回数: **{before_count}回 → 0回**\n"
            f"タイムアウト回数: **{before_timeout}回 → 0回**\n"
            "（警告履歴は保持されます）",
            discord.Color.blurple(),
        ))

    # ── !wn status ────────────────────────────────────────────────
    @wn.command(name="status")
    @commands.has_permissions(administrator=True)
    async def wn_status(self, ctx: commands.Context) -> None:
        """サーバーの警告設定と統計を表示"""
        data     = _load()
        gd       = _guild(data, ctx.guild.id)
        settings = gd["settings"]
        users    = gd["users"]

        total_warns = sum(u.get("count", 0) for u in users.values())
        warned_users = len([u for u in users.values() if u.get("count", 0) > 0])

        log_id = settings.get("log_channel_id")
        to_min = settings["timeout_duration_min"]
        rp_min = settings["repeat_timeout_min"]
        to_h, to_m = divmod(to_min, 60)
        rp_h, rp_m = divmod(rp_min, 60)

        embed = discord.Embed(
            title="⚠️ 警告システム — 設定",
            description=(
                f"**タイムアウト発動:** {settings['timeout_at']}回目\n"
                f"**BAN発動:** {settings['ban_at']}回目\n"
                f"**初回タイムアウト時間:** {to_h}h" + (f" {to_m}m" if to_m else "") + "\n"
                f"**2回目以降:** {rp_h}h" + (f" {rp_m}m" if rp_m else "") + "\n"
                f"**ログch:** {f'<#{log_id}>' if log_id else '未設定'}\n\n"
                f"**警告済みユーザー数:** {warned_users}人\n"
                f"**累計警告数:** {total_warns}回"
            ),
            color=discord.Color.orange(),
        )
        await ctx.send(embed=embed)

    # ── !wn config ────────────────────────────────────────────────
    @wn.group(name="config", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def wn_config(self, ctx: commands.Context) -> None:
        await ctx.send(embed=self._embed(
            "⚙️ 警告設定 — ヘルプ",
            "**`!wn config timeout <回数>`** — タイムアウトする警告回数を設定\n"
            "**`!wn config ban <回数>`** — BANする警告回数を設定\n"
            "**`!wn config duration <分>`** — 初回タイムアウト時間を設定\n"
            "**`!wn config repeat <分>`** — 2回目以降のタイムアウト時間を設定\n"
            "**`!wn config log #ch`** — 警告ログchを設定",
            discord.Color.blurple(),
        ))

    @wn_config.command(name="timeout")
    @commands.has_permissions(administrator=True)
    async def wn_cfg_timeout(self, ctx: commands.Context, count: int) -> None:
        if count < 1:
            await ctx.send(embed=self._embed("❌ 無効", "1以上の値を指定してください。", discord.Color.red()))
            return
        data = _load()
        gd   = _guild(data, ctx.guild.id)
        gd["settings"]["timeout_at"] = count
        _save(data)
        await ctx.send(embed=self._embed("✅ 設定変更", f"タイムアウト発動を **{count}回目** に設定しました。", discord.Color.green()))

    @wn_config.command(name="ban")
    @commands.has_permissions(administrator=True)
    async def wn_cfg_ban(self, ctx: commands.Context, count: int) -> None:
        if count < 1:
            await ctx.send(embed=self._embed("❌ 無効", "1以上の値を指定してください。", discord.Color.red()))
            return
        data = _load()
        gd   = _guild(data, ctx.guild.id)
        gd["settings"]["ban_at"] = count
        _save(data)
        await ctx.send(embed=self._embed("✅ 設定変更", f"BAN発動を **{count}回目** に設定しました。", discord.Color.green()))

    @wn_config.command(name="duration")
    @commands.has_permissions(administrator=True)
    async def wn_cfg_duration(self, ctx: commands.Context, minutes: int) -> None:
        if minutes < 1:
            await ctx.send(embed=self._embed("❌ 無効", "1以上の分数を指定してください。", discord.Color.red()))
            return
        data = _load()
        gd   = _guild(data, ctx.guild.id)
        gd["settings"]["timeout_duration_min"] = minutes
        _save(data)
        h, m = divmod(minutes, 60)
        await ctx.send(embed=self._embed("✅ 設定変更", f"初回タイムアウト時間を **{h}h {m}m** に設定しました。", discord.Color.green()))

    @wn_config.command(name="repeat")
    @commands.has_permissions(administrator=True)
    async def wn_cfg_repeat(self, ctx: commands.Context, minutes: int) -> None:
        if minutes < 1:
            await ctx.send(embed=self._embed("❌ 無効", "1以上の分数を指定してください。", discord.Color.red()))
            return
        data = _load()
        gd   = _guild(data, ctx.guild.id)
        gd["settings"]["repeat_timeout_min"] = minutes
        _save(data)
        h, m = divmod(minutes, 60)
        await ctx.send(embed=self._embed("✅ 設定変更", f"2回目以降のタイムアウト時間を **{h}h {m}m** に設定しました。", discord.Color.green()))

    @wn_config.command(name="log")
    @commands.has_permissions(administrator=True)
    async def wn_cfg_log(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        data = _load()
        gd   = _guild(data, ctx.guild.id)
        gd["settings"]["log_channel_id"] = channel.id
        _save(data)
        await ctx.send(embed=self._embed("✅ 設定変更", f"警告ログchを {channel.mention} に設定しました。", discord.Color.green()))

    # ── エラーハンドラ ────────────────────────────────────────────
    @wn.error
    async def wn_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._embed("🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red()))
        elif isinstance(error, commands.MemberNotFound):
            await ctx.send(embed=self._embed("❌ メンバーが見つかりません", "正しいメンションまたはIDを指定してください。", discord.Color.red()))
        elif isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(embed=self._embed(
                "❌ 引数不足",
                "使い方: `!wn @ユーザー [理由]`\n\n"
                "**サブコマンド一覧:**\n"
                "`!wn list @user` — 警告履歴を表示\n"
                "`!wn remove @user [回数]` — 警告を削減\n"
                "`!wn reset @user` — カウントを0にリセット\n"
                "`!wn clear @user` — 完全リセット（Bot制作者専用）\n"
                "`!wn status` — 設定と統計を表示\n"
                "`!wn config` — 設定変更",
                discord.Color.red(),
            ))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(WarnSystem(bot))
    print("[WarnSystem] 警告・制裁システムを読み込みました")