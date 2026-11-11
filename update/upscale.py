"""
Akril — 画像高画質化 (upscale.py)

コマンド:
  !ups [2|4]      — OpenCV FSRCNN で高画質化（写真・一般画像向け）
  !ups ani [2|4]  — Waifu2x で高画質化（アニメ・イラスト向け）

デフォルト倍率: x2
最大入力サイズ: 1024x1024（それ以上はリサイズして処理）
最大出力ファイルサイズ: 9MB

必要な事前インストール:
  pip install opencv-contrib-python          ← OpenCV SR（必須）
  pip install waifu2x-ncnn-vulkan-python     ← !ups ani に必要（任意）

モデルファイル（update/sr_models/ に自動ダウンロード）:
  FSRCNN_x2.pb  FSRCNN_x4.pb
"""
from __future__ import annotations

import asyncio
import io
import os
import sys
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord.ext import commands

from utils import create_embed

JST         = timezone(timedelta(hours=9))
MAX_OUT_MB  = 9 * 1024 * 1024   # 9MB
# 入力制限: FSRCNNはVRAM/RAM節約のため大きすぎる画像はリサイズ
# 推奨入力: 1280px以下の小〜中サイズ画像（低解像度 → 高解像度が目的）
MAX_INPUT   = 1280               # 処理前の最大辺長（px）
RECOMMEND_MAX = 640              # これ以下なら効果が出やすい（px）
MODEL_DIR   = Path(__file__).parent / "sr_models"

# 画像の拡大は1回で CPU を数秒〜十数秒占有する。
# asyncio.to_thread は既定のスレッドプール（最大 min(32, CPU+4) 本）を使うので、
# 何人かが同時に叩くとプールを食い尽くし、
# **Bot 全体（読み上げ・監視・コマンド応答）が止まる。**
# ここで1本に直列化して、待たせる代わりに必ず応答を保つ。
_UPSCALE_SEM = asyncio.Semaphore(1)
_UPSCALE_TIMEOUT = 180.0   # これを超えたら諦める（壊れた入力で無限に粘らせない）

# ── モデル・バイナリの取得元 ──────────────────────────────────────
# どちらも起動時に無ければ自動で落とす。リポジトリには同梱しない。
WAIFU2X_RELEASE = (
    "https://github.com/nihui/waifu2x-ncnn-vulkan/releases/download/"
    "20220728/waifu2x-ncnn-vulkan-20220728-{plat}.zip"
)
WAIFU2X_DIR = Path(__file__).parent / "waifu2x"

FSRCNN_URLS = {
    2: "https://raw.githubusercontent.com/Saafke/FSRCNN_Tensorflow/master/models/FSRCNN_x2.pb",
    4: "https://raw.githubusercontent.com/Saafke/FSRCNN_Tensorflow/master/models/FSRCNN_x4.pb",
}

# ── ライブラリチェック ─────────────────────────────────────────────
try:
    import cv2
    from cv2 import dnn_superres
    import numpy as np
    _HAS_CV2 = True
except ImportError:
    _HAS_CV2 = False

try:
    from PIL import Image
    _HAS_PIL = True
except ImportError:
    _HAS_PIL = False

# Waifu2x: Pythonパッケージ or バイナリ(.exe)を自動検出
try:
    from waifu2x_ncnn_vulkan import Waifu2x as _Waifu2xLib
    _HAS_WAIFU2X_PY = True
except Exception:
    _HAS_WAIFU2X_PY = False

_HAS_WAIFU2X = False
_WAIFU2X_EXE = ""

# バイナリを検索（update/waifu2x/ または update/ 直下）
_W2X_SEARCH = [
    Path(__file__).parent / "waifu2x" / "waifu2x-ncnn-vulkan.exe",
    Path(__file__).parent / "waifu2x-ncnn-vulkan.exe",
    Path("waifu2x-ncnn-vulkan.exe"),
]
def _find_waifu2x() -> str:
    for p in _W2X_SEARCH:
        if p.exists():
            return str(p)
    # 展開先が入れ子になっていることがあるので一段だけ掘る
    if WAIFU2X_DIR.is_dir():
        for p in WAIFU2X_DIR.rglob("waifu2x-ncnn-vulkan*"):
            if p.is_file() and p.suffix.lower() in ("", ".exe"):
                return str(p)
    return ""


def ensure_waifu2x() -> str:
    """無ければ公式リリースから取ってくる。戻り値は実行ファイルのパス。

    リポジトリに 40MB のバイナリを置かないための仕組み。
    取得に失敗しても例外は投げない（イラスト向けの拡大だけが使えなくなる）。
    """
    found = _find_waifu2x()
    if found:
        return found

    plat = {"win32": "windows", "linux": "ubuntu", "darwin": "macos"}.get(sys.platform)
    if not plat:
        return ""
    url = WAIFU2X_RELEASE.format(plat=plat)
    try:
        WAIFU2X_DIR.mkdir(parents=True, exist_ok=True)
        tmp = WAIFU2X_DIR / "_w2x.zip"
        print(f"[Upscale] waifu2x を取得中: {url}")
        urllib.request.urlretrieve(url, tmp)
        with zipfile.ZipFile(tmp) as z:
            z.extractall(WAIFU2X_DIR)
        tmp.unlink(missing_ok=True)
        exe = _find_waifu2x()
        if exe:
            if not sys.platform.startswith("win"):
                os.chmod(exe, 0o755)
            print(f"[Upscale] waifu2x を用意しました: {exe}")
        return exe
    except Exception as e:  # noqa: BLE001 — 取得失敗で Bot を止めない
        print(f"[Upscale] waifu2x の取得に失敗: {type(e).__name__}: {e}")
        return ""


_WAIFU2X_EXE = _find_waifu2x()
_HAS_WAIFU2X = bool(_WAIFU2X_EXE)

if not _HAS_WAIFU2X and _HAS_WAIFU2X_PY:
    _HAS_WAIFU2X = True  # Pythonパッケージが使える場合


def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")


# ── モデルダウンロード ─────────────────────────────────────────────
def _ensure_models() -> dict[int, Path]:
    MODEL_DIR.mkdir(exist_ok=True)
    paths = {}
    for scale, url in FSRCNN_URLS.items():
        p = MODEL_DIR / f"FSRCNN_x{scale}.pb"
        if not p.exists():
            print(f"[Upscale] モデルをダウンロード中: {p.name}")
            try:
                urllib.request.urlretrieve(url, p)
                print(f"[Upscale] ダウンロード完了: {p.name}")
            except Exception as e:
                print(f"[Upscale] ダウンロード失敗: {e}")
                continue
        paths[scale] = p
    return paths


# ── 画像処理（同期・to_thread で呼ぶ）────────────────────────────
def _upscale_fsrcnn(img_bytes: bytes, scale: int, model_path: str) -> bytes:
    """OpenCV FSRCNN で高画質化して PNG/JPEG bytes を返す"""
    img_pil = Image.open(io.BytesIO(img_bytes)).convert("RGB")

    # 入力サイズ制限
    w, h = img_pil.size
    if max(w, h) > MAX_INPUT:
        ratio   = MAX_INPUT / max(w, h)
        img_pil = img_pil.resize((int(w * ratio), int(h * ratio)), Image.LANCZOS)

    # PIL → OpenCV（BGR）
    img_bgr = cv2.cvtColor(np.array(img_pil), cv2.COLOR_RGB2BGR)

    # SR処理
    sr = dnn_superres.DnnSuperResImpl_create()
    sr.readModel(model_path)
    sr.setModel("fsrcnn", scale)
    out_bgr = sr.upsample(img_bgr)

    # OpenCV → PIL（RGB）
    out_pil = Image.fromarray(cv2.cvtColor(out_bgr, cv2.COLOR_BGR2RGB))
    return _to_bytes(out_pil)


def _upscale_waifu2x(img_bytes: bytes, scale: int) -> bytes:
    """
    Waifu2x で高画質化して bytes を返す。
    Pythonパッケージ版 → バイナリ(.exe)版 の順で自動選択。
    """
    import tempfile, subprocess, os

    img_pil = Image.open(io.BytesIO(img_bytes))
    w, h    = img_pil.size
    if max(w, h) > MAX_INPUT:
        ratio   = MAX_INPUT / max(w, h)
        img_pil = img_pil.resize((int(w * ratio), int(h * ratio)), Image.LANCZOS)

    # ── Pythonパッケージ版（インストールできた場合）────────────────
    if _HAS_WAIFU2X_PY:
        has_alpha = img_pil.mode == "RGBA"
        img_rgb   = img_pil.convert("RGB")
        w2x       = _Waifu2xLib(gpuid=0, noise=1, scale=scale)
        out_rgb   = w2x.process_pil(img_rgb)
        if has_alpha:
            out_w, out_h = out_rgb.size
            img_a_up     = img_pil.split()[-1].resize((out_w, out_h), Image.LANCZOS)
            out_rgba     = out_rgb.convert("RGBA")
            out_rgba.putalpha(img_a_up)
            return _to_bytes(out_rgba)
        return _to_bytes(out_rgb)

    # ── バイナリ版（.exe を subprocess で呼び出す）─────────────────
    with tempfile.TemporaryDirectory() as tmp:
        in_path  = os.path.join(tmp, "input.png")
        out_path = os.path.join(tmp, "output.png")
        img_pil.save(in_path, format="PNG")

        cmd = [
            _WAIFU2X_EXE,
            "-i", in_path,
            "-o", out_path,
            "-n", "1",          # ノイズ除去レベル（0〜3）
            "-s", str(scale),   # 倍率
            "-f", "png",
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            raise RuntimeError(f"waifu2x 失敗: {result.stderr[:200]}")
        if not os.path.exists(out_path):
            raise RuntimeError("waifu2x 出力ファイルが生成されませんでした。")

        with open(out_path, "rb") as f:
            return _to_bytes(Image.open(f))


def _to_bytes(img: "Image.Image") -> bytes:
    """PIL Image を 9MB 以下の bytes に変換（PNG優先 → JPEG圧縮）"""
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    if buf.tell() <= MAX_OUT_MB:
        buf.seek(0)
        return buf.getvalue()

    # PNG が 9MB 超 → JPEG に変換して圧縮
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    for quality in [95, 85, 75, 60]:
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        if buf.tell() <= MAX_OUT_MB:
            buf.seek(0)
            return buf.getvalue()

    buf.seek(0)
    return buf.getvalue()  # 最悪品質でも返す


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class Upscale(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot        = bot
        self._models: dict[int, str] = {}

        if not _HAS_CV2:
            print("[Upscale] ⚠️  opencv-contrib-python が未インストールです。")
            print("[Upscale]     pip install opencv-contrib-python")
            return
        if not _HAS_PIL:
            print("[Upscale] ⚠️  Pillow が未インストールです。")
            return

        # モデル確認・ダウンロード（無ければ起動時にここで取得する）
        global _WAIFU2X_EXE, _HAS_WAIFU2X
        if not _HAS_WAIFU2X and not _HAS_WAIFU2X_PY:
            _WAIFU2X_EXE = ensure_waifu2x()
            _HAS_WAIFU2X = bool(_WAIFU2X_EXE)
        paths = _ensure_models()
        self._models = {k: str(v) for k, v in paths.items()}
        print(f"[Upscale] FSRCNN モデル: {list(self._models.keys())} 倍")
        if _HAS_WAIFU2X:
            if _HAS_WAIFU2X_PY:
                print("[Upscale] Waifu2x: Pythonパッケージ版 利用可能")
            else:
                print(f"[Upscale] Waifu2x: バイナリ版 利用可能 ({_WAIFU2X_EXE})")
        else:
            print("[Upscale] Waifu2x: 未設定（バイナリを update/waifu2x/ に配置してください）")

    # ── 共通: 添付画像チェック ───────────────────────────────────
    async def _get_image(self, ctx: commands.Context) -> tuple[bytes, bool] | None:
        att = ctx.message.attachments
        if not att:
            await ctx.send(embed=create_embed("❌ 画像がありません",
                "メッセージに画像を添付してください。", discord.Color.red()))
            return None
        a = att[0]
        if not any(a.filename.lower().endswith(ext)
                   for ext in [".png",".jpg",".jpeg",".webp",".gif"]):
            await ctx.send(embed=create_embed("❌ 対応外の形式",
                "PNG / JPEG / WebP / GIF を添付してください。", discord.Color.red()))
            return None
        w, h = a.width or 0, a.height or 0
        is_highres = max(w, h) > RECOMMEND_MAX
        if max(w, h) > MAX_INPUT:
            msg = (
                f"添付画像: {w}x{h}px - 大きすぎます（上限 {MAX_INPUT}px）.\n"
                f"{RECOMMEND_MAX}px 以下の画像に使用してください。\n"
                "例: SNSアイコン、古い写真、サムネイルなど"
            )
            await ctx.send(embed=create_embed("⚠️ 入力サイズ超過", msg, discord.Color.orange()))
            return None
        return (await a.read(), is_highres)


    def _is_ready(self, ctx: commands.Context) -> bool:
        if not _HAS_CV2 or not _HAS_PIL:
            return False
        return True

    # ── !ups ──────────────────────────────────────────────────────
    @commands.group(name="ups", invoke_without_command=True)
    async def ups(self, ctx: commands.Context, scale: int = 2) -> None:
        """
        OpenCV FSRCNN で画像を高画質化する（写真・一般画像向け）。
        scale: 2（デフォルト）または 4
        """
        if not self._is_ready(ctx):
            await ctx.send(embed=create_embed("❌ ライブラリ未インストール",
                "```\npip install opencv-contrib-python\n```",
                discord.Color.red()))
            return

        if scale not in (2, 4):
            await ctx.send(embed=create_embed("❌ 倍率エラー",
                "`2` または `4` を指定してください。", discord.Color.red()))
            return

        if scale not in self._models:
            await ctx.send(embed=create_embed("❌ モデルなし",
                f"FSRCNN x{scale} のモデルファイルが見つかりません。\n"
                f"`sr_models/FSRCNN_x{scale}.pb` を確認してください。",
                discord.Color.red()))
            return

        result = await self._get_image(ctx)
        if result is None:
            return
        img_bytes, is_highres = result

        att = ctx.message.attachments[0]
        w, h = att.width or 0, att.height or 0
        warn = ""
        if is_highres:
            warn = f"\n⚠️ {w}×{h}px は比較的大きめです。効果が薄い可能性があります。"

        prog = await ctx.send(embed=discord.Embed(
            description=(
                f"⏳ FSRCNN x{scale} で処理中…\n"
                f"入力: {att.filename} ({w}×{h}px)\n"
                f"出力予定: {w*scale}×{h*scale}px{warn}"
            ),
            color=discord.Color.blurple(),
        ))

        try:
            async with _UPSCALE_SEM:
                out_bytes = await asyncio.wait_for(
                    asyncio.to_thread(
                        _upscale_fsrcnn, img_bytes, scale, self._models[scale]
                    ),
                    timeout=_UPSCALE_TIMEOUT,
                )
        except asyncio.TimeoutError:
            await prog.edit(embed=create_embed(
                "⏱️ 時間切れ",
                f"処理が {int(_UPSCALE_TIMEOUT)} 秒を超えたため中止しました。\n"
                "もっと小さい画像でお試しください。",
                discord.Color.orange()))
            return
        except Exception as e:
            await prog.edit(embed=create_embed(
                "❌ 処理エラー", f"```{type(e).__name__}: {e}```"[:1000],
                discord.Color.red()))
            return

        await self._send_result(ctx, prog, out_bytes, att.filename,
                                f"FSRCNN x{scale}", "OpenCV DNN SR")

    # ── !ups ani ──────────────────────────────────────────────────
    @ups.command(name="ani", aliases=["anime", "waifu"])
    async def ups_ani(self, ctx: commands.Context, scale: int = 2) -> None:
        """
        Waifu2x でアニメ・イラスト向け高画質化を行う。
        scale: 2（デフォルト）または 4
        """
        if not _HAS_WAIFU2X:
            await ctx.send(embed=discord.Embed(
                title="❌ Waifu2x が見つかりません",
                description=(
                    "以下のいずれかの方法でセットアップしてください。\n\n"
                    "**推奨：バイナリ版（コンパイル不要）**\n"
                    "1. https://github.com/nihui/waifu2x-ncnn-vulkan/releases から"
                    " 最新の `windows.zip` をダウンロード\n"
                    "2. 解凍して `update/waifu2x/` フォルダに配置\n"
                    "3. `update/waifu2x/waifu2x-ncnn-vulkan.exe` があればOK\n\n"
                    "**pip版（Python 3.12以下のみ動作）**\n"
                    "```\npip install waifu2x-ncnn-vulkan-python\n```\n"
                    "※ Python 3.14では現在ビルドエラーが発生します"
                ),
                color=discord.Color.orange(),
            ))
            return

        if scale not in (2, 4):
            await ctx.send(embed=create_embed("❌ 倍率エラー",
                "`2` または `4` を指定してください。", discord.Color.red()))
            return

        result = await self._get_image(ctx)
        if result is None:
            return
        img_bytes, is_highres = result

        att = ctx.message.attachments[0]
        w, h = att.width or 0, att.height or 0

        prog = await ctx.send(embed=discord.Embed(
            description=(
                f"⏳ Waifu2x x{scale} で処理中…\n"
                f"入力: {att.filename} ({w}×{h}px)\n"
                "アニメ・イラスト特化モデル使用"
            ),
            color=discord.Color.blurple(),
        ))

        try:
            async with _UPSCALE_SEM:
                out_bytes = await asyncio.wait_for(
                    asyncio.to_thread(_upscale_waifu2x, img_bytes, scale),
                    timeout=_UPSCALE_TIMEOUT,
                )
        except asyncio.TimeoutError:
            await prog.edit(embed=create_embed(
                "⏱️ 時間切れ",
                f"処理が {int(_UPSCALE_TIMEOUT)} 秒を超えたため中止しました。\n"
                "もっと小さい画像でお試しください。",
                discord.Color.orange()))
            return
        except Exception as e:
            await prog.edit(embed=create_embed(
                "❌ 処理エラー", f"```{type(e).__name__}: {e}```"[:1000],
                discord.Color.red()))
            return

        await self._send_result(ctx, prog, out_bytes, att.filename,
                                f"Waifu2x x{scale}", "Waifu2x アニメモデル")

    # ── 結果送信 ──────────────────────────────────────────────────
    async def _send_result(
        self,
        ctx:       commands.Context,
        prog:      discord.Message,
        out_bytes: bytes,
        orig_name: str,
        label:     str,
        method:    str,
    ) -> None:
        size_kb = len(out_bytes) / 1024
        ext     = "jpg" if out_bytes[:3] == b"\xff\xd8\xff" else "png"
        stem    = os.path.splitext(orig_name)[0]
        out_name = f"{stem}_upscaled.{ext}"

        # 出力画像の解像度を取得
        out_pil = Image.open(io.BytesIO(out_bytes))
        out_w, out_h = out_pil.size

        embed = discord.Embed(
            title=f"✅ 高画質化完了 — {label}",
            color=discord.Color.green(),
        )
        embed.add_field(name="手法",     value=method,                 inline=True)
        embed.add_field(name="出力解像度",value=f"{out_w}×{out_h}px",  inline=True)
        embed.add_field(name="ファイルサイズ", value=f"{size_kb:.0f} KB", inline=True)
        if ext == "jpg":
            embed.add_field(
                name="⚠️ JPEG変換",
                value="PNG が 9MB を超えたため JPEG に自動変換しました。",
                inline=False,
            )
        embed.set_footer(text=f"{_now()} JST  |  Akril 高画質化")

        file = discord.File(io.BytesIO(out_bytes), filename=out_name)
        await prog.edit(embed=embed, attachments=[])
        await ctx.send(file=file)

    @ups.error
    async def ups_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.BadArgument):
            await ctx.send(embed=create_embed("❌ 引数エラー",
                "`!ups [2|4]` または `!ups ani [2|4]`\n画像を添付して送信してください。",
                discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Upscale(bot))
    print("[Upscale] 画像高画質化機能を読み込みました")