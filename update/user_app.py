"""
Akril — ユーザーインストール対応（スラッシュコマンド）

Discord の「ユーザーインストール」は、**Bot をサーバーに入れなくても**
自分のアカウントにアプリを追加して、どこでもスラッシュコマンドを使える仕組み。
DM でも、グループDMでも、Akril が居ないサーバーでも動く。

── なぜ既存のコマンドをそのまま使えないか ────────────────────────
Akril は `!` 始まりのプレフィックスコマンドで作られている。
プレフィックスは **メッセージ本文を読める** ことが前提だが、
Akril が入っていないサーバーではメッセージを一切読めない。
したがってユーザーインストールで動かせるのは
**スラッシュコマンド（アプリケーションコマンド）だけ**になる。

── どこまでできるか ──────────────────────────────────────────────
Akril が居ないサーバーでは、受け取れるのは「このコマンドが実行された」
という通知1件だけ。次のものは **一切取れない**。
  ・サーバー名 / メンバー / ロール / チャンネル / 権限
  ・過去のメッセージ / 添付以外のファイル
  ・ボイスチャンネルへの接続
逆に、次のものは Discord が解決して渡してくれるので使える。
  ・実行した本人（interaction.user）
  ・コマンドの引数（文字列・数値・**ユーザー指定**・**添付ファイル**）
  ・応答の送信（本人だけに見える形／全員に見える形）

そのため、ここに載せたのは
**「入力だけで完結し、サーバーの情報を必要としない機能」** に限られる。

移植できなかったもの（理由）:
  経済・ミニゲーム … データがサーバー単位。外では意味を成さない
  しりとり         … チャンネルの発言を読む必要がある
  読み上げ         … ボイスチャンネルへの接続が必要
  モデレーション   … 権限が無い。そもそも実行できない
  !do              … サーバーの権限とコマンド一覧が前提
  サーバー情報系   … Akril が居ないサーバーの情報は取得できない

── 誰が使えるか（登録制）──────────────────────────────────────────
ユーザーインストールは **世界中の誰でも追加できる**。
アプリを追加した時点で `/upscale` などが叩けてしまうと、
**このPCの CPU と GPU を見知らぬ相手に貸す**ことになる。

そこで 2026-09-24 に **ホワイトリスト方式** に変えた。
  ・**登録されたユーザーIDだけ**がスラッシュコマンドを使える
  ・**制作者は最初から登録済み**（設定ファイルを消しても起動時に必ず入る）
  ・**登録できるのは制作者だけ**（`!userapp add`）
  ・制作者自身の登録は外せない（外すと自分を締め出して戻せなくなる）

断られた相手は控えておき、`!userapp requests` で一覧を見てそのまま登録できる。
これが無いと「誰も使えないだけの仕組み」になって、依頼に気づけない。

適用範囲は `!userapp scope` で切り替えられる。
  everywhere（既定）… サーバーの中でも登録が必要
  outside          … Akril が入っているサーバーの中だけ登録不要
"""
from __future__ import annotations

import asyncio
import colorsys
import io
import os
import random
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from utils import (create_embed, read_json_or_bak, write_json_atomic,
                   is_owner_id, owner_ids)

BASE_DIR  = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(BASE_DIR, "user_app_data.json")
JST       = timezone(timedelta(hours=9))

# 持ち主の判定は config.json の owner_ids を使う

# ── ホワイトリストの適用範囲 ──────────────────────────────────────
# 2026-09-24: 「誰でも／サーバーの人／制作者のみ」の3段階をやめ、
# **登録されたユーザーIDだけが使える**ホワイトリスト方式に変えた。
# 誰が使えるかを Akril の外側の事情（どのサーバーに居るか）で決めず、
# 制作者が明示的に登録した人だけにする、という考え方。
WL_EVERYWHERE = "everywhere"  # どこでも登録必須（既定）
WL_OUTSIDE    = "outside"     # Akril が居るサーバーの中だけ登録不要
WL_SCOPES     = (WL_EVERYWHERE, WL_OUTSIDE)
WL_SCOPE_LABEL = {
    WL_EVERYWHERE: "🔒 どこでも登録が必要（サーバー内でも）",
    WL_OUTSIDE:    "🏠 Akril が入っているサーバーの中では登録不要",
}

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled":       True,
    "wl_scope":      WL_EVERYWHERE,
    "whitelist":     {},      # user_id -> {"name","by","at","note"}
    "denied":        {},      # user_id -> {"name","n","last","cmd"} 断られた記録
    "stats":         {},      # user_id -> {コマンド名: 回数}
    "kuzi":          {},      # user_id -> {"date": "YYYY-MM-DD", "n": 回数}
    "kuzi_limit":    1,
    "last_sync":     0,
}

# 登録されていない人に返す文面
_DENY_TEXT = (
    "Akril のスラッシュコマンドは **登録制** です。\n"
    "あなたのアカウントはまだ登録されていません。\n\n"
    "利用したい場合は、**Akril の制作者に登録を依頼**してください。\n"
    "登録できるのは制作者だけです。\n\n"
    "※ この操作の記録は制作者に残ります。"
)

# 画像の受け入れ条件
MAX_IMAGE_MB = 8
ALLOWED_IMAGE_TYPES = frozenset({
    "image/png", "image/jpeg", "image/webp", "image/bmp", "image/tiff",
})

ASK_TIMEOUT   = 90


# ══════════════════════════════════════════════════════════════════
# 設定の読み書き
# ══════════════════════════════════════════════════════════════════
_cfg: dict[str, Any] = read_json_or_bak(DATA_PATH, {})
for _k, _v in DEFAULT_CONFIG.items():
    if _k not in _cfg:
        _cfg[_k] = (list(_v) if isinstance(_v, list)
                    else dict(_v) if isinstance(_v, dict) else _v)
_dirty = False


def _touch() -> None:
    global _dirty
    _dirty = True


def _save(force: bool = False) -> None:
    global _dirty
    if _dirty or force:
        write_json_atomic(DATA_PATH, _cfg, indent=2)
        _dirty = False


def _bump(user_id: int, name: str) -> None:
    s = _cfg["stats"].setdefault(str(user_id), {})
    s[name] = int(s.get(name, 0)) + 1
    s["_last"] = int(time.time())
    _touch()


def _record_denied(user: discord.abc.User, cmd: str) -> None:
    """断った相手を控えておく。

    「使いたい人がいる」ことが制作者に伝わらないと、
    登録制は「誰も使えないだけの仕組み」になってしまう。
    !userapp requests で一覧を見て、その場で登録できるようにする。
    """
    d = _cfg.setdefault("denied", {}).setdefault(str(user.id), {})
    d["name"] = getattr(user, "display_name", None) or getattr(user, "name", "?")
    d["n"] = int(d.get("n", 0)) + 1
    d["last"] = int(time.time())
    d["cmd"] = cmd
    # 増え続けないように上限を設ける（古い順に捨てる）
    if len(_cfg["denied"]) > 200:
        oldest = sorted(_cfg["denied"].items(),
                        key=lambda kv: int(kv[1].get("last", 0)))[:50]
        for k, _v in oldest:
            _cfg["denied"].pop(k, None)
    _touch()


def _ensure_creator() -> None:
    """制作者を必ずホワイトリストに載せる。

    起動のたびに確認する。設定ファイルを消しても、
    作り直しても、制作者だけは最初から入っている状態にする。
    """
    wl = _cfg.setdefault("whitelist", {})
    for _oid in sorted(owner_ids()):
      if str(_oid) not in wl:
        wl[str(_oid)] = {
            "name": "制作者",
            "by":   "（自動登録）",
            "at":   int(time.time()),
            "note": "Akril の制作者。この登録は外せません。",
        }
        _touch()


_ensure_creator()
_save()


# ══════════════════════════════════════════════════════════════════
# 制作者専用チェック
# ══════════════════════════════════════════════════════════════════
def creator_only():
    """制作者以外にはコマンドが存在しないように見せる。

    内部関数名を is_owner_creator にしているのは意図的。
    dynamic_help._inspect_checks() は __qualname__ に "is_owner" が
    含まれるかで owner 権限を判定するため、普通の名前にすると
    !help がこのコマンド群を「メンバー用」に分類して露出してしまう。
    """
    async def is_owner_creator(ctx: commands.Context) -> bool:
        if not is_owner_id(ctx.author.id):
            raise commands.CommandNotFound()
        return True
    return commands.check(is_owner_creator)


# ══════════════════════════════════════════════════════════════════
# どこでも使えるようにするデコレータ
# ══════════════════════════════════════════════════════════════════
def anywhere():
    """ギルド導入・ユーザー導入の両方で、サーバー / DM / グループDM すべてで使えるようにする。

    この2つを付けないと、Discord 側で「サーバーに導入されている場合のみ」
    という既定のままになり、ユーザーインストールしても一覧に出てこない。
    """
    def deco(fn):
        fn = app_commands.allowed_installs(guilds=True, users=True)(fn)
        fn = app_commands.allowed_contexts(
            guilds=True, dms=True, private_channels=True)(fn)
        return fn
    return deco


def _where(interaction: discord.Interaction) -> str:
    """どこから呼ばれたかを日本語で返す（ログ用）。"""
    if interaction.guild is not None:
        return f"サーバー {interaction.guild.name}"
    if interaction.guild_id:
        return f"サーバー（Akril 未参加 / ID {interaction.guild_id}）"
    return "DM またはグループDM"


# ══════════════════════════════════════════════════════════════════
# 色の解釈（/color 用）
# ══════════════════════════════════════════════════════════════════
_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
# rgb(255,136,0) / rgba(...) / 255,136,0 / 255 136 0 のどれでも受ける
_RGB_RE = re.compile(
    r"^(?:rgba?\s*\(?)?\s*(\d{1,3})\s*[, ]\s*(\d{1,3})\s*[, ]\s*(\d{1,3})")

_NAMED = {
    "赤": (231, 76, 60), "あか": (231, 76, 60), "red": (231, 76, 60),
    "青": (52, 152, 219), "あお": (52, 152, 219), "blue": (52, 152, 219),
    "緑": (46, 204, 113), "みどり": (46, 204, 113), "green": (46, 204, 113),
    "黄": (241, 196, 15), "きいろ": (241, 196, 15), "yellow": (241, 196, 15),
    "紫": (155, 89, 182), "むらさき": (155, 89, 182), "purple": (155, 89, 182),
    "橙": (230, 126, 34), "オレンジ": (230, 126, 34), "orange": (230, 126, 34),
    "桃": (255, 121, 198), "ピンク": (255, 121, 198), "pink": (255, 121, 198),
    "白": (255, 255, 255), "しろ": (255, 255, 255), "white": (255, 255, 255),
    "黒": (0, 0, 0), "くろ": (0, 0, 0), "black": (0, 0, 0),
    "灰": (149, 165, 166), "グレー": (149, 165, 166), "gray": (149, 165, 166),
    "akril": (245, 102, 13),
}


def _parse_color(text: str) -> tuple[int, int, int] | None:
    t = unicodedata.normalize("NFKC", (text or "").strip())
    low = t.lower()
    if low in _NAMED:
        return _NAMED[low]
    m = _HEX_RE.match(t)
    if m:
        h = m.group(1)
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    m = _RGB_RE.match(low)
    if m:
        vals = [int(m.group(i)) for i in (1, 2, 3)]
        if all(0 <= v <= 255 for v in vals):
            return vals[0], vals[1], vals[2]
    return None


def _swatch_png(rgb: tuple[int, int, int]) -> bytes | None:
    """色見本の画像を作る。PIL が無ければ None。"""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    w, h = 420, 160
    img = Image.new("RGB", (w, h), rgb)
    d = ImageDraw.Draw(img)
    # 明るい色でも縁が見えるように枠を引く
    edge = (20, 20, 24) if sum(rgb) > 320 else (235, 235, 238)
    d.rectangle([0, 0, w - 1, h - 1], outline=edge, width=3)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class UserApp(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._session: aiohttp.ClientSession | None = None
        bot.tree.on_error = self._tree_error
        # 右クリックメニューは Cog のメソッドに出来ないので、
        # モジュール直下で作ったものをここで tree に登録する。
        for cm in _CONTEXT_MENUS:
            try:
                bot.tree.add_command(cm)
            except app_commands.CommandAlreadyRegistered:
                pass

    def cog_unload(self) -> None:
        for cm in _CONTEXT_MENUS:
            try:
                self.bot.tree.remove_command(cm.name, type=cm.type)
            except Exception:  # noqa: BLE001 — 外せなくても停止は続ける
                pass
        _save(force=True)
        if self._session and not self._session.closed:
            self.bot.loop.create_task(self._session.close())

    def _e(self, title: str, desc: str, color: discord.Color) -> discord.Embed:
        return create_embed(title, desc, color)

    # ── 共通の入口チェック ────────────────────────────────────────
    async def _guard(self, interaction: discord.Interaction, name: str,
                     *, heavy: bool = False) -> bool:
        """使ってよいかを判定して、駄目なら理由を返信する。

        heavy は「重い処理かどうか」の目印として残してあるが、
        ホワイトリスト方式にしたので判定そのものには使っていない。
        登録されているかどうかだけで決まる。
        """
        if not _cfg.get("enabled", True):
            await self._deny(interaction,
                             "いまスラッシュコマンドを停止しています。しばらくお待ちください。")
            return False

        if not self._allowed(interaction):
            _record_denied(interaction.user, name)
            _save()
            await self._deny(interaction, _DENY_TEXT)
            return False

        _bump(interaction.user.id, name)
        _save()
        return True

    def _allowed(self, interaction: discord.Interaction) -> bool:
        """ホワイトリストに載っているか。

        制作者は常に通る。ホワイトリストから制作者を外すことはできない
        （外せてしまうと、自分で自分を締め出して復旧できなくなる）。
        """
        uid = interaction.user.id
        if is_owner_id(uid):
            return True
        if str(uid) in _cfg.get("whitelist", {}):
            return True

        # scope=outside のときは、Akril が居るサーバーの中でだけ登録不要にする。
        # そのサーバーの管理者が Akril を招き入れた時点で、
        # 参加者に使わせる判断は済んでいるという考え方。
        if _cfg.get("wl_scope", WL_EVERYWHERE) == WL_OUTSIDE:
            return interaction.guild is not None
        return False

    async def _deny(self, interaction: discord.Interaction, reason: str) -> None:
        embed = self._e("🚫 使用できません", reason, discord.Color.orange())
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    # ── スラッシュコマンドの共通エラー処理 ────────────────────────
    async def _tree_error(self, interaction: discord.Interaction,
                          error: app_commands.AppCommandError) -> None:
        if isinstance(error, app_commands.CommandOnCooldown):
            body = (f"このコマンドは連続で実行できません。\n"
                    f"**あと {error.retry_after:.0f} 秒**待ってからお試しください。")
            color = discord.Color.orange()
            title = "⏳ 少し待ってください"
        elif isinstance(error, app_commands.CheckFailure):
            title, body = "🚫 使用できません", "実行条件を満たしていません。"
            color = discord.Color.orange()
        else:
            title = "❌ エラー"
            body = f"```{type(error).__name__}: {error}```"[:1000]
            color = discord.Color.red()
            print(f"[UserApp] コマンドエラー: {type(error).__name__}: {error}")

        embed = self._e(title, body, color)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except discord.HTTPException:
            pass

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    # ══════════════════════════════════════════════════════════════
    # /akril — 情報
    # ══════════════════════════════════════════════════════════════
    @app_commands.command(name="akril", description="Akril の情報と、どこで何が使えるかを表示します")
    @anywhere()
    @app_commands.checks.cooldown(3, 30.0, key=lambda i: i.user.id)
    async def cmd_akril(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction, "akril"):
            return
        try:
            from update.akril_info import VERSION, CODENAME
        except Exception:  # noqa: BLE001
            VERSION, CODENAME = "?", "?"

        in_guild = interaction.guild is not None
        embed = discord.Embed(
            title=f"🤖 Akril v{VERSION}「{CODENAME}」",
            description=(
                "Discord サーバーの運営を手伝う Bot です。\n"
                "**この一覧はどこでも使えるコマンドだけです。**"
            ),
            color=discord.Color.from_rgb(245, 102, 13),
        )
        embed.add_field(
            name="📍 いまの場所",
            value=(f"**{_where(interaction)}**\n"
                   + ("Akril がこのサーバーに居るので、`!help` で全機能を見られます。"
                      if in_guild else
                      "Akril はこのサーバーに居ません。下のコマンドだけ使えます。")),
            inline=False,
        )
        embed.add_field(
            name="🌐 どこでも使えるコマンド",
            value=(
                "`/akril` — この画面\n"
                "`/upscale` — 画像を高画質化する\n"
                "`/icon` — ユーザーのアイコンやバナーを取り出す\n"
                "`/emoji` — 絵文字を画像として取り出す\n"
                "`/kuzi` — おみくじを引く\n"
                "`/timestamp` — Discord の日時表示タグを作る\n"
                "`/color` — 色を確認する"
            ),
            inline=False,
        )
        embed.add_field(
            name="🖱️ 右クリックからも使えます",
            value=(
                "**メッセージを右クリック → アプリ**\n"
                "・画像を高画質化\n"
                "・絵文字・スタンプを取り出す\n\n"
                "**ユーザーを右クリック → アプリ**\n"
                "・アイコンを見る"
            ),
            inline=False,
        )
        embed.add_field(
            name="🏠 サーバーに入れると増えるもの",
            value=("読み上げ・経済ゲーム・しりとり・自動モデレーション・"
                   "認証・ダッシュボードなど 300 以上のコマンドが使えます。"),
            inline=False,
        )
        me = str(interaction.user.id)
        wl = _cfg.get("whitelist", {})
        reg = wl.get(me)
        embed.add_field(
            name="🔑 あなたの登録状態",
            value=(("🟢 **登録済み**"
                    + (f"（{datetime.fromtimestamp(int(reg['at']), JST):%Y/%m/%d} 登録）"
                       if reg and reg.get("at") else ""))
                   if (is_owner_id(interaction.user.id) or reg)
                   else "🔴 未登録（制作者に登録を依頼してください）"),
            inline=False)
        embed.set_footer(text="この応答はあなたにだけ表示されています")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ══════════════════════════════════════════════════════════════
    # /upscale — 画像高画質化
    # ══════════════════════════════════════════════════════════════
    @app_commands.command(name="upscale", description="画像を高画質化します（写真向け／イラスト向けを選べます）")
    @anywhere()
    @app_commands.describe(
        画像="高画質化したい画像（8MBまで）",
        倍率="何倍に拡大するか",
        種類="写真向けかイラスト向けか",
        公開="結果を全員に見えるようにするか",
    )
    @app_commands.choices(
        倍率=[app_commands.Choice(name="2倍", value=2),
              app_commands.Choice(name="4倍", value=4)],
        種類=[app_commands.Choice(name="写真・一般画像（FSRCNN）", value="photo"),
              app_commands.Choice(name="アニメ・イラスト（Waifu2x）", value="anime")],
    )
    @app_commands.checks.cooldown(1, 60.0, key=lambda i: i.user.id)
    async def cmd_upscale(
        self,
        interaction: discord.Interaction,
        画像: discord.Attachment,
        倍率: app_commands.Choice[int] | None = None,
        種類: app_commands.Choice[str] | None = None,
        公開: bool = False,
    ) -> None:
        if not await self._guard(interaction, "upscale", heavy=True):
            return

        scale = 倍率.value if 倍率 else 2
        kind  = 種類.value if 種類 else "photo"

        ok, why = self._check_image(画像)
        if not ok:
            await self._deny(interaction, why)
            return

        await interaction.response.defer(thinking=True, ephemeral=not 公開)

        try:
            from update import upscale as U
        except Exception as e:  # noqa: BLE001
            await interaction.followup.send(embed=self._e(
                "❌ 使えません", f"画像処理モジュールを読み込めません。\n```{e}```",
                discord.Color.red()), ephemeral=True)
            return

        try:
            raw = await 画像.read()
        except (discord.HTTPException, discord.NotFound) as e:
            await interaction.followup.send(embed=self._e(
                "❌ 取得できません", f"画像を読み込めませんでした。\n```{e}```",
                discord.Color.red()), ephemeral=True)
            return

        try:
            if kind == "anime":
                if not getattr(U, "_HAS_WAIFU2X", False):
                    await interaction.followup.send(embed=self._e(
                        "❌ 使えません",
                        "イラスト向けの処理（Waifu2x）が用意されていません。\n"
                        "`種類` を「写真・一般画像」にしてお試しください。",
                        discord.Color.red()), ephemeral=True)
                    return
                fn, label = U._upscale_waifu2x, f"Waifu2x x{scale}"
                args = (raw, scale)
            else:
                models = U._ensure_models()
                if scale not in models:
                    await interaction.followup.send(embed=self._e(
                        "❌ モデルがありません",
                        f"FSRCNN x{scale} のモデルが見つかりません。",
                        discord.Color.red()), ephemeral=True)
                    return
                fn, label = U._upscale_fsrcnn, f"FSRCNN x{scale}"
                args = (raw, scale, str(models[scale]))

            # 既存のセマフォを共有する。
            # `!ups` と `/upscale` が別々に走ると、
            # CPU を2本分占有して Bot 全体が止まるため。
            async with U._UPSCALE_SEM:
                out = await asyncio.wait_for(
                    asyncio.to_thread(fn, *args), timeout=U._UPSCALE_TIMEOUT)
        except asyncio.TimeoutError:
            await interaction.followup.send(embed=self._e(
                "⏱️ 時間切れ",
                f"処理が {int(U._UPSCALE_TIMEOUT)} 秒を超えたため中止しました。\n"
                "もっと小さい画像でお試しください。",
                discord.Color.orange()), ephemeral=True)
            return
        except Exception as e:  # noqa: BLE001 — 変換失敗は利用者に返す
            await interaction.followup.send(embed=self._e(
                "❌ 処理エラー", f"```{type(e).__name__}: {e}```"[:1000],
                discord.Color.red()), ephemeral=True)
            return

        stem = os.path.splitext(画像.filename)[0][:40] or "image"
        file = discord.File(io.BytesIO(out), filename=f"{stem}_upscaled.png")
        embed = self._e(
            "✨ 高画質化しました",
            f"**方式:** {label}\n"
            f"**元:** {画像.filename}（{画像.size / 1024:.0f} KB）\n"
            f"**後:** {len(out) / 1024:.0f} KB",
            discord.Color.green())
        embed.set_image(url=f"attachment://{stem}_upscaled.png")
        await interaction.followup.send(embed=embed, file=file, ephemeral=not 公開)

    def _check_image(self, att: discord.Attachment) -> tuple[bool, str]:
        if att.size > MAX_IMAGE_MB * 1024 * 1024:
            return False, (f"画像が大きすぎます（{att.size / 1024 / 1024:.1f} MB）。\n"
                           f"**{MAX_IMAGE_MB} MB 以下**にしてください。")
        ct = (att.content_type or "").split(";")[0].strip().lower()
        if ct and ct not in ALLOWED_IMAGE_TYPES:
            return False, (f"この形式は扱えません（`{ct}`）。\n"
                           "PNG / JPEG / WebP / BMP / TIFF に対応しています。")
        if not ct and not att.filename.lower().endswith(
                (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff")):
            return False, "画像ファイルを指定してください。"
        return True, ""

    # ══════════════════════════════════════════════════════════════
    # /icon — アイコン・バナー
    # ══════════════════════════════════════════════════════════════
    @app_commands.command(name="icon", description="ユーザーのアイコンやバナーを大きく表示します")
    @anywhere()
    @app_commands.describe(
        ユーザー="対象のユーザー（省略すると自分）",
        種類="取り出すもの",
        公開="結果を全員に見えるようにするか",
    )
    @app_commands.choices(種類=[
        app_commands.Choice(name="アイコン", value="avatar"),
        app_commands.Choice(name="バナー", value="banner"),
        app_commands.Choice(name="サーバー専用アイコン", value="guild"),
    ])
    @app_commands.checks.cooldown(5, 20.0, key=lambda i: i.user.id)
    async def cmd_icon(
        self,
        interaction: discord.Interaction,
        ユーザー: discord.User | None = None,
        種類: app_commands.Choice[str] | None = None,
        公開: bool = False,
    ) -> None:
        if not await self._guard(interaction, "icon"):
            return
        target = ユーザー or interaction.user
        kind = 種類.value if 種類 else "avatar"

        url: str | None = None
        label = "アイコン"
        if kind == "guild":
            ga = getattr(target, "guild_avatar", None)
            if ga is None:
                await self._deny(
                    interaction,
                    "このユーザーはサーバー専用アイコンを設定していないか、"
                    "ここからは取得できません。\n`種類` を「アイコン」にしてお試しください。")
                return
            url, label = ga.url, "サーバー専用アイコン"
        elif kind == "banner":
            # バナーは members の情報に含まれないので、毎回 REST で取り直す。
            # Akril が居ないサーバーでもユーザー単体なら取得できる。
            await interaction.response.defer(thinking=True, ephemeral=not 公開)
            try:
                full = await self.bot.fetch_user(target.id)
            except (discord.NotFound, discord.HTTPException):
                full = None
            if full is None or full.banner is None:
                await interaction.followup.send(embed=self._e(
                    "🖼️ バナーなし",
                    f"**{target.display_name}** はバナーを設定していません。",
                    discord.Color.dark_gray()), ephemeral=True)
                return
            url, label = full.banner.url, "バナー"
        else:
            url = target.display_avatar.url

        embed = discord.Embed(
            title=f"🖼️ {target.display_name} の{label}",
            description=f"<@{target.id}>　`{target.id}`\n[画像を開く]({url})",
            color=discord.Color.blurple())
        embed.set_image(url=url)
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=not 公開)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=not 公開)

    # ══════════════════════════════════════════════════════════════
    # /emoji — 絵文字を画像化
    # ══════════════════════════════════════════════════════════════
    @app_commands.command(name="emoji", description="絵文字を画像として取り出します")
    @anywhere()
    @app_commands.describe(
        絵文字="😀 のような絵文字、または <:名前:ID> 形式",
        公開="結果を全員に見えるようにするか",
    )
    @app_commands.checks.cooldown(4, 20.0, key=lambda i: i.user.id)
    async def cmd_emoji(self, interaction: discord.Interaction,
                        絵文字: str, 公開: bool = False) -> None:
        if not await self._guard(interaction, "emoji"):
            return

        text = (絵文字 or "").strip()[:120]
        try:
            from update.emoji_converter import (
                _parse_custom_emoji, _unicode_to_twemoji, _emoji_url,
            )
        except Exception as e:  # noqa: BLE001
            await self._deny(interaction, f"絵文字モジュールを読み込めません。\n```{e}```")
            return

        url: str | None = None
        name = text
        parsed = _parse_custom_emoji(text)
        if parsed:
            url, name = parsed["url"], parsed["name"]
        elif text.isdigit():
            # ID 直指定。アニメーションかどうかは分からないので GIF を先に試す
            url, name = _emoji_url(text, True), text
        else:
            got = _unicode_to_twemoji(text)
            if got:
                url = got[1]

        if not url:
            await self._deny(
                interaction,
                "絵文字を認識できませんでした。\n"
                "`😀` のような絵文字か、`<:名前:ID>` 形式で指定してください。\n"
                "※ サーバー内の絵文字を名前で探す機能は、"
                "Akril が入っているサーバーでのみ使えます（`!emoji :名前:`）。")
            return

        await interaction.response.defer(thinking=True, ephemeral=not 公開)
        data = await self._get(url)
        if data is None and text.isdigit():
            url = _emoji_url(text, False)      # GIF で駄目なら PNG
            data = await self._get(url)
        if data is None:
            await interaction.followup.send(embed=self._e(
                "❌ 取得できません",
                "その絵文字の画像を取得できませんでした。IDをご確認ください。",
                discord.Color.red()), ephemeral=True)
            return

        ext = "gif" if data[:6] in (b"GIF87a", b"GIF89a") else "png"
        safe = re.sub(r"[^\w.-]", "_", name)[:32] or "emoji"
        file = discord.File(io.BytesIO(data), filename=f"{safe}.{ext}")
        embed = self._e("😀 絵文字を取り出しました",
                        f"**{name}**　（{len(data) / 1024:.0f} KB / {ext.upper()}）",
                        discord.Color.blurple())
        embed.set_image(url=f"attachment://{safe}.{ext}")
        await interaction.followup.send(embed=embed, file=file, ephemeral=not 公開)

    async def _get(self, url: str) -> bytes | None:
        try:
            s = await self.session()
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status == 200:
                    return await r.read()
        except Exception:  # noqa: BLE001 — 取得失敗は None で返す
            pass
        return None

    # ══════════════════════════════════════════════════════════════
    # /kuzi — おみくじ
    # ══════════════════════════════════════════════════════════════
    @app_commands.command(name="kuzi", description="おみくじを引きます（1日1回）")
    @anywhere()
    @app_commands.describe(公開="結果を全員に見えるようにするか")
    @app_commands.checks.cooldown(3, 20.0, key=lambda i: i.user.id)
    async def cmd_kuzi(self, interaction: discord.Interaction,
                       公開: bool = False) -> None:
        if not await self._guard(interaction, "kuzi"):
            return
        try:
            from update.kuzi import FORTUNES, WEIGHTS
        except Exception as e:  # noqa: BLE001
            await self._deny(interaction, f"おみくじを読み込めません。\n```{e}```")
            return

        # サーバー単位ではなく**ユーザー単位**で数える。
        # ユーザーインストールではサーバーが特定できないため。
        today = datetime.now(JST).strftime("%Y-%m-%d")
        limit = int(_cfg.get("kuzi_limit", 1))
        rec = _cfg["kuzi"].setdefault(str(interaction.user.id), {})
        if rec.get("date") != today:
            rec["date"], rec["n"] = today, 0
        if limit > 0 and int(rec.get("n", 0)) >= limit:
            nxt = (datetime.now(JST) + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0)
            await self._deny(
                interaction,
                f"おみくじは1日 **{limit}回** までです。\n"
                f"次に引けるのは <t:{int(nxt.timestamp())}:R> です。")
            return

        name, _w, color, emoji, msg = random.choices(
            FORTUNES, weights=WEIGHTS, k=1)[0]
        rec["n"] = int(rec.get("n", 0)) + 1
        _touch()
        _save()

        embed = discord.Embed(
            title=f"{emoji} {name}",
            description=msg,
            color=color)
        embed.set_author(
            name=f"{interaction.user.display_name} の今日の運勢",
            icon_url=interaction.user.display_avatar.url)
        embed.set_footer(text=f"{today}　｜　毎日 0時（日本時間）にリセット")
        await interaction.response.send_message(embed=embed, ephemeral=not 公開)

    # ══════════════════════════════════════════════════════════════
    # /timestamp — Discord の日時タグを作る
    # ══════════════════════════════════════════════════════════════
    @app_commands.command(name="timestamp",
                          description="Discord の日時表示タグを作ります（相手の時間帯で表示されます）")
    @anywhere()
    @app_commands.describe(
        日時="例: 2026-10-01 20:00 / 10-01 20:00 / 20:00 / +90m（90分後）",
        形式="表示のしかた",
    )
    @app_commands.choices(形式=[
        app_commands.Choice(name="相対（3時間後）", value="R"),
        app_commands.Choice(name="日付と時刻（2026年10月1日 20:00）", value="f"),
        app_commands.Choice(name="曜日つき（2026年10月1日(木) 20:00）", value="F"),
        app_commands.Choice(name="日付のみ（2026/10/01）", value="d"),
        app_commands.Choice(name="時刻のみ（20:00）", value="t"),
    ])
    @app_commands.checks.cooldown(5, 20.0, key=lambda i: i.user.id)
    async def cmd_timestamp(
        self,
        interaction: discord.Interaction,
        日時: str | None = None,
        形式: app_commands.Choice[str] | None = None,
    ) -> None:
        if not await self._guard(interaction, "timestamp"):
            return

        dt = _parse_when(日時)
        if dt is None:
            await self._deny(
                interaction,
                "日時を読み取れませんでした。次のように指定してください。\n"
                "`2026-10-01 20:00` / `10-01 20:00` / `20:00` / `+90m` / `+3h` / `+2d`\n"
                "※ 日本時間として扱います。")
            return

        ts = int(dt.timestamp())
        styles = [("R", "相対"), ("f", "日付と時刻"), ("F", "曜日つき"),
                  ("d", "日付のみ"), ("t", "時刻のみ"), ("D", "長い日付"), ("T", "秒つき時刻")]
        picked = 形式.value if 形式 else "f"

        lines = [f"`<t:{ts}:{s}>`　→　<t:{ts}:{s}>　（{label}）"
                 for s, label in styles]
        embed = self._e(
            "🕐 日時タグ",
            f"**そのままコピーして貼り付けてください。**\n"
            f"見る人それぞれの時間帯で表示されます。\n\n"
            f"### おすすめ\n```\n<t:{ts}:{picked}>\n```\n"
            + "\n".join(lines),
            discord.Color.blurple())
        embed.set_footer(
            text=f"日本時間 {dt.strftime('%Y/%m/%d %H:%M')} として計算しました")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ══════════════════════════════════════════════════════════════
    # /color — 色の確認
    # ══════════════════════════════════════════════════════════════
    @app_commands.command(name="color", description="色を確認します（見本画像と各種表記）")
    @anywhere()
    @app_commands.describe(
        色="#ff8800 / rgb(255,136,0) / 赤 / blue など",
        公開="結果を全員に見えるようにするか",
    )
    @app_commands.checks.cooldown(5, 20.0, key=lambda i: i.user.id)
    async def cmd_color(self, interaction: discord.Interaction,
                        色: str, 公開: bool = False) -> None:
        if not await self._guard(interaction, "color"):
            return

        rgb = _parse_color(色)
        if rgb is None:
            await self._deny(
                interaction,
                "色を読み取れませんでした。次のように指定してください。\n"
                "`#ff8800` / `ff8800` / `rgb(255,136,0)` / `赤` / `blue`")
            return

        r, g, b = rgb
        h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
        hexv = f"#{r:02x}{g:02x}{b:02x}"
        embed = discord.Embed(
            title=f"🎨 {hexv.upper()}",
            description=(
                f"**HEX:** `{hexv}`\n"
                f"**RGB:** `rgb({r}, {g}, {b})`\n"
                f"**HSL:** `hsl({h * 360:.0f}, {s * 100:.0f}%, {l * 100:.0f}%)`\n"
                f"**10進:** `{(r << 16) + (g << 8) + b}`"
            ),
            color=discord.Color.from_rgb(r, g, b))

        png = _swatch_png(rgb)
        if png:
            file = discord.File(io.BytesIO(png), filename="color.png")
            embed.set_image(url="attachment://color.png")
            await interaction.response.send_message(
                embed=embed, file=file, ephemeral=not 公開)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=not 公開)

    # ══════════════════════════════════════════════════════════════
    # 管理（制作者専用・プレフィックス）
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="userapp", aliases=["uapp"], invoke_without_command=True,
                    brief="ユーザーインストールの状態と同期（制作者専用）")
    @creator_only()
    async def userapp(self, ctx: commands.Context) -> None:
        """ユーザーインストール対応の状態を表示します。"""
        # スラッシュだけでなく右クリックメニューも数える
        cmds = list(self.bot.tree.get_commands())
        for t in (discord.AppCommandType.user, discord.AppCommandType.message):
            cmds.extend(self.bot.tree.get_commands(type=t))
        user_installable = []
        for c in cmds:
            inst = getattr(c, "allowed_installs", None)
            if inst is not None and getattr(inst, "user", False):
                user_installable.append(c.name)

        stats = _cfg.get("stats", {})
        total = sum(int(v) for s in stats.values()
                    for k, v in s.items() if not k.startswith("_"))
        last = int(_cfg.get("last_sync", 0))

        _ensure_creator()
        wl = _cfg.get("whitelist", {})
        denied = _cfg.get("denied", {})

        embed = self._e(
            "🌐 ユーザーインストール（登録制）",
            f"**状態:** {'🟢 有効' if _cfg.get('enabled', True) else '🔴 無効'}\n"
            f"**適用範囲:** "
            f"{WL_SCOPE_LABEL.get(_cfg.get('wl_scope'), WL_SCOPE_LABEL[WL_EVERYWHERE])}",
            discord.Color.blurple())
        embed.add_field(
            name="👤 登録ユーザー",
            value=(f"**{len(wl)}** 人（制作者を含む）\n"
                   + (" ".join(f"<@{u}>" for u in list(wl)[:15])
                      + ("…" if len(wl) > 15 else ""))),
            inline=False)
        embed.add_field(
            name="登録済みのスラッシュコマンド",
            value=(f"全体 **{len(cmds)}** 件 / "
                   f"ユーザー導入で使えるもの **{len(user_installable)}** 件\n"
                   + (", ".join(f"`/{n}`" for n in sorted(user_installable))
                      or "（未同期）")),
            inline=False)
        embed.add_field(
            name="利用状況",
            value=f"のべ **{total}** 回 / 利用者 **{len(stats)}** 人",
            inline=True)
        embed.add_field(
            name="最終同期",
            value=(f"<t:{last}:R>" if last else "まだ同期していません"),
            inline=True)
        if denied:
            embed.add_field(
                name="🙋 登録待ち",
                value=(f"**{len(denied)}** 人が使おうとして断られています。\n"
                       "`!userapp requests` で確認できます。"),
                inline=False)
        embed.add_field(
            name="コマンド",
            value=("`!userapp add @ユーザー [メモ]` — **登録する（制作者のみ）**\n"
                   "`!userapp remove @ユーザー` — 登録を外す\n"
                   "`!userapp list` — 登録者の一覧\n"
                   "`!userapp requests` — 断られた人の一覧（そのまま登録できます）\n"
                   "`!userapp scope <everywhere|outside>` — 適用範囲\n"
                   "`!userapp sync` — Discord へ登録（反映に最大1時間）\n"
                   "`!userapp stats` — よく使われているコマンド\n"
                   "`!userapp on` / `!userapp off` — 一括で停止・再開"),
            inline=False)
        embed.add_field(
            name="⚠️ 先に開発者ポータルの設定が必要です",
            value=("Discord Developer Portal → 該当アプリ → **Installation** で\n"
                   "`User Install` を有効にしてください。\n"
                   "コード側の対応だけでは、ユーザーは追加できません。"),
            inline=False)
        await ctx.send(embed=embed)

    @userapp.command(name="sync", brief="スラッシュコマンドを Discord へ登録")
    @creator_only()
    async def userapp_sync(self, ctx: commands.Context) -> None:
        """グローバル同期を実行します。反映まで最大1時間かかります。"""
        msg = await ctx.send(embed=self._e(
            "⏳ 同期中...", "Discord へコマンドを登録しています。",
            discord.Color.blurple()))
        try:
            synced = await self.bot.tree.sync()
        except discord.HTTPException as e:
            await msg.edit(embed=self._e(
                "❌ 同期に失敗しました", f"```{e}```", discord.Color.red()))
            return

        _cfg["last_sync"] = int(time.time())
        _touch()
        _save(force=True)

        names = sorted(c.name for c in synced)
        await msg.edit(embed=self._e(
            "✅ 同期しました",
            f"**{len(synced)} 件**を登録しました。\n"
            + ", ".join(f"`/{n}`" for n in names)[:1500]
            + "\n\n**反映まで最大1時間かかります。**\n"
              "ユーザーインストールの追加リンクは、開発者ポータルの\n"
              "Installation → Install Link から取得できます。",
            discord.Color.green()))

    # ── ホワイトリスト ────────────────────────────────────────────
    @userapp.command(name="add", aliases=["allow", "register"],
                     brief="スラッシュコマンドの利用者を登録（制作者のみ）")
    @creator_only()
    async def userapp_add(self, ctx: commands.Context,
                          member: discord.Member | discord.User,
                          *, note: str = "") -> None:
        """指定ユーザーを登録します。ユーザーIDを直接書いても登録できます。"""
        uid = str(member.id)
        wl = _cfg.setdefault("whitelist", {})
        already = uid in wl

        wl[uid] = {
            "name": getattr(member, "display_name", None) or str(member),
            "by":   str(ctx.author),
            "at":   int(time.time()),
            "note": note.strip()[:200],
        }
        # 登録したら「断られた記録」からは外す
        _cfg.setdefault("denied", {}).pop(uid, None)
        _touch()
        _save(force=True)

        body = (f"{member.mention}（`{member.id}`）を登録しました。\n"
                f"どこからでも Akril のスラッシュコマンドを使えます。\n\n"
                f"現在の登録者: **{len(wl)}** 人")
        if note.strip():
            body += f"\n**メモ:** {note.strip()[:200]}"
        await ctx.send(embed=self._e(
            "✅ 登録しました" if not already else "🔄 登録を更新しました",
            body, discord.Color.green()))

        # 本人に知らせる。DM が閉じていても登録自体は成立する
        try:
            await member.send(embed=self._e(
                "✅ Akril の利用登録が完了しました",
                "どこでも Akril のスラッシュコマンドが使えるようになりました。\n"
                "サーバー・DM・グループDM のどこでも `/akril` と入力すると一覧が出ます。\n\n"
                "※ 先にアプリをあなたのアカウントに追加しておく必要があります。",
                discord.Color.green()))
        except (discord.Forbidden, discord.HTTPException):
            pass

    @userapp.command(name="remove", aliases=["deny", "unregister"],
                     brief="登録を外す（制作者のみ）")
    @creator_only()
    async def userapp_remove(self, ctx: commands.Context,
                             member: discord.Member | discord.User) -> None:
        """指定ユーザーの登録を外します。制作者自身は外せません。"""
        uid = str(member.id)
        if is_owner_id(member.id):
            await ctx.send(embed=self._e(
                "🔒 外せません",
                "制作者の登録は外せません。\n"
                "外せてしまうと、自分で自分を締め出して戻せなくなります。",
                discord.Color.red()))
            return

        wl = _cfg.setdefault("whitelist", {})
        if uid not in wl:
            await ctx.send(embed=self._e(
                "❓ 登録されていません",
                f"{member.mention} はもともと登録されていません。",
                discord.Color.dark_gray()))
            return

        wl.pop(uid, None)
        _touch()
        _save(force=True)
        await ctx.send(embed=self._e(
            "↩️ 登録を外しました",
            f"{member.mention} はスラッシュコマンドを使えなくなりました。\n"
            f"現在の登録者: **{len(wl)}** 人",
            discord.Color.orange()))

    @userapp.command(name="list", aliases=["ls"], brief="登録者の一覧")
    @creator_only()
    async def userapp_list(self, ctx: commands.Context, page: int = 1) -> None:
        """登録されているユーザーの一覧を表示します。"""
        _ensure_creator()
        wl = _cfg.get("whitelist", {})
        rows = sorted(wl.items(), key=lambda kv: int(kv[1].get("at", 0)))
        per = 10
        pages = max(1, (len(rows) + per - 1) // per)
        page = max(1, min(pages, page))
        chunk = rows[(page - 1) * per: page * per]

        lines = []
        for uid, info in chunk:
            mark = "👑 " if is_owner_id(uid) else ""
            at = int(info.get("at", 0))
            line = f"{mark}<@{uid}>　`{uid}`"
            if at:
                line += f"　<t:{at}:d>"
            if info.get("note"):
                line += f"\n　　{info['note'][:80]}"
            lines.append(line)

        embed = self._e("👤 登録ユーザー一覧",
                        "\n".join(lines) or "登録者がいません。",
                        discord.Color.blurple())
        embed.set_footer(text=f"{page} / {pages} ページ　全 {len(rows)} 人")
        await ctx.send(embed=embed)

    @userapp.command(name="requests", aliases=["req", "pending"],
                     brief="登録されずに断られた人の一覧")
    @creator_only()
    async def userapp_requests(self, ctx: commands.Context) -> None:
        """使おうとして断られた人を新しい順に表示します。"""
        denied = _cfg.get("denied", {})
        if not denied:
            await ctx.send(embed=self._e(
                "🙋 登録待ち", "断られた記録はありません。",
                discord.Color.dark_gray()))
            return

        rows = sorted(denied.items(),
                      key=lambda kv: int(kv[1].get("last", 0)), reverse=True)[:20]
        lines = [
            f"<@{uid}>　`{uid}`\n"
            f"　　**{d.get('n', 1)} 回**試行　最後 <t:{int(d.get('last', 0))}:R>"
            f"　`/{d.get('cmd', '?')}`"
            for uid, d in rows
        ]
        embed = self._e(
            "🙋 登録待ち",
            "\n".join(lines),
            discord.Color.orange())
        embed.set_footer(text="登録するには !userapp add <ユーザーID>")
        await ctx.send(embed=embed)

    @userapp.command(name="clearreq", brief="登録待ちの記録を消す")
    @creator_only()
    async def userapp_clearreq(self, ctx: commands.Context) -> None:
        """断られた記録を消去します。"""
        n = len(_cfg.get("denied", {}))
        _cfg["denied"] = {}
        _touch()
        _save(force=True)
        await ctx.send(embed=self._e(
            "🧹 消去しました", f"登録待ちの記録 **{n} 件**を消しました。",
            discord.Color.green()))

    @userapp.command(name="scope", brief="登録制をどこまで適用するか")
    @creator_only()
    async def userapp_scope(self, ctx: commands.Context, mode: str) -> None:
        """everywhere / outside から選びます。"""
        m = mode.lower().strip()
        if m not in WL_SCOPES:
            await ctx.send(embed=self._e(
                "❌ 指定エラー",
                "次から選んでください。\n"
                + "\n".join(f"`{k}` — {v}" for k, v in WL_SCOPE_LABEL.items()),
                discord.Color.red()))
            return
        _cfg["wl_scope"] = m
        _touch()
        _save(force=True)
        extra = ("\n\nAkril が入っているサーバーの中では、"
                 "登録されていない人もスラッシュコマンドを使えます。\n"
                 "DM・グループDM・Akril が居ないサーバーでは登録が必要です。"
                 if m == WL_OUTSIDE else
                 "\n\nサーバーの中でも登録が必要です。"
                 "登録されていない人には、どこでも一切使えません。")
        await ctx.send(embed=self._e(
            "⚙️ 適用範囲を変更しました",
            f"{WL_SCOPE_LABEL[m]}{extra}",
            discord.Color.green()))

    @userapp.command(name="stats", brief="利用状況")
    @creator_only()
    async def userapp_stats(self, ctx: commands.Context) -> None:
        """どのコマンドが何回使われたかを表示します。"""
        stats = _cfg.get("stats", {})
        if not stats:
            await ctx.send(embed=self._e(
                "📊 利用状況", "まだ記録がありません。", discord.Color.dark_gray()))
            return

        per_cmd: dict[str, int] = {}
        for s in stats.values():
            for k, v in s.items():
                if not k.startswith("_"):
                    per_cmd[k] = per_cmd.get(k, 0) + int(v)

        top_users = sorted(
            ((sum(int(v) for k, v in s.items() if not k.startswith("_")), uid)
             for uid, s in stats.items()), reverse=True)[:10]

        embed = self._e("📊 スラッシュコマンドの利用状況", "", discord.Color.blurple())
        embed.add_field(
            name="コマンド別",
            value="\n".join(f"`/{k}` — **{v}** 回"
                            for k, v in sorted(per_cmd.items(), key=lambda x: -x[1]))
                  or "なし",
            inline=False)
        embed.add_field(
            name="よく使う人",
            value="\n".join(f"<@{uid}> — {n} 回" for n, uid in top_users) or "なし",
            inline=False)
        embed.set_footer(text=f"利用者 {len(stats)} 人")
        await ctx.send(embed=embed)

    @userapp.command(name="on", brief="スラッシュコマンドを再開")
    @creator_only()
    async def userapp_on(self, ctx: commands.Context) -> None:
        """一時停止を解除します。"""
        _cfg["enabled"] = True
        _touch()
        _save(force=True)
        await ctx.send(embed=self._e(
            "🟢 再開しました", "スラッシュコマンドを受け付けます。",
            discord.Color.green()))

    @userapp.command(name="off", brief="スラッシュコマンドを一時停止")
    @creator_only()
    async def userapp_off(self, ctx: commands.Context) -> None:
        """一時停止します。登録は消さず、応答だけ止めます。"""
        _cfg["enabled"] = False
        _touch()
        _save(force=True)
        await ctx.send(embed=self._e(
            "🔴 停止しました",
            "スラッシュコマンドへの応答を止めました。\n"
            "Discord 側の登録は残っているので、`!userapp on` ですぐ戻せます。",
            discord.Color.dark_gray()))


# ══════════════════════════════════════════════════════════════════
# 日時の解釈（/timestamp 用）
# ══════════════════════════════════════════════════════════════════
_REL_RE = re.compile(r"^\+?(\d+)\s*(分|時間|日|m|min|h|hour|d|day)s?$", re.I)


def _parse_when(text: str | None) -> datetime | None:
    """日本語まじりの入力を日本時間の datetime に直す。読めなければ None。"""
    now = datetime.now(JST)
    if not text or not text.strip():
        return now

    t = unicodedata.normalize("NFKC", text.strip())

    m = _REL_RE.match(t)
    if m:
        n = int(m.group(1))
        unit = m.group(2).lower()
        if unit in ("分", "m", "min"):
            return now + timedelta(minutes=n)
        if unit in ("時間", "h", "hour"):
            return now + timedelta(hours=n)
        return now + timedelta(days=n)

    t = t.replace("年", "-").replace("月", "-").replace("日", " ")
    t = t.replace("時", ":").replace("分", "").replace("/", "-")
    t = re.sub(r"\s+", " ", t).strip()

    patterns = [
        ("%Y-%m-%d %H:%M:%S", None),
        ("%Y-%m-%d %H:%M",    None),
        ("%Y-%m-%d",          None),
        ("%m-%d %H:%M",       "year"),
        ("%m-%d",             "year"),
        ("%H:%M:%S",          "date"),
        ("%H:%M",             "date"),
    ]
    for fmt, fill in patterns:
        try:
            dt = datetime.strptime(t, fmt)
        except ValueError:
            continue
        if fill == "year":
            dt = dt.replace(year=now.year)
        elif fill == "date":
            dt = dt.replace(year=now.year, month=now.month, day=now.day)
        return dt.replace(tzinfo=JST)
    return None


# ══════════════════════════════════════════════════════════════════
# 右クリックメニュー（コンテキストメニュー）
#
# ユーザーインストールで一番効くのはここ。
# スラッシュコマンドと違い、**相手のメッセージそのものを渡してもらえる**ので、
# Akril が居ないサーバーでも、そのメッセージの添付・スタンプ・絵文字を扱える。
# （渡されるのは右クリックした1通だけ。前後のメッセージは読めない）
#
# Cog のメソッドには出来ないので、モジュール直下に置いて
# UserApp.__init__ で tree に登録し、cog_unload で外す。
# ══════════════════════════════════════════════════════════════════
@app_commands.context_menu(name="アイコンを見る")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def ctx_icon(interaction: discord.Interaction, user: discord.User) -> None:
    cog: UserApp | None = interaction.client.get_cog("UserApp")  # type: ignore[assignment]
    if cog is None or not await cog._guard(interaction, "icon"):
        return
    url = user.display_avatar.url
    embed = discord.Embed(
        title=f"🖼️ {user.display_name} のアイコン",
        description=f"<@{user.id}>　`{user.id}`\n[画像を開く]({url})",
        color=discord.Color.blurple())
    embed.set_image(url=url)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@app_commands.context_menu(name="画像を高画質化")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def ctx_upscale(interaction: discord.Interaction,
                      message: discord.Message) -> None:
    cog: UserApp | None = interaction.client.get_cog("UserApp")  # type: ignore[assignment]
    if cog is None or not await cog._guard(interaction, "upscale", heavy=True):
        return

    att = next((a for a in message.attachments
                if (a.content_type or "").startswith("image/")), None)
    if att is None:
        att = next((a for a in message.attachments
                    if a.filename.lower().endswith(
                        (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"))), None)
    if att is None:
        await cog._deny(interaction,
                        "このメッセージに画像が添付されていません。\n"
                        "画像が付いたメッセージを右クリックしてください。")
        return

    ok, why = cog._check_image(att)
    if not ok:
        await cog._deny(interaction, why)
        return

    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        from update import upscale as U
        raw = await att.read()
        models = U._ensure_models()
        if 2 not in models:
            await interaction.followup.send(embed=cog._e(
                "❌ モデルがありません", "FSRCNN x2 のモデルが見つかりません。",
                discord.Color.red()), ephemeral=True)
            return
        # 右クリックからは設定を選べないので、無難な「写真向け・2倍」で固定する
        async with U._UPSCALE_SEM:
            out = await asyncio.wait_for(
                asyncio.to_thread(U._upscale_fsrcnn, raw, 2, str(models[2])),
                timeout=U._UPSCALE_TIMEOUT)
    except asyncio.TimeoutError:
        await interaction.followup.send(embed=cog._e(
            "⏱️ 時間切れ", "処理が長すぎたため中止しました。小さい画像でお試しください。",
            discord.Color.orange()), ephemeral=True)
        return
    except Exception as e:  # noqa: BLE001
        await interaction.followup.send(embed=cog._e(
            "❌ 処理エラー", f"```{type(e).__name__}: {e}```"[:1000],
            discord.Color.red()), ephemeral=True)
        return

    stem = os.path.splitext(att.filename)[0][:40] or "image"
    file = discord.File(io.BytesIO(out), filename=f"{stem}_upscaled.png")
    embed = cog._e("✨ 高画質化しました",
                   f"**方式:** FSRCNN x2（右クリックからは2倍固定）\n"
                   f"倍率や方式を選びたいときは `/upscale` を使ってください。",
                   discord.Color.green())
    embed.set_image(url=f"attachment://{stem}_upscaled.png")
    await interaction.followup.send(embed=embed, file=file, ephemeral=True)


@app_commands.context_menu(name="絵文字・スタンプを取り出す")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def ctx_extract(interaction: discord.Interaction,
                      message: discord.Message) -> None:
    cog: UserApp | None = interaction.client.get_cog("UserApp")  # type: ignore[assignment]
    if cog is None or not await cog._guard(interaction, "emoji"):
        return

    try:
        from update.emoji_converter import CUSTOM_EMOJI_RE, _emoji_url
    except Exception as e:  # noqa: BLE001
        await cog._deny(interaction, f"絵文字モジュールを読み込めません。\n```{e}```")
        return

    targets: list[tuple[str, str]] = []   # (名前, URL)
    for st in message.stickers:
        targets.append((st.name, st.url))
    for m in CUSTOM_EMOJI_RE.finditer(message.content or ""):
        targets.append((m.group(2), _emoji_url(m.group(3), bool(m.group(1)))))

    if not targets:
        await cog._deny(
            interaction,
            "このメッセージにスタンプもカスタム絵文字も含まれていません。\n"
            "※ 標準の絵文字（😀 など）は `/emoji 😀` で取り出せます。")
        return

    await interaction.response.defer(thinking=True, ephemeral=True)

    files: list[discord.File] = []
    failed: list[str] = []
    for name, url in targets[:4]:          # 1回の応答に4件まで
        data = await cog._get(url)
        if data is None:
            failed.append(name)
            continue
        ext = ("gif" if data[:6] in (b"GIF87a", b"GIF89a")
               else "png" if data[:4] == b"\x89PNG" else "webp")
        safe = re.sub(r"[^\w.-]", "_", name)[:28] or "item"
        files.append(discord.File(io.BytesIO(data), filename=f"{safe}.{ext}"))

    if not files:
        await interaction.followup.send(embed=cog._e(
            "❌ 取得できません", "画像を取得できませんでした。",
            discord.Color.red()), ephemeral=True)
        return

    body = f"**{len(files)} 件**を取り出しました。"
    if len(targets) > 4:
        body += f"\n（このメッセージには {len(targets)} 件あります。先頭4件のみ）"
    if failed:
        body += f"\n取得できなかったもの: {', '.join(failed)}"
    await interaction.followup.send(
        embed=cog._e("📦 取り出しました", body, discord.Color.blurple()),
        files=files, ephemeral=True)


_CONTEXT_MENUS = (ctx_icon, ctx_upscale, ctx_extract)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(UserApp(bot))
    print("[UserApp] ユーザーインストール対応"
          "（スラッシュ8種＋右クリック3種）を読み込みました")
