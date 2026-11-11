"""
プレゼンス（ステータス）ローテーション
20秒ごとに PRESENCE_MESSAGES を順番に「プレイ中」として表示

動的な値はプレースホルダーで指定できます:
  {ping}    → 現在のping値 (ms)
  {guilds}  → 参加サーバー数
  {members} → 合計メンバー数
"""
from __future__ import annotations

import math

import discord
from discord.ext import commands, tasks

# ここに表示したいメッセージを自由に追加・編集してください
PRESENCE_MESSAGES: list[str] = [
    "現在のPing: {ping}ms",
    "不審なURLには注意してください",
    "DMで通報を送ることができます",
    "!vcで読み上げを開始します",
    "現在のPing: {ping}ms",
    "スパムは自動で検知・削除されます",
    "!bds infoでサーバー状態を確認できます",
    "公式以外のNitroリンクは詐欺です",
    "Akrilは企業になる可能性が高まっています",
    "現在のPing: {ping}ms",
    "招待リンクの共有は禁止されています",
    "何かお困りですか？管理者にDMを！",
    "AkrilにDMすることで管理者に通報できます",
]


class PresenceRotation(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._index = 0
        self.rotate_presence.start()

    def cog_unload(self) -> None:
        self.rotate_presence.cancel()

    def _resolve(self, template: str) -> str:
        """プレースホルダーを実際の値に置換する（エラー時は安全に処理）"""
        # latency が inf / nan になることがあるので安全に変換
        raw_latency = self.bot.latency * 1000
        if math.isfinite(raw_latency):
            ping = round(raw_latency)
        else:
            ping = 0

        try:
            return template.format(
                ping=ping,
                guilds=len(self.bot.guilds),
                members=sum(g.member_count or 0 for g in self.bot.guilds),
            )
        except (KeyError, IndexError, ValueError):
            # 不明なプレースホルダーがあってもそのまま返す
            return template

    @tasks.loop(seconds=20)
    async def rotate_presence(self) -> None:
        template = PRESENCE_MESSAGES[self._index % len(PRESENCE_MESSAGES)]
        msg = self._resolve(template)
        await self.bot.change_presence(activity=discord.Game(name=msg))
        self._index += 1

    @rotate_presence.error
    async def on_rotate_error(self, error: Exception) -> None:
        """ループ内でエラーが起きても自動で再起動する"""
        print(f"[Presence] エラーが発生したため再起動します: {error}")
        self.rotate_presence.restart()

    @rotate_presence.before_loop
    async def before_rotate(self) -> None:
        """bot が ready になるまで待機してから開始"""
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PresenceRotation(bot))
    print("[Presence] ステータスローテーションを開始しました")