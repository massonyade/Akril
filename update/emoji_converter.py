"""
Akril — 絵文字・スタンプ画像変換 v2
アニメーション絵文字を GIF で、静止絵文字を PNG で送信。

対応:
  <:name:id>   → 静止カスタム絵文字 (PNG)
  <a:name:id>  → アニメーションカスタム絵文字 (GIF) ★
  😀           → Unicode絵文字 (PNG / Twemoji)
  数字のみ     → 絵文字IDで直接指定 (GIF優先→PNG)
  :name:       → サーバー内名前検索 (アニメはGIF、静止はPNG)
  返信         → スタンプを変換
"""
from __future__ import annotations

import io
import re
import unicodedata
from typing import Any

import aiohttp
import discord
from discord.ext import commands

from utils import create_embed

CUSTOM_EMOJI_RE  = re.compile(r"<(a?):(\w+):(\d+)>")
EMOJI_NAME_RE    = re.compile(r":(\w+):")

TWEMOJI_PNG = "https://cdn.jsdelivr.net/gh/twitter/twemoji@latest/assets/72x72/{}.png"

# GIF と PNG で URL を分けて quality=lossless を GIF には使わない
# （quality=lossless を GIF URL に付けると PNG に変換されてしまう）
_EMOJI_GIF  = "https://cdn.discordapp.com/emojis/{id}.gif?size=512"
_EMOJI_PNG  = "https://cdn.discordapp.com/emojis/{id}.png?size=512&quality=lossless"
_STICKER    = "https://cdn.discordapp.com/stickers/{id}.{ext}?size=512"


# ── ユーティリティ ────────────────────────────────────────────────
def _emoji_url(emoji_id: str | int, animated: bool) -> str:
    if animated:
        return _EMOJI_GIF.format(id=emoji_id)
    return _EMOJI_PNG.format(id=emoji_id)


def _parse_custom_emoji(text: str) -> dict[str, Any] | None:
    m = CUSTOM_EMOJI_RE.search(text)
    if not m:
        return None
    animated = bool(m.group(1))   # "a" があればアニメーション
    eid      = m.group(3)
    return {
        "kind":     "animated" if animated else "static",
        "name":     m.group(2),
        "id":       eid,
        "animated": animated,
        "url":      _emoji_url(eid, animated),
    }


def _find_emoji_by_name(guild: discord.Guild, name: str) -> discord.Emoji | None:
    nl = name.lower()
    for em in guild.emojis:
        if em.name.lower() == nl:
            return em
    return None


def _unicode_to_twemoji(emoji_str: str) -> tuple[str, str] | None:
    codepoints = [f"{ord(c):x}" for c in emoji_str if c != "\ufe0f"]
    if not codepoints:
        return None
    cp_str = "-".join(codepoints)
    return cp_str, TWEMOJI_PNG.format(cp_str)


async def _download(url: str) -> bytes | None:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status == 200:
                    return await r.read()
    except Exception:
        pass
    return None


def _is_animated_gif(data: bytes) -> bool:
    """GIF データが複数フレーム（アニメーション）かどうか確認する"""
    # GIF ヘッダーチェック
    if not data[:6] in (b"GIF87a", b"GIF89a"):
        return False
    # 0x21 0xF9 (Graphic Control Extension) が複数あればアニメーション
    return data.count(b"\x21\xF9") > 1


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class EmojiConverter(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    # ── !emoji ────────────────────────────────────────────────────
    @commands.command(name="emoji")
    async def emoji_cmd(self, ctx: commands.Context, *, text: str) -> None:
        """
        絵文字を画像に変換して送信（アニメーション絵文字はGIF対応）。
        使い方:
          !emoji 😀              ← Unicode絵文字 (PNG)
          !emoji <:name:id>      ← 静止カスタム絵文字 (PNG)
          !emoji <a:name:id>     ← アニメーション絵文字 (GIF) ★
          !emoji :name:          ← サーバー内検索 (アニメはGIF)
          !emoji 1234567890      ← IDで直接指定 (GIF優先)
        """
        text = text.strip()

        # ① <:name:id> / <a:name:id>
        parsed = _parse_custom_emoji(text)
        if parsed:
            await self._send_emoji(ctx, parsed)
            return

        # ② 数字のみ → ID直接指定
        if text.isdigit():
            await self._send_by_id(ctx, int(text))
            return

        # ③ :name: → サーバー内検索
        m = EMOJI_NAME_RE.fullmatch(text)
        if m:
            em = _find_emoji_by_name(ctx.guild, m.group(1))
            if em:
                parsed = {
                    "kind":     "animated" if em.animated else "static",
                    "name":     em.name,
                    "id":       str(em.id),
                    "animated": em.animated,
                    "url":      _emoji_url(em.id, em.animated),
                }
                await self._send_emoji(ctx, parsed)
            else:
                await ctx.send(embed=self._e(
                    "❌ 絵文字が見つかりません",
                    f"このサーバーに `:{m.group(1)}:` という絵文字はありません。\n"
                    "カスタム絵文字は `<:name:id>` / `<a:name:id>` 形式でも指定できます。",
                    discord.Color.red(),
                ))
            return

        # ④ Unicode絵文字
        result = _unicode_to_twemoji(text)
        if result:
            await self._send_unicode(ctx, text, *result)
            return

        await ctx.send(embed=self._e(
            "❌ 認識できません",
            "有効な絵文字・カスタム絵文字・IDを指定してください。\n\n"
            "**使い方:**\n"
            "`!emoji 😀` — Unicode絵文字\n"
            "`!emoji <:name:id>` — 静止カスタム絵文字\n"
            "`!emoji <a:name:id>` — アニメーション絵文字 (GIF)\n"
            "`!emoji :name:` — サーバー内の絵文字を名前検索\n"
            "`!emoji 1234567890` — 絵文字IDで直接指定\n"
            "`!sticker` — スタンプ（メッセージへの返信）",
            discord.Color.red(),
        ))

    # ── 共通送信処理 ───────────────────────────────────────────────
    async def _send_emoji(self, ctx: commands.Context, p: dict[str, Any]) -> None:
        prog = await ctx.send(embed=self._e(
            "⏳ 変換中...",
            f"`:{ p['name'] }:` を変換しています。",
            discord.Color.blurple(),
        ))

        data = await _download(p["url"])
        if not data:
            await prog.edit(embed=self._e(
                "❌ ダウンロード失敗",
                "絵文字の画像を取得できませんでした。",
                discord.Color.red(),
            ))
            return

        # 実際にアニメーションGIFかどうか確認
        is_anim = p.get("animated") and _is_animated_gif(data)
        ext     = "gif" if is_anim else "png"

        if p.get("animated") and not is_anim:
            # 宣言上アニメーションだが実態は静止 → PNG に切り替え
            ext  = "png"
            data2 = await _download(_emoji_url(p["id"], False))
            if data2:
                data = data2

        filename = f"{p['name']}_{p['id']}.{ext}"
        kind_jp  = f"{'🎞️ アニメーション絵文字 (GIF)' if is_anim else '🖼️ 静止絵文字 (PNG)'}"

        embed = discord.Embed(
            title=f":{p['name']}:",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="種類",   value=kind_jp,        inline=True)
        embed.add_field(name="ID",     value=f"`{p['id']}`", inline=True)
        embed.add_field(name="形式",   value=ext.upper(),    inline=True)
        embed.set_image(url=f"attachment://{filename}")
        embed.set_footer(text="Akril 絵文字変換 v2")

        file = discord.File(io.BytesIO(data), filename=filename)
        await prog.delete()
        await ctx.send(embed=embed, file=file)

    # ── ID直接指定（GIF優先で試みる）───────────────────────────────
    async def _send_by_id(self, ctx: commands.Context, emoji_id: int) -> None:
        prog = await ctx.send(embed=self._e(
            "⏳ 変換中...",
            f"ID `{emoji_id}` を変換しています（GIF優先で確認中）。",
            discord.Color.blurple(),
        ))

        # GIF を先に試みる（アニメーション絵文字の場合に対応）
        for try_animated, ext in [(True, "gif"), (False, "png")]:
            url  = _emoji_url(emoji_id, try_animated)
            data = await _download(url)
            if not data:
                continue

            # GIF ダウンロード成功 → アニメーションか確認
            if try_animated:
                is_anim = _is_animated_gif(data)
                if not is_anim:
                    # GIF は取得できたが静止 → PNG に切り替えて続行
                    continue
            else:
                is_anim = False

            filename = f"emoji_{emoji_id}.{ext}"
            kind_jp  = "🎞️ アニメーション絵文字 (GIF)" if is_anim else "🖼️ 静止絵文字 (PNG)"

            embed = discord.Embed(
                title=f"絵文字 ID: `{emoji_id}`",
                color=discord.Color.blurple(),
            )
            embed.add_field(name="種類", value=kind_jp,          inline=True)
            embed.add_field(name="ID",   value=f"`{emoji_id}`",  inline=True)
            embed.add_field(name="形式", value=ext.upper(),      inline=True)
            embed.add_field(
                name="💡 Nitro絵文字",
                value="他サーバーの絵文字もIDがわかれば変換できます。\n"
                      "絵文字を右クリック → 「IDをコピー」で取得できます。",
                inline=False,
            )
            embed.set_image(url=f"attachment://{filename}")
            embed.set_footer(text="Akril 絵文字変換 v2")

            file = discord.File(io.BytesIO(data), filename=filename)
            await prog.delete()
            await ctx.send(embed=embed, file=file)
            return

        # どちらも失敗
        await prog.edit(embed=self._e(
            "❌ 絵文字が見つかりません",
            f"ID `{emoji_id}` の絵文字が見つかりませんでした（GIF/PNG 両方を試みましたが404）。\n"
            "IDが正しいか確認してください。",
            discord.Color.red(),
        ))

    # ── Unicode絵文字 (PNG / Twemoji) ─────────────────────────────
    async def _send_unicode(
        self, ctx: commands.Context, emoji_str: str, cp_str: str, url: str
    ) -> None:
        prog = await ctx.send(embed=self._e(
            "⏳ 変換中...",
            f"`{emoji_str}` を変換しています。",
            discord.Color.blurple(),
        ))

        data = await _download(url)
        if not data:
            # 別コードポイント形式を試みる
            alt = "-".join(f"{ord(c):x}" for c in emoji_str if ord(c) > 0xFF)
            if alt and alt != cp_str:
                data = await _download(TWEMOJI_PNG.format(alt))

        if not data:
            await prog.edit(embed=self._e(
                "❌ 変換失敗",
                f"`{emoji_str}` の画像を取得できませんでした。\n"
                "Twemoji未対応の絵文字の可能性があります。\n"
                "※ Unicode絵文字は GIF 非対応（Twemoji は PNG のみ提供）",
                discord.Color.red(),
            ))
            return

        try:
            name = unicodedata.name(emoji_str[0], "Unknown Emoji").title()
        except (TypeError, ValueError):
            name = "Unicode Emoji"

        filename = f"emoji_{cp_str}.png"
        embed    = discord.Embed(title=f"{emoji_str}  {name}", color=discord.Color.blurple())
        embed.add_field(name="種類",         value="🖼️ Unicode絵文字 (PNG)", inline=True)
        embed.add_field(name="コードポイント", value=f"`U+{cp_str.upper()}`", inline=True)
        embed.add_field(name="提供元",        value="Twemoji 72px",          inline=True)
        embed.set_image(url=f"attachment://{filename}")
        embed.set_footer(text="Powered by Twemoji  |  Akril 絵文字変換 v2")
        file = discord.File(io.BytesIO(data), filename=filename)
        await prog.delete()
        await ctx.send(embed=embed, file=file)

    # ── !sticker ──────────────────────────────────────────────────
    @commands.command(name="sticker")
    async def sticker_cmd(self, ctx: commands.Context, *, name: str | None = None) -> None:
        """
        スタンプを画像として送信。
        使い方:
          （スタンプ付きメッセージに返信して）!sticker
          !sticker <スタンプ名>
          !sticker <ID>
        """
        # 返信元のスタンプを取得
        if ctx.message.reference and not name:
            ref_msg = ctx.message.reference.resolved
            if isinstance(ref_msg, discord.Message) and ref_msg.stickers:
                st = ref_msg.stickers[0]
                await self._send_sticker(ctx, st.id, st.name, st.format)
                return
            await ctx.send(embed=self._e("❌ スタンプなし", "返信先にスタンプがありません。", discord.Color.red()))
            return

        if name and name.isdigit():
            await self._send_sticker(ctx, int(name), f"sticker_{name}", None)
            return

        if name:
            nl      = name.lower()
            matched = next((s for s in ctx.guild.stickers if s.name.lower() == nl), None)
            if not matched:
                matched = next((s for s in ctx.guild.stickers if nl in s.name.lower()), None)
            if matched:
                await self._send_sticker(ctx, matched.id, matched.name, matched.format)
                return
            await ctx.send(embed=self._e("❌ スタンプなし", f"`{name}` に一致するスタンプはありません。", discord.Color.red()))
            return

        await ctx.send(embed=discord.Embed(
            title="🎭 スタンプ変換 — 使い方",
            description=(
                "**スタンプ付きメッセージに返信して:**\n> `!sticker`\n\n"
                "**名前で検索:**\n> `!sticker スタンプ名`\n\n"
                "**IDで直接指定:**\n> `!sticker 1234567890`"
            ),
            color=discord.Color.blurple(),
        ))

    async def _send_sticker(
        self, ctx, sticker_id: int, sticker_name: str,
        fmt: discord.StickerFormatType | None,
    ) -> None:
        prog = await ctx.send(embed=self._e("⏳ 変換中...", f"`{sticker_name}` を変換しています。", discord.Color.blurple()))

        if fmt == discord.StickerFormatType.lottie:
            await prog.edit(embed=self._e("❌ 変換不可（Lottie形式）", "Lottieアニメーションは画像変換できません。", discord.Color.red()))
            return

        if fmt == discord.StickerFormatType.gif:
            try_exts = [("gif", "GIF"), ("png", "PNG")]
        elif fmt == discord.StickerFormatType.apng:
            try_exts = [("png", "APNG")]
        else:
            try_exts = [("gif", "GIF"), ("png", "PNG")]

        data = None; used_ext = "png"; used_fmt = "PNG"
        for ext, fmt_label in try_exts:
            url  = _STICKER.format(id=sticker_id, ext=ext)
            data = await _download(url)
            if data:
                used_ext = ext; used_fmt = fmt_label; break

        if not data:
            await prog.edit(embed=self._e("❌ 取得失敗", f"スタンプ ID `{sticker_id}` の画像を取得できませんでした。", discord.Color.red()))
            return

        filename = f"sticker_{sticker_id}.{used_ext}"
        embed    = discord.Embed(title=f"🎭  {sticker_name}", color=discord.Color.teal())
        embed.add_field(name="種類", value="スタンプ",         inline=True)
        embed.add_field(name="ID",   value=f"`{sticker_id}`", inline=True)
        embed.add_field(name="形式", value=used_fmt,           inline=True)
        embed.set_image(url=f"attachment://{filename}")
        embed.set_footer(text="Akril スタンプ変換 v2")
        file = discord.File(io.BytesIO(data), filename=filename)
        await prog.delete()
        await ctx.send(embed=embed, file=file)

    # ── !emojilist / !stickerlist ──────────────────────────────────
    @commands.command(name="emojilist")
    async def emojilist_cmd(self, ctx: commands.Context) -> None:
        emojis = ctx.guild.emojis
        if not emojis:
            await ctx.send(embed=self._e("📭 絵文字なし", "カスタム絵文字はありません。", discord.Color.dark_gray())); return
        static   = [e for e in emojis if not e.animated]
        animated = [e for e in emojis if e.animated]
        embed = discord.Embed(
            title=f"🖼️ 絵文字一覧 — {ctx.guild.name}",
            description=(
                f"合計: **{len(emojis)}個**（静止: {len(static)}個 / 🎞️ アニメーション: {len(animated)}個）\n"
                "変換: `!emoji <絵文字>` または `!emoji :名前:`"
            ),
            color=discord.Color.blurple(),
        )
        if ctx.guild.icon: embed.set_thumbnail(url=ctx.guild.icon.url)
        if static:
            for chunk in [static[i:i+15] for i in range(0, min(len(static), 30), 15)]:
                embed.add_field(name="静止絵文字", value=" ".join(str(e) for e in chunk), inline=False)
        if animated:
            for chunk in [animated[i:i+15] for i in range(0, min(len(animated), 30), 15)]:
                embed.add_field(name="🎞️ アニメーション絵文字", value=" ".join(str(e) for e in chunk), inline=False)
        if len(emojis) > 30: embed.set_footer(text=f"30件まで表示（全{len(emojis)}件）")
        await ctx.send(embed=embed)

    @commands.command(name="stickerlist")
    async def stickerlist_cmd(self, ctx: commands.Context) -> None:
        stickers = ctx.guild.stickers
        if not stickers:
            await ctx.send(embed=self._e("📭 スタンプなし", "カスタムスタンプはありません。", discord.Color.dark_gray())); return
        embed = discord.Embed(
            title=f"🎭 スタンプ一覧 — {ctx.guild.name}",
            description=f"合計: **{len(stickers)}個**\n変換: `!sticker <名前>` または返信して `!sticker`",
            color=discord.Color.teal(),
        )
        for st in stickers[:25]:
            embed.add_field(name=st.name, value=f"ID: `{st.id}`\n形式: {st.format.name}", inline=True)
        if len(stickers) > 25: embed.set_footer(text=f"25件まで表示（全{len(stickers)}件）")
        await ctx.send(embed=embed)

    @emoji_cmd.error
    async def emoji_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(embed=self._e("❌ 引数不足", "`!emoji <絵文字>` の形式で指定してください。", discord.Color.red()))

    @sticker_cmd.error
    async def sticker_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(embed=self._e("❌ 引数不足", "スタンプ付きメッセージに返信して `!sticker` を使用してください。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EmojiConverter(bot))
    print("[EmojiConverter] 絵文字・スタンプ変換システム v2 を読み込みました（GIF対応）")