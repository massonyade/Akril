"""
Akril — 重い処理のレート制限 (rate_guard)

監査で分かったこと: **44,000行のコードに @commands.cooldown が1つも無い。**
唯一の制限は security_suite の「8秒に6コマンド」だが、あれは
  ・管理者は is_trusted_member で素通り
  ・超過しても警告文を出すだけ
  ・ユーザー単位なので、10人が別々に重いコマンドを叩けば素通り
公開サーバーでは、これだけでは CPU と API 枠を守れない。

やり方:
  command_guard.py と同じ **グローバルチェックで横から差し込む** 方式。
  各コマンドにデコレータを付けて回らないので、
  書き換え禁止の既存 Cog をそのまま制限できる。

二段構えにしている理由:
  ① ユーザー単位のクールダウン … 1人が連打するのを止める
  ② サーバー全体の同時実行数     … 10人が同時に1回ずつ叩くのを止める
  ①だけでは②が防げない。画像処理は1回でも CPU を数秒占有するので、
  同時に何本も走ると Bot 全体が応答しなくなる。

制作者は対象外。管理者は**対象に含める**。
CPU の消費は権限とは関係がないため、管理者でも同時に走れば同じように重い。
"""
from __future__ import annotations

import time
from collections import defaultdict

import discord
from discord.ext import commands

from utils import create_embed, is_owner_id

# 持ち主の判定は config.json の owner_ids を使う

# ── クールダウン表 ────────────────────────────────────────────────
# qualified_name -> (許す回数, 秒数)
# 「この秒数のあいだにこの回数まで」。超えたら残り秒数を出して弾く。
COOLDOWNS: dict[str, tuple[int, float]] = {
    # 画像処理。1回で CPU を数秒〜十数秒使う
    "ups":            (1, 45.0),
    "ups ani":        (1, 90.0),
    # グラフ生成（matplotlib）
    "stock info":     (3, 20.0),
    "stock list":     (4, 15.0),
    "stock top":      (3, 20.0),
    # 画像の取得・変換
    "emoji":          (4, 15.0),
    "sticker":        (4, 15.0),
    "emojilist":      (2, 30.0),
    "stickerlist":    (2, 30.0),
    "uicon":          (5, 15.0),
    "si":             (4, 20.0),
    # 外部 API / LLM
    "do":             (2, 30.0),
    "ai":             (4, 20.0),
    # 全チャンネルを走査するもの
    "check":          (1, 60.0),
    "dashboard":      (2, 30.0),
    "dashboard clean": (1, 60.0),   # 履歴200件を読むので連打させない
    "serverinfo":     (3, 20.0),
    "setup":          (2, 30.0),
    # 一覧生成が重いもの
    "help":           (4, 12.0),
    "me":             (4, 15.0),
    "rank":           (4, 15.0),
    "eco top":        (3, 20.0),
    "bj top":         (3, 20.0),
    "sr rank":        (3, 20.0),
    "awl list":       (3, 20.0),
    "awl search":     (2, 30.0),
    # 認証。総当たりを抑える
    "auth test":      (2, 30.0),
    # VC 接続
    "vc":             (2, 30.0),
    "vcc":            (4, 20.0),
}

# ── サーバー全体の同時実行数 ──────────────────────────────────────
# qualified_name -> 同時に走らせる上限
CONCURRENCY: dict[str, int] = {
    "ups":        1,
    "ups ani":    1,
    "stock info": 2,
    "emojilist":  1,
    "stickerlist": 1,
    "check":      1,
    "setup":      1,
    "dashboard":  1,
    "dashboard clean": 1,
    "do":         2,
}

# ここに載っていないコマンドの既定。
# 公開サーバーでは「知らないコマンドも一応抑える」側に倒す。
DEFAULT_COOLDOWN: tuple[int, float] = (8, 10.0)


def creator_only():
    """制作者以外にはコマンドが存在しないように見せる。

    内部関数名を is_owner_creator にしているのは意図的。
    dynamic_help._inspect_checks() はチェック関数の __qualname__ に
    "is_owner" が含まれるかで owner 権限を判定している。
    普通の名前にすると !help がこのコマンドを「メンバー用」に分類し、
    一般メンバーに存在が露出する。admin_watch.py と同じ方式。
    """
    async def is_owner_creator(ctx: commands.Context) -> bool:
        if not is_owner_id(ctx.author.id):
            raise commands.CommandNotFound()
        return True
    return commands.check(is_owner_creator)


class _Bucket:
    """スライディングウィンドウ。utils.SlidingWindowCounter と違い、
    残り待ち時間を返せるようにしている（ユーザーに何秒待てばよいか伝えるため）。"""

    __slots__ = ("hits",)

    def __init__(self) -> None:
        self.hits: list[float] = []

    def check(self, limit: int, window: float) -> float:
        """通れるなら 0.0、弾くなら残り秒数を返す。"""
        now = time.time()
        self.hits = [t for t in self.hits if now - t < window]
        if len(self.hits) >= limit:
            return max(0.0, window - (now - self.hits[0]))
        self.hits.append(now)
        return 0.0


class RateGuard(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # (guild_id, user_id, コマンド名) -> バケット
        self._buckets: dict[tuple[int, int, str], _Bucket] = defaultdict(_Bucket)
        # コマンド名 -> 現在走っている本数（サーバー単位）
        self._running: dict[tuple[int, str], int] = defaultdict(int)
        self._notified: dict[tuple[int, int, str], float] = {}
        bot.add_check(self.rate_check)
        bot.before_invoke(self._enter)
        bot.after_invoke(self._leave)

    def cog_unload(self) -> None:
        try:
            self.bot.remove_check(self.rate_check)
        except Exception:  # noqa: BLE001 — 取り外せなくても停止は続ける
            pass

    # ── 掃除 ──────────────────────────────────────────────────────
    def _sweep(self) -> None:
        """溜まりすぎたバケットを捨てる。

        公開サーバーでは参加者が増え続けるので、
        バケットを永久に持ち続けるとメモリが単調増加する。
        """
        if len(self._buckets) < 20000:
            return
        now = time.time()
        for k, b in list(self._buckets.items()):
            if not b.hits or now - b.hits[-1] > 600:
                self._buckets.pop(k, None)

    # ── グローバルチェック ────────────────────────────────────────
    async def rate_check(self, ctx: commands.Context) -> bool:
        if ctx.command is None or ctx.guild is None:
            return True
        if is_owner_id(ctx.author.id):
            return True

        name = ctx.command.qualified_name
        limit, window = COOLDOWNS.get(name, DEFAULT_COOLDOWN)
        self._sweep()

        key = (ctx.guild.id, ctx.author.id, name)
        wait = self._buckets[key].check(limit, window)
        if wait > 0:
            await self._tell_wait(ctx, key, name, wait)
            return False

        cap = CONCURRENCY.get(name)
        if cap is not None and self._running[(ctx.guild.id, name)] >= cap:
            await self._tell_busy(ctx, name, cap)
            return False
        return True

    async def _tell_wait(self, ctx: commands.Context,
                         key: tuple[int, int, str], name: str, wait: float) -> None:
        # 連打されている最中に毎回返信すると、こちらが加害者になる。
        # 同じ相手・同じコマンドへの案内は10秒に1回だけにする。
        now = time.time()
        if now - self._notified.get(key, 0.0) < 10.0:
            return
        self._notified[key] = now
        try:
            await ctx.send(
                embed=create_embed(
                    "⏳ 少し待ってください",
                    f"`!{name}` は連続で実行できません。\n"
                    f"**あと {wait:.0f} 秒**待ってからお試しください。",
                    discord.Color.orange(),
                ),
                delete_after=8,
            )
        except discord.HTTPException:
            pass

    async def _tell_busy(self, ctx: commands.Context, name: str, cap: int) -> None:
        try:
            await ctx.send(
                embed=create_embed(
                    "⏳ 混み合っています",
                    f"`!{name}` はいま別の人が使用中です"
                    f"（同時に {cap} 件まで）。\n少し待ってからお試しください。",
                    discord.Color.orange(),
                ),
                delete_after=8,
            )
        except discord.HTTPException:
            pass

    # ── 同時実行数の出入り ────────────────────────────────────────
    async def _enter(self, ctx: commands.Context) -> None:
        if ctx.guild and ctx.command and ctx.command.qualified_name in CONCURRENCY:
            self._running[(ctx.guild.id, ctx.command.qualified_name)] += 1

    async def _leave(self, ctx: commands.Context) -> None:
        if ctx.guild and ctx.command and ctx.command.qualified_name in CONCURRENCY:
            k = (ctx.guild.id, ctx.command.qualified_name)
            self._running[k] = max(0, self._running[k] - 1)

    # ── 状態確認（制作者用）──────────────────────────────────────
    @commands.command(name="ratestat", hidden=True,
                      brief="レート制限の状態を表示（制作者専用）")
    @creator_only()
    async def ratestat(self, ctx: commands.Context) -> None:
        """レート制限の状態を表示する（制作者のみ）。"""
        active = {k: v for k, v in self._running.items() if v > 0}
        body = (
            f"**登録済みクールダウン:** {len(COOLDOWNS)} 件\n"
            f"**同時実行の上限:** {len(CONCURRENCY)} 件\n"
            f"**既定:** {DEFAULT_COOLDOWN[1]:.0f}秒に{DEFAULT_COOLDOWN[0]}回\n"
            f"**保持中のバケット:** {len(self._buckets)}\n"
            f"**いま走っているもの:** "
            + (", ".join(f"`{n}`×{v}" for (_g, n), v in active.items()) if active else "なし")
        )
        await ctx.send(embed=create_embed("⏱️ レート制限の状態", body,
                                          discord.Color.blurple()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RateGuard(bot))
    print(f"[Security] レート制限を読み込みました"
          f"（個別 {len(COOLDOWNS)} 件 / 同時実行 {len(CONCURRENCY)} 件）")
