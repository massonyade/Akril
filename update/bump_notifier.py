"""
Akril — Bump通知システム
DISBOARDのbumpを検出し、2時間1分後にメンション付きで通知
再起動後も未送信の通知を復元してスケジュール
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Union

import discord
from discord.ext import commands, tasks

from utils import create_embed, write_json_atomic

DISBOARD_BOT_ID  = 302050872383242240
BUMP_WAIT_SEC    = 121 * 60   # 2時間1分（秒）

BUMP_DATA_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "bump_data.json"
)

# DISBOARDがbump後に送るembedのキーワード（日本語・英語）
# 「アップしたよ」「アップしました」など語尾の違いに対応するため短く設定
BUMP_KEYWORDS = [
    "表示順をアップした",
    "Bump done",
    "bump done",
]

# ── データ読み書き ─────────────────────────────────────────────────
def _load() -> dict:
    if not os.path.exists(BUMP_DATA_PATH):
        return {}
    with open(BUMP_DATA_PATH, "r", encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return {}


def _save(data: dict) -> None:
    write_json_atomic(BUMP_DATA_PATH, data, indent=4)


def _default_cfg() -> dict:
    return {
        "enabled":      False,
        "channel_id":   None,
        "mention_id":   None,
        "mention_type": None,   # "role" | "user"
        "next_notify_at": None, # UNIX timestamp (float)
    }


class BumpNotifier(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot  = bot
        self._tasks: dict[int, asyncio.Task] = {}
        self._restore_loop.start()

    def cog_unload(self) -> None:
        self._restore_loop.cancel()
        for t in self._tasks.values():
            t.cancel()

    # ── 起動時に未送信通知を復元 ────────────────────────────────────
    @tasks.loop(count=1)
    async def _restore_loop(self) -> None:
        data = _load()
        now  = datetime.now(timezone.utc).timestamp()
        for gid_str, cfg in data.items():
            if not cfg.get("enabled") or not cfg.get("next_notify_at"):
                continue
            remaining = cfg["next_notify_at"] - now
            guild_id  = int(gid_str)
            # 再起動中に通知時刻を過ぎていたら即通知（delay=0）
            self._schedule(guild_id, max(remaining, 0))

    @_restore_loop.before_loop
    async def _before_restore(self) -> None:
        await self.bot.wait_until_ready()

    # ── 内部ヘルパー ────────────────────────────────────────────────
    def _get_cfg(self, guild_id: int) -> dict:
        return _load().get(str(guild_id), _default_cfg())

    def _set_cfg(self, guild_id: int, cfg: dict) -> None:
        data = _load()
        data[str(guild_id)] = cfg
        _save(data)

    def _mention_str(self, cfg: dict) -> str:
        mid  = cfg.get("mention_id")
        mtyp = cfg.get("mention_type")
        if mid and mtyp == "role":
            return f"<@&{mid}>"
        if mid and mtyp == "user":
            return f"<@{mid}>"
        return ""

    def _schedule(self, guild_id: int, delay: float) -> None:
        if guild_id in self._tasks:
            self._tasks[guild_id].cancel()
        task = asyncio.create_task(self._notify_after(guild_id, delay))
        self._tasks[guild_id] = task

    async def _notify_after(self, guild_id: int, delay: float) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)

            cfg = self._get_cfg(guild_id)
            if not cfg.get("enabled"):
                return

            ch_id = cfg.get("channel_id")
            if not ch_id:
                return

            guild   = self.bot.get_guild(guild_id)
            channel = guild and guild.get_channel(ch_id)
            if not isinstance(channel, discord.TextChannel):
                return

            mention = self._mention_str(cfg)
            embed   = discord.Embed(
                title="⏰ Bumpの時間です！",
                description=(
                    "2時間が経過しました！\n"
                    "`/bump` でサーバーをアップしましょう！"
                    + (f"\n\n{mention}" if mention else "")
                ),
                color=discord.Color.green(),
            )
            embed.set_footer(text="DISBOARD Bump通知 | Akril")

            await channel.send(
                content=mention if mention else None,
                embed=embed,
            )

            cfg["next_notify_at"] = None
            self._set_cfg(guild_id, cfg)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"[Bump] 通知エラー (guild={guild_id}): {e}")
        finally:
            self._tasks.pop(guild_id, None)

    # ── DISBOARDのbump検出 ──────────────────────────────────────────
    @staticmethod
    def _is_bump_embed(embed: discord.Embed) -> bool:
        """embed の title / description / fields いずれかにbumpキーワードがあるか確認"""
        texts = [
            embed.title or "",
            embed.description or "",
            *(f.name  for f in embed.fields),
            *(f.value for f in embed.fields),
        ]
        combined = " ".join(texts).lower()
        return any(kw.lower() in combined for kw in BUMP_KEYWORDS)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not message.guild:
            return
        if message.author.id != DISBOARD_BOT_ID:
            return

        # DISBOARDからのメッセージをデバッグ出力（検出確認用）
        print(
            f"[Bump] DISBOARD message detected | embeds={len(message.embeds)} "
            f"| desc={message.embeds[0].description[:30] if message.embeds else 'none'!r}"
        )

        detected = any(self._is_bump_embed(e) for e in message.embeds)
        if not detected:
            print("[Bump] キーワード不一致 — bump未検出としてスキップ")
            return

        guild_id = message.guild.id
        cfg      = self._get_cfg(guild_id)
        if not cfg.get("enabled"):
            return

        # 次の通知時刻を保存してスケジュール
        next_ts = (
            datetime.now(timezone.utc) + timedelta(seconds=BUMP_WAIT_SEC)
        ).timestamp()
        cfg["next_notify_at"] = next_ts
        self._set_cfg(guild_id, cfg)
        self._schedule(guild_id, BUMP_WAIT_SEC)

        # Bump検出を通知チャンネルに報告
        ch_id     = cfg.get("channel_id")
        report_ch = (
            message.guild.get_channel(ch_id)
            if ch_id
            else message.channel
        )
        if isinstance(report_ch, discord.TextChannel):
            embed = discord.Embed(
                title="✅ Bump 検出",
                description="bumpを受け付けました！\n**2時間後** に通知します。",
                color=discord.Color.blurple(),
            )
            embed.set_footer(text="DISBOARD Bump通知 | Akril")
            await report_ch.send(embed=embed)

    # ── コマンド群 ─────────────────────────────────────────────────
    def _embed(self, title: str, desc: str, color: discord.Color) -> discord.Embed:
        return create_embed(title, desc, color)

    @commands.group(name="bump", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def bump_cmd(self, ctx: commands.Context) -> None:
        cfg     = self._get_cfg(ctx.guild.id)
        enabled = "🟢 ON" if cfg.get("enabled") else "🔴 OFF"
        ch_id   = cfg.get("channel_id")
        mention = self._mention_str(cfg) or "未設定"

        await ctx.send(
            embed=self._embed(
                "⏰ Bump通知 — ヘルプ",
                f"**現在の状態:** {enabled}\n"
                f"**通知チャンネル:** {f'<#{ch_id}>' if ch_id else '未設定'}\n"
                f"**メンション対象:** {mention}\n\n"
                "**`!bump on`** — 通知を有効化\n"
                "**`!bump off`** — 通知を無効化\n"
                "**`!bump channel #ch`** — 通知先チャンネルを設定\n"
                "**`!bump mention @ロール/@ユーザー`** — メンション対象を設定\n"
                "**`!bump status`** — 現在の設定と次の通知時刻を確認",
                discord.Color.blurple(),
            )
        )

    @bump_cmd.command(name="on")
    @commands.has_permissions(administrator=True)
    async def bump_on(self, ctx: commands.Context) -> None:
        cfg = self._get_cfg(ctx.guild.id)
        if cfg.get("enabled"):
            await ctx.send(embed=self._embed("⚠️ 既に有効", "Bump通知はすでに有効です。", discord.Color.orange()))
            return
        cfg["enabled"] = True
        self._set_cfg(ctx.guild.id, cfg)
        await ctx.send(embed=self._embed("✅ Bump通知 有効化", "Bump通知を **有効** にしました。", discord.Color.green()))

    @bump_cmd.command(name="off")
    @commands.has_permissions(administrator=True)
    async def bump_off(self, ctx: commands.Context) -> None:
        cfg = self._get_cfg(ctx.guild.id)
        cfg["enabled"]        = False
        cfg["next_notify_at"] = None
        self._set_cfg(ctx.guild.id, cfg)
        if ctx.guild.id in self._tasks:
            self._tasks[ctx.guild.id].cancel()
        await ctx.send(embed=self._embed("🔴 Bump通知 無効化", "Bump通知を **無効** にしました。", discord.Color.dark_gray()))

    @bump_cmd.command(name="channel")
    @commands.has_permissions(administrator=True)
    async def bump_channel(
        self, ctx: commands.Context, channel: discord.TextChannel
    ) -> None:
        cfg = self._get_cfg(ctx.guild.id)
        cfg["channel_id"] = channel.id
        self._set_cfg(ctx.guild.id, cfg)
        await ctx.send(
            embed=self._embed(
                "✅ 通知チャンネル設定",
                f"通知チャンネルを {channel.mention} に設定しました。",
                discord.Color.green(),
            )
        )

    @bump_cmd.command(name="mention")
    @commands.has_permissions(administrator=True)
    async def bump_mention(
        self,
        ctx: commands.Context,
        target: Union[discord.Role, discord.Member],
    ) -> None:
        cfg = self._get_cfg(ctx.guild.id)
        cfg["mention_id"]   = target.id
        cfg["mention_type"] = "role" if isinstance(target, discord.Role) else "user"
        self._set_cfg(ctx.guild.id, cfg)
        await ctx.send(
            embed=self._embed(
                "✅ メンション設定",
                f"Bump通知のメンション対象を {target.mention} に設定しました。",
                discord.Color.green(),
            )
        )

    @bump_cmd.command(name="status")
    @commands.has_permissions(administrator=True)
    async def bump_status(self, ctx: commands.Context) -> None:
        cfg     = self._get_cfg(ctx.guild.id)
        enabled = "🟢 ON" if cfg.get("enabled") else "🔴 OFF"
        ch_id   = cfg.get("channel_id")
        mention = self._mention_str(cfg) or "未設定"
        next_ts = cfg.get("next_notify_at")

        if next_ts:
            remaining = max(0, next_ts - datetime.now(timezone.utc).timestamp())
            h, rem = divmod(int(remaining), 3600)
            m, s   = divmod(rem, 60)
            next_str = f"あと **{h}時間 {m:02d}分 {s:02d}秒**"
        else:
            next_str = "スケジュールなし"

        await ctx.send(
            embed=self._embed(
                "⏰ Bump通知 — 現在の設定",
                f"**状態:** {enabled}\n"
                f"**通知チャンネル:** {f'<#{ch_id}>' if ch_id else '未設定'}\n"
                f"**メンション対象:** {mention}\n"
                f"**次の通知まで:** {next_str}",
                discord.Color.blurple(),
            )
        )

    @bump_cmd.command(name="test")
    @commands.has_permissions(administrator=True)
    async def bump_test(self, ctx: commands.Context) -> None:
        """通知タイマーを手動で起動（動作確認用・30秒後に通知）"""
        cfg = self._get_cfg(ctx.guild.id)
        if not cfg.get("enabled"):
            await ctx.send(embed=self._embed("⚠️ 無効", "先に `!bump on` で有効化してください。", discord.Color.orange()))
            return

        TEST_SEC = 30
        next_ts  = (datetime.now(timezone.utc) + timedelta(seconds=TEST_SEC)).timestamp()
        cfg["next_notify_at"] = next_ts
        self._set_cfg(ctx.guild.id, cfg)
        self._schedule(ctx.guild.id, TEST_SEC)

        await ctx.send(
            embed=self._embed(
                "🧪 テスト開始",
                f"**30秒後** にBump通知を送信します。\n通知チャンネルと設定が正しいか確認してください。",
                discord.Color.blurple(),
            )
        )

    @bump_cmd.error
    async def bump_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._embed("🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red()))
        elif isinstance(error, commands.BadArgument):
            await ctx.send(embed=self._embed("❌ 引数エラー", "ロールまたはメンバーをメンションで指定してください。\n例: `!bump mention @常連`", discord.Color.red()))
        elif isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(embed=self._embed("❌ 引数不足", "引数が足りません。`!bump` でヘルプを確認してください。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(BumpNotifier(bot))
    print("[Bump] Bump通知システムを読み込みました")