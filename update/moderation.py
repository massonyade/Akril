"""
Akril — 基本モデレーション (BAN / キック / タイムアウト)   [v4]

なぜ追加したか:
  v3 まで Akril には「この人を今すぐ処分する」直接的なコマンドが無かった。
  タイムアウトは warn_system の警告回数が閾値に達したときと、
  bot.py のアンチスパム／アンチレイドの自動処理でしか発生しなかった。

  そのため `!do 〇〇さんを1時間タイムアウト` のような自然な指示に対して
  対応するコマンドが存在せず、AI が「タイムアウト」「1時間」という語だけに反応して
  `!wn config duration 60`（サーバー全体の設定変更）を選ぶ事故が起きていた。
  素直なコマンドを用意すれば、AI は迷わず正しいものを選べる。

コマンド（すべて管理者）:
  !ban @user [理由]              — BAN（DM通知つき）
  !ban @user --days 7 [理由]     — 直近7日のメッセージも削除してBAN
  !unban <ユーザーID> [理由]      — BAN解除
  !kick @user [理由]             — キック（DM通知つき）
  !timeout @user <期間> [理由]   — タイムアウト（例: 30m / 1h / 2d）
  !untimeout @user [理由]        — タイムアウト解除

期間の書き方:
  30m / 90分 / 1h / 2時間 / 3d / 1日 / 数字だけなら分として扱う
  Discord の上限は 28日。
"""
from __future__ import annotations

import re
from datetime import timedelta

import discord
from discord.ext import commands

from utils import create_embed
from update.audit_log import record

MAX_TIMEOUT_DAYS = 28          # Discord 側の上限
DEFAULT_REASON = "理由の記載なし"

_DURATION_RE = re.compile(
    r"(?P<num>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>秒|分|時間|時|日|週間|週|s|sec|m|min|h|hr|hour|d|day|w|week)?",
    re.I,
)
_UNIT_SECONDS = {
    "秒": 1, "s": 1, "sec": 1,
    "分": 60, "m": 60, "min": 60,
    "時間": 3600, "時": 3600, "h": 3600, "hr": 3600, "hour": 3600,
    "日": 86400, "d": 86400, "day": 86400,
    "週間": 604800, "週": 604800, "w": 604800, "week": 604800,
}


def parse_duration(text: str) -> int | None:
    """「1h」「30分」「2日」などを秒数に変換する。単位なしは分として扱う。"""
    m = _DURATION_RE.fullmatch(text.strip())
    if not m:
        return None
    num = float(m.group("num"))
    unit = (m.group("unit") or "m").lower()
    sec = int(num * _UNIT_SECONDS.get(unit, 60))
    return sec if sec > 0 else None


def fmt_duration(seconds: int) -> str:
    d, r = divmod(seconds, 86400)
    h, r = divmod(r, 3600)
    mi, s = divmod(r, 60)
    parts = []
    if d:  parts.append(f"{d}日")
    if h:  parts.append(f"{h}時間")
    if mi: parts.append(f"{mi}分")
    if s and not parts: parts.append(f"{s}秒")
    return "".join(parts) or "0分"


class Moderation(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # ── 事前チェック ────────────────────────────────────────────
    def _can_act(self, ctx: commands.Context, target: discord.Member) -> str | None:
        """処分してよい相手かを判定する。ダメなら理由を返す。"""
        if target.id == ctx.author.id:
            return "自分自身に対しては実行できません。"
        if target.id == ctx.guild.owner_id:
            return "サーバー所有者に対しては実行できません。"
        if self.bot.user and target.id == self.bot.user.id:
            return "Akril 自身に対しては実行できません。"

        me = ctx.guild.me
        if me and me.top_role <= target.top_role:
            return (f"{target.display_name} のロールが Akril と同じか上位のため操作できません。\n"
                    "サーバー設定でAkrilのロールを上へ移動してください。")
        if (ctx.author.id != ctx.guild.owner_id
                and ctx.author.top_role <= target.top_role):
            return f"{target.display_name} はあなたと同じか上位のロールを持っています。"
        return None

    async def _notify(self, target: discord.Member, title: str, body: str) -> bool:
        """処分前に本人へDMする。拒否されていても処理は続行する。"""
        try:
            await target.send(embed=create_embed(title, body, discord.Color.orange()))
            return True
        except (discord.Forbidden, discord.HTTPException):
            return False

    def _result(self, action: str, target: discord.Member, ctx: commands.Context,
                reason: str, dm_sent: bool, extra: str = "") -> discord.Embed:
        embed = create_embed(
            f"✅ {action}しました",
            f"**{target.display_name}** (<@{target.id}>)\n`{target.id}`",
            discord.Color.green(),
        )
        if extra:
            embed.add_field(name="内容", value=extra, inline=False)
        embed.add_field(name="理由", value=reason[:1000], inline=False)
        embed.add_field(name="実行者", value=ctx.author.mention, inline=True)
        embed.add_field(name="本人への通知", value="✅ 送信済み" if dm_sent else "❌ DM拒否", inline=True)
        return embed

    # ══════════════════════════════════════════════════════════════
    # !timeout
    # ══════════════════════════════════════════════════════════════
    @commands.command(name="timeout", aliases=["to"],
                      brief="指定した人を一定時間タイムアウトする（期間は 30m / 1h / 2d / 90分 のように書く）")
    @commands.has_permissions(administrator=True)
    async def timeout_cmd(self, ctx: commands.Context, member: discord.Member,
                          duration: str = "", *, reason: str = DEFAULT_REASON) -> None:
        """指定したユーザーを一定時間タイムアウトします（例: !timeout @user 1h 荒らし）。"""
        if not duration:
            await ctx.send(embed=create_embed(
                "❌ 期間を指定してください",
                "```\n!timeout @user 1h 理由\n```\n"
                "**期間の書き方**: `30m` `90分` `1h` `2時間` `3d` `1日`\n"
                "数字だけなら分として扱います。上限は 28日 です。",
                discord.Color.red(),
            ))
            return

        sec = parse_duration(duration)
        if sec is None:
            await ctx.send(embed=create_embed(
                "❌ 期間の書き方が正しくありません",
                f"`{duration}` を期間として解釈できませんでした。\n"
                "`30m` `1h` `2d` `90分` のように指定してください。",
                discord.Color.red(),
            ))
            return
        if sec > MAX_TIMEOUT_DAYS * 86400:
            await ctx.send(embed=create_embed(
                "❌ 期間が長すぎます",
                f"Discord のタイムアウト上限は **{MAX_TIMEOUT_DAYS}日** です。\n"
                "それ以上は BAN の使用を検討してください。",
                discord.Color.red(),
            ))
            return

        ng = self._can_act(ctx, member)
        if ng:
            await ctx.send(embed=create_embed("❌ 実行できません", ng, discord.Color.red()))
            return

        label = fmt_duration(sec)
        dm = await self._notify(
            member, "🔇 タイムアウトのお知らせ",
            f"**{ctx.guild.name}** で **{label}** のタイムアウトが適用されました。\n\n"
            f"**理由:** {reason}\n\n"
            "この間はメッセージの送信や通話への参加ができません。",
        )
        try:
            await member.timeout(timedelta(seconds=sec),
                                 reason=f"[Akril] {ctx.author}: {reason}")
        except discord.Forbidden:
            await ctx.send(embed=create_embed(
                "❌ 権限が足りません",
                "Akril に **メンバーをタイムアウト** 権限がありません。\n"
                "`!setup perms` で確認してください。",
                discord.Color.red(),
            ))
            return
        except discord.HTTPException as e:
            await ctx.send(embed=create_embed("❌ 失敗", f"```{e}```", discord.Color.red()))
            return

        until = discord.utils.utcnow() + timedelta(seconds=sec)
        record(ctx.guild.id, "member_timeout", actor=ctx.author, target=member,
               detail=f"{label} / {reason}")
        await ctx.send(embed=self._result(
            "タイムアウト", member, ctx, reason, dm,
            extra=f"**{label}**（<t:{int(until.timestamp())}:R> に解除）",
        ))

    @commands.command(name="untimeout", aliases=["untime"],
                      brief="タイムアウトを解除する")
    @commands.has_permissions(administrator=True)
    async def untimeout_cmd(self, ctx: commands.Context, member: discord.Member,
                            *, reason: str = DEFAULT_REASON) -> None:
        """指定したユーザーのタイムアウトを解除します。"""
        if not member.is_timed_out():
            await ctx.send(embed=create_embed(
                "ℹ️ 対象外",
                f"{member.display_name} はタイムアウトされていません。",
                discord.Color.blue(),
            ))
            return
        try:
            await member.timeout(None, reason=f"[Akril] {ctx.author}: {reason}")
        except discord.Forbidden:
            await ctx.send(embed=create_embed(
                "❌ 権限が足りません", "**メンバーをタイムアウト** 権限が必要です。",
                discord.Color.red()))
            return

        record(ctx.guild.id, "member_timeout", actor=ctx.author, target=member,
               detail=f"解除 / {reason}")
        await ctx.send(embed=create_embed(
            "🔓 タイムアウトを解除しました",
            f"**{member.display_name}** (<@{member.id}>)\n\n**理由:** {reason}",
            discord.Color.green(),
        ))

    # ══════════════════════════════════════════════════════════════
    # !kick
    # ══════════════════════════════════════════════════════════════
    @commands.command(name="kick", brief="指定した人をキックする")
    @commands.has_permissions(administrator=True)
    async def kick_cmd(self, ctx: commands.Context, member: discord.Member,
                       *, reason: str = DEFAULT_REASON) -> None:
        """指定したユーザーをサーバーからキックします（再参加は可能です）。"""
        ng = self._can_act(ctx, member)
        if ng:
            await ctx.send(embed=create_embed("❌ 実行できません", ng, discord.Color.red()))
            return

        dm = await self._notify(
            member, "👢 キックのお知らせ",
            f"**{ctx.guild.name}** からキックされました。\n\n"
            f"**理由:** {reason}\n\n"
            "招待リンクがあれば再度参加できます。",
        )
        try:
            await member.kick(reason=f"[Akril] {ctx.author}: {reason}")
        except discord.Forbidden:
            await ctx.send(embed=create_embed(
                "❌ 権限が足りません",
                "Akril に **メンバーをキック** 権限がありません。",
                discord.Color.red()))
            return
        except discord.HTTPException as e:
            await ctx.send(embed=create_embed("❌ 失敗", f"```{e}```", discord.Color.red()))
            return

        record(ctx.guild.id, "member_kick", actor=ctx.author, target=member, detail=reason)
        await ctx.send(embed=self._result(
            "キック", member, ctx, reason, dm, extra="再参加は可能です"))

    # ══════════════════════════════════════════════════════════════
    # !ban / !unban
    # ══════════════════════════════════════════════════════════════
    @commands.command(name="ban", brief="指定した人をBANする")
    @commands.has_permissions(administrator=True)
    async def ban_cmd(self, ctx: commands.Context, member: discord.Member,
                      *, reason: str = DEFAULT_REASON) -> None:
        """指定したユーザーをBANします。`--days N` で直近N日のメッセージも削除します。"""
        # --days N でメッセージ削除日数を指定できる
        days = 0
        m = re.search(r"--days\s+(\d+)", reason)
        if m:
            days = max(0, min(7, int(m.group(1))))
            reason = _DAYS_RE.sub("", reason).strip() or DEFAULT_REASON

        ng = self._can_act(ctx, member)
        if ng:
            await ctx.send(embed=create_embed("❌ 実行できません", ng, discord.Color.red()))
            return

        dm = await self._notify(
            member, "🔨 BANのお知らせ",
            f"**{ctx.guild.name}** からBANされました。\n\n"
            f"**理由:** {reason}\n\n"
            "このサーバーには再参加できません。",
        )
        try:
            await member.ban(reason=f"[Akril] {ctx.author}: {reason}",
                             delete_message_days=days)
        except discord.Forbidden:
            await ctx.send(embed=create_embed(
                "❌ 権限が足りません",
                "Akril に **メンバーをBAN** 権限がありません。",
                discord.Color.red()))
            return
        except discord.HTTPException as e:
            await ctx.send(embed=create_embed("❌ 失敗", f"```{e}```", discord.Color.red()))
            return

        record(ctx.guild.id, "member_ban", actor=ctx.author, target=member, detail=reason)
        extra = f"直近 **{days}日** のメッセージも削除しました" if days else "メッセージは削除していません"
        await ctx.send(embed=self._result("BAN", member, ctx, reason, dm, extra=extra))

    @commands.command(name="unban", brief="BANを解除する")
    @commands.has_permissions(administrator=True)
    async def unban_cmd(self, ctx: commands.Context, user_id: str,
                        *, reason: str = DEFAULT_REASON) -> None:
        """ユーザーIDを指定してBANを解除します（BAN済みの人はメンションできないため）。"""
        if not user_id.isdigit():
            await ctx.send(embed=create_embed(
                "❌ 指定エラー",
                "BAN解除は**ユーザーID**で指定してください。\n"
                "```\n!unban 123456789012345678 理由\n```\n"
                "IDはサーバー設定 → BAN一覧、または `!log type member_ban` で確認できます。",
                discord.Color.red(),
            ))
            return

        uid = int(user_id)
        try:
            user = await self.bot.fetch_user(uid)
        except discord.NotFound:
            await ctx.send(embed=create_embed(
                "❌ 見つかりません", f"ID `{uid}` のユーザーは存在しません。", discord.Color.red()))
            return

        try:
            await ctx.guild.unban(user, reason=f"[Akril] {ctx.author}: {reason}")
        except discord.NotFound:
            await ctx.send(embed=create_embed(
                "ℹ️ 対象外",
                f"**{user}** はこのサーバーでBANされていません。",
                discord.Color.blue()))
            return
        except discord.Forbidden:
            await ctx.send(embed=create_embed(
                "❌ 権限が足りません", "**メンバーをBAN** 権限が必要です。", discord.Color.red()))
            return

        record(ctx.guild.id, "member_unban", actor=ctx.author, target=user, detail=reason)
        await ctx.send(embed=create_embed(
            "🕊️ BANを解除しました",
            f"**{user}**\n`{user.id}`\n\n**理由:** {reason}\n\n"
            "再参加には招待リンクが必要です。",
            discord.Color.green(),
        ))

    # ── エラー処理 ──────────────────────────────────────────────
    async def _err(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=create_embed(
                "🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red()))
        elif isinstance(error, commands.MemberNotFound):
            await ctx.send(embed=create_embed(
                "❌ ユーザーが見つかりません",
                "サーバー内のメンバーを `@メンション` で指定してください。\n"
                "既に退出している場合はキック・タイムアウトできません。",
                discord.Color.red()))
        elif isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(embed=create_embed(
                "❌ 引数が足りません",
                "```\n!ban @user 理由\n!kick @user 理由\n!timeout @user 1h 理由\n```",
                discord.Color.red()))

    @timeout_cmd.error
    async def _e1(self, ctx, error): await self._err(ctx, error)
    @untimeout_cmd.error
    async def _e2(self, ctx, error): await self._err(ctx, error)
    @kick_cmd.error
    async def _e3(self, ctx, error): await self._err(ctx, error)
    @ban_cmd.error
    async def _e4(self, ctx, error): await self._err(ctx, error)
    @unban_cmd.error
    async def _e5(self, ctx, error): await self._err(ctx, error)


_DAYS_RE = re.compile(r"--days\s+\d+")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Moderation(bot))
    print("[Moderation] BAN / キック / タイムアウトを読み込みました")
