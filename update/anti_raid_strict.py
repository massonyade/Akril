"""
強力な荒らし対策モジュール (Webhooks/アプリ連携のブロック、完全な招待リンク排除、ホワイトリスト対応)
"""
from __future__ import annotations

import re
import json
import os
import discord
from discord.ext import commands

# 招待リンクの強力な正規表現
STRICT_INVITE_RE = re.compile(
    r"(?i)(?:https?://)?(?:www\.)?(?:discord\.(?:gg|io|me|li|com/(?:invite|events))|discordapp\.com/invite)/[a-zA-Z0-9-]+"
)

# 読み込むファイル名を変更
WHITELIST_FILE = "webhook_whitelist.json"

def load_whitelist() -> list[int]:
    """webhook_whitelist.jsonからWebhookのホワイトリストを読み込む"""
    if not os.path.exists(WHITELIST_FILE):
        return []
    try:
        with open(WHITELIST_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            # 文字列で書かれていても数値(int)に変換してリストにする
            return [int(wid) for wid in data.get("webhook_whitelist", [])]
    except (json.JSONDecodeError, ValueError, KeyError):
        print(f"[警告] {WHITELIST_FILE} の読み込みに失敗しました。")
        return []

class AntiRaidStrict(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not message.guild:
            return

        # --- 1. 外部アプリ(Webhook)のチャットを制限（ホワイトリスト対応） ---
        if message.webhook_id is not None:
            # ホワイトリストを読み込む
            whitelist = load_whitelist()
            
            # メッセージ送信元(Webhook)のIDがホワイトリストに含まれていれば許可
            if message.webhook_id in whitelist:
                pass # 削除処理をスキップ
            else:
                # ホワイトリストにないWebhookは削除
                try:
                    await message.delete()
                    return
                except (discord.Forbidden, discord.NotFound):
                    pass

        # --- 2. 招待リンクの完全排除 ---
        if message.author.guild_permissions.administrator:
            return

        if STRICT_INVITE_RE.search(message.content):
            try:
                await message.delete()
                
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
        if not isinstance(channel, discord.TextChannel):
            return
        
        try:
            async for entry in channel.guild.audit_logs(limit=3, action=discord.AuditLogAction.webhook_create):
                if entry.user and not entry.user.guild_permissions.administrator:
                    webhook = entry.target
                    if isinstance(webhook, discord.Webhook):
                        whitelist = load_whitelist()
                        if webhook.id not in whitelist:
                            await webhook.delete(reason="Anti-Raid: 管理者以外の不正なWebhook作成をブロック")
        except discord.Forbidden:
            pass

async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AntiRaidStrict(bot))
    print("[Security] 厳格な荒らし対策モジュール(ホワイトリスト対応)を読み込みました")
