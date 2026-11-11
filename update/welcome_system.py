"""
Akril — ウェルカムメッセージシステム
メンバー参加時に50種類のメッセージをランダム/順番に送信。
メッセージは update/welcome_messages.json で自由に追加・編集可能。

プレースホルダー一覧（メッセージ内で使用可能）:
  {user}         → @メンション
  {user_name}    → 表示名
  {server}       → サーバー名
  {member_count} → 現在のメンバー数
"""
from __future__ import annotations

import json
import os
import random
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from utils import create_embed, read_json_or_bak, write_json_atomic, is_owner_id

UPD_DIR  = os.path.dirname(os.path.abspath(__file__))
MSG_PATH = os.path.join(UPD_DIR, "welcome_messages.json")
CFG_PATH = os.path.join(UPD_DIR, "welcome_config.json")

JST = timezone(timedelta(hours=9))

# ── デフォルトメッセージ 50種 ─────────────────────────────────────
DEFAULT_MESSAGES: list[str] = [
    "🎉 {user} さん、ようこそ {server} へ！",
    "👋 {user} さんが参加しました！一緒に楽しみましょう！",
    "🌟 {user} さん、いらっしゃいませ！{server} の {member_count} 人目のメンバーです！",
    "🚀 {user} さんが {server} に着陸しました！",
    "🎊 {user} さん、ようこそ！楽しんでいってね！",
    "🌈 新しい仲間 {user} さんが来たよ！みんなで歓迎しよう！",
    "✨ {user} さんが {server} の扉を開けました！",
    "🎵 ♪ {user} さんがやってきた ♪ ようこそ！",
    "🏠 {user} さん、{server} へようこそ！ゆっくりしていってね！",
    "🎭 {user} さん、待ってたよ！ようこそ {server} へ！",
    "💫 {user} さんが降臨！{server} がまた賑やかになりました！",
    "🌸 {user} さんの参加を心から歓迎します！",
    "🎮 {user} さんがゲームに参戦！ようこそ {server} へ！",
    "🦋 {user} さんが羽を広げて {server} に飛び込んできました！",
    "🌙 {user} さん、{server} へようこそ。ゆっくりしていってね！",
    "⚡ {user} さんが電撃参加！歓迎します！",
    "🎯 {user} さんが {server} を目標に選んでくれました！ありがとう！",
    "🌊 {user} さんが大波とともにやってきました！ようこそ！",
    "🔥 {user} さんが炎のように登場！{server} を盛り上げてね！",
    "🌺 {user} さんをお迎えします！{server} の {member_count} 人目です！",
    "🎸 {user} さんがサプライズ登場！ようこそ {server} へ！",
    "🏆 {user} さん、{server} に参加おめでとうございます！",
    "🌍 どこかの世界から {user} さんがやってきました！ようこそ！",
    "🎀 {user} さんへ、心からの歓迎をお届けします！",
    "🚂 ようこそ！{user} さんが {server} 駅に到着しました！",
    "🌻 {user} さんが笑顔で登場！みんなよろしくね！",
    "🎪 {user} さん、{server} サーカスへようこそ！",
    "🦄 {user} さんが奇跡のように参加してくれました！",
    "🌅 {user} さんとともに新しい一日が始まります！ようこそ！",
    "🎆 {user} さんの参加を花火で祝おう！🎆",
    "🍀 {user} さんが幸運を持ってやってきました！ようこそ！",
    "🎠 {user} さんが {server} のメリーゴーランドに乗り込みました！",
    "🌠 {user} さんが流れ星のように現れた！ようこそ！",
    "🎨 {user} さんが {server} のキャンバスに加わりました！",
    "🦁 {user} さんが勇ましく参加！{server} へようこそ！",
    "🎬 新キャスト {user} さんが登場！ようこそ {server} へ！",
    "🏄 {user} さんが波に乗って {server} に到着！",
    "🎲 {user} さんがサイコロを振って {server} に参加！ようこそ！",
    "🌝 {user} さんが満月のように明るく参加！",
    "🚁 {user} さんがヘリコプターで降り立ちました！ようこそ！",
    "🎋 {user} さんの参加を竹のように力強く歓迎します！",
    "🌴 {user} さんが南国から {server} へやってきました！",
    "🎺 ファンファーレ！{user} さんの入場です！ようこそ！",
    "🦊 {user} さんがこっそり {server} に忍び込んできました！ようこそ！",
    "🌋 {user} さんが火山のように熱くデビュー！歓迎します！",
    "🎡 {user} さん、{server} という名の遊園地へようこそ！",
    "🦅 {user} さんが大空から舞い降りました！ようこそ！",
    "🎗 {user} さんの参加を記念してリボンを飾ります！",
    "🌏 {user} さんが地球の裏側からやってきたかもしれない！ようこそ {server} へ！",
    "🎇 {user} さんが {server} の新しい星になりました！ようこそ！",
]

# 使用するembed色リスト（メッセージごとにランダム）
COLORS = [
    discord.Color.blurple(), discord.Color.green(),  discord.Color.teal(),
    discord.Color.gold(),    discord.Color.purple(),  discord.Color.orange(),
    discord.Color.magenta(), discord.Color.blue(),
]

MSGS_PER_PAGE = 10


# ── データ読み書き ─────────────────────────────────────────────────
def _load_msgs() -> list[str]:
    if not os.path.exists(MSG_PATH):
        _save_msgs(DEFAULT_MESSAGES)
        return list(DEFAULT_MESSAGES)
    with open(MSG_PATH, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
            return data if isinstance(data, list) else list(DEFAULT_MESSAGES)
        except json.JSONDecodeError:
            return list(DEFAULT_MESSAGES)

def _save_msgs(msgs: list[str]) -> None:
    write_json_atomic(MSG_PATH, msgs, indent=2)

def _load_cfg() -> dict:
    return read_json_or_bak(CFG_PATH, {})

def _save_cfg(data: dict) -> None:
    write_json_atomic(CFG_PATH, data, indent=4)

def _guild_cfg(data: dict, guild_id: int) -> dict:
    gid = str(guild_id)
    data.setdefault(gid, {
        "enabled":          False,
        "channel_id":       None,
        "mode":             "random",    # "random" or "sequential"
        "seq_index":        0,
        "show_avatar":      True,
        "show_account_age": True,
    })
    return data[gid]

def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")


# ── メッセージ選択 ────────────────────────────────────────────────
def _pick_message(cfg: dict, msgs: list[str]) -> str:
    if not msgs:
        return "ようこそ！"
    if cfg.get("mode") == "sequential":
        idx       = cfg.get("seq_index", 0) % len(msgs)
        cfg["seq_index"] = (idx + 1) % len(msgs)
        return msgs[idx]
    return random.choice(msgs)

def _format_msg(template: str, member: discord.Member) -> str:
    return template.format(
        user=f"**{member.display_name}** ({member.mention})",
        user_name=member.display_name,
        server=member.guild.name,
        member_count=member.guild.member_count,
    )

def _account_age(created: datetime) -> str:
    days = (datetime.now(timezone.utc) - created).days
    if days < 1:
        return "本日作成"
    if days < 30:
        return f"{days}日前"
    if days < 365:
        return f"{days // 30}ヶ月前"
    return f"{days // 365}年前"


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class WelcomeSystem(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    # ── 入室検知 ──────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            return
        data = _load_cfg()
        cfg  = _guild_cfg(data, member.guild.id)
        if not cfg.get("enabled"):
            return
        ch_id = cfg.get("channel_id")
        if not ch_id:
            return
        channel = member.guild.get_channel(int(ch_id))
        if not isinstance(channel, discord.TextChannel):
            return

        msgs    = _load_msgs()
        tmpl    = _pick_message(cfg, msgs)
        msg_txt = _format_msg(tmpl, member)

        # sequential モードはインデックスを保存
        _save_cfg(data)

        embed = self._build_welcome_embed(member, msg_txt, cfg)
        try:
            await channel.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass

    def _build_welcome_embed(
        self, member: discord.Member, msg_txt: str, cfg: dict
    ) -> discord.Embed:
        color = random.choice(COLORS)
        embed = discord.Embed(description=msg_txt, color=color)

        if cfg.get("show_avatar", True):
            embed.set_thumbnail(url=member.display_avatar.url)

        embed.add_field(
            name="メンバー",
            value=f"**{member.display_name}** ({member.mention})\n`{member.id}`",
            inline=True,
        )
        embed.add_field(
            name="サーバー人数",
            value=f"**{member.guild.member_count}** 人",
            inline=True,
        )
        if cfg.get("show_account_age", True):
            embed.add_field(
                name="アカウント作成",
                value=f"{member.created_at.strftime('%Y/%m/%d')}\n（{_account_age(member.created_at)}）",
                inline=True,
            )
        embed.set_footer(
            text=f"{member.guild.name}  |  Akril ウェルカムシステム",
            icon_url=member.guild.icon.url if member.guild.icon else None,
        )
        return embed

    # ══════════════════════════════════════════════════════════════
    # コマンド群
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="welcome", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def welcome_cmd(self, ctx: commands.Context) -> None:
        data = _load_cfg()
        cfg  = _guild_cfg(data, ctx.guild.id)
        msgs = _load_msgs()
        await self._show_status(ctx, cfg, msgs)

    async def _show_status(self, ctx: commands.Context, cfg: dict, msgs: list[str]) -> None:
        enabled = cfg.get("enabled", False)
        ch_id   = cfg.get("channel_id")
        mode    = cfg.get("mode", "random")
        idx     = cfg.get("seq_index", 0)

        mode_jp = f"🔀 ランダム" if mode == "random" else f"🔢 順番（次: No.{idx+1}）"

        embed = discord.Embed(
            title="👋 ウェルカムメッセージ — 設定",
            color=discord.Color.green() if enabled else discord.Color.dark_gray(),
        )
        embed.add_field(name="状態",           value="🟢 有効" if enabled else "🔴 無効", inline=True)
        embed.add_field(name="送信チャンネル", value=f"<#{ch_id}>" if ch_id else "未設定", inline=True)
        embed.add_field(name="選択モード",     value=mode_jp,                             inline=True)
        embed.add_field(name="アバター表示",   value="✅" if cfg.get("show_avatar", True) else "❌", inline=True)
        embed.add_field(name="アカウント年齢", value="✅" if cfg.get("show_account_age", True) else "❌", inline=True)
        embed.add_field(name="メッセージ数",   value=f"{len(msgs)}種類",                  inline=True)
        embed.add_field(
            name="コマンド一覧",
            value=(
                "`!welcome on/off` — 有効/無効\n"
                "`!welcome channel #ch` — 送信チャンネル設定\n"
                "`!welcome mode random/sequential` — 選択モード\n"
                "`!welcome test [@user]` — テスト送信\n"
                "`!welcome list [ページ]` — メッセージ一覧\n"
                "`!welcome preview <番号>` — メッセージをプレビュー\n"
                "`!welcome add <メッセージ>` — メッセージを追加\n"
                "`!welcome remove <番号>` — メッセージを削除\n"
                "`!welcome avatar on/off` — アバター表示切替\n"
                "`!welcome age on/off` — アカウント年齢表示切替"
            ),
            inline=False,
        )
        embed.set_footer(text="メッセージはupdate/welcome_messages.jsonで直接編集もできます")
        await ctx.send(embed=embed)

    # ── on / off ──────────────────────────────────────────────────
    @welcome_cmd.command(name="on")
    @commands.has_permissions(administrator=True)
    async def welcome_on(self, ctx: commands.Context) -> None:
        data = _load_cfg(); cfg = _guild_cfg(data, ctx.guild.id)
        if cfg.get("enabled"):
            await ctx.send(embed=self._e("⚠️ 既に有効", "ウェルカムメッセージはすでに有効です。", discord.Color.orange())); return
        if not cfg.get("channel_id"):
            await ctx.send(embed=self._e("❌ チャンネル未設定", "先に `!welcome channel #ch` で送信先を設定してください。", discord.Color.red())); return
        cfg["enabled"] = True; _save_cfg(data)
        await ctx.send(embed=self._e("✅ ウェルカムメッセージ 有効化", f"メンバー参加時にウェルカムメッセージを送信します。\n送信先: <#{cfg['channel_id']}>", discord.Color.green()))

    @welcome_cmd.command(name="off")
    @commands.has_permissions(administrator=True)
    async def welcome_off(self, ctx: commands.Context) -> None:
        data = _load_cfg(); cfg = _guild_cfg(data, ctx.guild.id)
        if not cfg.get("enabled"):
            await ctx.send(embed=self._e("⚠️ 既に無効", "ウェルカムメッセージはすでに無効です。", discord.Color.orange())); return
        cfg["enabled"] = False; _save_cfg(data)
        await ctx.send(embed=self._e("🔴 ウェルカムメッセージ 無効化", "メンバー参加時の送信を停止しました。", discord.Color.dark_gray()))

    # ── channel ───────────────────────────────────────────────────
    @welcome_cmd.command(name="channel")
    @commands.has_permissions(administrator=True)
    async def welcome_channel(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        data = _load_cfg(); cfg = _guild_cfg(data, ctx.guild.id)
        cfg["channel_id"] = channel.id; _save_cfg(data)
        await ctx.send(embed=self._e("✅ チャンネル設定", f"ウェルカムメッセージの送信先を {channel.mention} に設定しました。", discord.Color.green()))

    # ── mode ──────────────────────────────────────────────────────
    @welcome_cmd.command(name="mode")
    @commands.has_permissions(administrator=True)
    async def welcome_mode(self, ctx: commands.Context, mode: str) -> None:
        if mode not in ("random", "sequential"):
            await ctx.send(embed=self._e("❌ 無効なモード", "`random`（ランダム）または `sequential`（順番）を指定してください。", discord.Color.red())); return
        data = _load_cfg(); cfg = _guild_cfg(data, ctx.guild.id)
        cfg["mode"] = mode; _save_cfg(data)
        jp = "🔀 ランダム" if mode == "random" else "🔢 順番（最初から）"
        await ctx.send(embed=self._e("✅ モード変更", f"選択モードを **{jp}** に変更しました。", discord.Color.green()))

    # ── test ──────────────────────────────────────────────────────
    @welcome_cmd.command(name="test")
    @commands.has_permissions(administrator=True)
    async def welcome_test(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        target = member or ctx.author
        data   = _load_cfg(); cfg = _guild_cfg(data, ctx.guild.id)
        msgs   = _load_msgs()

        tmpl    = _pick_message(cfg, msgs)
        msg_txt = _format_msg(tmpl, target)
        embed   = self._build_welcome_embed(target, msg_txt, cfg)

        await ctx.send(
            content="🧪 **テスト送信**（実際の送信先には送りません）",
            embed=embed,
        )

    # ── list ──────────────────────────────────────────────────────
    @welcome_cmd.command(name="list")
    @commands.has_permissions(administrator=True)
    async def welcome_list(self, ctx: commands.Context, page: int = 1) -> None:
        msgs       = _load_msgs()
        total_pages = max(1, -(-len(msgs) // MSGS_PER_PAGE))
        page        = max(1, min(page, total_pages))
        start       = (page - 1) * MSGS_PER_PAGE
        chunk       = msgs[start:start + MSGS_PER_PAGE]

        embed = discord.Embed(
            title=f"📋 ウェルカムメッセージ一覧 — {len(msgs)}種",
            color=discord.Color.blurple(),
        )
        lines = "\n".join(f"**{start+i+1}.** {m}" for i, m in enumerate(chunk))
        embed.description = lines or "メッセージがありません。"
        embed.set_footer(text=f"ページ {page}/{total_pages}  |  !welcome list {page+1} で次のページ")
        await ctx.send(embed=embed)

    # ── preview ───────────────────────────────────────────────────
    @welcome_cmd.command(name="preview")
    @commands.has_permissions(administrator=True)
    async def welcome_preview(self, ctx: commands.Context, number: int) -> None:
        msgs = _load_msgs()
        if not (1 <= number <= len(msgs)):
            await ctx.send(embed=self._e("❌ 範囲外", f"1〜{len(msgs)} の番号を指定してください。", discord.Color.red())); return
        tmpl    = msgs[number - 1]
        msg_txt = _format_msg(tmpl, ctx.author)
        data    = _load_cfg(); cfg = _guild_cfg(data, ctx.guild.id)
        embed   = self._build_welcome_embed(ctx.author, msg_txt, cfg)
        await ctx.send(content=f"🔍 **No.{number} のプレビュー**", embed=embed)

    # ── add ───────────────────────────────────────────────────────
    @welcome_cmd.command(name="add")
    @commands.has_permissions(administrator=True)
    async def welcome_add(self, ctx: commands.Context, *, message: str) -> None:
        if len(message) > 300:
            await ctx.send(embed=self._e("❌ テキストが長すぎます", "300文字以内で入力してください。", discord.Color.red())); return
        msgs = _load_msgs()
        msgs.append(message)
        _save_msgs(msgs)
        await ctx.send(embed=discord.Embed(
            title="✅ メッセージを追加しました",
            description=f"**No.{len(msgs)}** として追加しました:\n{message}",
            color=discord.Color.green(),
        ).add_field(
            name="使えるプレースホルダー",
            value="`{user}` `{user_name}` `{server}` `{member_count}`",
            inline=False,
        ))
# ── listall（Bot制作者のみ）──────────────────────────────────
    @welcome_cmd.command(name="listall")
    async def welcome_listall(self, ctx: commands.Context) -> None:
        """全メッセージを一括表示（Bot制作者のみ）"""
        from utils import load_config
        owner_ids = set(load_config().get("owner_ids", []))
        if not is_owner_id(ctx.author.id) and ctx.author.id not in owner_ids:
            await ctx.send(embed=self._e("🔒 権限エラー", "このコマンドは **Bot制作者** のみ使用できます。", discord.Color.red()))
            return

        msgs = _load_msgs()
        if not msgs:
            await ctx.send(embed=self._e("📭 メッセージなし", "ウェルカムメッセージが登録されていません。", discord.Color.dark_gray()))
            return

        # 4000文字を超える場合は複数embedに分割
        lines   = [f"`{i+1:>3}.` {m}" for i, m in enumerate(msgs)]
        chunks:  list[list[str]] = []
        current: list[str]       = []
        length  = 0

        for line in lines:
            if length + len(line) + 1 > 3800:
                chunks.append(current)
                current = [line]
                length  = len(line)
            else:
                current.append(line)
                length += len(line) + 1
        if current:
            chunks.append(current)

        for i, chunk in enumerate(chunks, 1):
            embed = discord.Embed(
                title=f"📋 ウェルカムメッセージ 全一覧 — {len(msgs)}種"
                      + (f" ({i}/{len(chunks)})" if len(chunks) > 1 else ""),
                description="\n".join(chunk),
                color=discord.Color.blurple(),
            )
            if i == len(chunks):
                embed.set_footer(text=f"合計 {len(msgs)}種  |  update/welcome_messages.json で直接編集可能")
            await ctx.send(embed=embed)
    # ── remove ────────────────────────────────────────────────────
    @welcome_cmd.command(name="remove")
    @commands.has_permissions(administrator=True)
    async def welcome_remove(self, ctx: commands.Context, number: int) -> None:
        msgs = _load_msgs()
        if not (1 <= number <= len(msgs)):
            await ctx.send(embed=self._e("❌ 範囲外", f"1〜{len(msgs)} の番号を指定してください。", discord.Color.red())); return
        if len(msgs) <= 1:
            await ctx.send(embed=self._e("❌ 削除不可", "メッセージが1件しかないため削除できません。", discord.Color.red())); return
        removed = msgs.pop(number - 1)
        _save_msgs(msgs)
        await ctx.send(embed=self._e("🗑️ メッセージを削除しました", f"**No.{number}** を削除しました:\n{removed}", discord.Color.green()))

    # ── avatar ────────────────────────────────────────────────────
    @welcome_cmd.command(name="avatar")
    @commands.has_permissions(administrator=True)
    async def welcome_avatar(self, ctx: commands.Context, mode: str) -> None:
        if mode not in ("on", "off"):
            await ctx.send(embed=self._e("❌ 無効", "`on` または `off` を指定してください。", discord.Color.red())); return
        data = _load_cfg(); cfg = _guild_cfg(data, ctx.guild.id)
        cfg["show_avatar"] = mode == "on"; _save_cfg(data)
        await ctx.send(embed=self._e("✅ アバター表示", f"アバター表示を **{'有効' if mode=='on' else '無効'}** にしました。", discord.Color.green()))

    # ── age ───────────────────────────────────────────────────────
    @welcome_cmd.command(name="age")
    @commands.has_permissions(administrator=True)
    async def welcome_age(self, ctx: commands.Context, mode: str) -> None:
        if mode not in ("on", "off"):
            await ctx.send(embed=self._e("❌ 無効", "`on` または `off` を指定してください。", discord.Color.red())); return
        data = _load_cfg(); cfg = _guild_cfg(data, ctx.guild.id)
        cfg["show_account_age"] = mode == "on"; _save_cfg(data)
        await ctx.send(embed=self._e("✅ アカウント年齢表示", f"アカウント年齢表示を **{'有効' if mode=='on' else '無効'}** にしました。", discord.Color.green()))

    # ── エラーハンドラ ────────────────────────────────────────────
    @welcome_cmd.error
    async def welcome_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e("🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red()))
        elif isinstance(error, commands.BadArgument):
            await ctx.send(embed=self._e("❌ 引数エラー", "チャンネルの指定が正しくありません。", discord.Color.red()))
        elif isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(embed=self._e("❌ 引数不足", "`!welcome` でヘルプを確認してください。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(WelcomeSystem(bot))
    # メッセージファイルが存在しない場合は初期化
    if not os.path.exists(MSG_PATH):
        _save_msgs(DEFAULT_MESSAGES)
        print(f"[Welcome] welcome_messages.json を初期化しました（{len(DEFAULT_MESSAGES)}種）")
    else:
        msgs = _load_msgs()
        print(f"[Welcome] ウェルカムメッセージシステムを読み込みました（{len(msgs)}種）")