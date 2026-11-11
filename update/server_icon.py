"""
Akril — サーバーアイコン取得 (server_icon.py)

!si            — 現在のサーバーのアイコンを取得
!si <server_id> — 指定サーバーのアイコンを取得
               （botが参加中のサーバー、または公開サーバーに対応）
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

JST = timezone(timedelta(hours=9))


def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")


def _icon_urls(guild: discord.Guild | discord.PartialInviteGuild | None,
               icon: discord.Asset | None) -> dict[str, str]:
    """PNGとGIF（アニメーション時）のURLを返す"""
    if not icon:
        return {}
    base = str(icon.url)
    # サイズバリエーション
    sizes = [128, 256, 512, 1024, 2048, 4096]
    urls  = {}
    for s in sizes:
        urls[str(s)] = icon.with_size(s).url
    urls["gif"] = icon.with_format("gif").url if icon.is_animated() else None
    return urls


class ServerIcon(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # ── !si ──────────────────────────────────────────────────────
    @commands.command(name="si", aliases=["servericon", "sicon"])
    @commands.guild_only()
    async def server_icon(
        self, ctx: commands.Context, *, target: str | None = None
    ) -> None:
        """
        サーバーアイコンを取得する。
        引数なし        → 現在のサーバー
        <サーバーID>    → 参加中または公開サーバー
        <招待URL/コード> → 招待リンクから取得（未参加サーバーも対応）
        """
        # ── ① 引数なし → 現在のサーバー ───────────────────────────
        if target is None:
            await self._send_icon(ctx, ctx.guild)
            return

        async with ctx.typing():
            # ── ② 招待リンク・招待コードの判定 ─────────────────────
            invite_code = None
            t = target.strip()
            if "discord.gg/" in t:
                invite_code = t.split("discord.gg/")[-1].split("/")[0].split("?")[0]
            elif "discord.com/invite/" in t:
                invite_code = t.split("discord.com/invite/")[-1].split("/")[0].split("?")[0]
            elif t.startswith("https://") or t.startswith("http://"):
                pass  # 不明なURLはIDとして試みる
            elif not t.lstrip("-").isdigit():
                # 数字でもURLでもない → 招待コードとして扱う
                invite_code = t

            if invite_code:
                await self._from_invite(ctx, invite_code)
                return

            # ── ③ サーバーID として処理 ─────────────────────────────
            try:
                server_id = int(t)
            except ValueError:
                await ctx.send(embed=discord.Embed(
                    title="❌ 無効な入力",
                    description=(
                        "サーバーIDか招待リンクを指定してください。\n"
                        "`!si` — 現在のサーバー\n"
                        "`!si 123456789` — サーバーID指定\n"
                        "`!si discord.gg/xxx` — 招待リンク指定"
                    ),
                ))
                return

            # キャッシュを確認
            guild = self.bot.get_guild(server_id)
            if guild:
                await self._send_icon(ctx, guild, external=True)
                return

            # fetch を試みる
            try:
                guild = await self.bot.fetch_guild(server_id)
                await self._send_icon(ctx, guild, external=True)
            except discord.Forbidden:
                await ctx.send(embed=discord.Embed(
                    title="🔒 IDからのアクセス不可",
                    description=(
                        f"サーバー `{server_id}` はIDからアクセスできませんでした。\n\n"
                        "招待リンクを使うと未参加サーバーでも取得できます:\n"
                        "`!si discord.gg/招待コード`\n\n"
                        "招待リンクはそのサーバーのメンバーに教えてもらうか、公開のものを使用してください。"
                    ),
                ))
            except discord.NotFound:
                await ctx.send(embed=discord.Embed(
                    title="❌ サーバーが見つかりません",
                    description=f"ID `{server_id}` のサーバーは存在しないか、無効なIDです。",
                    color=discord.Color.red(),
                ))
            except discord.HTTPException as e:
                await ctx.send(embed=discord.Embed(
                    title="⚠️ 取得エラー",
                    description=f"Discord API エラー: `{e}`",
                    color=discord.Color.orange(),
                ))

    # ── 招待リンクからアイコン取得 ────────────────────────────────
    async def _from_invite(self, ctx: commands.Context, code: str) -> None:
        """招待コードからサーバー情報とアイコンを取得する"""
        try:
            invite = await self.bot.fetch_invite(
                code,
                with_counts=True,
                with_expiration=False,
            )
        except discord.NotFound:
            await ctx.send(embed=discord.Embed(
                title="❌ 招待リンクが無効",
                description=(
                    f"招待コード `{code}` は存在しないか、期限切れです。\n"
                    "有効な招待リンクを確認してください。"
                ),
            ))
            return
        except discord.HTTPException as e:
            await ctx.send(embed=discord.Embed(
                title="⚠️ 取得エラー",
                description=f"Discord API エラー: `{e}`",
                color=discord.Color.orange(),
            ))
            return

        guild = invite.guild
        if not guild:
            await ctx.send(embed=discord.Embed(
                title="❌ サーバー情報なし",
                description="招待リンクからサーバー情報を取得できませんでした。",
                color=discord.Color.red(),
            ))
            return

        icon = guild.icon
        if not icon:
            await ctx.send(embed=discord.Embed(
                title=f"🖼️ {guild.name}",
                description="このサーバーはアイコンが設定されていません。",
                color=discord.Color.dark_gray(),
            ))
            return

        animated = icon.is_animated()
        main_url  = str(icon.with_size(4096).url)

        embed = discord.Embed(
            title=f"🖼️ {guild.name}{'  🎞️' if animated else ''}",
            description=(
                "🌐 招待リンクから取得\n"
                + (f"👥 {invite.approximate_member_count:,}人 "
                   f"オンライン: {invite.approximate_presence_count:,}人\n"
                   if invite.approximate_member_count else "")
                + f"ID: `{guild.id}`"
            ),
        )
        embed.set_image(url=main_url)

        # サイズ別リンク
        png_links = "  ·  ".join(
            f"[{s}px]({icon.with_size(s).with_format('png').url})"
            for s in [128, 256, 512, 1024, 2048, 4096]
        )
        embed.add_field(name="📐 サイズ別 (PNG)", value=png_links, inline=False)

        if animated:
            gif_links = "  ·  ".join(
                f"[{s}px]({icon.with_size(s).with_format('gif').url})"
                for s in [128, 256, 512, 1024]
            )
            embed.add_field(name="🎞️ アニメーション (GIF)", value=gif_links, inline=False)

        embed.add_field(
            name="🔗 最高解像度",
            value=(
                f"[4096px PNG]({main_url})  ·  "
                f"[4096px WebP]({icon.with_size(4096).with_format('webp').url})"
            ),
            inline=False,
        )
        embed.set_footer(text=f"{'🎞️ アニメーション  |  ' if animated else ''}{_now()} JST  |  Akril")
        await ctx.send(embed=embed)

    # ── アイコン表示 ──────────────────────────────────────────────
    async def _send_icon(
        self,
        ctx:      commands.Context,
        guild:    discord.Guild,
        external: bool = False,
    ) -> None:
        icon = guild.icon

        if not icon:
            label = "外部サーバー" if external else "このサーバー"
            await ctx.send(embed=discord.Embed(
                title=f"🖼️ {guild.name}",
                description=f"{label} はアイコンが設定されていません。",
                color=discord.Color.dark_gray(),
            ))
            return

        animated = icon.is_animated()
        # 最高解像度（4096px）をメイン表示
        main_url = str(icon.with_size(4096).url)

        embed = discord.Embed(
            title=f"🖼️ {guild.name}{'  🎞️' if animated else ''}",
            color=discord.Color.blurple(),
        )

        # サーバー情報
        info_parts = []
        if hasattr(guild, "member_count") and guild.member_count:
            info_parts.append(f"👥 {guild.member_count:,}人")
        if hasattr(guild, "id"):
            info_parts.append(f"ID: `{guild.id}`")
        if external:
            info_parts.append("🌐 外部サーバー")
        if info_parts:
            embed.description = "  ·  ".join(info_parts)

        # メイン画像
        embed.set_image(url=main_url)

        # フォーマット別リンク
        fmt_lines = []
        for size in [128, 256, 512, 1024, 2048, 4096]:
            url_png = icon.with_size(size).with_format("png").url
            fmt_lines.append(f"[{size}px (PNG)]({url_png})")

        embed.add_field(
            name="📐 サイズ別リンク（PNG）",
            value="  ·  ".join(fmt_lines),
            inline=False,
        )

        # アニメーションアイコンの場合 GIF リンクも追加
        if animated:
            gif_lines = []
            for size in [128, 256, 512, 1024]:
                url_gif = icon.with_size(size).with_format("gif").url
                gif_lines.append(f"[{size}px (GIF)]({url_gif})")
            embed.add_field(
                name="🎞️ アニメーション (GIF)",
                value="  ·  ".join(gif_lines),
                inline=False,
            )

        # WebP
        webp_url = icon.with_size(4096).with_format("webp").url
        embed.add_field(
            name="🔗 最高解像度リンク",
            value=(
                f"[4096px PNG]({main_url})  ·  "
                f"[4096px WebP]({webp_url})"
                + (f"  ·  [1024px GIF]({icon.with_size(1024).with_format('gif').url})"
                   if animated else "")
            ),
            inline=False,
        )

        embed.set_footer(text=f"{'🎞️ アニメーションアイコン  |  ' if animated else ''}{_now()} JST  |  Akril")
        await ctx.send(embed=embed)

    @server_icon.error
    async def si_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.BadArgument):
            await ctx.send(embed=discord.Embed(
                title="❌ 引数エラー",
                description=(
                    "`!si` — 現在のサーバーのアイコン\n"
                    "`!si <サーバーID>` — IDで指定\n"
                    "`!si discord.gg/xxx` — 招待リンクで指定（未参加サーバーも対応）"
                ),
                color=discord.Color.red(),
            ))
        elif isinstance(error, commands.NoPrivateMessage):
            await ctx.send("このコマンドはサーバー内でのみ使用できます。")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerIcon(bot))
    print("[ServerIcon] サーバーアイコン機能を読み込みました")