"""
Akril — 畑システム (farm.py)

種を購入して植え、時間経過で作物を育てて収穫するシステム。
収穫したコインは共通通貨（economy.py）に入る。

種の種類（3種）:
  豊穣の種 🌾  — 収穫額が高いが価格も高く成長も遅い
  疾風の種 ⚡  — 成長が早いが収穫額が低い
  節約の種 🌿  — 購入が安いが成長がとにかく遅い

コマンド（!farm が基礎）:
  !farm                   — 自分の畑の状態を確認
  !farm seeds             — 種の一覧と価格・収益を確認
  !farm plant <種名>       — 種を購入して植える
  !farm harvest [番号|all] — 収穫する
  管理者のみ:
  !farm set plots <1〜5>  — 区画数を設定（デフォルト3）
  !farm reset [@user]     — データをリセット
"""
from __future__ import annotations

import json
import os
import time
from datetime import timedelta, timezone

import discord
from discord.ext import commands

from utils import create_embed, read_json_or_bak, write_json_atomic
from update.economy import eco_get, eco_add, eco_remove, eco_has

FARM_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "farm_data.json")
JST       = timezone(timedelta(hours=9))


# ── 種の定義 ──────────────────────────────────────────────────────
SEEDS: dict[str, dict] = {
    "豊穣": {
        "icon":    "🌾",
        "label":   "豊穣の種",
        "price":   500,           # 購入価格（コイン）
        "grow":    6 * 3600,      # 成長時間（秒）= 6時間
        "harvest": 1800,          # 収穫額（コイン）
        "desc":    "収穫額が最も高いが、価格も高く成長も遅め。放置プレイ向け。",
    },
    "疾風": {
        "icon":    "⚡",
        "label":   "疾風の種",
        "price":   100,
        "grow":    45 * 60,       # 45分
        "harvest": 210,
        "desc":    "45分で育つ高速タイプ。こまめにDiscordを開く人向け。",
    },
    "節約": {
        "icon":    "🌿",
        "label":   "節約の種",
        "price":   50,
        "grow":    4 * 3600,      # 4時間
        "harvest": 350,
        "desc":    "とにかく安い。成長は遅いが初期投資を抑えたい人向け。",
    },
}

# エイリアス（ひらがな・フルネームでも検索できる）
SEED_ALIASES: dict[str, str] = {
    "豊穣の種":"豊穣","ほうじょう":"豊穣","ほうじょうのたね":"豊穣",
    "疾風の種":"疾風","しっぷう":"疾風","しっぷうのたね":"疾風","はやて":"疾風",
    "節約の種":"節約","せつやく":"節約","せつやくのたね":"節約",
}


# ── ユーティリティ ─────────────────────────────────────────────────
def _now_ts() -> float:
    return time.time()

def _fmt_time(seconds: float) -> str:
    s = int(seconds)
    if s <= 0:   return "もうすぐ！"
    if s < 60:   return f"{s}秒"
    if s < 3600: m = s // 60; return f"{m}分"
    h, r = divmod(s, 3600); m = r // 60
    return f"{h}時間{m:02d}分" if m else f"{h}時間"

def _progress_bar(ratio: float, width: int = 10) -> str:
    filled = int(ratio * width)
    return "█" * filled + "░" * (width - filled)


def _get_seeds(gdata: dict) -> dict[str, dict]:
    """サーバーのカスタム種設定を反映した種辞書を返す"""
    custom = gdata["settings"].get("custom_seeds", {})
    result = {}
    for key, base in SEEDS.items():
        merged = dict(base)
        if key in custom:
            merged.update(custom[key])
        result[key] = merged
    return result

def _get_seed(gdata: dict, key: str) -> dict:
    """デフォルト種設定にサーバーのカスタム設定を上書きして返す"""
    base      = dict(SEEDS.get(key, {}))
    overrides = gdata["settings"].get("seed_overrides", {}).get(key, {})
    base.update(overrides)
    return base

def _get_seeds(gdata: dict) -> dict:
    """全種のカスタム設定適用済み辞書を返す"""
    return {k: _get_seed(gdata, k) for k in SEEDS}

def _resolve_seed(query: str) -> str | None:
    q = query.strip().lower()
    if q in SEEDS: return q
    if q in SEED_ALIASES: return SEED_ALIASES[q]
    # 前方一致
    for k in SEEDS:
        if k.startswith(q) or SEEDS[k]["label"].startswith(query.strip()):
            return k
    return None


# ── データ読み書き ─────────────────────────────────────────────────
def _load() -> dict:
    return read_json_or_bak(FARM_PATH, {})

def _save(data: dict) -> None:
    write_json_atomic(FARM_PATH, data, indent=2)

# 区画解放価格（区画1は無料、区画2・3は有料）
DEFAULT_UNLOCK_PRICES = [0, 2000, 5000]

def _guild(data: dict, gid: int) -> dict:
    g = str(gid)
    data.setdefault(g, {
        "settings": {
            "max_plots":      3,
            "unlock_prices":  list(DEFAULT_UNLOCK_PRICES),
        },
        "farms": {}
    })
    data[g].setdefault("settings", {})
    data[g]["settings"].setdefault("max_plots",     3)
    data[g]["settings"].setdefault("unlock_prices", list(DEFAULT_UNLOCK_PRICES))
    data[g]["settings"].setdefault("custom_seeds",  {})  # 種のカスタム設定
    data[g].setdefault("farms", {})
    return data[g]

def _farm(gdata: dict, uid: int) -> dict:
    max_p = gdata["settings"]["max_plots"]
    u     = str(uid)
    if u not in gdata["farms"]:
        # 区画1のみ最初から解放
        unlocked = [i == 0 for i in range(max_p)]
        gdata["farms"][u] = {"plots": [None] * max_p, "unlocked": unlocked}
    farm = gdata["farms"][u]
    # 区画数が変わっていたら調整
    cur = len(farm["plots"])
    if cur < max_p:
        farm["plots"]    += [None] * (max_p - cur)
        farm["unlocked"] += [False] * (max_p - cur)
    elif cur > max_p:
        farm["plots"]    = farm["plots"][:max_p]
        farm["unlocked"] = farm["unlocked"][:max_p]
    farm.setdefault("unlocked", [i == 0 for i in range(max_p)])
    return farm


# ── 畑の状態Embedを生成 ────────────────────────────────────────────
def _make_farm_embed(
    member: discord.Member,
    farm:   dict,
    gdata:  dict,
    bal:    int,
    seeds:  dict | None = None,
) -> discord.Embed:
    now     = _now_ts()
    plots   = farm["plots"]
    max_p   = gdata["settings"]["max_plots"]
    ready   = 0
    growing = 0
    empty   = 0

    embed = discord.Embed(
        title=f"🌱 {member.display_name} の畑",
        color=discord.Color.green(),
    )

    unlock_prices = gdata["settings"].get("unlock_prices", DEFAULT_UNLOCK_PRICES)
    unlocked      = farm.get("unlocked", [True] + [False] * (len(plots) - 1))

    for i, plot in enumerate(plots, 1):
        is_unlocked = unlocked[i - 1] if i - 1 < len(unlocked) else False
        # ロック済みの区画
        if not is_unlocked:
            price = unlock_prices[i - 1] if i - 1 < len(unlock_prices) else "?"
            embed.add_field(
                name=f"区画 {i}  🔒 ロック中",
                value=(
                    f"解放費用: **{price:,}コイン**\n"
                    f"`!farm unlock {i}` で解放する"
                ),
                inline=False,
            )
            continue

        if plot is None:
            embed.add_field(
                name=f"区画 {i}  🈳 空き",
                value="`!farm plant <種名>` で植える",
                inline=False,
            )
            empty += 1
            continue

        seed_key = plot["seed"]
        if seeds is None: seeds = _get_seeds(gdata)
        seed     = seeds.get(seed_key, {})
        planted  = plot["planted_at"]
        ready_at = plot["ready_at"]
        elapsed  = now - planted
        total    = ready_at - planted
        ratio    = min(1.0, elapsed / total) if total > 0 else 1.0
        is_ready = now >= ready_at

        bar  = _progress_bar(ratio)
        icon = seed.get("icon", "🌱")

        if is_ready:
            embed.add_field(
                name=f"区画 {i}  {icon} {seed.get('label','?')} — ✅ 収穫可能！",
                value=(
                    f"`{bar}` **100%**\n"
                    f"収穫額: **{seed.get('harvest',0):,}コイン**\n"
                    f"▶ `!farm harvest {i}` で収穫"
                ),
                inline=False,
            )
            ready += 1
        else:
            remain = ready_at - now
            embed.add_field(
                name=f"区画 {i}  {icon} {seed.get('label','?')} — 成長中…",
                value=(
                    f"`{bar}` {ratio*100:.0f}%\n"
                    f"収穫まで: **{_fmt_time(remain)}**\n"
                    f"収穫額（予定）: {seed.get('harvest',0):,}コイン"
                ),
                inline=False,
            )
            growing += 1

    status_parts = []
    if ready   > 0: status_parts.append(f"✅ 収穫可能 {ready}区画")
    if growing > 0: status_parts.append(f"🌱 成長中 {growing}区画")
    if empty   > 0: status_parts.append(f"🈳 空き {empty}区画")
    embed.description = "  /  ".join(status_parts) or "全区画が空きです"

    embed.add_field(
        name="💰 残高", value=f"{bal:,}コイン", inline=True
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text="Akril 畑システム")
    return embed


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class Farm(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    @commands.group(name="farm", invoke_without_command=True)
    async def farm(self, ctx: commands.Context) -> None:
        """自分の畑の状態を確認する"""
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        fm    = _farm(gdata, ctx.author.id)
        bal   = eco_get(ctx.guild.id, ctx.author.id)
        seeds = _get_seeds(gdata)
        embed = _make_farm_embed(ctx.author, fm, gdata, bal, seeds)
        await ctx.send(embed=embed)

    # ── seeds ─────────────────────────────────────────────────────
    @farm.command(name="seeds", aliases=["list"])
    async def farm_seeds(self, ctx: commands.Context) -> None:
        """種の一覧と価格・収益を表示する"""
        bal   = eco_get(ctx.guild.id, ctx.author.id)
        embed = discord.Embed(
            title="🌱 種の一覧",
            description=f"💰 あなたの残高: **{bal:,}コイン**",
            color=discord.Color.green(),
        )
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        seeds = _get_seeds(gdata)
        overrides = gdata["settings"].get("seed_overrides", {})
        for key, s in seeds.items():
            grow_str    = _fmt_time(s["grow"])
            profit      = s["harvest"] - s["price"]
            sign        = "+" if profit >= 0 else ""
            can         = "✅" if bal >= s["price"] else "❌"
            custom_mark = " ✏️" if overrides.get(key) else ""
            embed.add_field(
                name=f"{s['icon']} {s['label']}{custom_mark}",
                value=(
                    f"**購入価格**: {s['price']:,}コイン {can}\n"
                    f"**成長時間**: {grow_str}\n"
                    f"**収穫額**: {s['harvest']:,}コイン（利益: **{sign}{profit:,}コイン**）\n"
                    f"📝 {s['desc']}\n"
                    f"植えるには: `!farm plant {key}`"
                ),
                inline=False,
            )
        has_custom = bool(overrides)
        note = "✏️ = カスタム設定あり  |  " if has_custom else ""
        embed.set_footer(text=note + "Akril 畑システム")
        await ctx.send(embed=embed)

    # ── plant ─────────────────────────────────────────────────────
    @farm.command(name="plant", aliases=["p"])
    async def farm_plant(self, ctx: commands.Context, *, seed_name: str) -> None:
        """種を購入して空き区画に植える"""
        data2  = _load()
        gdata2 = _guild(data2, ctx.guild.id)
        seeds  = _get_seeds(gdata2)
        seed_key = _resolve_seed(seed_name)
        if not seed_key:
            names = "  /  ".join(f"{s['icon']} {k}" for k, s in seeds.items())
            await ctx.send(embed=self._e("❌ 種が見つかりません",
                f"種名: {names}\n例: `!farm plant 疾風`",
                discord.Color.red()))
            return

        seed  = seeds[seed_key]
        price = seed["price"]

        if not eco_has(ctx.guild.id, ctx.author.id, price):
            bal = eco_get(ctx.guild.id, ctx.author.id)
            await ctx.send(embed=self._e("❌ コイン不足",
                f"**{seed['label']}** の購入に **{price:,}コイン** 必要です。\n"
                f"残高: {bal:,}コイン",
                discord.Color.red()))
            return

        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        fm    = _farm(gdata, ctx.author.id)
        plots = fm["plots"]

        # 空き区画を探す（解放済みのみ対象）
        unlocked  = fm.get("unlocked", [True] + [False] * (len(plots) - 1))
        empty_idx = next(
            (i for i, (p, u) in enumerate(zip(plots, unlocked)) if p is None and u),
            None
        )
        if empty_idx is None:
            has_locked = any(not u for u in unlocked)
            if has_locked:
                await ctx.send(embed=self._e("❌ 空き区画なし",
                    "解放済みの区画が全て埋まっています。\n"
                    "`!farm harvest` で収穫するか `!farm unlock` で区画を解放してください。",
                    discord.Color.orange()))
            else:
                await ctx.send(embed=self._e("❌ 区画が満杯",
                    "全ての区画が埋まっています。\n`!farm harvest` で収穫してから植えてください。",
                    discord.Color.orange()))
            return

        # コイン消費 + 植える
        eco_remove(ctx.guild.id, ctx.author.id, price)
        now = _now_ts()
        plots[empty_idx] = {
            "seed":       seed_key,
            "planted_at": now,
            "ready_at":   now + seed["grow"],
        }
        _save(data)

        bal = eco_get(ctx.guild.id, ctx.author.id)
        embed = discord.Embed(
            title=f"🌱 {seed['icon']} {seed['label']} を植えました！",
            color=discord.Color.green(),
        )
        embed.add_field(name="区画",     value=f"区画 {empty_idx + 1}",        inline=True)
        embed.add_field(name="成長時間", value=_fmt_time(seed["grow"]),        inline=True)
        embed.add_field(name="収穫予定", value=f"**{seed['harvest']:,}コイン**", inline=True)
        embed.add_field(name="残高",     value=f"{bal:,}コイン",               inline=True)
        embed.set_footer(text=f"収穫は `!farm harvest {empty_idx + 1}` または `!farm harvest all`  |  Akril 畑システム")
        await ctx.send(embed=embed)

    # ── harvest ───────────────────────────────────────────────────
    @farm.command(name="harvest", aliases=["h"])
    async def farm_harvest(self, ctx: commands.Context, target: str = "all") -> None:
        """
        収穫する。
        target: 区画番号（1〜）または all（デフォルト）
        """
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        fm    = _farm(gdata, ctx.author.id)
        plots = fm["plots"]
        now   = _now_ts()

        # 対象区画を決定
        if target.lower() == "all":
            indices = list(range(len(plots)))
        else:
            try:
                idx = int(target) - 1
                if not 0 <= idx < len(plots):
                    raise ValueError
                indices = [idx]
            except ValueError:
                await ctx.send(embed=self._e("❌ 無効な区画番号",
                    f"1〜{len(plots)} の番号または `all` を指定してください。",
                    discord.Color.red()))
                return

        harvested = []
        not_ready = []
        empty_cnt = 0

        for idx in indices:
            plot = plots[idx]
            if plot is None:
                empty_cnt += 1
                continue
            if now < plot["ready_at"]:
                remain = plot["ready_at"] - now
                not_ready.append((idx + 1, plot["seed"], remain))
                continue
            # 収穫！
            seed_key = plot["seed"]
            seed   = _get_seed(gdata, seed_key)
            reward = seed.get("harvest", 0)
            eco_add(ctx.guild.id, ctx.author.id, reward)
            harvested.append((idx + 1, seed_key, reward))
            plots[idx] = None  # 区画をクリア

        _save(data)

        if not harvested and not not_ready:
            await ctx.send(embed=self._e("🈳 収穫する作物なし",
                "植えられた作物がありません。`!farm plant <種名>` で植えてください。",
                discord.Color.dark_gray()))
            return

        bal   = eco_get(ctx.guild.id, ctx.author.id)
        total = sum(r for _, _, r in harvested)
        embed = discord.Embed(
            title="🎉 収穫完了！" if harvested else "⏳ まだ収穫できません",
            color=discord.Color.gold() if harvested else discord.Color.orange(),
        )

        if harvested:
            lines = [
                f"区画 {i}  {SEEDS.get(k,{}).get('icon','🌱')} {SEEDS.get(k,{}).get('label','?')} → **+{r:,}コイン**"
                for i, k, r in harvested
            ]
            embed.add_field(name="✅ 収穫した作物", value="\n".join(lines), inline=False)
            embed.add_field(name="💰 今回の合計",   value=f"**+{total:,}コイン**", inline=True)
            embed.add_field(name="💳 残高",         value=f"{bal:,}コイン",        inline=True)

        if not_ready:
            nr_lines = [
                f"区画 {i}  {SEEDS.get(k,{}).get('icon','🌱')} {SEEDS.get(k,{}).get('label','?')} — あと **{_fmt_time(r)}**"
                for i, k, r in not_ready
            ]
            embed.add_field(name="⏳ まだ成長中", value="\n".join(nr_lines), inline=False)

        embed.set_footer(text="Akril 畑システム")
        await ctx.send(embed=embed)

    # ── set（管理者）─────────────────────────────────────────────
    @farm.group(name="set", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def farm_set(self, ctx: commands.Context) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        s     = gdata["settings"]
        await ctx.send(embed=self._e("⚙️ 畑設定",
            f"最大区画数: **{s['max_plots']}**\n"
            "`!farm set plots <1〜5>` で変更できます。",
            discord.Color.blurple()))

    @farm_set.command(name="plots")
    @commands.has_permissions(administrator=True)
    async def farm_set_plots(self, ctx: commands.Context, count: int) -> None:
        """最大区画数を設定する（1〜5）"""
        if not 1 <= count <= 5:
            await ctx.send(embed=self._e("❌", "1〜5 の範囲で指定してください。", discord.Color.red()))
            return
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        old   = gdata["settings"]["max_plots"]
        gdata["settings"]["max_plots"] = count
        _save(data)
        await ctx.send(embed=self._e("✅ 区画数変更",
            f"最大区画数: **{old}** → **{count}**",
            discord.Color.green()))


    # ── unlock ────────────────────────────────────────────────────
    @farm.command(name="unlock")
    async def farm_unlock(self, ctx: commands.Context, plot_num: int) -> None:
        """
        コインを支払って区画を解放する。
        区画1は最初から解放済み。区画2・3は有料。
        """
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        fm    = _farm(gdata, ctx.author.id)
        plots    = fm["plots"]
        unlocked = fm.get("unlocked", [True] + [False] * (len(plots) - 1))
        prices   = gdata["settings"].get("unlock_prices", DEFAULT_UNLOCK_PRICES)
        max_p    = gdata["settings"]["max_plots"]

        if not 1 <= plot_num <= max_p:
            await ctx.send(embed=self._e("❌ 無効な区画番号",
                f"1〜{max_p} の番号を指定してください。", discord.Color.red()))
            return
        idx = plot_num - 1
        if unlocked[idx]:
            await ctx.send(embed=self._e("⚠️ 解放済み",
                f"区画 {plot_num} はすでに解放されています。", discord.Color.orange()))
            return

        price = prices[idx] if idx < len(prices) else 0
        if price == 0:
            # 無料解放
            unlocked[idx] = True
            fm["unlocked"] = unlocked
            _save(data)
            await ctx.send(embed=self._e("✅ 区画を解放しました",
                f"区画 {plot_num} を解放しました！", discord.Color.green()))
            return

        if not eco_has(ctx.guild.id, ctx.author.id, price):
            bal = eco_get(ctx.guild.id, ctx.author.id)
            await ctx.send(embed=self._e("❌ コイン不足",
                f"区画 {plot_num} の解放には **{price:,}コイン** 必要です。"
                f" 残高: {bal:,}コイン（不足: {price - bal:,}コイン）",
                discord.Color.red()))
            return

        eco_remove(ctx.guild.id, ctx.author.id, price)
        unlocked[idx]  = True
        fm["unlocked"] = unlocked
        _save(data)

        bal   = eco_get(ctx.guild.id, ctx.author.id)
        embed = discord.Embed(
            title=f"✅ 区画 {plot_num} を解放しました！",
            color=discord.Color.gold(),
        )
        embed.add_field(name="支払い額", value=f"**{price:,}コイン**", inline=True)
        embed.add_field(name="残高",     value=f"{bal:,}コイン",       inline=True)
        embed.add_field(name="使い方",   value=f"`!farm plant <種名>` で種を植えましょう", inline=False)
        embed.set_footer(text="Akril 畑システム")
        await ctx.send(embed=embed)


    @farm_set.command(name="unlock")
    @commands.has_permissions(administrator=True)
    async def farm_set_unlock(self, ctx: commands.Context, plot_num: int, price: int) -> None:
        """区画の解放価格を設定する（管理者のみ）。区画番号 2〜3 を指定。"""
        if not 2 <= plot_num <= 3:
            await ctx.send(embed=self._e("❌", "2 または 3 を指定してください（区画1は常に無料）。", discord.Color.red()))
            return
        if price < 0:
            await ctx.send(embed=self._e("❌", "0以上の値を指定してください。", discord.Color.red()))
            return
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        prices = gdata["settings"].setdefault("unlock_prices", list(DEFAULT_UNLOCK_PRICES))
        idx    = plot_num - 1
        while len(prices) <= idx:
            prices.append(0)
        old   = prices[idx]
        prices[idx] = price
        _save(data)
        await ctx.send(embed=self._e("✅ 解放価格変更",
            f"区画 {plot_num} の解放価格: **{old:,}** → **{price:,}コイン**",
            discord.Color.green()))


    @farm_set.command(name="reset_seeds")
    @commands.has_permissions(administrator=True)
    async def farm_set_reset_seeds(self, ctx: commands.Context) -> None:
        """全種の設定をデフォルトに戻す（管理者のみ）"""
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        gdata["settings"]["custom_seeds"] = {}
        _save(data)
        await ctx.send(embed=self._e("✅ 種設定をリセット",
            "全ての種の価格・収穫額・成長時間をデフォルトに戻しました。",
            discord.Color.green()))


    @farm_set.command(name="seed")
    @commands.has_permissions(administrator=True)
    async def farm_set_seed(
        self, ctx: commands.Context,
        seed_name: str, key: str, value: str
    ) -> None:
        """
        種の設定を変更する（管理者のみ）。

        種名: 豊穣 / 疾風 / 節約
        変更できる項目（key）:
          price   — 購入価格（コイン）
          harvest — 収穫額（コイン）
          grow    — 成長時間（分）

        例:
          !farm set seed 疾風 price 200
          !farm set seed 豊穣 harvest 2500
          !farm set seed 節約 grow 180   （180分 = 3時間）
        """
        seed_key = _resolve_seed(seed_name)
        if not seed_key:
            names = " / ".join(SEEDS.keys())
            await ctx.send(embed=self._e("❌ 種が見つかりません",
                f"種名: {names}", discord.Color.red()))
            return

        key = key.lower()
        if key not in ("price", "harvest", "grow"):
            await ctx.send(embed=self._e("❌ 無効な項目",
                "`price`（購入価格）/ `harvest`（収穫額）/ `grow`（成長時間・分）のいずれかを指定してください。",
                discord.Color.red()))
            return

        try:
            val = int(value)
            if val <= 0:
                raise ValueError
        except ValueError:
            await ctx.send(embed=self._e("❌", "1以上の整数を指定してください。", discord.Color.red()))
            return

        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        ov    = gdata["settings"].setdefault("seed_overrides", {})
        ov.setdefault(seed_key, {})

        seed_default = SEEDS[seed_key]
        old_val      = ov[seed_key].get(key, seed_default.get(key, 0))

        # grow は「分」で入力して秒に変換して保存
        if key == "grow":
            ov[seed_key][key] = val * 60
            old_str = _fmt_time(old_val)
            new_str = _fmt_time(val * 60)
        else:
            ov[seed_key][key] = val
            old_str = f"{old_val:,}コイン"
            new_str = f"{val:,}コイン"

        # カスタム設定が全てデフォルトと同じなら削除
        base = seed_default
        if all(ov[seed_key].get(k) == base.get(k) for k in ov[seed_key]):
            del ov[seed_key]

        _save(data)

        label_map = {"price": "購入価格", "harvest": "収穫額", "grow": "成長時間"}
        seed = SEEDS[seed_key]
        embed = discord.Embed(
            title=f"✅ {seed['icon']} {seed['label']} の {label_map[key]} を変更しました",
            color=discord.Color.green(),
        )
        embed.add_field(name="変更前", value=old_str, inline=True)
        embed.add_field(name="変更後", value=new_str, inline=True)
        if key == "grow":
            embed.set_footer(text=f"成長時間は分で入力（{val}分 = {_fmt_time(val*60)}）  |  Akril 畑システム")
        else:
            # 利益も表示
            effective = _get_seed(gdata, seed_key)
            profit    = effective["harvest"] - effective["price"]
            sign      = "+" if profit >= 0 else ""
            embed.add_field(name="現在の利益", value=f"{sign}{profit:,}コイン", inline=True)
        await ctx.send(embed=embed)

    @farm_set.command(name="reset_seed")
    @commands.has_permissions(administrator=True)
    async def farm_set_reset_seed(
        self, ctx: commands.Context, seed_name: str | None = None
    ) -> None:
        """種の設定をデフォルトに戻す（管理者のみ）。種名省略で全種リセット。"""
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        ov    = gdata["settings"].get("seed_overrides", {})

        if seed_name:
            seed_key = _resolve_seed(seed_name)
            if not seed_key:
                await ctx.send(embed=self._e("❌", "種が見つかりません。", discord.Color.red())); return
            ov.pop(seed_key, None)
            msg = f"**{SEEDS[seed_key]['label']}** をデフォルト設定に戻しました。"
        else:
            gdata["settings"]["seed_overrides"] = {}
            msg = "全種の設定をデフォルトに戻しました。"

        _save(data)
        await ctx.send(embed=self._e("✅ リセット完了", msg, discord.Color.green()))

    # ── reset（管理者）───────────────────────────────────────────
    @farm.command(name="reset")
    @commands.has_permissions(administrator=True)
    async def farm_reset(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        if member:
            gdata["farms"].pop(str(member.id), None)
            _save(data)
            await ctx.send(embed=self._e("✅",
                f"{member.mention} の畑データをリセットしました。", discord.Color.green()))
        else:
            gdata["farms"] = {}
            _save(data)
            await ctx.send(embed=self._e("✅ 全リセット",
                "全ユーザーの畑データをリセットしました。", discord.Color.green()))

    # ── エラーハンドラ ────────────────────────────────────────────
    @farm.error
    async def farm_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e("🔒", "管理者権限が必要です。", discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._e("❌ 引数エラー",
                "`!farm` でヘルプを確認してください。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Farm(bot))
    print("[Farm] 畑システムを読み込みました")