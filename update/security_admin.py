"""
セキュリティ設定・管理コマンド（管理者専用）
"""
from __future__ import annotations

import asyncio

import discord
from discord.ext import commands

from update._lib import (
    get_guild_security_settings,
    get_main_module,
    load_security_config,
    set_guild_security_toggle,
)


TOGGLE_KEYS = (
    "invite_block",
    "everyone_ping_block",
    "scam_filter",
    "token_leak_block",
    "dangerous_files",
    "advanced_url",
    "dm_report_limit",
    "command_rate_limit",
    "dangerous_role_alert",
    "webhook_alert",
    "channel_nuke_alert",
    "honeypot_enabled",
)


class SecurityAdmin(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _embed(self, title: str, description: str, color=discord.Color.blue()):
        main = get_main_module()
        fn = getattr(main, "create_embed", None)
        if fn:
            return fn(title, description, color)
        return discord.Embed(title=title, description=description, color=color)

    @commands.group(name="sec", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def sec(self, ctx: commands.Context) -> None:
        """セキュリティ拡張のヘルプ: `!sec`"""
        embed = self._embed(
            "🛡️ Akril Security",
            "追加されたセキュリティレイヤーの管理コマンドです。\n\n"
            "**`!sec status`** — 現在の設定を表示\n"
            "**`!sec toggle <項目>`** — ON/OFF 切替\n"
            "**`!sec log #channel`** — 専用ログチャンネル\n"
            "**`!sec honeypot #channel`** — ハニーポット設置\n"
            "**`!sec trust @role`** — 全監視除外ロール追加\n"
            "**`!sec urlbypass @role`** — URLフィルター除外ロール追加/解除\n"
            "**`!sec lockdown`** — 緊急ロックダウン（送信禁止）\n"
            "**`!sec unlock`** — ロックダウン解除\n\n"
            f"切替可能項目: `{', '.join(TOGGLE_KEYS)}`",
            discord.Color.dark_teal(),
        )
        await ctx.send(embed=embed)

    @sec.command(name="status")
    @commands.has_permissions(administrator=True)
    async def sec_status(self, ctx: commands.Context) -> None:
        s = get_guild_security_settings(ctx.guild.id)
        lines = []
        for key in TOGGLE_KEYS:
            val = s.get(key, "—")
            if isinstance(val, bool):
                val = "🟢 ON" if val else "🔴 OFF"
            lines.append(f"**{key}:** {val}")

        log_id  = s.get("security_log_channel_id")
        hp_id   = s.get("honeypot_channel_id")
        bypass  = s.get("url_bypass_role_ids", [])
        bypass_str = ", ".join(f"<@&{r}>" for r in bypass) if bypass else "なし"
        extra = (
            f"\n**security_log:** {f'<#{log_id}>' if log_id else '未設定（gatekeeper等を利用）'}\n"
            f"**honeypot:** {f'<#{hp_id}>' if hp_id else '未設定'}\n"
            f"**URLバイパスロール:** {bypass_str}"
        )
        embed = self._embed(
            f"セキュリティ設定 — {ctx.guild.name}",
            "\n".join(lines) + extra,
        )
        await ctx.send(embed=embed)

    @sec.command(name="toggle")
    @commands.has_permissions(administrator=True)
    async def sec_toggle(self, ctx: commands.Context, key: str) -> None:
        cfg = load_security_config()
        defaults = cfg.get("defaults", {})
        if key not in defaults and key != "mention_limit":
            await ctx.send(
                embed=self._embed(
                    "エラー",
                    f"不明な項目です。\n利用可能: `{', '.join(TOGGLE_KEYS)}`",
                    discord.Color.red(),
                )
            )
            return

        current = get_guild_security_settings(ctx.guild.id).get(key)
        if isinstance(current, bool):
            new_val = not current
        else:
            new_val = not bool(current)

        set_guild_security_toggle(ctx.guild.id, key, new_val)
        state = "有効" if new_val else "無効"
        await ctx.send(
            embed=self._embed(
                "設定更新",
                f"`{key}` を **{state}** にしました。",
                discord.Color.green() if new_val else discord.Color.dark_gray(),
            )
        )

    @sec.command(name="log")
    @commands.has_permissions(administrator=True)
    async def sec_log(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        set_guild_security_toggle(ctx.guild.id, "security_log_channel_id", channel.id)
        await ctx.send(
            embed=self._embed(
                "設定完了",
                f"セキュリティログを {channel.mention} に送信します。",
                discord.Color.green(),
            )
        )

    @sec.command(name="honeypot")
    @commands.has_permissions(administrator=True)
    async def sec_honeypot(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        set_guild_security_toggle(ctx.guild.id, "honeypot_channel_id", channel.id)
        set_guild_security_toggle(ctx.guild.id, "honeypot_enabled", True)
        await ctx.send(
            embed=self._embed(
                "ハニーポット設定",
                f"{channel.mention} に投稿した非管理者は自動削除・タイムアウトの対象になります。\n"
                "一般ユーザーにはこのチャンネルを見せないでください。",
                discord.Color.orange(),
            )
        )

    @sec.command(name="trust")
    @commands.has_permissions(administrator=True)
    async def sec_trust(self, ctx: commands.Context, role: discord.Role) -> None:
        s = get_guild_security_settings(ctx.guild.id)
        trusted = list(s.get("immune_role_ids", []))
        if role.id not in trusted:
            trusted.append(role.id)
        set_guild_security_toggle(ctx.guild.id, "immune_role_ids", trusted)
        await ctx.send(
            embed=self._embed(
                "信頼ロール追加",
                f"{role.mention} をセキュリティ監視の除外対象にしました。",
                discord.Color.green(),
            )
        )

    @sec.command(name="urlbypass")
    @commands.has_permissions(administrator=True)
    async def sec_urlbypass(self, ctx: commands.Context, role: discord.Role) -> None:
        """URLフィルターをバイパスするロールを追加/解除します（トグル）"""
        s = get_guild_security_settings(ctx.guild.id)
        bypass = list(s.get("url_bypass_role_ids", []))
        if role.id in bypass:
            bypass.remove(role.id)
            action = "解除"
            color = discord.Color.dark_gray()
        else:
            bypass.append(role.id)
            action = "追加"
            color = discord.Color.green()
        set_guild_security_toggle(ctx.guild.id, "url_bypass_role_ids", bypass)
        msg = f"{role.mention} のURLフィルタースキップを **{action}** しました。\n現在の対象ロール数: **{len(bypass)}件**"
        await ctx.send(
            embed=self._embed("🔗 URLバイパスロール更新", msg, color)
        )

    @sec.command(name="lockdown")
    @commands.has_permissions(administrator=True)
    async def sec_lockdown(self, ctx: commands.Context) -> None:
        """@everyone の送信権を全テキストチャンネルで一時停止"""
        confirm = await ctx.send(
            embed=self._embed(
                "⚠️ ロックダウン確認",
                "10秒以内に ✅ を押すと、全テキストチャンネルで @everyone の送信を禁止します。",
                discord.Color.red(),
            )
        )
        await confirm.add_reaction("✅")

        def check(reaction, user):
            return (
                user.id == ctx.author.id
                and reaction.message.id == confirm.id
                and str(reaction.emoji) == "✅"
            )

        try:
            await self.bot.wait_for("reaction_add", timeout=10.0, check=check)
        except asyncio.TimeoutError:
            await confirm.edit(embed=self._embed("中止", "ロックダウンはキャンセルされました。", discord.Color.dark_gray()))
            return

        changed = 0
        for channel in ctx.guild.text_channels:
            overwrite = channel.overwrites_for(ctx.guild.default_role)
            if overwrite.send_messages is not False:
                overwrite.send_messages = False
                try:
                    await channel.set_permissions(
                        ctx.guild.default_role,
                        overwrite=overwrite,
                        reason=f"Security lockdown by {ctx.author}",
                    )
                    changed += 1
                except discord.Forbidden:
                    pass

        await ctx.send(
            embed=self._embed(
                "🔒 ロックダウン実行",
                f"{changed} 個のチャンネルで送信を禁止しました。`!sec unlock` で解除できます。",
                discord.Color.red(),
            )
        )

    @sec.command(name="unlock")
    @commands.has_permissions(administrator=True)
    async def sec_unlock(self, ctx: commands.Context) -> None:
        changed = 0
        for channel in ctx.guild.text_channels:
            overwrite = channel.overwrites_for(ctx.guild.default_role)
            if overwrite.send_messages is False:
                overwrite.send_messages = None
                try:
                    await channel.set_permissions(
                        ctx.guild.default_role,
                        overwrite=overwrite,
                        reason=f"Security unlock by {ctx.author}",
                    )
                    changed += 1
                except discord.Forbidden:
                    pass
        await ctx.send(
            embed=self._embed(
                "🔓 ロックダウン解除",
                f"{changed} 個のチャンネルで送信禁止を解除しました。",
                discord.Color.green(),
            )
        )

    @sec.error
    async def sec_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(
                embed=self._embed(
                    "権限エラー",
                    "このコマンドには **管理者** 権限が必要です。",
                    discord.Color.red(),
                )
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SecurityAdmin(bot))
    print("[Security] 管理コマンド (sec) を読み込みました")