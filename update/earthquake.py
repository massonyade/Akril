"""
Akril — 地震・津波速報システム v2（高速化版）

速報の優先順位:
  1. EEW (code=554)         — 緊急地震速報・地震発生前に到達可能 ★最速
  2. 地震感知情報 (code=556) — ユーザー報告ベース・数秒後 ★新規
  3. 地震情報 (code=551)    — JMA公式・約1分後（既存）

改善点:
  - WebSocket heartbeat で接続を安定維持（切断防止）
  - 切断時に即座に再接続（指数バックオフ）
  - 重複通知防止（デduplication）
  - 震源地・震度情報を整形して送信
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
import discord
from discord.ext import commands

from utils import read_json_or_bak, write_json_atomic

EQ_CFG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "earthquake_config.json")
WS_URL      = "wss://api.p2pquake.net/v2/ws"
JST         = timezone(timedelta(hours=9))

# 通知する最低震度スケール（20=震度2）
MIN_SCALE_551 = 40   # 地震情報: 震度4以上
MIN_SCALE_556 = 40   # 感知情報: 震度4以上
MIN_SCALE_EEW = 40   # EEW:     震度4以上の予測

SCALE_MAP: dict[int, str] = {
    -1: "不明",
    10: "1",
    20: "2",
    30: "3",
    40: "4",
    45: "4強",
    50: "5弱",
    55: "5強",
    60: "6弱",
    65: "6強",
    70: "7",
}

def _scale_str(scale: int) -> str:
    return SCALE_MAP.get(scale, f"不明({scale})")

def _scale_color(scale: int) -> discord.Color:
    if scale >= 70: return discord.Color.from_rgb(180, 0, 0)
    if scale >= 65: return discord.Color.from_rgb(220, 0, 0)
    if scale >= 60: return discord.Color.from_rgb(255, 60, 0)
    if scale >= 55: return discord.Color.from_rgb(255, 120, 0)
    if scale >= 50: return discord.Color.from_rgb(255, 180, 0)
    if scale >= 40: return discord.Color.from_rgb(100, 100, 255)
    return discord.Color.blurple()

def _tsunami_str(code: str) -> str | None:
    mapping = {
        "MajorWarning": "🚨 大津波警報",
        "Warning":      "⚠️ 津波警報",
        "Watch":        "🌊 津波注意報",
        "None":         None,
        "Unknown":      None,
    }
    return mapping.get(code)

def _now_jst() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")


# ── 設定読み書き ───────────────────────────────────────────────────
def _load_cfg() -> dict:
    return read_json_or_bak(EQ_CFG_PATH, {})

def _save_cfg(data: dict) -> None:
    write_json_atomic(EQ_CFG_PATH, data, indent=4)

def _get_channels(bot: commands.Bot, cfg: dict) -> list[discord.TextChannel]:
    """全サーバーの通知チャンネルリストを返す"""
    result = []
    for gid, gcfg in cfg.items():
        ch_id = gcfg.get("channel_id")
        if not ch_id: continue
        ch = bot.get_channel(int(ch_id))
        if isinstance(ch, discord.TextChannel):
            result.append(ch)
    return result


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class EarthquakeMonitor(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot      = bot
        self._task:   asyncio.Task | None = None
        # 重複通知防止: (type_str, key) のセット
        self._seen:   set[tuple[str, str]] = set()
        self._seen_ts: float = time.monotonic()

    def cog_unload(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._ws_loop())

    # ── WebSocket 接続ループ ───────────────────────────────────────
    async def _ws_loop(self) -> None:
        backoff = 1
        while True:
            try:
                await self._connect()
                backoff = 1   # 接続成功したらバックオフをリセット
            except asyncio.CancelledError:
                break
            except Exception as e:
                print(f"[Earthquake] 接続エラー: {e} → {backoff}秒後に再接続")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)   # 最大30秒まで指数バックオフ

    async def _connect(self) -> None:
        """P2PQuake WebSocket に接続してメッセージを受信する"""
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(
                WS_URL,
                heartbeat=25.0,        # ← 25秒ごとに ping を送信（接続維持）
                receive_timeout=60.0,  # 60秒応答なしで切断 → 即再接続
            ) as ws:
                print("[Earthquake] P2P地震情報 WebSocket 接続完了（高速化 v2）")
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        asyncio.ensure_future(self._dispatch(msg.data))
                    elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                        print(f"[Earthquake] WebSocket 切断: {msg.type}")
                        break

    # ── メッセージ振り分け ────────────────────────────────────────
    async def _dispatch(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return

        # 1時間ごとに seen セットをクリア（メモリ節約）
        if time.monotonic() - self._seen_ts > 3600:
            self._seen.clear()
            self._seen_ts = time.monotonic()

        code = data.get("code")
        if code == 554:
            await self._on_eew(data)
        elif code == 556:
            await self._on_kanchi(data)
        elif code == 551:
            await self._on_quake(data)
        elif code == 552:
            await self._on_tsunami(data)

    # ── 重複チェック ──────────────────────────────────────────────
    def _is_new(self, type_str: str, key: str) -> bool:
        token = (type_str, key)
        if token in self._seen:
            return False
        self._seen.add(token)
        return True

    # ── 送信ヘルパー ──────────────────────────────────────────────
    async def _broadcast(self, embed: discord.Embed, content: str = "") -> None:
        cfg      = _load_cfg()
        channels = _get_channels(self.bot, cfg)
        for ch in channels:
            try:
                await ch.send(content=content, embed=embed)
            except (discord.Forbidden, discord.HTTPException):
                pass

    # ══════════════════════════════════════════════════════════════
    # code=554 緊急地震速報（EEW）— 最速・地震前に到達
    # ══════════════════════════════════════════════════════════════
    async def _on_eew(self, data: dict[str, Any]) -> None:
        quake      = data.get("earthquake") or data.get("body", {})
        issue_time = data.get("time", "")
        eq_time    = quake.get("time") or issue_time
        hypo       = quake.get("hypocenter", {})
        name       = hypo.get("name") or "不明"
        max_scale  = quake.get("maxScale", -1)
        magnitude  = hypo.get("magnitude", -1)
        depth      = hypo.get("depth", -1)
        issue_type = (data.get("issue") or {}).get("type", "")

        # 重複チェック（震源地 + 発生時刻）
        key = f"{eq_time}_{name}"
        if not self._is_new("eew", key):
            return
        if max_scale != -1 and max_scale < MIN_SCALE_EEW:
            return

        # 発表種別
        type_jp = {
            "ScaleAndDestination": "震度・震源",
            "Destination":         "震源",
            "ScaleOnly":           "震度",
            "Cancel":              "取消",
        }.get(issue_type, issue_type)

        embed = discord.Embed(
            title="🚨 緊急地震速報 (EEW)",
            description=(
                "**強い揺れに備えてください！**\n"
                "（予測値のため、実際の揺れと異なる場合があります）"
            ),
            color=discord.Color.from_rgb(220, 0, 0),
        )
        if name != "不明":
            embed.add_field(name="予測震源地", value=name,                 inline=True)
        if max_scale != -1:
            embed.add_field(name="予測最大震度", value=f"**震度{_scale_str(max_scale)}**", inline=True)
        if magnitude != -1:
            embed.add_field(name="マグニチュード", value=f"M{magnitude}", inline=True)
        if depth != -1:
            embed.add_field(name="深さ",        value=f"{depth}km",        inline=True)
        if type_jp:
            embed.add_field(name="発表種別",    value=type_jp,             inline=True)
        embed.set_footer(text=f"EEW 発表: {issue_time}  |  Akril 地震速報 v2")

        # 震度5弱以上はメンション付き
        mention = "@everyone " if max_scale >= 50 else ""
        await self._broadcast(embed, content=mention)
        print(f"[Earthquake] EEW送信: {name} 最大震度{_scale_str(max_scale)}")

    # ══════════════════════════════════════════════════════════════
    # code=556 地震感知情報 — ユーザー報告ベース・数秒後に配信
    # ══════════════════════════════════════════════════════════════
    async def _on_kanchi(self, data: dict[str, Any]) -> None:
        quake     = data.get("earthquake") or {}
        eq_time   = quake.get("time") or data.get("time", "")
        hypo      = quake.get("hypocenter") or {}
        name      = hypo.get("name") or "調査中"
        max_scale = quake.get("maxScale", -1)
        count     = data.get("count", 0)

        key = f"{eq_time}_{name}"
        if not self._is_new("kanchi", key):
            return
        if max_scale != -1 and max_scale < MIN_SCALE_556:
            return

        embed = discord.Embed(
            title="⚡ 地震感知情報（速報）",
            description=(
                "ユーザー報告に基づく速報です。\n"
                "詳細は後続の地震情報をご確認ください。"
            ),
            color=discord.Color.from_rgb(255, 140, 0),
        )
        embed.add_field(name="発生時刻",   value=eq_time or "調査中",              inline=True)
        embed.add_field(name="推定震源地", value=name,                              inline=True)
        if max_scale != -1:
            embed.add_field(name="推定最大震度", value=f"**震度{_scale_str(max_scale)}**", inline=True)
        if count:
            embed.add_field(name="感知報告数", value=f"{count}件",                 inline=True)
        embed.set_footer(text=f"報告時刻: {_now_jst()}  |  Akril 地震速報 v2（P2P感知情報）")

        await self._broadcast(embed)
        print(f"[Earthquake] 感知情報送信: {name} 推定震度{_scale_str(max_scale)}")

    # ══════════════════════════════════════════════════════════════
    # code=551 地震情報（JMA公式）— 約1分後・最も正確
    # ══════════════════════════════════════════════════════════════
    async def _on_quake(self, data: dict[str, Any]) -> None:
        quake     = data.get("earthquake") or {}
        issue     = data.get("issue") or {}
        eq_time   = quake.get("time", "不明")
        hypo      = quake.get("hypocenter") or {}
        name      = hypo.get("name") or "不明"
        magnitude = hypo.get("magnitude", -1)
        depth     = hypo.get("depth", -1)
        max_scale = quake.get("maxScale", -1)
        tsunami   = quake.get("domesticTsunami") or "None"
        points    = data.get("points") or []
        issue_type= issue.get("type", "")
        issue_time= issue.get("time") or _now_jst()

        # 発表種別
        is_final = issue_type in ("DetailScale", "ScaleAndDestination")
        report_label = "最終報" if is_final else "第1報"

        # 重複チェック（第1報・最終報で別キー）
        key = f"{eq_time}_{name}_{report_label}"
        if not self._is_new("quake", key):
            return
        if max_scale != -1 and max_scale < MIN_SCALE_551:
            return

        scale_str = _scale_str(max_scale)
        color     = _scale_color(max_scale)

        # 震度分布（上位10地点）
        area_lines: list[str] = []
        for p in sorted(points, key=lambda x: -x.get("scale", 0))[:10]:
            sc    = p.get("scale", -1)
            pref  = p.get("pref", "")
            addr  = p.get("addr", "")
            label = f"{pref} {addr}".strip()
            if label and sc != -1:
                area_lines.append(f"震度{_scale_str(sc)}: {label}")
        areas_str = "\n".join(area_lines) if area_lines else "情報なし"

        # 津波情報
        tsunami_warn = _tsunami_str(tsunami)

        embed = discord.Embed(
            title=f"{'🔴' if max_scale >= 50 else '🟡' if max_scale >= 40 else '🔵'} "
                  f"【地震情報】{report_label}",
            color=color,
        )
        embed.add_field(name="発生時刻",      value=eq_time,                                     inline=True)
        embed.add_field(name="震源地",        value=name,                                        inline=True)
        embed.add_field(name="最大震度",      value=f"**震度{scale_str}**",                      inline=True)
        if magnitude != -1:
            embed.add_field(name="マグニチュード", value=f"M{magnitude}",                        inline=True)
        if depth != -1:
            embed.add_field(name="深さ",      value=f"{depth}km",                                inline=True)
        if tsunami_warn:
            embed.add_field(name="津波情報",  value=f"**{tsunami_warn}**",                       inline=False)
        if area_lines:
            embed.add_field(name="震度分布（上位）", value=areas_str,                            inline=False)

        embed.set_footer(text=f"発表: {issue_time}  |  情報源: 気象庁  |  Akril 地震速報 v2")

        # 震度5弱以上はメンション付き
        mention = "@everyone " if max_scale >= 50 else ""
        await self._broadcast(embed, content=mention)
        print(f"[Earthquake] 地震情報{report_label}送信: {name} 最大震度{scale_str} M{magnitude}")

    # ══════════════════════════════════════════════════════════════
    # code=552 津波予報
    # ══════════════════════════════════════════════════════════════
    async def _on_tsunami(self, data: dict[str, Any]) -> None:
        issue_time = (data.get("issue") or {}).get("time") or _now_jst()
        items      = data.get("areas") or []

        major_warn = [a for a in items if a.get("grade") == "MajorWarning"]
        warning    = [a for a in items if a.get("grade") == "Warning"]
        watch      = [a for a in items if a.get("grade") == "Watch"]

        if not (major_warn or warning or watch):
            return

        key = f"tsunami_{issue_time}"
        if not self._is_new("tsunami", key):
            return

        embed = discord.Embed(
            title="🌊 津波警報・注意報",
            color=discord.Color.from_rgb(0, 80, 200),
        )
        if major_warn:
            embed.add_field(name="🚨 大津波警報",
                value="\n".join(a.get("name","") for a in major_warn[:5]), inline=False)
        if warning:
            embed.add_field(name="⚠️ 津波警報",
                value="\n".join(a.get("name","") for a in warning[:5]), inline=False)
        if watch:
            embed.add_field(name="🌊 津波注意報",
                value="\n".join(a.get("name","") for a in watch[:5]), inline=False)
        embed.set_footer(text=f"発表: {issue_time}  |  Akril 地震速報 v2")

        await self._broadcast(embed, content="@everyone ")

    # ══════════════════════════════════════════════════════════════
    # コマンド
    # ══════════════════════════════════════════════════════════════
    @commands.command(name="eqset")
    @commands.has_permissions(administrator=True)
    async def eqset(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        """地震速報の送信チャンネルを設定する（省略で現在のチャンネル）"""
        target = channel or ctx.channel
        cfg    = _load_cfg()
        cfg.setdefault(str(ctx.guild.id), {})["channel_id"] = target.id
        _save_cfg(cfg)

        embed = discord.Embed(
            title="✅ 地震速報チャンネルを設定しました",
            description=(
                f"地震・津波速報を {target.mention} に送信します。\n\n"
                "**通知される速報の種類:**\n"
                "🚨 **緊急地震速報 (EEW)** — 震度4以上の予測時・最速\n"
                "⚡ **地震感知情報** — ユーザー報告ベース・数秒後\n"
                "🔵 **地震情報** — JMA公式・約1分後・最も正確\n"
                "🌊 **津波警報・注意報** — 発令時即時通知"
            ),
            color=discord.Color.green(),
        )
        embed.add_field(
            name="⚡ v2 改善点",
            value=(
                "・EEW対応（地震発生前に通知）\n"
                "・地震感知情報対応（数秒後に通知）\n"
                "・WebSocket heartbeat（接続安定化）\n"
                "・切断時に即時再接続"
            ),
            inline=False,
        )
        embed.set_footer(text="Akril 地震速報 v2  |  P2PQuake API")
        await ctx.send(embed=embed)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EarthquakeMonitor(bot))
    print("[Earthquake] 地震・津波速報システム v2（高速化版）を読み込みました")