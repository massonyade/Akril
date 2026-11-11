"""
Akril — 個人宛のお知らせ (!notify)

これまで Akril はサーバーには通知するが、個人には通知していなかった。
そのため「畑に植えたまま忘れる」「デイリーを取り忘れる」「特典が黙って失効する」
という取りこぼしが起きていた。すでにある機能を思い出してもらうための仕組み。

**必ずオプトイン。** 既定は無効で、`!notify on` を実行した人にだけ届く。
勝手に DM を送る Bot は嫌われるため、ここは緩めない。

送る内容:
  🌱 畑の収穫  — 作物が育ったとき（1回の収穫につき1通）
  ✨ 特典の失効 — 失効の1時間前
  🎁 デイリー   — その日まだ受け取っていないものを、指定時刻にまとめて1通

送り先:
  DM を既定とし、DM が閉じている人には送らない（サーバーで晒さないため）。
  `!notify here` を使うと、そのチャンネルでのメンションに切り替えられる。

コマンド:
  !notify              — 自分の設定を表示
  !notify on / off     — 受け取りの有効・無効
  !notify farm|perk|daily  — 種類ごとに切替
  !notify hour <0-23>  — デイリーのお知らせ時刻（JST）
  !notify here / dm    — 送り先の切替
  !notify test         — テスト送信
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

from utils import create_embed, load_json, save_json

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "notify_config.json")
JST         = timezone(timedelta(hours=9))

CHECK_MINUTES = 2          # 畑・特典の見回り間隔
PERK_LEAD_SEC = 3600       # 特典の失効を何秒前に知らせるか
SAVE_SEC      = 60

DEFAULT_USER = {
    "enabled": False,      # 既定は無効。!notify on を実行した人にだけ届く
    "farm":    True,
    "perk":    True,
    "daily":   True,
    "hour":    20,          # JST。デイリーのお知らせ時刻
    "channel": None,        # None なら DM、数値ならそのチャンネルでメンション
    "sent":    {},          # 重複防止マーカー
}

KIND_LABEL = {
    "farm":  "🌱 畑の収穫",
    "perk":  "✨ 特典の失効",
    "daily": "🎁 デイリーの取り忘れ",
}


def _j(name: str) -> dict:
    try:
        d = load_json(os.path.join(BASE_DIR, name), {})
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _today() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d")


class NotifyMe(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._cfg: dict = load_json(CONFIG_PATH, {})
        self._dirty = False
        self.watcher.start()
        self.saver.start()

    def cog_unload(self) -> None:
        self.watcher.cancel()
        self.saver.cancel()
        self._save(force=True)

    # ── 設定 ──────────────────────────────────────────────────────
    def u(self, guild_id: int, user_id: int) -> dict:
        g = self._cfg.setdefault(str(guild_id), {})
        cur = g.setdefault(str(user_id), {})
        for k, v in DEFAULT_USER.items():
            if k not in cur:
                cur[k] = dict(v) if isinstance(v, dict) else v
        return cur

    def _subscribers(self, guild_id: int) -> dict[str, dict]:
        return {
            uid: c for uid, c in self._cfg.get(str(guild_id), {}).items()
            if isinstance(c, dict) and c.get("enabled")
        }

    def _save(self, force: bool = False) -> None:
        if self._dirty or force:
            save_json(CONFIG_PATH, self._cfg)
            self._dirty = False

    @tasks.loop(seconds=SAVE_SEC)
    async def saver(self) -> None:
        self._save()

    # ── 送信 ──────────────────────────────────────────────────────
    async def _deliver(self, guild: discord.Guild, member: discord.Member,
                       cfg: dict, embed: discord.Embed) -> bool:
        ch_id = cfg.get("channel")
        if ch_id:
            ch = guild.get_channel(int(ch_id))
            if isinstance(ch, discord.TextChannel):
                try:
                    await ch.send(member.mention, embed=embed)
                    return True
                except (discord.Forbidden, discord.HTTPException):
                    return False
            return False
        try:
            await member.send(embed=embed)
            return True
        except (discord.Forbidden, discord.HTTPException):
            return False

    def _once(self, cfg: dict, key: str, ttl: int = 86400) -> bool:
        """同じお知らせを二重に送らないための印。送ってよければ True。"""
        sent = cfg.setdefault("sent", {})
        now = int(time.time())
        for k, t in list(sent.items()):
            if now - int(t) > 7 * 86400:
                sent.pop(k, None)
        if now - int(sent.get(key, 0)) < ttl:
            return False
        sent[key] = now
        self._dirty = True
        return True

    # ── 見回り ────────────────────────────────────────────────────
    @tasks.loop(minutes=CHECK_MINUTES)
    async def watcher(self) -> None:
        for guild in list(self.bot.guilds):
            subs = self._subscribers(guild.id)
            if not subs:
                continue
            try:
                await self._check_farm(guild, subs)
                await self._check_perk(guild, subs)
                await self._check_daily(guild, subs)
            except Exception as e:  # noqa: BLE001 — 1サーバーの失敗で全体を止めない
                print(f"[NotifyMe] {guild.name}: {type(e).__name__}: {e}")
        self._save()

    @watcher.before_loop
    @saver.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()

    async def _check_farm(self, guild: discord.Guild, subs: dict) -> None:
        farms = _j("farm_data.json").get(str(guild.id), {}).get("farms", {})
        if not farms:
            return
        now = time.time()
        for uid, cfg in subs.items():
            if not cfg.get("farm", True):
                continue
            f = farms.get(uid)
            if not f:
                continue
            plots = [p for p in (f.get("plots") or []) if p]
            ready = [p for p in plots if now >= float(p.get("ready_at", 0))]
            if not ready:
                continue
            # 収穫されるまで鳴り続けないよう、同じ区画構成では1日1回だけにする
            key = "farm:" + ",".join(sorted(str(p.get("planted_at", "")) for p in ready))
            if not self._once(cfg, key):
                continue
            member = guild.get_member(int(uid))
            if not member:
                continue
            await self._deliver(guild, member, cfg, create_embed(
                "🌱 作物が育ちました",
                f"**{guild.name}** の畑で **{len(ready)} 区画** が収穫できます。\n"
                "`!farm harvest` で収穫してください。",
                discord.Color.green(),
            ))

    async def _check_perk(self, guild: discord.Guild, subs: dict) -> None:
        owned_all = _j("economy_link.json").get(str(guild.id), {}).get("owned", {})
        if not owned_all:
            return
        now = time.time()
        names = {"color": "🎨 カラーロール", "vc": "🔊 一時ボイスチャンネル",
                 "pin": "📌 ピン留め権"}
        for uid, cfg in subs.items():
            if not cfg.get("perk", True):
                continue
            owned = owned_all.get(uid, {})
            soon = []
            for pid, info in owned.items():
                exp = float(info.get("expires", 0) or 0)
                if exp and 0 < exp - now <= PERK_LEAD_SEC:
                    soon.append((pid, int(exp)))
            if not soon:
                continue
            key = "perk:" + ",".join(f"{p}:{e}" for p, e in sorted(soon))
            if not self._once(cfg, key, ttl=PERK_LEAD_SEC):
                continue
            member = guild.get_member(int(uid))
            if not member:
                continue
            body = "\n".join(
                f"{names.get(p, p)} — <t:{e}:R> に失効" for p, e in soon
            )
            await self._deliver(guild, member, cfg, create_embed(
                "✨ 特典がまもなく失効します",
                f"**{guild.name}**\n\n{body}\n\n"
                "続けたい場合は `!perk buy <ID>` で買い直せます。",
                discord.Color.orange(),
            ))

    async def _check_daily(self, guild: discord.Guild, subs: dict) -> None:
        now = datetime.now(JST)
        today = _today()
        eco = _j("economy.json").get(str(guild.id), {}).get("users", {})
        bj  = _j("blackjack_data.json").get(str(guild.id), {}).get("users", {})
        kuzi = _j("kuzi_data.json").get(str(guild.id), {})
        kuzi_draws = kuzi.get("draws", {}) if isinstance(kuzi, dict) else {}
        kuzi_limit = int(kuzi.get("daily_limit", 1)) if isinstance(kuzi, dict) else 1

        for uid, cfg in subs.items():
            if not cfg.get("daily", True):
                continue
            if now.hour != int(cfg.get("hour", 20)):
                continue
            if not self._once(cfg, f"daily:{today}"):
                continue

            pending = []
            has_eco = uid in eco
            if has_eco and eco[uid].get("last_daily") != today:
                pending.append("`!eco daily` — デイリーボーナス")
            if uid in bj and bj[uid].get("last_bonus") != today:
                pending.append("`!bj bonus` — ブラックジャックのボーナス")
            # kuzi_data.json の draws は {ユーザーID: 本日の回数} で、
            # JST 00:00 に丸ごと消える。過去に引いたかどうかは残らないので、
            # 経済に参加している人（= コインを使う人）にだけ声をかける。
            if has_eco and kuzi_limit > 0 and int(kuzi_draws.get(uid, 0) or 0) < kuzi_limit:
                pending.append("`!kuzi` — おみくじ")

            if not pending:
                continue
            member = guild.get_member(int(uid))
            if not member:
                continue
            await self._deliver(guild, member, cfg, create_embed(
                "🎁 今日まだ受け取っていないものがあります",
                f"**{guild.name}**\n\n" + "\n".join(f"・{p}" for p in pending)
                + "\n\n受け取りは日付が変わるとリセットされます。",
                discord.Color.gold(),
            ))

    # ── コマンド ──────────────────────────────────────────────────
    @commands.group(name="notify", aliases=["notice", "おしらせ"],
                    invoke_without_command=True,
                    brief="自分あてのお知らせ設定（DM）")
    async def notify(self, ctx: commands.Context) -> None:
        """畑の収穫や特典の失効を、自分だけに知らせてもらう設定です。"""
        cfg = self.u(ctx.guild.id, ctx.author.id)
        state = "🟢 受け取る" if cfg["enabled"] else "🔴 受け取らない"
        kinds = "\n".join(
            f"{'🟢' if cfg.get(k, True) else '🔴'} {v}" for k, v in KIND_LABEL.items()
        )
        dest = (f"<#{cfg['channel']}> でメンション" if cfg.get("channel") else "DM（ダイレクトメッセージ）")

        embed = create_embed(
            "🔔 個人あてのお知らせ",
            f"**状態:** {state}\n**送り先:** {dest}",
            discord.Color.blurple() if cfg["enabled"] else discord.Color.dark_gray(),
        )
        embed.add_field(name="種類", value=kinds, inline=False)
        embed.add_field(name="デイリーのお知らせ時刻",
                        value=f"毎日 **{int(cfg.get('hour', 20)):02d}:00**（日本時間）", inline=True)
        embed.add_field(
            name="使い方",
            value=("`!notify on` / `!notify off`\n"
                   "`!notify farm` `!notify perk` `!notify daily` — 種類ごとに切替\n"
                   "`!notify hour <0〜23>` — デイリーの時刻\n"
                   "`!notify dm` / `!notify here` — 送り先\n"
                   "`!notify test` — テスト送信"),
            inline=False,
        )
        embed.set_footer(text="既定は無効です。!notify on を実行した人にだけ届きます。")
        await ctx.send(embed=embed)

    @notify.command(name="on", brief="お知らせを受け取る")
    async def notify_on(self, ctx: commands.Context) -> None:
        cfg = self.u(ctx.guild.id, ctx.author.id)
        cfg["enabled"] = True
        self._save(force=True)
        ok = await self._deliver(ctx.guild, ctx.author, cfg, create_embed(
            "🔔 お知らせを有効にしました",
            f"**{ctx.guild.name}** からのお知らせがここに届きます。\n"
            "止めたいときは `!notify off` を実行してください。",
            discord.Color.green(),
        ))
        note = "" if ok else "\n\n⚠️ DM を送れませんでした。サーバーの DM 設定を確認するか、`!notify here` を使ってください。"
        await ctx.send(embed=create_embed(
            "🔔 有効にしました",
            "畑の収穫・特典の失効・デイリーの取り忘れをお知らせします。" + note,
            discord.Color.green(),
        ))

    @notify.command(name="off", brief="お知らせを止める")
    async def notify_off(self, ctx: commands.Context) -> None:
        self.u(ctx.guild.id, ctx.author.id)["enabled"] = False
        self._save(force=True)
        await ctx.send(embed=create_embed(
            "🔕 停止しました", "お知らせを送りません。", discord.Color.dark_gray()))

    @notify.command(name="farm", brief="畑のお知らせを切替")
    async def notify_farm(self, ctx: commands.Context) -> None:
        await self._toggle(ctx, "farm")

    @notify.command(name="perk", brief="特典失効のお知らせを切替")
    async def notify_perk(self, ctx: commands.Context) -> None:
        await self._toggle(ctx, "perk")

    @notify.command(name="daily", brief="デイリー取り忘れのお知らせを切替")
    async def notify_daily(self, ctx: commands.Context) -> None:
        await self._toggle(ctx, "daily")

    async def _toggle(self, ctx: commands.Context, kind: str) -> None:
        cfg = self.u(ctx.guild.id, ctx.author.id)
        cfg[kind] = not cfg.get(kind, True)
        self._save(force=True)
        await ctx.send(embed=create_embed(
            "⚙️ 設定を変更しました",
            f"{KIND_LABEL[kind]} を **{'受け取る' if cfg[kind] else '受け取らない'}** にしました。",
            discord.Color.green(),
        ))

    @notify.command(name="hour", brief="デイリーのお知らせ時刻を設定")
    async def notify_hour(self, ctx: commands.Context, hour: int) -> None:
        if not (0 <= hour <= 23):
            await ctx.send(embed=create_embed(
                "❌ 範囲エラー", "0〜23 で指定してください。", discord.Color.red()))
            return
        self.u(ctx.guild.id, ctx.author.id)["hour"] = hour
        self._save(force=True)
        await ctx.send(embed=create_embed(
            "⏰ 時刻を変更しました",
            f"毎日 **{hour:02d}:00**（日本時間）にお知らせします。",
            discord.Color.green(),
        ))

    @notify.command(name="dm", brief="送り先をDMにする")
    async def notify_dm(self, ctx: commands.Context) -> None:
        self.u(ctx.guild.id, ctx.author.id)["channel"] = None
        self._save(force=True)
        await ctx.send(embed=create_embed(
            "📬 送り先を変更", "お知らせを **DM** で送ります。", discord.Color.green()))

    @notify.command(name="here", brief="送り先をこのチャンネルにする")
    async def notify_here(self, ctx: commands.Context) -> None:
        self.u(ctx.guild.id, ctx.author.id)["channel"] = ctx.channel.id
        self._save(force=True)
        await ctx.send(embed=create_embed(
            "📬 送り先を変更",
            f"お知らせを {ctx.channel.mention} でメンションします。",
            discord.Color.green()))

    @notify.command(name="test", brief="テスト送信")
    async def notify_test(self, ctx: commands.Context) -> None:
        cfg = self.u(ctx.guild.id, ctx.author.id)
        ok = await self._deliver(ctx.guild, ctx.author, cfg, create_embed(
            "🔔 テスト送信",
            "これはテストです。この形式でお知らせが届きます。",
            discord.Color.blurple(),
        ))
        await ctx.send(embed=create_embed(
            "✅ 送信しました" if ok else "❌ 送信できませんでした",
            "届いているか確認してください。" if ok else
            "DM が閉じている可能性があります。`!notify here` でチャンネル通知に切り替えられます。",
            discord.Color.green() if ok else discord.Color.red(),
        ))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(NotifyMe(bot))
    print("[Feature] 個人あてのお知らせ(!notify) を読み込みました")
