"""
強力な荒らし対策モジュール (Webhooks/アプリ連携のブロック、完全な招待リンク排除)
"""
from __future__ import annotations

import re
import discord
from discord.ext import commands

# 招待リンクの強力な正規表現
STRICT_INVITE_RE = re.compile(
    r"(?i)(?:https?://)?(?:www\.)?(?:discord\.(?:gg|io|me|li|com/(?:invite|events))|discordapp\.com/invite)/[a-zA-Z0-9-]+"
)

class AntiRaidStrict(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not message.guild:
            return

        # --- 1. 外部アプリ(Webhook)のチャットを完全禁止 ---
        # bot.pyが無視したWebhookも、ここではしっかり検知して削除します。
        if message.webhook_id is not None:
            try:
                await message.delete()
                return
            except (discord.Forbidden, discord.NotFound):
                pass

        # --- 2. 招待リンクの完全排除 ---
        # 管理者は除外
        if message.author.guild_permissions.administrator:
            return

        # メッセージ内に招待リンクが含まれているか厳格にチェック
        if STRICT_INVITE_RE.search(message.content):
            try:
                await message.delete()
                
                # 送信者が一般ユーザーの場合、1日(24時間)のタイムアウト(隔離)を付与して連投を阻止
                if not message.author.bot:
                    await message.author.timeout(
                        discord.utils.utcnow() + discord.utils.timedelta(days=1), 
                        reason="Anti-Raid: 招待リンクの送信"
                    )
                return
            except (discord.Forbidden, discord.NotFound):
                pass

    # --- 3. 不正なWebhookの作成自体をブロック ---
    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.abc.GuildChannel) -> None:
        """
        荒らしは権限を奪ってWebhookを作成し、そこからスパムを送信します。
        管理者以外がWebhookを作成した場合、即座にそのWebhookを破壊します。
        """
        if not isinstance(channel, discord.TextChannel):
            return
        
        try:
            # 監査ログから直近のWebhook作成履歴を確認
            async for entry in channel.guild.audit_logs(limit=3, action=discord.AuditLogAction.webhook_create):
                # 作成者が管理者権限を持っていない場合
                if entry.user and not entry.user.guild_permissions.administrator:
                    webhook = entry.target
                    if isinstance(webhook, discord.Webhook):
                        await webhook.delete(reason="Anti-Raid: 管理者以外の不正なWebhook作成をブロック")
        except discord.Forbidden:
            pass

async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AntiRaidStrict(bot))
    print("[Security] 厳格な荒らし対策(AntiRaidStrict)モジュールを読み込みました")