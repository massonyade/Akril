"""
Akril — 宝くじシステム (lottery.py)

チケットを購入すると即時抽選される。
価格が高いほど当選確率は低いが利益は大きい。

初期チケット（3種類）:
  ブロンズ: 100コイン・当選率35%・2.5倍払い → 期待値87.5コイン
  シルバー: 500コイン・当選率15%・5倍払い  → 期待値375コイン
  ゴールド: 2000コイン・当選率5%・15倍払い → 期待値1500コイン

コマンド（!lottery / !lot が基礎）:
  !lottery                 — チケット一覧
  !lottery buy <ID>        — チケットを購入して即時抽選
  !lottery stats [@user]   — 統計情報
  管理者のみ:
  !lottery add <名前> <価格> <当選率%> <倍率> [説明] — 追加
  !lottery remove <ID>     — 削除
  !lottery edit <ID> <項目> <値>                      — 編集
"""
from __future__ import annotations

import json
import os
import random
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from utils import create_embed, read_json_or_bak, write_json_atomic
from update.economy import eco_get, eco_add, eco_remove, eco_has

LOT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lottery_data.json")
JST      = timezone(timedelta(hours=9))

DEFAULT_TICKETS = {
    "1": {
        "name":       "ブロンズくじ",
        "price":      100,
        "win_chance": 0.35,
        "multiplier": 2.5,
        "icon":       "🟢",
        "description":"当選率35%・2.5倍払い",
    },
    "2": {
        "name":       "シルバーくじ",
        "price":      500,
        "win_chance": 0.15,
        "multiplier": 5.0,
        "icon":       "🔵",
        "description":"当選率15%・5倍払い",
    },
    "3": {
        "name":       "ゴールドくじ",
        "price":      2000,
        "win_chance": 0.05,
        "multiplier": 15.0,
        "icon":       "🔴",
        "description":"当選率5%・15倍払い",
    },
}


def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")

def _load() -> dict:
    return read_json_or_bak(LOT_PATH, {})

def _save(data: dict) -> None:
    write_json_atomic(LOT_PATH, data, indent=2)

def _guild(data: dict, gid: int) -> dict:
    g = str(gid)
    data.setdefault(g, {"tickets": dict(DEFAULT_TICKETS), "stats": {}, "next_id": 4})
    data[g].setdefault("tickets",  dict(DEFAULT_TICKETS))
    data[g].setdefault("stats",    {})
    data[g].setdefault("next_id",  4)
    return data[g]

def _user_stats(gdata: dict, uid: int) -> dict:
    u = str(uid)
    gdata["stats"].setdefault(u, {
        "total_spent": 0, "total_won": 0,
        "tickets_bought": 0, "biggest_win": 0,
        "win_count": 0,
    })
    return gdata["stats"][u]

def _ev(ticket: dict) -> float:
    return round(ticket["price"] * ticket["win_chance"] * ticket["multiplier"], 1)


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class Lottery(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    @commands.group(name="lottery", aliases=["lot"], invoke_without_command=True)
    async def lottery(self, ctx: commands.Context) -> None:
        """チケット一覧を表示する"""
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        bal   = eco_get(ctx.guild.id, ctx.author.id)

        embed = discord.Embed(
            title="🎟️ 宝くじ — チケット一覧",
            description=(
                "チケットを購入すると即座に抽選されます。\n"
                f"💰 あなたの残高: **{bal:,}コイン**"
            ),
            color=discord.Color.gold(),
        )
        for tid, t in sorted(gdata["tickets"].items()):
            payout = round(t["price"] * t["multiplier"])
            ev     = _ev(t)
            can    = "✅" if bal >= t["price"] else "❌"
            embed.add_field(
                name=f"[{tid}] {t['icon']} {t['name']}",
                value=(
                    f"**{t['price']:,}コイン** {can}\n"
                    f"当選率: **{t['win_chance']*100:.1f}%**  払い: **{payout:,}コイン** ({t['multiplier']}倍)\n"
                    f"期待値: {ev:,}コイン  |  {t.get('description','')}\n"
                    f"購入: `!lottery buy {tid}`"
                ),
                inline=False,
            )
        embed.set_footer(text="Akril 宝くじ")
        await ctx.send(embed=embed)

    @lottery.command(name="buy", aliases=["b"])
    async def lottery_buy(self, ctx: commands.Context, ticket_id: str) -> None:
        """チケットを購入して即時抽選する"""
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        t     = gdata["tickets"].get(str(ticket_id))
        if not t:
            await ctx.send(embed=self._e("❌ チケットなし",
                f"ID `{ticket_id}` のチケットが見つかりません。`!lottery` で一覧を確認してください。",
                discord.Color.red())); return

        price = t["price"]
        if not eco_has(ctx.guild.id, ctx.author.id, price):
            bal = eco_get(ctx.guild.id, ctx.author.id)
            await ctx.send(embed=self._e("❌ コイン不足",
                f"必要: **{price:,}コイン**\n残高: {bal:,}コイン",
                discord.Color.red())); return

        # コイン消費
        eco_remove(ctx.guild.id, ctx.author.id, price)

        # 即時抽選
        won    = random.random() < t["win_chance"]
        payout = round(price * t["multiplier"]) if won else 0
        if won:
            eco_add(ctx.guild.id, ctx.author.id, payout)

        # 統計更新
        ud = _user_stats(gdata, ctx.author.id)
        ud["total_spent"]   += price
        ud["tickets_bought"] += 1
        if won:
            ud["total_won"]  += payout
            ud["win_count"]  += 1
            ud["biggest_win"] = max(ud["biggest_win"], payout - price)
        _save(data)

        bal  = eco_get(ctx.guild.id, ctx.author.id)
        net  = payout - price
        sign = "+" if net >= 0 else ""

        # ── 実績トリガー ──────────────────────────────────────────
        if won:
            try:
                from update.achievement import trigger as _ach
                await _ach(self.bot, ctx.guild.id, ctx.author.id, "lottery_win")
                await _ach(self.bot, ctx.guild.id, ctx.author.id,
                           "eco_balance", {"balance": bal})
            except Exception:
                pass

        if won:
            embed = discord.Embed(
                title=f"🎉 当選！ {t['icon']} {t['name']}",
                description=(
                    f"✨ **おめでとうございます！** ✨\n"
                    f"**{payout:,}コイン** を獲得しました！"
                ),
                color=discord.Color.gold(),
            )
        else:
            embed = discord.Embed(
                title=f"💸 ハズレ… {t['icon']} {t['name']}",
                description=f"残念！次回に期待しましょう。",
                color=discord.Color.dark_gray(),
            )

        embed.add_field(name="購入価格",  value=f"{price:,}コイン",       inline=True)
        embed.add_field(name="払い戻し",  value=f"{payout:,}コイン",      inline=True)
        embed.add_field(name="損益",      value=f"**{sign}{net:,}コイン**", inline=True)
        embed.add_field(name="残高",      value=f"{bal:,}コイン",          inline=True)
        embed.add_field(name="当選率",    value=f"{t['win_chance']*100:.1f}%", inline=True)
        embed.set_footer(text=_now() + " JST  |  Akril 宝くじ")
        await ctx.send(embed=embed)

    @lottery.command(name="stats")
    async def lottery_stats(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        """統計情報を表示する"""
        target = member or ctx.author
        data   = _load()
        gdata  = _guild(data, ctx.guild.id)
        ud     = _user_stats(gdata, target.id)

        spent = ud["total_spent"]
        won   = ud["total_won"]
        n     = ud["tickets_bought"]
        wins  = ud["win_count"]
        rate  = round(wins / n * 100, 1) if n else 0
        net   = won - spent
        sign  = "+" if net >= 0 else ""

        embed = discord.Embed(
            title=f"🎟️ {target.display_name} の宝くじ統計",
            color=discord.Color.gold(),
        )
        embed.add_field(name="購入枚数",   value=f"**{n:,}枚**",           inline=True)
        embed.add_field(name="当選回数",   value=f"**{wins:,}回**",         inline=True)
        embed.add_field(name="当選率",     value=f"**{rate}%**",            inline=True)
        embed.add_field(name="合計支出",   value=f"{spent:,}コイン",        inline=True)
        embed.add_field(name="合計獲得",   value=f"{won:,}コイン",          inline=True)
        embed.add_field(name="純損益",     value=f"**{sign}{net:,}コイン**", inline=True)
        embed.add_field(name="最大利益",   value=f"{ud['biggest_win']:,}コイン", inline=True)
        embed.set_thumbnail(url=target.display_avatar.url)
        embed.set_footer(text="Akril 宝くじ")
        await ctx.send(embed=embed)

    # ── 管理者コマンド ─────────────────────────────────────────────
    @lottery.command(name="add")
    @commands.has_permissions(administrator=True)
    async def lottery_add(
        self,
        ctx:        commands.Context,
        name:       str,
        price:      int,
        win_chance: float,  # 0〜100（%）
        multiplier: float,
        *,
        desc: str = "",
    ) -> None:
        """チケットを追加する（当選率は0〜100の%で指定）"""
        if not 0 < win_chance <= 100:
            await ctx.send(embed=self._e("❌","当選率は0より大きく100以下で指定してください。(%)",discord.Color.red())); return
        if multiplier <= 0:
            await ctx.send(embed=self._e("❌","倍率は0より大きく指定してください。",discord.Color.red())); return
        if price <= 0:
            await ctx.send(embed=self._e("❌","価格は1以上を指定してください。",discord.Color.red())); return

        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        tid   = str(gdata["next_id"])
        gdata["next_id"] += 1
        rate  = win_chance / 100
        gdata["tickets"][tid] = {
            "name":        name,
            "price":       price,
            "win_chance":  rate,
            "multiplier":  multiplier,
            "icon":        "🎟️",
            "description": desc,
        }
        _save(data)
        payout = round(price * multiplier)
        ev     = round(price * rate * multiplier, 1)
        embed  = discord.Embed(title=f"✅ [{tid}] {name} を追加しました", color=discord.Color.green())
        embed.add_field(name="価格",   value=f"{price:,}コイン",      inline=True)
        embed.add_field(name="当選率", value=f"{win_chance:.1f}%",    inline=True)
        embed.add_field(name="払い",   value=f"{payout:,}コイン ({multiplier}倍)", inline=True)
        embed.add_field(name="期待値", value=f"{ev:,}コイン",         inline=True)
        await ctx.send(embed=embed)

    @lottery.command(name="remove")
    @commands.has_permissions(administrator=True)
    async def lottery_remove(self, ctx: commands.Context, ticket_id: str) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        if ticket_id not in gdata["tickets"]:
            await ctx.send(embed=self._e("❌",f"ID `{ticket_id}` のチケットが見つかりません。",discord.Color.red())); return
        name = gdata["tickets"][ticket_id]["name"]
        del gdata["tickets"][ticket_id]
        _save(data)
        await ctx.send(embed=self._e("✅ チケット削除",f"**{name}** を削除しました。",discord.Color.green()))

    @lottery.command(name="edit")
    @commands.has_permissions(administrator=True)
    async def lottery_edit(
        self, ctx: commands.Context, ticket_id: str, key: str, *, value: str
    ) -> None:
        """チケットを編集する。key: price / chance / multiplier / name / desc"""
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        t     = gdata["tickets"].get(str(ticket_id))
        if not t:
            await ctx.send(embed=self._e("❌",f"ID `{ticket_id}` が見つかりません。",discord.Color.red())); return

        k = key.lower()
        try:
            if k == "price":
                v = int(value); assert v > 0
                t["price"] = v
            elif k == "chance":
                v = float(value); assert 0 < v <= 100
                t["win_chance"] = v / 100
            elif k == "multiplier":
                v = float(value); assert v > 0
                t["multiplier"] = v
            elif k == "name":
                t["name"] = value
            elif k == "desc":
                t["description"] = value
            else:
                raise ValueError
        except (ValueError, AssertionError):
            await ctx.send(embed=self._e("❌ 無効な値",
                "`price`/`chance`/`multiplier`/`name`/`desc` のいずれかを指定してください。",
                discord.Color.red())); return

        _save(data)
        await ctx.send(embed=self._e("✅ チケット編集",
            f"[{ticket_id}] **{t['name']}** の `{key}` を `{value}` に変更しました。",
            discord.Color.green()))

    @lottery.error
    async def lottery_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e("🔒","管理者権限が必要です。",discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._e("❌","引数エラー。`!lottery` で確認してください。",discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Lottery(bot))
    print("[Lottery] 宝くじシステムを読み込みました")
