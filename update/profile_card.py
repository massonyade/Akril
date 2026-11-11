"""
Akril — 統合プロフィール (!me)

これまで自分の情報を見るには
  !eco / !eco stats / !bj stats / !vcinfo / !activity / !ach / !stock portfolio / !farm
と6〜8個のコマンドを打つ必要があった。それを1枚にまとめる。

設計方針:
  ・**他モジュールの関数は呼ばず、保存済み JSON を直接読む。**
    economy.py などは呼ぶたびにファイルを書き戻す実装なので、
    表示のためだけに呼ぶと不要な書き込みが発生する。
  ・**キーは必ず .get() で読む。**
    どのモジュールもサーバーごとに構造が育つ作りで、
    古いサーバーのデータには新しいキーが無いことがある。
    1つ欠けただけでプロフィール全体が落ちるのは割に合わない。
  ・データが無いセクションは黙って省く。ミニゲームを入れていないサーバーで
    「0コイン」「0勝0敗」が並ぶと、あるはずのない機能があるように見えるため。

コマンド:
  !me [@ユーザー]   — プロフィールカード
  !rank [@ユーザー] — 各ランキングでの順位だけをまとめて表示
"""
from __future__ import annotations

import os
import time

import discord
from discord.ext import commands

from utils import create_embed, load_json

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _j(name: str) -> dict:
    """update/ 直下の JSON を読む。壊れていても空辞書を返す。"""
    try:
        data = load_json(os.path.join(BASE_DIR, name), {})
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — 表示のために落ちない
        return {}


def _g(data: dict, guild_id: int) -> dict:
    v = data.get(str(guild_id), {})
    return v if isinstance(v, dict) else {}


def _fmt_dur(sec: int) -> str:
    sec = int(sec)
    h, r = divmod(sec, 3600)
    m = r // 60
    if h >= 24:
        d, h = divmod(h, 24)
        return f"{d}日{h}時間"
    if h:
        return f"{h}時間{m}分"
    return f"{m}分"


def _rank_of(values: dict[str, float], user_id: int) -> tuple[int, int]:
    """(順位, 母数)。対象が居なければ (0, 母数)。"""
    items = sorted(values.items(), key=lambda kv: -kv[1])
    total = len(items)
    for i, (uid, _v) in enumerate(items, 1):
        if uid == str(user_id):
            return i, total
    return 0, total


def _medal(rank: int) -> str:
    return {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank, f"#{rank}")


class Profile(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # ── 各セクションの組み立て ──────────────────────────────────
    def _economy(self, gid: int, uid: int) -> tuple[str | None, int]:
        g = _g(_j("economy.json"), gid)
        users = g.get("users", {})
        u = users.get(str(uid))
        if not u:
            return None, 0
        bal = int(u.get("balance", 0))
        earned = int(u.get("total_earned", 0))
        spent = int(u.get("total_spent", 0))
        rank, total = _rank_of(
            {k: float(v.get("balance", 0)) for k, v in users.items()}, uid
        )
        body = f"**{bal:,}** コイン"
        if rank:
            body += f"　（{_medal(rank)} / {total}人）"
        body += f"\n累計 +{earned:,} / -{spent:,}　取引 {u.get('transaction_count', 0)} 回"
        return body, bal

    def _activity(self, gid: int, uid: int) -> str | None:
        g = _g(_j("economy_link.json"), gid)
        st = g.get("stats", {}).get(str(uid))
        if not st:
            return None
        msgs = int(st.get("msgs", 0))
        vc_min = int(st.get("vc_min", 0))
        earned = int(st.get("earned", 0))
        return (f"発言 **{msgs:,}** 回　VC **{_fmt_dur(vc_min * 60)}**\n"
                f"活動で稼いだコイン **{earned:,}**")

    def _perks(self, gid: int, uid: int) -> str | None:
        g = _g(_j("economy_link.json"), gid)
        owned = g.get("owned", {}).get(str(uid), {})
        if not owned:
            return None
        names = {"color": "🎨 カラーロール", "vc": "🔊 一時VC", "pin": "📌 ピン留め権"}
        lines = []
        for pid, info in owned.items():
            exp = int(info.get("expires", 0) or 0)
            when = f"<t:{exp}:R> まで" if exp else "使い切り"
            lines.append(f"{names.get(pid, pid)}　{when}")
        return "\n".join(lines)

    def _blackjack(self, gid: int, uid: int) -> str | None:
        g = _g(_j("blackjack_data.json"), gid)
        u = g.get("users", {}).get(str(uid))
        if not u:
            return None
        w, l, p = int(u.get("wins", 0)), int(u.get("losses", 0)), int(u.get("pushes", 0))
        if w + l + p == 0:
            return None
        rate = w / (w + l) * 100 if (w + l) else 0.0
        net = int(u.get("total_won", 0)) - int(u.get("total_wagered", 0))
        sign = "+" if net >= 0 else ""
        return (f"**{w}**勝 **{l}**敗 **{p}**分　勝率 **{rate:.1f}%**\n"
                f"BJ {u.get('blackjacks', 0)} 回　最高連勝 {u.get('win_streak', 0)}　"
                f"収支 {sign}{net:,}")

    def _stock(self, gid: int, uid: int) -> tuple[str | None, int]:
        g = _g(_j("stock_data.json"), gid)
        stocks = g.get("stocks", {})
        hold = g.get("holdings", {}).get(str(uid), {})
        if not hold:
            return None, 0
        value = 0.0
        cost = 0.0
        lines = []
        for sym, h in hold.items():
            shares = int(h.get("shares", 0))
            if shares <= 0:
                continue
            price = float(stocks.get(sym, {}).get("price", 0.0))
            avg = float(h.get("avg_cost", 0.0))
            value += price * shares
            cost += avg * shares
            lines.append(f"`{sym}` {shares:,}株")
        if not lines:
            return None, 0
        pl = value - cost
        sign = "+" if pl >= 0 else ""
        return (f"評価額 **{int(value):,}** コイン　（{sign}{int(pl):,}）\n"
                + "　".join(lines[:6])), int(value)

    def _vc(self, gid: int, uid: int) -> str | None:
        g = _g(_j("vcinfo_data.json"), gid)
        u = g.get(str(uid))
        if not u:
            return None
        sec = int(u.get("total_time_sec", 0))
        if sec <= 0:
            return None
        rank, total = _rank_of(
            {k: float(v.get("total_time_sec", 0)) for k, v in g.items()
             if isinstance(v, dict)}, uid
        )
        body = f"通算 **{_fmt_dur(sec)}**"
        if rank:
            body += f"　（{_medal(rank)} / {total}人）"
        body += (f"\n参加 {u.get('join_count', 0)} 回　"
                 f"最長 {_fmt_dur(u.get('longest_session', 0))}")
        return body

    def _achievements(self, gid: int, uid: int) -> str | None:
        g = _g(_j("achievement_data.json"), gid)
        allach = g.get("achievements", {})
        if not allach:
            return None
        mine = g.get("user_ach", {}).get(str(uid), [])
        got, total = len(mine), len(allach)
        filled = int(got / total * 10) if total else 0
        bar = "█" * filled + "░" * (10 - filled)
        return f"`[{bar}]` **{got} / {total}** 解除"

    def _farm(self, gid: int, uid: int) -> str | None:
        g = _g(_j("farm_data.json"), gid)
        f = g.get("farms", {}).get(str(uid))
        if not f:
            return None
        plots = f.get("plots", []) or []
        planted = [p for p in plots if p]
        if not plots:
            return None
        now = time.time()
        ready = sum(1 for p in planted if now >= float(p.get("ready_at", 0)))
        unlocked = sum(1 for u in (f.get("unlocked", []) or []) if u)
        body = f"区画 **{len(planted)} / {unlocked or len(plots)}** 使用中"
        if ready:
            body += f"\n🎉 **{ready} 区画が収穫できます**（`!farm harvest`）"
        elif planted:
            nxt = min(float(p.get("ready_at", 0)) for p in planted)
            body += f"\n次の収穫 <t:{int(nxt)}:R>"
        return body

    # ── !me ───────────────────────────────────────────────────────
    @commands.command(name="me", aliases=["profile", "mypage"],
                      brief="自分の情報をまとめて表示")
    async def me(self, ctx: commands.Context,
                 member: discord.Member | None = None) -> None:
        """コイン・活動・ミニゲーム・VC・実績を1枚にまとめて表示します。"""
        target = member or ctx.author
        gid, uid = ctx.guild.id, target.id

        eco_body, bal = self._economy(gid, uid)
        stock_body, stock_val = self._stock(gid, uid)

        embed = discord.Embed(
            title=f"👤 {target.display_name} のプロフィール",
            color=target.color if target.color.value else discord.Color.blurple(),
        )
        embed.set_thumbnail(url=target.display_avatar.url if target.display_avatar else None)

        joined = getattr(target, "joined_at", None)
        head = [f"<@{uid}>"]
        if joined:
            head.append(f"参加 <t:{int(joined.timestamp())}:R>")
        head.append(f"アカウント作成 <t:{int(target.created_at.timestamp())}:R>")
        embed.description = "　·　".join(head)

        sections: list[tuple[str, str | None]] = [
            ("💰 コイン",       eco_body),
            ("📈 保有株",       stock_body),
            ("🎁 活動",         self._activity(gid, uid)),
            ("✨ 有効な特典",   self._perks(gid, uid)),
            ("🃏 ブラックジャック", self._blackjack(gid, uid)),
            ("🌱 畑",           self._farm(gid, uid)),
            ("🔊 ボイスチャット", self._vc(gid, uid)),
            ("🏆 実績",         self._achievements(gid, uid)),
        ]
        shown = 0
        for name, body in sections:
            if body:
                embed.add_field(name=name, value=body, inline=False)
                shown += 1

        if not shown:
            embed.add_field(
                name="まだ記録がありません",
                value=("このサーバーでの活動記録がまだありません。\n"
                       "`!eco daily` や `!kuzi` から始めてみてください。"),
                inline=False,
            )
        elif bal or stock_val:
            embed.add_field(
                name="💎 総資産",
                value=f"**{bal + stock_val:,}** コイン相当（現金 + 株式評価額）",
                inline=False,
            )

        roles = [r.mention for r in reversed(target.roles) if not r.is_default()][:8]
        if roles:
            embed.add_field(name="🎭 ロール", value=" ".join(roles), inline=False)

        embed.set_footer(text="!me @ユーザー で他の人も見られます")
        await ctx.send(embed=embed)

    @commands.command(name="rank", aliases=["myrank"],
                      brief="各ランキングでの自分の順位")
    async def rank(self, ctx: commands.Context,
                   member: discord.Member | None = None) -> None:
        """コイン・VC時間・活動量それぞれの順位をまとめて表示します。"""
        target = member or ctx.author
        gid, uid = ctx.guild.id, target.id
        rows = []

        eco = _g(_j("economy.json"), gid).get("users", {})
        if eco:
            r, t = _rank_of({k: float(v.get("balance", 0)) for k, v in eco.items()}, uid)
            rows.append(f"💰 コイン　{_medal(r) if r else '圏外'}　/ {t}人")

        vc = _g(_j("vcinfo_data.json"), gid)
        vcv = {k: float(v.get("total_time_sec", 0)) for k, v in vc.items()
               if isinstance(v, dict)}
        if vcv:
            r, t = _rank_of(vcv, uid)
            rows.append(f"🔊 VC滞在　{_medal(r) if r else '圏外'}　/ {t}人")

        st = _g(_j("economy_link.json"), gid).get("stats", {})
        if st:
            r, t = _rank_of({k: float(v.get("msgs", 0)) for k, v in st.items()}, uid)
            rows.append(f"💬 発言数　{_medal(r) if r else '圏外'}　/ {t}人")
            r, t = _rank_of({k: float(v.get("earned", 0)) for k, v in st.items()}, uid)
            rows.append(f"🎁 活動報酬　{_medal(r) if r else '圏外'}　/ {t}人")

        bj = _g(_j("blackjack_data.json"), gid).get("users", {})
        if bj:
            r, t = _rank_of({k: float(v.get("wins", 0)) for k, v in bj.items()}, uid)
            rows.append(f"🃏 BJ勝利数　{_medal(r) if r else '圏外'}　/ {t}人")

        await ctx.send(embed=create_embed(
            f"📊 {target.display_name} の順位",
            "\n".join(rows) or "まだ集計できるデータがありません。",
            discord.Color.blurple(),
        ))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Profile(bot))
    print("[Feature] 統合プロフィール(!me) を読み込みました")
