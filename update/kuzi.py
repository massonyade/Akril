"""
Akril — おみくじ機能
!kuzi で運勢を引く。ユーザーごとに1日の引ける回数を管理。
JST 00:00 に全サーバーの回数を自動リセット。
"""
from __future__ import annotations

import json
import os
import random
from datetime import datetime, time, timezone, timedelta

import discord
from discord.ext import commands, tasks

from utils import create_embed, write_json_atomic

KUZI_DATA_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "kuzi_data.json"
)

JST = timezone(timedelta(hours=9))

# JST 00:00 にリセットを実行
RESET_TIME = time(hour=0, minute=0, second=0, tzinfo=JST)

# ── 運勢定義 ───────────────────────────────────────────────────────
# (名前, 重み, 色, 絵文字, メッセージ)
FORTUNES = [
    ("一生の運", 0.5, discord.Color.gold(),        "😮",
     "最大級の運勢です！これで運を使い切ったといっても過言ではないかも…"),
    ("大吉", 10.4, discord.Color.gold(),        "🌟",
     "最高の運気！何事も積極的に挑戦しましょう。"),
    ("中吉", 17, discord.Color.yellow(),      "✨",
     "良い運気が続きます。前向きな気持ちで過ごしましょう。"),
    ("吉",   20, discord.Color.green(),       "🍀",
     "まずまずの運勢です。コツコツ努力が実を結びます。"),
    ("並吉", 28, discord.Color.teal(),        "🔔",
     "平穏な一日になりそうです。焦らずマイペースで。"),
    ("凶",   15, discord.Color.orange(),      "🌧️",
     "少し注意が必要な日。慎重に行動しましょう。"),
    ("大凶",  9, discord.Color.red(),         "⚡",
     "厳しい運気です。無理をせず大人しく過ごすが吉。"),
    ("🤯",    1., discord.Color.dark_red(),    "💀",
     "…最悪の運勢。今日は何もしないほうが良いかもしれません。"),
    ("💩",    0.1, discord.Color.dark_orange(), "💩",
     "伝説級の不運。これはもはや運命。笑って乗り越えよう（笑）"),
]

WEIGHTS = [f[1] for f in FORTUNES]


# ── データ読み書き ─────────────────────────────────────────────────
def _load() -> dict:
    if not os.path.exists(KUZI_DATA_PATH):
        return {}
    with open(KUZI_DATA_PATH, "r", encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return {}


def _save(data: dict) -> None:
    write_json_atomic(KUZI_DATA_PATH, data, indent=4)


def _guild_cfg(data: dict, guild_id: int) -> dict:
    gid = str(guild_id)
    data.setdefault(gid, {"daily_limit": 1, "draws": {}})
    return data[gid]


# ── Cog ───────────────────────────────────────────────────────────
class Kuzi(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.daily_reset.start()

    def cog_unload(self) -> None:
        self.daily_reset.cancel()

    # ── JST 00:00 に全サーバーの回数をリセット ────────────────────
    @tasks.loop(time=RESET_TIME)
    async def daily_reset(self) -> None:
        data = _load()
        reset_count = 0
        for gid in data:
            draws = data[gid].get("draws", {})
            if draws:
                data[gid]["draws"] = {}
                reset_count += len(draws)
        _save(data)
        if reset_count:
            print(f"[Kuzi] JST 00:00 リセット完了 — {reset_count} 件のカウントをリセットしました")

    @daily_reset.before_loop
    async def before_reset(self) -> None:
        await self.bot.wait_until_ready()

    def _embed(self, title: str, desc: str, color: discord.Color) -> discord.Embed:
        return create_embed(title, desc, color)

    def _remaining_str(self) -> str:
        """次の00:00まで何時間何分か返す"""
        now  = datetime.now(JST)
        next_reset = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        diff = next_reset - now
        h, rem = divmod(int(diff.total_seconds()), 3600)
        m = rem // 60
        return f"{h}時間{m:02d}分後（JST 00:00）"

    # ── !kuzi（おみくじを引く）────────────────────────────────────
    @commands.group(name="kuzi", invoke_without_command=True)
    async def kuzi(self, ctx: commands.Context) -> None:
        """おみくじを引く"""
        data    = _load()
        cfg     = _guild_cfg(data, ctx.guild.id)
        limit   = cfg.get("daily_limit", 1)
        uid     = str(ctx.author.id)
        draws   = cfg.setdefault("draws", {})
        count   = draws.get(uid, 0)

        # 上限チェック
        if count >= limit:
            await ctx.send(
                embed=self._embed(
                    "🚫 本日の上限に達しました",
                    f"おみくじは1日 **{limit}回** まで引けます。\n"
                    f"🕛 次のリセットまで: **{self._remaining_str()}**",
                    discord.Color.dark_gray(),
                )
            )
            return

        # 運勢を引く
        fortune = random.choices(FORTUNES, weights=WEIGHTS, k=1)[0]
        name, _, color, emoji, msg = fortune

        # カウントを更新
        draws[uid] = count + 1
        _save(data)

        # ── 実績トリガー（引いた結果の名前を渡す）──────────────────
        try:
            from update.achievement import trigger as _ach
            await _ach(self.bot, ctx.guild.id, ctx.author.id,
                       "kuzi", {"result": name})
        except Exception:
            pass

        remaining_after = limit - draws[uid]

        embed = discord.Embed(
            title=f"{emoji}  本日の運勢: **{name}**",
            description=msg,
            color=color,
        )
        embed.set_author(
            name=ctx.author.display_name,
            icon_url=ctx.author.display_avatar.url,
        )

        if remaining_after > 0:
            footer = f"本日残り {remaining_after} 回 / {limit} 回  |  Akril おみくじ"
        else:
            footer = f"本日の上限です。リセット: {self._remaining_str()}  |  Akril おみくじ"

        embed.set_footer(text=footer)
        await ctx.send(embed=embed)

    # ── !kuzi limit <回数>（管理者：1日の上限を変更）─────────────
    @kuzi.command(name="limit")
    @commands.has_permissions(administrator=True)
    async def kuzi_limit(self, ctx: commands.Context, count: int) -> None:
        """1日の引ける回数を変更する（管理者専用）"""
        if count < 1 or count > 99:
            await ctx.send(
                embed=self._embed(
                    "❌ 無効な値",
                    "回数は **1〜99** の間で指定してください。",
                    discord.Color.red(),
                )
            )
            return

        data = _load()
        cfg  = _guild_cfg(data, ctx.guild.id)
        cfg["daily_limit"] = count
        _save(data)

        await ctx.send(
            embed=self._embed(
                "✅ 上限を変更しました",
                f"おみくじの1日の引ける回数を **{count}回** に変更しました。",
                discord.Color.green(),
            )
        )

    # ── !kuzi reset [@user]（管理者：引いた回数をリセット）───────
    @kuzi.command(name="reset")
    @commands.has_permissions(administrator=True)
    async def kuzi_reset(
        self,
        ctx: commands.Context,
        member: discord.Member | None = None,
    ) -> None:
        """引いた回数をリセットする（管理者専用）"""
        data = _load()
        cfg  = _guild_cfg(data, ctx.guild.id)

        if member:
            uid = str(member.id)
            cfg["draws"].pop(uid, None)
            _save(data)
            await ctx.send(
                embed=self._embed(
                    "✅ リセット完了",
                    f"{member.mention} の本日のおみくじ回数をリセットしました。",
                    discord.Color.green(),
                )
            )
        else:
            cfg["draws"] = {}
            _save(data)
            await ctx.send(
                embed=self._embed(
                    "✅ 全員リセット完了",
                    "全メンバーの本日のおみくじ回数をリセットしました。",
                    discord.Color.green(),
                )
            )

    # ── !kuzi status（管理者：現在の設定確認）────────────────────
    @kuzi.command(name="status")
    @commands.has_permissions(administrator=True)
    async def kuzi_status(self, ctx: commands.Context) -> None:
        """現在の設定と確率表を表示する（管理者専用）"""
        data  = _load()
        cfg   = _guild_cfg(data, ctx.guild.id)
        limit = cfg.get("daily_limit", 1)
        drew_today = len(cfg.get("draws", {}))

        total_w = sum(WEIGHTS)
        prob_lines = "\n".join(
            f"{f[3]} **{f[0]}**: {f[1]/total_w*100:.1f}%"
            for f in FORTUNES
        )

        embed = discord.Embed(
            title="🎋 おみくじ — 設定情報",
            description=(
                f"**1日の上限:** {limit} 回\n"
                f"**本日引いたメンバー数:** {drew_today} 人\n"
                f"**次のリセット:** {self._remaining_str()}\n\n"
                f"**確率一覧**\n{prob_lines}"
            ),
            color=discord.Color.blurple(),
        )
        embed.set_footer(text="リセット時刻: 毎日 JST 00:00  |  Akril おみくじ")
        await ctx.send(embed=embed)

    # ── エラーハンドラ ────────────────────────────────────────────
    @kuzi.error
    async def kuzi_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._embed("🔒 権限エラー", "この設定コマンドには **管理者** 権限が必要です。", discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._embed("❌ 引数エラー", "使い方: `!kuzi limit <回数>`", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Kuzi(bot))
    print("[Kuzi] おみくじ機能を読み込みました（JST 00:00 自動リセット）")