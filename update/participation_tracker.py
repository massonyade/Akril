"""
Akril — 参加状況トラッカー
特定チャンネルへの発言有無をメンバーごとにリスト化する
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

MAX_HISTORY = 3000   # 取得するメッセージ数の上限
DEFAULT_DAYS = 7     # デフォルトで遡る日数
FIELD_CHAR_LIMIT = 900  # embedフィールドの文字数上限（Discord上限1024の余裕分）


def _format_member_list(members: list[discord.Member]) -> str:
    """メンバーリストを表示用文字列に変換（文字数上限付き）"""
    if not members:
        return "なし"
    lines: list[str] = []
    total = 0
    for i, m in enumerate(members):
        name = m.display_name[:20]  # 最大20文字
        line = f"・{name}"
        if total + len(line) + 1 > FIELD_CHAR_LIMIT:
            remaining = len(members) - i
            lines.append(f"...他 {remaining}人")
            break
        lines.append(line)
        total += len(line) + 1
    return "\n".join(lines)


class ParticipationTracker(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _embed(self, title: str, desc: str, color: discord.Color) -> discord.Embed:
        return discord.Embed(title=title, description=desc, color=color)

    @commands.command(name="check")
    @commands.has_permissions(administrator=True)
    async def check_participation(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel,
        days: int = DEFAULT_DAYS,
    ) -> None:
        """
        指定チャンネルへの発言有無をリスト化します。
        使い方: !check #チャンネル [日数]
        例:     !check #general 30
        """
        if days < 1 or days > 365:
            await ctx.send(
                embed=self._embed(
                    "❌ 引数エラー",
                    "日数は 1〜365 の間で指定してください。\n使い方: `!check #チャンネル [日数]`",
                    discord.Color.red(),
                )
            )
            return

        # スキャン開始メッセージ
        processing = await ctx.send(
            embed=self._embed(
                "🔍 スキャン中...",
                f"{channel.mention} の過去 **{days}** 日間のメッセージを取得しています。\n"
                f"メンバー数・メッセージ量によっては時間がかかる場合があります。",
                discord.Color.blurple(),
            )
        )

        since = datetime.now(timezone.utc) - timedelta(days=days)
        participated: set[int] = set()

        try:
            async for msg in channel.history(limit=MAX_HISTORY, after=since, oldest_first=False):
                if not msg.author.bot:
                    participated.add(msg.author.id)
        except discord.Forbidden:
            await processing.edit(
                embed=self._embed(
                    "❌ 権限不足",
                    f"{channel.mention} のメッセージ履歴を読む権限がありません。",
                    discord.Color.red(),
                )
            )
            return

        # botを除いたメンバーで分類
        all_members = [m for m in ctx.guild.members if not m.bot]
        yes_members = sorted(
            [m for m in all_members if m.id in participated],
            key=lambda m: m.display_name,
        )
        no_members = sorted(
            [m for m in all_members if m.id not in participated],
            key=lambda m: m.display_name,
        )

        embed = discord.Embed(
            title=f"📋 参加状況レポート — #{channel.name}",
            description=(
                f"📅 集計期間: 過去 **{days}** 日間\n"
                f"👥 対象メンバー: **{len(all_members)}人**（bot除く）\n"
                f"📩 スキャン上限: {MAX_HISTORY:,} 件"
            ),
            color=discord.Color.teal(),
        )
        embed.add_field(
            name=f"✅ 発言あり — {len(yes_members)}人",
            value=_format_member_list(yes_members),
            inline=True,
        )
        embed.add_field(
            name=f"❌ 発言なし（放置）— {len(no_members)}人",
            value=_format_member_list(no_members),
            inline=True,
        )
        embed.set_footer(
            text=f"集計: {ctx.guild.name}  |  {datetime.now().strftime('%Y/%m/%d %H:%M')}"
        )
        if ctx.guild.icon:
            embed.set_thumbnail(url=ctx.guild.icon.url)

        await processing.edit(embed=embed)

    @check_participation.error
    async def check_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(
                embed=self._embed(
                    "🔒 権限エラー",
                    "このコマンドには **管理者** 権限が必要です。",
                    discord.Color.red(),
                )
            )
        elif isinstance(error, commands.BadArgument):
            await ctx.send(
                embed=self._embed(
                    "❌ 引数エラー",
                    "使い方: `!check #チャンネル [日数]`\n例: `!check #general 30`",
                    discord.Color.red(),
                )
            )
        elif isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(
                embed=self._embed(
                    "❌ 引数不足",
                    "チャンネルを指定してください。\n使い方: `!check #チャンネル [日数]`",
                    discord.Color.red(),
                )
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ParticipationTracker(bot))
    print("[Tracker] 参加状況トラッカーを読み込みました")