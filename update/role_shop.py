"""
Akril — ロールショップ (role_shop.py)

稼いだコインでサーバーロールを購入できるシステム。
コインは economy.py の共通通貨を使用する。

コマンド（!shop が基礎）:
  !shop                          — ショップ一覧
  !shop info <ID>                — アイテム詳細
  !shop buy <ID>                 — ロール購入
  !shop sell <ID>                — ロール売却（払い戻し）
  !shop owned                    — 自分が購入済みのロール一覧
  管理者のみ:
  !shop add @role <価格> [説明] [在庫] — ロールを出品
  !shop remove <ID>              — 出品取り下げ
  !shop edit <ID> <項目> <値>   — アイテム編集
  !shop set sellback on/off      — 売却機能の有効/無効
  !shop set sellback rate <0〜1> — 払い戻し率（デフォルト0.5）
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from utils import create_embed, read_json_or_bak, write_json_atomic
from update.economy import eco_get, eco_add, eco_remove, eco_has

SHOP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shop_data.json")
JST       = timezone(timedelta(hours=9))
PAGE_SIZE = 5   # 1ページのアイテム数


# ── ユーティリティ ─────────────────────────────────────────────────
def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")

def _load() -> dict:
    return read_json_or_bak(SHOP_PATH, {})

def _save(data: dict) -> None:
    write_json_atomic(SHOP_PATH, data, indent=2)

def _guild(data: dict, gid: int) -> dict:
    g = str(gid)
    data.setdefault(g, {
        "items": {},
        "settings": {"sellback_enabled": True, "sellback_rate": 0.5},
        "next_id": 1,
    })
    data[g].setdefault("settings", {"sellback_enabled": True, "sellback_rate": 0.5})
    data[g].setdefault("items",    {})
    data[g].setdefault("next_id",  1)
    return data[g]

def _next_id(gdata: dict) -> str:
    nid = str(gdata["next_id"])
    gdata["next_id"] += 1
    return nid

def _item(gdata: dict, item_id: str) -> dict | None:
    return gdata["items"].get(str(item_id))

def _stock_str(item: dict) -> str:
    stock = item.get("stock", -1)
    if stock == -1: return "無制限"
    sold = item.get("sold_count", 0)
    return f"{max(0, stock - sold):,}個残り"

def _is_available(item: dict) -> bool:
    stock = item.get("stock", -1)
    if stock == -1: return True
    return stock - item.get("sold_count", 0) > 0


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class RoleShop(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    # ══════════════════════════════════════════════════════════════
    # コマンド群
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="shop", invoke_without_command=True)
    async def shop(self, ctx: commands.Context, page: int = 1) -> None:
        """ロールショップの一覧を表示する"""
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        items = gdata["items"]
        s     = gdata["settings"]

        if not items:
            await ctx.send(embed=self._e("🏪 ロールショップ",
                "現在出品されているアイテムはありません。\n"
                "管理者は `!shop add @role <価格> [説明]` で追加できます。",
                discord.Color.blurple()))
            return

        # アイテムをIDでソート
        sorted_items = sorted(items.items(), key=lambda x: int(x[0]))
        total_pages  = max(1, -(-len(sorted_items) // PAGE_SIZE))
        page         = max(1, min(page, total_pages))
        start        = (page - 1) * PAGE_SIZE
        chunk        = sorted_items[start:start + PAGE_SIZE]

        bal = eco_get(ctx.guild.id, ctx.author.id)
        embed = discord.Embed(
            title="🏪 ロールショップ",
            description=f"コインを使ってロールを購入できます。\n💰 あなたの残高: **{bal:,}コイン**",
            color=discord.Color.gold(),
        )

        for iid, item in chunk:
            role = ctx.guild.get_role(item["role_id"])
            if not role: continue

            available = _is_available(item)
            already   = ctx.author.id in item.get("buyers", [])
            price     = item["price"]
            sellback  = round(price * s["sellback_rate"])
            desc      = item.get("description", "説明なし")

            status = ""
            if already:        status = "✅ 購入済み"
            elif not available: status = "❌ 売り切れ"
            elif bal < price:   status = "💸 残高不足"

            sell_line = (
                f"売却: **{sellback:,}コイン**戻り" if s["sellback_enabled"] else "売却: 不可"
            )
            embed.add_field(
                name=f"[{iid}] {role.name} {'✅' if already else ''}",
                value=(
                    f"💰 **{price:,}コイン** {status}\n"
                    f"📦 在庫: {_stock_str(item)}  |  {sell_line}\n"
                    f"📝 {desc}\n"
                    f"購入: `!shop buy {iid}`"
                ),
                inline=False,
            )

        embed.set_footer(
            text=f"ページ {page}/{total_pages}  |  !shop buy <ID> で購入  |  Akril ロールショップ"
        )
        await ctx.send(embed=embed)

    # ── info ──────────────────────────────────────────────────────
    @shop.command(name="info", aliases=["i"])
    async def shop_info(self, ctx: commands.Context, item_id: str) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        item  = _item(gdata, item_id)
        if not item:
            await ctx.send(embed=self._e("❌ アイテムなし",
                f"ID `{item_id}` のアイテムが見つかりません。", discord.Color.red())); return

        role     = ctx.guild.get_role(item["role_id"])
        s        = gdata["settings"]
        bal      = eco_get(ctx.guild.id, ctx.author.id)
        price    = item["price"]
        sellback = round(price * s["sellback_rate"])
        already  = ctx.author.id in item.get("buyers", [])
        buyers   = len(item.get("buyers", []))

        embed = discord.Embed(
            title=f"🏷️ [{item_id}] {role.name if role else '不明なロール'}",
            color=role.color if role else discord.Color.blurple(),
        )
        embed.add_field(name="💰 価格",   value=f"**{price:,}コイン**",      inline=True)
        embed.add_field(name="📦 在庫",   value=_stock_str(item),             inline=True)
        embed.add_field(name="👥 購入者数", value=f"{buyers:,}人",            inline=True)
        embed.add_field(name="💱 売却",
            value=f"{'✅ 有効' if s['sellback_enabled'] else '❌ 無効'}"
            + (f" — **{sellback:,}コイン**戻り ({round(s['sellback_rate']*100)}%)" if s["sellback_enabled"] else ""),
            inline=False)
        embed.add_field(name="📝 説明",   value=item.get("description", "なし"), inline=False)
        embed.add_field(name="あなたの状態",
            value=(
                "✅ **購入済み**" if already else
                f"{'✅ 購入可能' if bal >= price and _is_available(item) else '❌ 購入不可'} "
                f"（残高: {bal:,}コイン）"
            ),
            inline=False)
        if role:
            embed.colour = role.colour
        embed.set_footer(text=f"`!shop buy {item_id}` で購入  |  Akril ロールショップ")
        await ctx.send(embed=embed)

    # ── buy ───────────────────────────────────────────────────────
    @shop.command(name="buy", aliases=["b"])
    async def shop_buy(self, ctx: commands.Context, item_id: str) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        item  = _item(gdata, item_id)
        if not item:
            await ctx.send(embed=self._e("❌ アイテムなし",
                f"ID `{item_id}` のアイテムが見つかりません。`!shop` で一覧を確認してください。",
                discord.Color.red())); return

        role = ctx.guild.get_role(item["role_id"])
        if not role:
            await ctx.send(embed=self._e("❌ ロールなし",
                "対象のロールがサーバーに見つかりません。管理者に連絡してください。",
                discord.Color.red())); return

        # 購入済みチェック
        buyers = item.setdefault("buyers", [])
        if ctx.author.id in buyers:
            await ctx.send(embed=self._e("⚠️ 購入済み",
                f"**{role.name}** はすでに購入済みです。\n"
                f"ロールを持っていない場合は管理者に連絡してください。",
                discord.Color.orange())); return

        # 在庫チェック
        if not _is_available(item):
            await ctx.send(embed=self._e("❌ 売り切れ",
                f"**{role.name}** は売り切れです。", discord.Color.red())); return

        # 残高チェック
        price = item["price"]
        if not eco_has(ctx.guild.id, ctx.author.id, price):
            bal = eco_get(ctx.guild.id, ctx.author.id)
            await ctx.send(embed=self._e("❌ コイン不足",
                f"購入に必要: **{price:,}コイン**\n残高: {bal:,}コイン\n"
                f"不足: {price - bal:,}コイン",
                discord.Color.red())); return

        # 購入処理
        eco_remove(ctx.guild.id, ctx.author.id, price)
        try:
            await ctx.author.add_roles(role, reason=f"ロールショップ購入 (ID:{item_id})")
        except discord.Forbidden:
            # ロール付与失敗 → 返金
            eco_add(ctx.guild.id, ctx.author.id, price)
            await ctx.send(embed=self._e("❌ ロール付与失敗",
                "Botにロール管理権限がないか、対象ロールがBotのロールより上にあります。\n"
                "コインは返金しました。", discord.Color.red())); return

        buyers.append(ctx.author.id)
        item["sold_count"] = item.get("sold_count", 0) + 1
        _save(data)

        bal = eco_get(ctx.guild.id, ctx.author.id)
        embed = discord.Embed(
            title=f"✅ {role.name} を購入しました！",
            color=role.colour,
        )
        embed.add_field(name="支払い額",  value=f"**{price:,}コイン**",   inline=True)
        embed.add_field(name="残高",      value=f"{bal:,}コイン",         inline=True)
        embed.add_field(name="取得ロール", value=role.mention,             inline=True)
        s = gdata["settings"]
        if s["sellback_enabled"]:
            sellback = round(price * s["sellback_rate"])
            embed.add_field(name="💡 売却",
                value=f"`!shop sell {item_id}` で **{sellback:,}コイン** に売却できます。",
                inline=False)
        embed.set_footer(text=_now() + " JST  |  Akril ロールショップ")
        await ctx.send(embed=embed)

    # ── sell ──────────────────────────────────────────────────────
    @shop.command(name="sell", aliases=["s"])
    async def shop_sell(self, ctx: commands.Context, item_id: str) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        s     = gdata["settings"]
        item  = _item(gdata, item_id)

        if not s["sellback_enabled"]:
            await ctx.send(embed=self._e("❌ 売却不可",
                "このサーバーではロールの売却が無効になっています。", discord.Color.red())); return
        if not item:
            await ctx.send(embed=self._e("❌ アイテムなし",
                f"ID `{item_id}` のアイテムが見つかりません。", discord.Color.red())); return

        buyers = item.get("buyers", [])
        if ctx.author.id not in buyers:
            await ctx.send(embed=self._e("❌ 未購入",
                f"このアイテムを購入した記録がありません。", discord.Color.red())); return

        role = ctx.guild.get_role(item["role_id"])
        refund = round(item["price"] * s["sellback_rate"])

        # ロール削除
        if role and role in ctx.author.roles:
            try:
                await ctx.author.remove_roles(role, reason=f"ロールショップ売却 (ID:{item_id})")
            except discord.Forbidden:
                await ctx.send(embed=self._e("❌ ロール削除失敗",
                    "Botにロール管理権限がないか、対象ロールがBotのロールより上にあります。",
                    discord.Color.red())); return

        # 払い戻し
        eco_add(ctx.guild.id, ctx.author.id, refund)
        buyers.remove(ctx.author.id)
        item["sold_count"] = max(0, item.get("sold_count", 1) - 1)
        _save(data)

        bal = eco_get(ctx.guild.id, ctx.author.id)
        embed = discord.Embed(
            title=f"💱 {role.name if role else 'ロール'} を売却しました",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="払い戻し額", value=f"**{refund:,}コイン**", inline=True)
        embed.add_field(name="残高",       value=f"{bal:,}コイン",        inline=True)
        embed.add_field(name="損失",
            value=f"{item['price'] - refund:,}コイン"
            f" ({round((1-s['sellback_rate'])*100)}%は手数料)",
            inline=True)
        embed.set_footer(text=_now() + " JST  |  Akril ロールショップ")
        await ctx.send(embed=embed)

    # ── owned ─────────────────────────────────────────────────────
    @shop.command(name="owned", aliases=["my"])
    async def shop_owned(self, ctx: commands.Context) -> None:
        """自分が購入済みのアイテム一覧を表示する"""
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        mine  = [
            (iid, item) for iid, item in gdata["items"].items()
            if ctx.author.id in item.get("buyers", [])
        ]
        if not mine:
            await ctx.send(embed=self._e("📭 購入履歴なし",
                "まだロールショップで購入したアイテムはありません。\n`!shop` で一覧を確認してください。",
                discord.Color.dark_gray())); return

        s     = gdata["settings"]
        embed = discord.Embed(title="🛍️ 購入済みアイテム", color=discord.Color.gold())
        for iid, item in mine:
            role     = ctx.guild.get_role(item["role_id"])
            has_role = role in ctx.author.roles if role else False
            sellback = round(item["price"] * s["sellback_rate"])
            embed.add_field(
                name=f"[{iid}] {role.name if role else '不明なロール'}",
                value=(
                    f"購入価格: {item['price']:,}コイン\n"
                    f"ロール保持: {'✅' if has_role else '❌ 失効（再購入可）'}\n"
                    + (f"売却: `!shop sell {iid}` → {sellback:,}コイン" if s["sellback_enabled"] else "売却: 不可")
                ),
                inline=True,
            )
        await ctx.send(embed=embed)

    # ══════════════════════════════════════════════════════════════
    # 管理者コマンド
    # ══════════════════════════════════════════════════════════════

    # ── add ───────────────────────────────────────────────────────
    @shop.command(name="add")
    @commands.has_permissions(administrator=True)
    async def shop_add(
        self,
        ctx:   commands.Context,
        role:  discord.Role,
        price: int,
        desc:  str = "説明なし",
        stock: int = -1,
    ) -> None:
        """ロールをショップに追加する（在庫: -1=無制限）"""
        if price <= 0:
            await ctx.send(embed=self._e("❌", "価格は1以上を指定してください。", discord.Color.red())); return
        if stock < -1:
            await ctx.send(embed=self._e("❌", "在庫は -1（無制限）または0以上を指定してください。", discord.Color.red())); return

        data  = _load()
        gdata = _guild(data, ctx.guild.id)

        # 同じロールが既に出品されていないか確認
        for item in gdata["items"].values():
            if item["role_id"] == role.id:
                await ctx.send(embed=self._e("⚠️ 既に出品済み",
                    f"**{role.name}** はすでにショップに出品されています。",
                    discord.Color.orange())); return

        iid = _next_id(gdata)
        gdata["items"][iid] = {
            "role_id":    role.id,
            "price":      price,
            "description": desc,
            "stock":      stock,
            "sold_count": 0,
            "buyers":     [],
        }
        _save(data)

        embed = discord.Embed(
            title=f"✅ [{iid}] {role.name} を出品しました",
            color=role.colour,
        )
        embed.add_field(name="価格",  value=f"{price:,}コイン", inline=True)
        embed.add_field(name="在庫",  value="無制限" if stock == -1 else f"{stock:,}個", inline=True)
        embed.add_field(name="説明",  value=desc,              inline=False)
        embed.set_footer(text=f"ID: {iid}  |  Akril ロールショップ")
        await ctx.send(embed=embed)

    # ── remove ────────────────────────────────────────────────────
    @shop.command(name="remove", aliases=["rm"])
    @commands.has_permissions(administrator=True)
    async def shop_remove(self, ctx: commands.Context, item_id: str) -> None:
        """アイテムをショップから取り下げる"""
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        item  = _item(gdata, item_id)
        if not item:
            await ctx.send(embed=self._e("❌", f"ID `{item_id}` のアイテムが見つかりません。", discord.Color.red())); return

        role     = ctx.guild.get_role(item["role_id"])
        del gdata["items"][str(item_id)]
        _save(data)
        await ctx.send(embed=self._e("✅ 出品取り下げ",
            f"**{role.name if role else item_id}** をショップから削除しました。\n"
            "購入者のロールはそのまま維持されます。",
            discord.Color.green()))

    # ── edit ──────────────────────────────────────────────────────
    @shop.command(name="edit")
    @commands.has_permissions(administrator=True)
    async def shop_edit(
        self, ctx: commands.Context, item_id: str, key: str, *, value: str
    ) -> None:
        """
        アイテム情報を編集する。
        key: price / desc / stock
        """
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        item  = _item(gdata, item_id)
        if not item:
            await ctx.send(embed=self._e("❌", f"ID `{item_id}` のアイテムが見つかりません。", discord.Color.red())); return

        key = key.lower()
        if key == "price":
            try:
                v = int(value)
                if v <= 0: raise ValueError
                old = item["price"]; item["price"] = v
                await ctx.send(embed=self._e("✅ 価格変更", f"`{old:,}` → `{v:,}コイン`", discord.Color.green()))
            except ValueError:
                await ctx.send(embed=self._e("❌", "価格は1以上の整数で指定してください。", discord.Color.red())); return

        elif key == "desc":
            item["description"] = value
            await ctx.send(embed=self._e("✅ 説明変更", f"`{value}`", discord.Color.green()))

        elif key == "stock":
            try:
                v = int(value)
                if v < -1: raise ValueError
                old = item["stock"]; item["stock"] = v
                old_s = "無制限" if old == -1 else str(old)
                new_s = "無制限" if v  == -1 else str(v)
                await ctx.send(embed=self._e("✅ 在庫変更", f"`{old_s}` → `{new_s}`", discord.Color.green()))
            except ValueError:
                await ctx.send(embed=self._e("❌", "在庫は -1（無制限）または0以上の整数で指定してください。", discord.Color.red())); return
        else:
            await ctx.send(embed=self._e("❌ 無効なキー",
                "`price` / `desc` / `stock` のいずれかを指定してください。", discord.Color.red())); return

        _save(data)

    # ── set ───────────────────────────────────────────────────────
    @shop.group(name="set", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def shop_set(self, ctx: commands.Context) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        s     = gdata["settings"]
        embed = discord.Embed(title="⚙️ ロールショップ設定", color=discord.Color.blurple())
        embed.add_field(name="売却機能",
            value="✅ 有効" if s["sellback_enabled"] else "❌ 無効", inline=True)
        embed.add_field(name="払い戻し率",
            value=f"**{round(s['sellback_rate']*100)}%**\n"
            f"例: 1000コインのロール → 売却で{round(1000*s['sellback_rate'])}コイン返還",
            inline=True)
        embed.add_field(name="コマンド",
            value="`!shop set sellback on/off` — 売却機能の有効/無効\n"
                  "`!shop set sellback rate <0.0〜1.0>` — 払い戻し率",
            inline=False)
        await ctx.send(embed=embed)

    @shop_set.group(name="sellback", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def shop_set_sellback(self, ctx: commands.Context, mode: str) -> None:
        if mode.lower() not in ("on", "off"):
            await ctx.send(embed=self._e("❌", "`on` または `off` を指定してください。", discord.Color.red())); return
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        gdata["settings"]["sellback_enabled"] = mode.lower() == "on"
        _save(data)
        await ctx.send(embed=self._e("✅ 売却機能",
            f"ロールの売却を **{'有効' if mode == 'on' else '無効'}** にしました。",
            discord.Color.green()))

    @shop_set_sellback.command(name="rate")
    @commands.has_permissions(administrator=True)
    async def shop_set_rate(self, ctx: commands.Context, rate: float) -> None:
        if not 0.0 <= rate <= 1.0:
            await ctx.send(embed=self._e("❌", "0.0〜1.0 の範囲で指定してください。\n例: 0.5 = 50%払い戻し",
                discord.Color.red())); return
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        old   = gdata["settings"]["sellback_rate"]
        gdata["settings"]["sellback_rate"] = rate
        _save(data)
        await ctx.send(embed=self._e("✅ 払い戻し率変更",
            f"**{round(old*100)}%** → **{round(rate*100)}%**\n"
            f"例: 1,000コインのロール → 売却で **{round(1000*rate):,}コイン** 返還",
            discord.Color.green()))

    # ── エラーハンドラ ────────────────────────────────────────────
    @shop.error
    async def shop_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e("🔒 権限エラー", "管理者権限が必要です。", discord.Color.red()))
        elif isinstance(error, commands.RoleNotFound):
            await ctx.send(embed=self._e("❌ ロールが見つかりません",
                "@メンションまたはロールIDで指定してください。", discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._e("❌ 引数エラー",
                "`!shop` でヘルプを確認してください。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RoleShop(bot))
    print("[RoleShop] ロールショップを読み込みました")