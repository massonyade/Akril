"""
Akril セキュリティ拡張 — 監査・ヌーク検知・コマンドレート制限
（メッセージ本体フィルタは bot.py に統合済み）
"""
from __future__ import annotations

import discord
from discord.ext import commands

from update._lib import (
    SlidingWindowCounter,
    get_guild_security_settings,
    get_main_module,
    is_trusted_member,
    role_has_dangerous_permissions,
    send_security_alert,
)
class SecuritySuite(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.command_counter = SlidingWindowCounter()
        self.channel_delete_counter = SlidingWindowCounter()

    async def cog_load(self) -> None:
        print("[Security] 監査・ヌーク検知モジュールを読み込みました")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            me = guild.me
            if not me:
                continue
            missing = []
            p = me.guild_permissions
            if not p.manage_messages:
                missing.append("メッセージの管理")
            if not p.moderate_members:
                missing.append("メンバーのタイムアウト")
            if not p.view_audit_log:
                missing.append("監査ログの表示")
            if missing:
                print(f"[Security][警告] {guild.name}: {', '.join(missing)}")

    async def _global_command_check(self, ctx: commands.Context) -> bool:
        if not ctx.guild:
            return True
        settings = get_guild_security_settings(ctx.guild.id)
        if not settings.get("command_rate_limit", True):
            return True
        if is_trusted_member(ctx.author, settings):
            return True
        window = float(settings.get("command_window_sec", 8.0))
        burst = int(settings.get("command_burst", 6))
        if self.command_counter.hit((ctx.guild.id, ctx.author.id), window, burst):
            try:
                await ctx.send(
                    embed=discord.Embed(
                        title="⏳ コマンド制限",
                        description="短時間にコマンドを使いすぎています。数秒待ってから再試行してください。",
                        color=discord.Color.orange(),
                    ),
                    delete_after=6,
                )
            except discord.HTTPException:
                pass
            return False
        return True

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        settings = get_guild_security_settings(after.guild.id)
        if not settings.get("dangerous_role_alert", True):
            return
        added = [r for r in after.roles if r not in before.roles]
        dangerous = [r for r in added if role_has_dangerous_permissions(r)]
        if not dangerous:
            return
        main = get_main_module()
        get_gd = getattr(main, "get_guild_data", None)
        if not get_gd:
            return
        audit_user = "不明"
        try:
            async for entry in after.guild.audit_logs(limit=5, action=discord.AuditLogAction.member_role_update):
                if entry.target.id == after.id:
                    audit_user = f"{entry.user} (`{entry.user.id}`)" if entry.user else "不明"
                    break
        except discord.Forbidden:
            pass
        await send_security_alert(
            after.guild,
            settings,
            "🚨 危険権限ロールの付与を検知",
            f"**対象:** {after.mention}\n**ロール:** {', '.join(r.mention for r in dangerous)}\n**操作者:** {audit_user}",
            get_gd,
            color=discord.Color.brand_red(),
        )

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.abc.GuildChannel) -> None:
        if not isinstance(channel, discord.TextChannel):
            return
        settings = get_guild_security_settings(channel.guild.id)
        if not settings.get("webhook_alert", True):
            return
        main = get_main_module()
        get_gd = getattr(main, "get_guild_data", None)
        if get_gd:
            await send_security_alert(
                channel.guild,
                settings,
                "🔗 Webhook 変更",
                f"**チャンネル:** {channel.mention}\nWebhook の変更がありました。",
                get_gd,
                color=discord.Color.orange(),
            )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if not channel.guild:
            return
        settings = get_guild_security_settings(channel.guild.id)
        if not settings.get("channel_nuke_alert", True):
            return
        window = float(settings.get("channel_nuke_window_sec", 12.0))
        threshold = int(settings.get("channel_nuke_threshold", 3))
        if self.channel_delete_counter.hit(channel.guild.id, window, threshold):
            main = get_main_module()
            get_gd = getattr(main, "get_guild_data", None)
            if get_gd:
                await send_security_alert(
                    channel.guild,
                    settings,
                    "💥 チャンネル大量削除の疑い",
                    f"短時間に {threshold} 件以上の削除 — 直近: `{channel.name}`",
                    get_gd,
                    color=discord.Color.brand_red(),
                )

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        if not isinstance(channel, discord.TextChannel):
            return
        settings = get_guild_security_settings(channel.guild.id)
        if not settings.get("channel_nuke_alert", True):
            return
        window = float(settings.get("channel_nuke_window_sec", 12.0))
        threshold = int(settings.get("channel_nuke_threshold", 3)) + 2
        if self.channel_delete_counter.hit(("create", channel.guild.id), window, threshold):
            main = get_main_module()
            get_gd = getattr(main, "get_guild_data", None)
            if get_gd:
                await send_security_alert(
                    channel.guild,
                    settings,
                    "📁 チャンネル大量作成の疑い",
                    f"直近: `{channel.name}`",
                    get_gd,
                    color=discord.Color.orange(),
                )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        settings = get_guild_security_settings(member.guild.id)
        if not settings.get("channel_nuke_alert", True):
            return
        if self.channel_delete_counter.hit(("mass_leave", member.guild.id), 8.0, 8):
            main = get_main_module()
            get_gd = getattr(main, "get_guild_data", None)
            if get_gd:
                await send_security_alert(
                    member.guild,
                    settings,
                    "👥 大量退出を検知",
                    "短時間に多数のメンバーが退出しています。",
                    get_gd,
                    color=discord.Color.dark_orange(),
                )


async def setup(bot: commands.Bot) -> None:
    cog = SecuritySuite(bot)
    await bot.add_cog(cog)
    bot.add_check(cog._global_command_check)
