"""
Akril — サーバー詳細情報コマンド（高速版）
API追加呼び出しなしでキャッシュ済みデータのみ使用
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

DISCORD_EPOCH = 1420070400000  # Discord snowflake 基準時刻(ms)

ACTIVITY_LEVELS = [
    (15, "🔥 超活発"),
    (8,  "⚡ 活発"),
    (3,  "💬 普通"),
    (1,  "🌙 低活動"),
    (0,  "😴 非活動"),
]


def _snowflake_to_dt(snowflake: int) -> datetime:
    """Discord Snowflake ID → UTC datetime（API呼び出し不要）"""
    return datetime.fromtimestamp(
        ((snowflake >> 22) + DISCORD_EPOCH) / 1000,
        tz=timezone.utc,
    )


def _daily_avg_joins(guild: discord.Guild) -> float:
    """過去30日の1日平均参加人数（キャッシュ済み members を使用）"""
    since = datetime.now(timezone.utc) - timedelta(days=30)
    count = sum(
        1 for m in guild.members
        if m.joined_at and m.joined_at >= since
    )
    return round(count / 30, 1)


def _activity_stats(guild: discord.Guild) -> tuple[int, int, str]:
    """
    各チャンネルの last_message_id から活動チャンネル数を算出。
    API呼び出し不要・即時。
    戻り値: (7日間アクティブch数, 全テキストch数, ラベル)
    """
    now = datetime.now(timezone.utc)
    week_ago = now - timedelta(days=7)
    active = 0
    total = len(guild.text_channels)

    for ch in guild.text_channels:
        if ch.last_message_id:
            try:
                if _snowflake_to_dt(ch.last_message_id) >= week_ago:
                    active += 1
            except (OverflowError, ValueError, OSError):
                pass

    label = "😴 非活動"
    for threshold, lbl in ACTIVITY_LEVELS:
        if active >= threshold:
            label = lbl
            break

    return active, total, label


class ServerInfo(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.command(name="serverinfo")
    @commands.has_permissions(administrator=True)
    async def server_info(self, ctx: commands.Context) -> None:
        """サーバーの詳細情報を表示します。"""
        guild = ctx.guild

        # ── 全て即時計算（API呼び出しなし）──
        daily_joins = _daily_avg_joins(guild)
        active_ch, total_ch, activity_label = _activity_stats(guild)

        humans    = sum(1 for m in guild.members if not m.bot)
        bots      = sum(1 for m in guild.members if m.bot)
        online    = sum(
            1 for m in guild.members
            if not m.bot and m.status != discord.Status.offline
        )

        text_chs  = len(guild.text_channels)
        voice_chs = len(guild.voice_channels)
        stage_chs = len(guild.stage_channels)
        forums    = len(guild.forums)
        cats      = len(guild.categories)

        age_days  = (datetime.now(timezone.utc) - guild.created_at.replace(tzinfo=timezone.utc)).days

        veri_map = {
            discord.VerificationLevel.none:    "なし",
            discord.VerificationLevel.low:     "低（メール認証済み）",
            discord.VerificationLevel.medium:  "中（5分以上在籍）",
            discord.VerificationLevel.high:    "高（10分以上在籍）",
            discord.VerificationLevel.highest: "最高（電話認証済み）",
        }
        verification = veri_map.get(guild.verification_level, "不明")
        mfa = "有効 🔒" if guild.mfa_level else "無効 🔓"

        ecf_map = {
            discord.ContentFilter.disabled:    "無効",
            discord.ContentFilter.no_role:     "ロールなしのみ",
            discord.ContentFilter.all_members: "全メンバー",
        }
        ecf = ecf_map.get(guild.explicit_content_filter, "不明")

        # ── embed組み立て ──
        embed = discord.Embed(
            title=f"🏠  {guild.name}",
            description=(
                f"**サーバーID:** `{guild.id}`\n"
                f"**作成日:** {guild.created_at.strftime('%Y/%m/%d')}（稼働 {age_days:,} 日）"
            ),
            color=discord.Color.blurple(),
        )
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        if guild.banner:
            embed.set_image(url=guild.banner.url)

        embed.add_field(
            name="👑 オーナー",
            value=guild.owner.mention if guild.owner else "不明",
            inline=True,
        )
        embed.add_field(name="✅ 認証レベル", value=verification, inline=True)
        embed.add_field(
            name="🚀 ブースト",
            value=f"Lv.**{guild.premium_tier}** ({guild.premium_subscription_count} 件)",
            inline=True,
        )

        embed.add_field(
            name="👥 メンバー統計",
            value=(
                f"総数: **{guild.member_count:,}人**\n"
                f"ユーザー: {humans:,}人 ／ Bot: {bots}体\n"
                f"オンライン: {online:,}人"
            ),
            inline=True,
        )
        embed.add_field(
            name="📈 参加状況",
            value=(
                f"1日平均: **{daily_joins}人** / 日\n"
                f"（過去30日間）"
            ),
            inline=True,
        )
        embed.add_field(
            name="💬 サーバー活動度",
            value=(
                f"{activity_label}\n"
                f"7日間アクティブch: {active_ch} / {total_ch}"
            ),
            inline=True,
        )

        embed.add_field(
            name="📁 チャンネル構成",
            value=(
                f"カテゴリ: {cats}個\n"
                f"テキスト: {text_chs}個 ／ ボイス: {voice_chs}個\n"
                f"ステージ: {stage_chs}個 ／ フォーラム: {forums}個"
            ),
            inline=True,
        )
        embed.add_field(
            name="🎭 ロール / 絵文字",
            value=(
                f"ロール: {len(guild.roles)}個\n"
                f"絵文字: {len(guild.emojis)}個\n"
                f"スタンプ: {len(guild.stickers)}個"
            ),
            inline=True,
        )
        embed.add_field(
            name="🛡️ セキュリティ",
            value=(
                f"2段階認証(管理): {mfa}\n"
                f"メディアフィルター: {ecf}"
            ),
            inline=True,
        )

        embed.set_footer(
            text=f"集計日時: {datetime.now().strftime('%Y/%m/%d %H:%M')}  |  Akril"
        )

        await ctx.send(embed=embed)

    @server_info.error
    async def server_info_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(
                embed=discord.Embed(
                    title="🔒 権限エラー",
                    description="このコマンドには **管理者** 権限が必要です。",
                    color=discord.Color.red(),
                )
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerInfo(bot))
    print("[ServerInfo] サーバー詳細情報コマンドを読み込みました")