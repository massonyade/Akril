"""
Akril — エラー翻訳・レポートシステム
コマンドエラー・APIエラー・予期しない例外を日本語に翻訳して管理者ログchに送信。
"""
from __future__ import annotations

import json
import os
import traceback
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from utils import create_embed, write_json_atomic

ERRLOG_DATA_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "errlog_config.json"
)

JST = timezone(timedelta(hours=9))

# ══════════════════════════════════════════════════════════════════
# 翻訳テーブル
# ══════════════════════════════════════════════════════════════════

# Discord権限名 → 日本語
PERM_JP: dict[str, str] = {
    "administrator":        "管理者",
    "manage_guild":         "サーバー管理",
    "manage_roles":         "ロール管理",
    "manage_channels":      "チャンネル管理",
    "manage_messages":      "メッセージ管理",
    "manage_webhooks":      "Webhook管理",
    "manage_nicknames":     "ニックネーム管理",
    "manage_emojis":        "絵文字管理",
    "manage_threads":       "スレッド管理",
    "manage_events":        "イベント管理",
    "kick_members":         "メンバーをキック",
    "ban_members":          "メンバーをBAN",
    "moderate_members":     "メンバーをタイムアウト",
    "mention_everyone":     "@everyone メンション",
    "view_audit_log":       "監査ログの閲覧",
    "send_messages":        "メッセージ送信",
    "embed_links":          "リンクの埋め込み",
    "attach_files":         "ファイルの添付",
    "read_message_history": "メッセージ履歴の閲覧",
    "add_reactions":        "リアクションの追加",
    "view_channel":         "チャンネルの閲覧",
    "move_members":         "メンバーの移動",
    "connect":              "VCへ接続",
    "speak":                "VCで発言",
    "mute_members":         "メンバーをミュート",
    "deafen_members":       "スピーカーミュート",
    "create_instant_invite":"招待リンクの作成",
    "use_slash_commands":   "スラッシュコマンドの使用",
    "request_to_speak":     "発言のリクエスト",
    "priority_speaker":     "優先スピーカー",
    "stream":               "画面共有",
}

# Discordイベント名 → 日本語
EVENT_JP: dict[str, str] = {
    "on_message":                "メッセージ受信",
    "on_message_edit":           "メッセージ編集",
    "on_message_delete":         "メッセージ削除",
    "on_bulk_message_delete":    "メッセージ一括削除",
    "on_member_join":            "メンバー参加",
    "on_member_remove":          "メンバー退出",
    "on_member_update":          "メンバー情報更新",
    "on_member_ban":             "メンバーBAN",
    "on_member_unban":           "BAN解除",
    "on_guild_channel_create":   "チャンネル作成",
    "on_guild_channel_delete":   "チャンネル削除",
    "on_guild_channel_update":   "チャンネル更新",
    "on_guild_role_create":      "ロール作成",
    "on_guild_role_delete":      "ロール削除",
    "on_guild_role_update":      "ロール更新",
    "on_guild_update":           "サーバー設定変更",
    "on_webhooks_update":        "Webhook変更",
    "on_raw_reaction_add":       "リアクション追加",
    "on_raw_reaction_remove":    "リアクション削除",
    "on_voice_state_update":     "ボイス状態変更",
    "on_ready":                  "起動処理",
    "on_connect":                "Discord接続",
    "on_disconnect":             "Discord切断",
    "on_resumed":                "セッション再開",
    "on_socket_event_type":      "Websocket受信",
    "setup_hook":                "拡張機能読み込み",
    "on_scheduled_event_create": "予定イベント作成",
    "on_scheduled_event_delete": "予定イベント削除",
    "on_scheduled_event_update": "予定イベント更新",
    "on_thread_create":          "スレッド作成",
    "on_thread_delete":          "スレッド削除",
    "on_thread_update":          "スレッド更新",
    "on_integration_update":     "連携サービス更新",
    "on_invite_create":          "招待リンク作成",
    "on_invite_delete":          "招待リンク削除",
    "on_typing":                 "入力中",
    "on_user_update":            "ユーザー情報更新",
    "on_presence_update":        "プレゼンス更新",
    "on_audit_log_entry_create": "監査ログ追加",
}

# HTTPステータスコード → (タイトル, 説明, 対処法)
HTTP_JP: dict[int, tuple[str, str, str]] = {
    400: ("不正なリクエスト",
          "送信内容に問題があります。",
          "メッセージが長すぎるか、不正な文字が含まれている可能性があります。"),
    401: ("認証エラー",
          "botトークンが無効です。",
          "config.json のトークンを確認してください。"),
    403: ("権限不足（Discordに拒否）",
          "Akrilに必要な権限がありません。",
          "Akrilのロールを対象ロールより上に移動するか、権限設定を見直してください。"),
    404: ("対象が存在しない",
          "対象のメッセージ・ユーザー・チャンネルがすでに削除されています。",
          "操作の対象を確認してください。"),
    405: ("操作不可",
          "この操作はDiscordで許可されていません。",
          "実行内容を確認してください。"),
    429: ("送信制限（レートリミット）",
          "短時間に送信しすぎました。discord.py が自動で再試行します。",
          "メッセージ送信の頻度を下げることを検討してください。"),
    500: ("Discordサーバーエラー",
          "Discord側で障害が発生しています。",
          "Discord公式サポートのステータスページを確認してください。"),
    502: ("ゲートウェイエラー",
          "Discordのサーバーが一時的に応答していません。",
          "しばらく待ってから再試行してください。"),
    503: ("サービス一時停止",
          "Discordが一時的にサービスを停止しています。",
          "Discordのステータスページを確認してください。"),
    504: ("タイムアウト",
          "Discordサーバーからの応答がタイムアウトしました。",
          "しばらく待ってから再試行してください。"),
}

# コマンドエラー型 → (種別名, 説明, 重要度, 色)
# 重要度: "info" / "warn" / "error" / "critical"
CMD_ERRORS: dict = {
    commands.CommandNotFound:        ("コマンドが見つかりません", "存在しないコマンドが入力されました。", "info",     discord.Color.blue()),
    commands.MissingRequiredArgument:("引数が不足しています",   "コマンドに必要な引数が入力されていません。",   "warn",     discord.Color.yellow()),
    commands.TooManyArguments:       ("引数が多すぎます",       "不要な引数が含まれています。",               "warn",     discord.Color.yellow()),
    commands.BadArgument:            ("引数の形式が違います",   "入力した値の形式が正しくありません。",         "warn",     discord.Color.yellow()),
    commands.BadUnionArgument:       ("引数の解析失敗",         "入力値をどの形式でも解析できませんでした。",   "warn",     discord.Color.yellow()),
    commands.ConversionError:        ("型変換エラー",           "入力値の変換中にエラーが発生しました。",       "warn",     discord.Color.yellow()),
    commands.ArgumentParsingError:   ("引数の解析エラー",       "コマンドの引数を正しく解析できませんでした。", "warn",     discord.Color.yellow()),
    commands.MissingPermissions:     ("実行権限なし",           "コマンドの実行に必要な権限がありません。",     "warn",     discord.Color.orange()),
    commands.BotMissingPermissions:  ("Akrilの権限不足",        "Akrilに必要な権限が付与されていません。",      "critical", discord.Color.red()),
    commands.MissingRole:            ("必要なロールなし",       "コマンドの実行に必要なロールを持っていません。","warn",     discord.Color.orange()),
    commands.BotMissingRole:         ("Akrilに必要なロールなし","Akrilが必要なロールを持っていません。",        "critical", discord.Color.red()),
    commands.MissingAnyRole:         ("必要なロールなし",       "必要なロールのいずれも持っていません。",       "warn",     discord.Color.orange()),
    commands.BotMissingAnyRole:      ("Akrilに必要なロールなし","Akrilが必要なロールのいずれも持っていません。","critical", discord.Color.red()),
    commands.CheckFailure:           ("実行条件を未達成",       "コマンドの実行条件が満たされていません。",     "info",     discord.Color.blue()),
    commands.CheckAnyFailure:        ("すべての条件を未達成",   "どの実行条件も満たされていません。",           "info",     discord.Color.blue()),
    commands.NotOwner:               ("制作者専用コマンド",     "Bot制作者のみ実行できるコマンドです。",        "warn",     discord.Color.orange()),
    commands.NoPrivateMessage:       ("DMで使用不可",           "このコマンドはサーバー内でのみ使用できます。", "info",     discord.Color.blue()),
    commands.PrivateMessageOnly:     ("サーバーで使用不可",     "このコマンドはDMでのみ使用できます。",         "info",     discord.Color.blue()),
    commands.NSFWChannelRequired:    ("NSFWチャンネルが必要",   "NSFWチャンネルでのみ使用できます。",           "info",     discord.Color.blue()),
    commands.CommandOnCooldown:      ("クールダウン中",         "このコマンドは連続使用が制限されています。",   "info",     discord.Color.blue()),
    commands.MaxConcurrencyReached:  ("同時実行数の上限",       "現在最大同時実行数に達しています。",           "warn",     discord.Color.yellow()),
    commands.DisabledCommand:        ("コマンドが無効",         "このコマンドは現在無効化されています。",       "warn",     discord.Color.yellow()),
    commands.CommandInvokeError:     ("コマンド実行中にエラー", "コマンドの処理中に予期しないエラーが発生しました。", "error", discord.Color.dark_red()),
    commands.ExtensionFailed:        ("拡張機能エラー",         "拡張機能の処理中にエラーが発生しました。",    "critical", discord.Color.dark_red()),
    commands.ExtensionNotFound:      ("拡張機能が見つかりません","指定した拡張機能が存在しません。",           "error",    discord.Color.red()),
    commands.ExtensionAlreadyLoaded: ("拡張機能が読込済み",     "この拡張機能はすでに読み込まれています。",    "warn",     discord.Color.orange()),
    commands.ExtensionNotLoaded:     ("拡張機能が未読込",       "この拡張機能はまだ読み込まれていません。",    "warn",     discord.Color.orange()),
    commands.NoEntryPointError:      ("setup関数なし",          "拡張機能にsetup関数がありません。",           "critical", discord.Color.dark_red()),
    commands.MemberNotFound:         ("メンバーが見つかりません","指定したユーザーがサーバーに存在しません。", "warn",     discord.Color.yellow()),
    commands.UserNotFound:           ("ユーザーが見つかりません","指定したユーザーが存在しません。",           "warn",     discord.Color.yellow()),
    commands.ChannelNotFound:        ("チャンネルが見つかりません","指定したチャンネルが存在しません。",       "warn",     discord.Color.yellow()),
    commands.RoleNotFound:           ("ロールが見つかりません",  "指定したロールが存在しません。",             "warn",     discord.Color.yellow()),
    commands.EmojiNotFound:          ("絵文字が見つかりません",  "指定した絵文字が見つかりません。",           "warn",     discord.Color.yellow()),
    commands.MessageNotFound:        ("メッセージが見つかりません","指定したメッセージが見つかりません。",     "warn",     discord.Color.yellow()),
    commands.GuildNotFound:          ("サーバーが見つかりません","指定したサーバーが見つかりません。",         "warn",     discord.Color.yellow()),
    commands.ThreadNotFound:         ("スレッドが見つかりません","指定したスレッドが見つかりません。",         "warn",     discord.Color.yellow()),
}

# デフォルトで抑制するエラー（ログchに送らない）
DEFAULT_SUPPRESS = {
    "CommandNotFound",
    "CheckFailure",
}


# ══════════════════════════════════════════════════════════════════
# ヘルパー
# ══════════════════════════════════════════════════════════════════
def _load() -> dict:
    if not os.path.exists(ERRLOG_DATA_PATH):
        return {}
    with open(ERRLOG_DATA_PATH, "r", encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return {}


def _save(data: dict) -> None:
    write_json_atomic(ERRLOG_DATA_PATH, data, indent=4)


def _cfg(data: dict, guild_id: int) -> dict:
    gid = str(guild_id)
    data.setdefault(gid, {
        "log_channel_id": None,
        "suppress": list(DEFAULT_SUPPRESS),
    })
    return data[gid]


def _perm_list(perms: list[str]) -> str:
    return "・".join(PERM_JP.get(p, p) for p in perms) or "不明"


def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")


def _severity_icon(level: str) -> str:
    return {"info": "🔵", "warn": "🟡", "error": "🔴", "critical": "🚨"}.get(level, "⚫")


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class ErrorReporter(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _get_log_channel(self, guild: discord.Guild | None) -> discord.TextChannel | None:
        if not guild:
            return None
        data = _load()
        cfg  = _cfg(data, guild.id)
        ch_id = cfg.get("log_channel_id")
        if not ch_id:
            return None
        ch = guild.get_channel(int(ch_id))
        return ch if isinstance(ch, discord.TextChannel) else None

    def _is_suppressed(self, guild_id: int, error_type: str) -> bool:
        data = _load()
        cfg  = _cfg(data, guild_id)
        return error_type in cfg.get("suppress", list(DEFAULT_SUPPRESS))

    async def _send(self, channel: discord.TextChannel, embed: discord.Embed) -> None:
        try:
            await channel.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass

    # ── コマンドエラーハンドラ ─────────────────────────────────────
    @commands.Cog.listener()
    async def on_command_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        # コマンド固有のエラーハンドラがある場合は重複ログを避けるが
        # BotMissingPermissions・CommandInvokeError などは管理者に知らせるため常に記録
        priority_errors = (
            commands.BotMissingPermissions,
            commands.BotMissingRole,
            commands.BotMissingAnyRole,
            commands.CommandInvokeError,
            commands.ExtensionFailed,
            commands.NoEntryPointError,
        )
        has_local_handler = hasattr(ctx.command, "on_error") if ctx.command else False
        if has_local_handler and not isinstance(error, priority_errors):
            return

        if not ctx.guild:
            return

        error_type = type(error).__name__
        if self._is_suppressed(ctx.guild.id, error_type):
            return

        log_ch = await self._get_log_channel(ctx.guild)
        if not log_ch:
            return

        embed = await self._build_cmd_embed(ctx, error)
        if embed:
            await self._send(log_ch, embed)

    async def _build_cmd_embed(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> discord.Embed | None:

        # CommandInvokeError は中身を取り出す
        original = getattr(error, "original", error)

        # ── Discord API エラー（Forbidden / HTTPException）──────
        if isinstance(original, discord.Forbidden):
            embed = discord.Embed(
                title="🚨 権限エラー — Akrilの権限が不足しています",
                color=discord.Color.dark_red(),
            )
            embed.add_field(name="コマンド",  value=f"`!{ctx.command}`" if ctx.command else "不明", inline=True)
            embed.add_field(name="チャンネル", value=ctx.channel.mention, inline=True)
            embed.add_field(name="実行者",    value=f"{ctx.author.mention}", inline=True)
            embed.add_field(
                name="内容",
                value="Akrilに必要な権限がないためDiscordに拒否されました。\nAkrilのロール順・権限設定を見直してください。",
                inline=False,
            )
            embed.set_footer(text=_now())
            return embed

        if isinstance(original, discord.HTTPException):
            code = original.status
            title_jp, desc_jp, fix_jp = HTTP_JP.get(
                code, ("通信エラー", f"Discord APIエラー (HTTP {code})", "しばらく待ってから再試行してください。")
            )
            # 429は通常自動リトライされるため重要度を下げる
            if code == 429:
                return None
            embed = discord.Embed(
                title=f"🟠 APIエラー — {title_jp}",
                color=discord.Color.orange(),
            )
            embed.add_field(name="コマンド",    value=f"`!{ctx.command}`" if ctx.command else "不明", inline=True)
            embed.add_field(name="エラーコード", value=str(code), inline=True)
            embed.add_field(name="チャンネル",  value=ctx.channel.mention, inline=True)
            embed.add_field(name="内容",        value=desc_jp, inline=False)
            embed.add_field(name="対処法",      value=fix_jp,  inline=False)
            embed.set_footer(text=_now())
            return embed

        if isinstance(original, discord.NotFound):
            embed = discord.Embed(
                title="🟡 対象が見つかりません",
                color=discord.Color.yellow(),
            )
            embed.add_field(name="コマンド",  value=f"`!{ctx.command}`" if ctx.command else "不明", inline=True)
            embed.add_field(name="チャンネル", value=ctx.channel.mention, inline=True)
            embed.add_field(name="内容", value="操作対象のメッセージ・ユーザー・チャンネルがすでに削除されています。", inline=False)
            embed.set_footer(text=_now())
            return embed

        # ── コマンドエラー翻訳 ──────────────────────────────────
        for err_cls, (name, desc, level, color) in CMD_ERRORS.items():
            if isinstance(error, err_cls):
                icon  = _severity_icon(level)
                embed = discord.Embed(
                    title=f"{icon} {name}",
                    color=color,
                )
                embed.add_field(
                    name="コマンド",
                    value=f"`!{ctx.command}` {ctx.message.content[len(ctx.prefix or '!')+len(str(ctx.command or '')):].strip()[:50]}"
                          if ctx.command else "不明",
                    inline=True,
                )
                embed.add_field(name="実行者",    value=f"{ctx.author} ({ctx.author.id})", inline=True)
                embed.add_field(name="チャンネル", value=ctx.channel.mention, inline=True)
                embed.add_field(name="内容",      value=desc, inline=False)

                # 権限エラーは不足している権限名を付加
                if isinstance(error, (commands.MissingPermissions, commands.BotMissingPermissions)):
                    missing = getattr(error, "missing_permissions", [])
                    if missing:
                        embed.add_field(
                            name="不足している権限",
                            value=_perm_list(missing),
                            inline=False,
                        )
                # クールダウンは残り時間を付加
                if isinstance(error, commands.CommandOnCooldown):
                    embed.add_field(
                        name="残り待機時間",
                        value=f"{error.retry_after:.1f}秒",
                        inline=True,
                    )

                embed.set_footer(text=f"エラー種別: {type(error).__name__}  |  {_now()}")
                return embed

        # ── 未分類の予期しないエラー ─────────────────────────────
        tb = "".join(traceback.format_exception(type(original), original, original.__traceback__))
        tb_short = tb[-800:] if len(tb) > 800 else tb

        embed = discord.Embed(
            title="🚨 予期しないエラー — 要確認",
            color=discord.Color.dark_red(),
        )
        embed.add_field(name="コマンド",  value=f"`!{ctx.command}`" if ctx.command else "不明", inline=True)
        embed.add_field(name="チャンネル", value=ctx.channel.mention, inline=True)
        embed.add_field(name="実行者",    value=str(ctx.author), inline=True)
        embed.add_field(name="エラー種別", value=type(original).__name__, inline=False)
        embed.add_field(name="詳細",      value=f"```\n{tb_short}\n```", inline=False)
        embed.set_footer(text=_now())
        return embed

    # ── イベントハンドラのエラー ──────────────────────────────────
    @commands.Cog.listener()
    async def on_error(self, event: str, *args, **kwargs) -> None:
        tb    = traceback.format_exc()
        tb_s  = tb[-800:] if len(tb) > 800 else tb
        event_jp = EVENT_JP.get(event, event)

        # argsからguildを取り出す試み
        guild: discord.Guild | None = None
        for arg in args:
            if isinstance(arg, discord.Guild):
                guild = arg
                break
            if hasattr(arg, "guild") and isinstance(getattr(arg, "guild"), discord.Guild):
                guild = arg.guild
                break
            if isinstance(arg, discord.Member):
                guild = arg.guild
                break
            if isinstance(arg, (discord.abc.GuildChannel, discord.Thread)):
                guild = arg.guild
                break

        for g in self.bot.guilds:
            log_ch = await self._get_log_channel(g)
            if not log_ch:
                continue
            embed = discord.Embed(
                title=f"🔴 イベント処理エラー — {event_jp}",
                color=discord.Color.dark_red(),
            )
            embed.add_field(name="イベント",  value=f"`{event}`", inline=True)
            embed.add_field(name="内容",      value=f"`{event_jp}` の処理中に予期しないエラーが発生しました。", inline=False)
            embed.add_field(name="エラー詳細", value=f"```\n{tb_s}\n```", inline=False)
            embed.set_footer(text=_now())
            await self._send(log_ch, embed)
            if guild:
                break  # guild特定できた場合は1サーバーにのみ送信

    # ══════════════════════════════════════════════════════════════
    # コマンド
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="errlog", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def errlog(self, ctx: commands.Context) -> None:
        data = _load()
        cfg  = _cfg(data, ctx.guild.id)
        ch_id    = cfg.get("log_channel_id")
        suppress = cfg.get("suppress", list(DEFAULT_SUPPRESS))

        await ctx.send(embed=create_embed(
            "🔴 エラーレポート設定",
            f"**ログチャンネル:** {f'<#{ch_id}>' if ch_id else '未設定'}\n"
            f"**抑制中のエラー:** `{'`, `'.join(suppress) if suppress else 'なし'}`\n\n"
            "**`!errlog set #ch`** — ログチャンネルを設定\n"
            "**`!errlog mute <種別>`** — 指定エラーを抑制/解除（トグル）\n"
            "**`!errlog list`** — 翻訳対象エラーの一覧\n"
            "**`!errlog test`** — テスト通知を送信",
            discord.Color.dark_red(),
        ))

    @errlog.command(name="set")
    @commands.has_permissions(administrator=True)
    async def errlog_set(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        data = _load()
        cfg  = _cfg(data, ctx.guild.id)
        cfg["log_channel_id"] = channel.id
        _save(data)
        await ctx.send(embed=create_embed(
            "✅ ログチャンネルを設定しました",
            f"エラーレポートを {channel.mention} に送信します。",
            discord.Color.green(),
        ))

    @errlog.command(name="mute")
    @commands.has_permissions(administrator=True)
    async def errlog_mute(self, ctx: commands.Context, error_type: str) -> None:
        """指定したエラー種別の通知を抑制/解除（トグル）"""
        data    = _load()
        cfg     = _cfg(data, ctx.guild.id)
        suppress = cfg.setdefault("suppress", list(DEFAULT_SUPPRESS))

        if error_type in suppress:
            suppress.remove(error_type)
            state = "解除"
            color = discord.Color.green()
        else:
            suppress.append(error_type)
            state = "抑制"
            color = discord.Color.dark_gray()

        _save(data)
        await ctx.send(embed=create_embed(
            f"✅ `{error_type}` の通知を{state}しました",
            f"現在の抑制リスト: `{'`, `'.join(suppress) if suppress else 'なし'}`",
            color,
        ))

    @errlog.command(name="list")
    @commands.has_permissions(administrator=True)
    async def errlog_list(self, ctx: commands.Context) -> None:
        """翻訳対象エラーの一覧を表示"""
        lines = [
            f"`{cls.__name__}` → {vals[0]}"
            for cls, vals in CMD_ERRORS.items()
        ]
        # 25行ごとに分割してフィールドに入れる
        embed = discord.Embed(
            title="📋 翻訳対象エラー一覧",
            color=discord.Color.blurple(),
        )
        chunk, chunks = [], []
        for line in lines:
            chunk.append(line)
            if len(chunk) == 12:
                chunks.append("\n".join(chunk))
                chunk = []
        if chunk:
            chunks.append("\n".join(chunk))

        for i, c in enumerate(chunks, 1):
            embed.add_field(name=f"一覧 ({i})", value=c, inline=False)

        embed.set_footer(text=f"合計 {len(lines)} 種類のエラーを翻訳")
        await ctx.send(embed=embed)

    @errlog.command(name="test")
    @commands.has_permissions(administrator=True)
    async def errlog_test(self, ctx: commands.Context) -> None:
        """テスト通知をログchに送信"""
        log_ch = await self._get_log_channel(ctx.guild)
        if not log_ch:
            await ctx.send(embed=create_embed(
                "❌ ログチャンネル未設定",
                "`!errlog set #ch` でログチャンネルを設定してください。",
                discord.Color.red(),
            ))
            return

        test_embed = discord.Embed(
            title="🧪 テスト通知",
            description="エラーレポートシステムが正常に動作しています。",
            color=discord.Color.green(),
        )
        test_embed.add_field(name="コマンド",   value="`!errlog test`", inline=True)
        test_embed.add_field(name="実行者",     value=str(ctx.author), inline=True)
        test_embed.add_field(name="チャンネル", value=ctx.channel.mention, inline=True)
        test_embed.add_field(name="内容", value="これはテスト通知です。実際のエラーではありません。", inline=False)
        test_embed.set_footer(text=_now())

        await self._send(log_ch, test_embed)
        await ctx.send(embed=create_embed(
            "✅ テスト送信完了",
            f"{log_ch.mention} にテスト通知を送信しました。",
            discord.Color.green(),
        ))

    @errlog.error
    async def errlog_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=create_embed("🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red()))
        elif isinstance(error, commands.BadArgument):
            await ctx.send(embed=create_embed("❌ 引数エラー", "チャンネルの指定が正しくありません。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ErrorReporter(bot))
    print("[ErrorReporter] エラー翻訳・レポートシステムを読み込みました")