"""
Akril — 初期設定ヘルパー `!setup`   [v4]

Akril を導入したばかりのサーバーで「まず何をすればいいか」を診断して案内する。

  !setup            — 診断結果のサマリー（未設定がひと目でわかる）
  !setup security   — セキュリティ項目の詳細と、設定用コマンド
  !setup options    — 入れなくてもよいが便利な機能を一覧（26種）
  !setup auto       — 安全な推奨設定をまとめて適用（確認ボタンあり）
  !setup perms      — Akril に足りていない Discord 権限を診断

設計:
  各項目は CHECKS に「どう調べるか」「なぜ要るか」「どう設定するか」を持たせた
  レジストリ方式。新しい機能が増えたらここに1件足すだけで診断に載る。

  既存 Cog は一切書き換えない。設定の読み書きは bot.py の data_store と
  各 Cog が持つ JSON を読むだけ（_lib.get_main_module() 経由。auth_button.py と同じ方式）。
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable

import discord
from discord.ext import commands

from utils import create_embed, save_json
from update._guard import ConfirmView
from update._lib import get_guild_security_settings, get_main_module

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CAT_ESSENTIAL = "essential"
CAT_SECURITY  = "security"
CAT_OPTIONAL  = "optional"

CAT_LABEL = {
    CAT_ESSENTIAL: "🔴 まず設定すべき項目",
    CAT_SECURITY:  "🛡️ セキュリティ",
    CAT_OPTIONAL:  "✨ 入れなくてもよい便利機能",
}
CAT_COLOR = {
    CAT_ESSENTIAL: discord.Color.red(),
    CAT_SECURITY:  discord.Color.gold(),
    CAT_OPTIONAL:  discord.Color.blurple(),
}


# ══════════════════════════════════════════════════════════════════
# 設定の読み取りヘルパー
# ══════════════════════════════════════════════════════════════════
def _json(name: str) -> dict:
    path = os.path.join(BASE_DIR, name)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _gdata(guild_id: int) -> dict:
    """bot.py の get_guild_data() を呼んでギルド設定を得る。"""
    main = get_main_module()
    fn = getattr(main, "get_guild_data", None)
    return fn(guild_id) if fn else {}


def _ch(guild_id: int, key: str) -> int | None:
    return _gdata(guild_id).get("channels", {}).get(key)


def _toggle(guild_id: int, key: str) -> bool:
    return bool(_gdata(guild_id).get("toggles", {}).get(key))


def _guild_cfg(name: str, guild_id: int) -> dict:
    return _json(name).get(str(guild_id), {}) or {}


# ══════════════════════════════════════════════════════════════════
# 診断項目
#   check: (ctx) -> bool          設定済みなら True
#   detail:(ctx) -> str | None    追加で表示する現状（任意）
# ══════════════════════════════════════════════════════════════════
CHECKS: list[dict[str, Any]] = [
    # ───────────── まず設定すべき ─────────────
    {
        "key": "ch_gatekeeper", "cat": CAT_ESSENTIAL, "name": "入退室ログチャンネル",
        "check": lambda c: _ch(c.guild.id, "gatekeeper") is not None,
        "why":  "参加・退出・BAN、参加者のリスク評価がここに流れます。未設定だと何も通知されません。",
        "how":  "!setchannel gatekeeper #チャンネル",
        "detail": lambda c: (f"<#{_ch(c.guild.id, 'gatekeeper')}>" if _ch(c.guild.id, "gatekeeper") else None),
    },
    {
        "key": "ch_report", "cat": CAT_ESSENTIAL, "name": "通報先チャンネル",
        "check": lambda c: _ch(c.guild.id, "report") is not None,
        "why":  "メンバーが Akril にDMで通報した内容の送り先です。ウイルス検知の報告もここに来ます。",
        "how":  "!setchannel report #チャンネル",
    },
    {
        "key": "ch_urllog", "cat": CAT_ESSENTIAL, "name": "URLフィルタのログch",
        "check": lambda c: _ch(c.guild.id, "url_log") is not None,
        "why":  "ブロックしたURLの記録先。「メッセージを復元」ボタンもここに出ます。",
        "how":  "!setchannel url_log #チャンネル",
    },
    {
        "key": "sec_log", "cat": CAT_ESSENTIAL, "name": "セキュリティログch",
        "check": lambda c: get_guild_security_settings(c.guild.id).get("security_log_channel_id") is not None,
        "why":  "危険権限の付与・Webhook変更・大量削除などの警告先です。",
        "how":  "!sec log #チャンネル",
    },
    {
        "key": "auth", "cat": CAT_ESSENTIAL, "name": "参加者の認証",
        "check": lambda c: bool(_gdata(c.guild.id).get("roles", {}).get("auth_role_id")),
        "why":  "このサーバーは全員に認証を要求する運用です。認証ロールを決めてパネルを設置します。",
        "how":  "!setauthrole @ロール → !auth panel → !toggle auth_chat",
    },
    {
        "key": "bot_perms", "cat": CAT_ESSENTIAL, "name": "Akril の Discord 権限",
        "check": lambda c: all([
            c.guild.me.guild_permissions.manage_messages,
            c.guild.me.guild_permissions.moderate_members,
            c.guild.me.guild_permissions.view_audit_log,
            c.guild.me.guild_permissions.ban_members,
        ]),
        "why":  "不足していると削除・タイムアウト・実行者の特定ができず、防御が丸ごと効きません。",
        "how":  "サーバー設定 → ロール → Akril に権限を付与（!setup perms で不足を確認）",
    },

    # ───────────── セキュリティ ─────────────
    {
        "key": "tg_url", "cat": CAT_SECURITY, "name": "URLフィルタ",
        "check": lambda c: _toggle(c.guild.id, "url_filter"),
        "why":  "ホワイトリスト外のURLを自動削除します。詐欺リンク対策の主力です。",
        "how":  "!toggle url_filter",
    },
    {
        "key": "tg_antispam", "cat": CAT_SECURITY, "name": "アンチスパム",
        "check": lambda c: _toggle(c.guild.id, "antispam"),
        "why":  "5秒に5件以上の連投を検知して10分タイムアウトします。",
        "how":  "!toggle antispam",
    },
    {
        "key": "tg_antiraid", "cat": CAT_SECURITY, "name": "アンチレイド",
        "check": lambda c: _toggle(c.guild.id, "antiraid"),
        "why":  "10秒に5人以上の参加を検知して新規参加者を隔離します。",
        "how":  "!toggle antiraid",
    },
    {
        "key": "tg_warn", "cat": CAT_SECURITY, "name": "禁止フレーズフィルタ",
        "check": lambda c: _toggle(c.guild.id, "warn_filter"),
        "why":  "warn.json に登録した禁止語を含む発言を自動削除します。",
        "how":  "!toggle warn_filter",
    },
    {
        "key": "tg_gatekeeper", "cat": CAT_SECURITY, "name": "入退室の記録",
        "check": lambda c: _toggle(c.guild.id, "gatekeeper"),
        "why":  "参加・退出・BANをログchに残します。荒らし後の追跡に必須です。",
        "how":  "!toggle gatekeeper",
    },
    {
        "key": "tg_tracer", "cat": CAT_SECURITY, "name": "権限変更の追跡",
        "check": lambda c: _toggle(c.guild.id, "tracer"),
        "why":  "ロールの付与・剥奪を記録します。権限昇格に気づけます。",
        "how":  "!setchannel tracer #ch → !toggle tracer",
    },
    {
        "key": "tg_vt", "cat": CAT_SECURITY, "name": "添付ファイルのウイルス検査",
        "check": lambda c: _toggle(c.guild.id, "vt_scan"),
        "why":  "VirusTotal で添付ファイルを検査し、検知したら削除します。",
        "how":  "!toggle vt_scan",
    },
    {
        "key": "v4_watch", "cat": CAT_SECURITY, "name": "管理者監視（v4）",
        "check": lambda c: bool(_guild_cfg("admin_watch_config.json", c.guild.id).get("enabled")),
        "why":  "乗っ取られた管理者アカウントによる権限昇格・大量BANを検知します。"
                "v3 まで管理者は全フィルタを免除されていました。",
        "how":  "制作者専用: !watch on（既定は検知のみで無害）",
        "detail": lambda c: (f"モード: `{_guild_cfg('admin_watch_config.json', c.guild.id).get('mode', 'detect')}`"
                             if _guild_cfg("admin_watch_config.json", c.guild.id) else None),
    },
    {
        "key": "v4_guard", "cat": CAT_SECURITY, "name": "破壊的コマンドガード（v4）",
        "check": lambda c: _guild_cfg("guard_config.json", c.guild.id).get("enabled", True),
        "why":  "!eco reset などの取り返しのつかないコマンドに確認を挟みます。既定で有効です。",
        "how":  "!guard on（既定で有効・!guard list で対象を確認）",
    },
    {
        "key": "v4_snap", "cat": CAT_SECURITY, "name": "権限スナップショット（v4）",
        "check": lambda c: bool(_snapshot_count(c.guild.id)),
        "why":  "毎日 0:00 に権限を保存し、荒らされた差分だけ巻き戻せます。最初の1枚は手動で。",
        "how":  "!snap now",
        "detail": lambda c: (f"{_snapshot_count(c.guild.id)} 件保存済み" if _snapshot_count(c.guild.id) else None),
    },
    {
        "key": "v4_join", "cat": CAT_SECURITY, "name": "参加時ガード（v4）",
        "check": lambda c: _guild_cfg("join_guard_config.json", c.guild.id).get("enabled", True),
        "why":  "作成直後のアカウントを自動キックし、参加者をリスク採点して通知します。",
        "how":  "!join on / !join newage 24",
    },
    {
        "key": "autoban", "cat": CAT_SECURITY, "name": "自動BANリスト",
        "check": lambda c: bool(_json("ban_list.json").get(str(c.guild.id), {}).get("entries")),
        "why":  "登録したユーザーは参加した瞬間にBANされます。出禁リストとして使えます。",
        "how":  "!autoban add @user 理由",
        "detail": lambda c: (f"{len(_json('ban_list.json').get(str(c.guild.id), {}).get('entries', []))} 件登録済み"
                             if _json("ban_list.json").get(str(c.guild.id)) else None),
    },
    {
        "key": "nsfw", "cat": CAT_SECURITY, "name": "NSFWフィルター",
        "check": lambda c: bool(_guild_cfg("nsfw_config.json", c.guild.id).get("enabled")),
        "why":  "画像をAIで判定して不適切なものを自動削除します。",
        "how":  "!nsfw on",
    },
    {
        "key": "errlog", "cat": CAT_SECURITY, "name": "エラーレポート先",
        "check": lambda c: bool(_guild_cfg("errlog_config.json", c.guild.id).get("log_channel_id")),
        "why":  "Akril 内部のエラーを日本語に翻訳して通知します。不具合に早く気づけます。",
        "how":  "!errlog set #チャンネル",
    },
    {
        "key": "d_verify", "cat": CAT_SECURITY, "name": "Discord の認証レベル",
        "check": lambda c: c.guild.verification_level >= discord.VerificationLevel.medium,
        "why":  "Discord 側の設定。「中」以上にすると捨てアカウントの流入がかなり減ります。",
        "how":  "サーバー設定 → 安全設定 → 認証レベルを「中」以上に",
        "detail": lambda c: f"現在: {c.guild.verification_level}",
    },
    {
        "key": "d_mfa", "cat": CAT_SECURITY, "name": "管理者への2要素認証の要求",
        "check": lambda c: bool(c.guild.mfa_level),
        "why":  "管理者アカウントの乗っ取り対策として最も効果があります。",
        "how":  "サーバー設定 → 安全設定 → 2要素認証を必須にする",
    },

    # ───────────── 便利機能（任意） ─────────────
    {
        "key": "welcome", "cat": CAT_OPTIONAL, "name": "ウェルカムメッセージ",
        "check": lambda c: bool(_guild_cfg("welcome_config.json", c.guild.id).get("enabled")),
        "why":  "50種類のメッセージから参加者を歓迎します。文面は自由に追加できます。",
        "how":  "!welcome channel #ch → !welcome on",
    },
    {
        "key": "tts", "cat": CAT_OPTIONAL, "name": "VC読み上げ（TTS）",
        "check": lambda c: str(c.guild.id) in _json("tts_config.json"),
        "why":  "VOICEVOX でチャットを読み上げます。ユーザーごとに声を変えられます。",
        "how":  "VCに入って !vc → !vcc で声を選択",
    },
    {
        "key": "economy", "cat": CAT_OPTIONAL, "name": "共通通貨システム",
        "check": lambda c: bool(_json("economy.json").get(str(c.guild.id), {}).get("users")),
        "why":  "全ミニゲームで共有するコイン。デイリーボーナスや送金ができます。",
        "how":  "!eco daily で受け取り開始 / !eco set daily 100 で額を設定",
    },
    {
        "key": "perk", "cat": CAT_OPTIONAL, "name": "活動報酬と特典ショップ（v4）",
        "check": lambda c: bool(_guild_cfg("economy_link.json", c.guild.id).get("stats")),
        "why":  "発言・VCでコインが貯まり、カラーロールや一時VCと交換できます。",
        "how":  "!perk で一覧 / !perk set reward msg 3 で報酬額を調整",
    },
    {
        "key": "stock", "cat": CAT_OPTIONAL, "name": "仮想株式市場",
        "check": lambda c: bool(_json("stock_data.json").get(str(c.guild.id), {}).get("stocks")),
        "why":  "ローソク足つきの株取引。30分ごとに値動きし、イベントも発生します。",
        "how":  "!stock create SYM 銘柄名 1000",
    },
    {
        "key": "shop", "cat": CAT_OPTIONAL, "name": "ロールショップ",
        "check": lambda c: bool(_guild_cfg("shop_data.json", c.guild.id).get("items")),
        "why":  "コインでロールを買えるようにします。売却の可否も設定できます。",
        "how":  "!shop add @ロール 5000 説明",
    },
    {
        "key": "farm", "cat": CAT_OPTIONAL, "name": "畑システム",
        "check": lambda c: bool(_guild_cfg("farm_data.json", c.guild.id)),
        "why":  "種を植えて時間経過で収穫。放置系の遊びとして人気が出やすい機能です。",
        "how":  "!farm seeds → !farm plant 疾風",
    },
    {
        "key": "lottery", "cat": CAT_OPTIONAL, "name": "宝くじ",
        "check": lambda c: bool(_guild_cfg("lottery_data.json", c.guild.id)),
        "why":  "購入すると即抽選。当選率と倍率を自由に設定できます。",
        "how":  "!lottery で一覧 / !lottery add 名前 100 35 2.5",
    },
    {
        "key": "ach", "cat": CAT_OPTIONAL, "name": "実績システム",
        "check": lambda c: bool(_guild_cfg("achievement_data.json", c.guild.id).get("achievements")),
        "why":  "条件を満たすと自動で解除される実績。隠し実績も作れます。",
        "how":  "!ach add 名前 報酬 → !ach setcond ID 条件",
    },
    {
        "key": "kuzi", "cat": CAT_OPTIONAL, "name": "おみくじ",
        "check": lambda c: bool(_guild_cfg("kuzi_data.json", c.guild.id)),
        "why":  "1日1回の運勢。実績と連動させると盛り上がります。",
        "how":  "!kuzi（設定は !kuzi limit 3）",
    },
    {
        "key": "bump", "cat": CAT_OPTIONAL, "name": "Bump通知",
        "check": lambda c: bool(_guild_cfg("bump_data.json", c.guild.id).get("enabled")),
        "why":  "DISBOARD の bump から2時間1分後にメンションで通知します。",
        "how":  "!bump channel #ch → !bump on",
    },
    {
        "key": "eq", "cat": CAT_OPTIONAL, "name": "地震・津波速報",
        "check": lambda c: bool(_guild_cfg("earthquake_config.json", c.guild.id)),
        "why":  "緊急地震速報（EEW）を最速で通知します。日本のサーバー向け。",
        "how":  "!eqset #チャンネル",
    },
    {
        "key": "dash", "cat": CAT_OPTIONAL, "name": "統計ダッシュボード",
        "check": lambda c: bool(_guild_cfg("dashboard_data.json", c.guild.id)),
        "why":  "サーバー統計を5分ごとに自動更新して常設表示します。",
        "how":  "!dashboard setup #チャンネル",
    },
    {
        "key": "audit", "cat": CAT_OPTIONAL, "name": "監査タイムライン（v4）",
        "check": lambda c: bool(_json("audit_timeline.json").get(str(c.guild.id))),
        "why":  "「誰が・いつ・何を」を14日間記録して検索できます。荒らし後の追跡に効きます。",
        "how":  "自動で記録されます。!log で閲覧",
    },
    {
        "key": "music", "cat": CAT_OPTIONAL, "name": "ミュージックプレイヤー",
        "check": lambda c: False,
        "why":  "update/music/ に置いた音声・動画をVCで再生します。TTSと同時再生できます。",
        "how":  "!music list → !music play 番号",
    },
    {
        "key": "reactrole", "cat": CAT_OPTIONAL, "name": "リアクションロール",
        "check": lambda c: bool(_gdata(c.guild.id).get("reaction_panels")),
        "why":  "リアクションでロールを配布します。最大9ロールのパネルを作れます。",
        "how":  "!roll @ロール1 @ロール2 → !toggle reaction_role",
    },
    {
        "key": "autorole", "cat": CAT_OPTIONAL, "name": "入室時の自動ロール付与",
        "check": lambda c: bool(_gdata(c.guild.id).get("roles", {}).get("autorole_id")),
        "why":  "参加した全員に自動でロールを付けます。",
        "how":  "!setautorole @ロール → !toggle autorole",
    },
    {
        "key": "limit", "cat": CAT_OPTIONAL, "name": "メンバー人数制限",
        "check": lambda c: bool(_guild_cfg("member_limit.json", c.guild.id)),
        "why":  "上限人数を超えた参加者をDM通知のうえキックします。",
        "how":  "制作者専用: !limit set 100 → !limit on",
    },
    {
        "key": "imgarchive", "cat": CAT_OPTIONAL, "name": "画像アーカイブ",
        "check": lambda c: bool(_json("image_archive_config.json").get(str(c.guild.id))),
        "why":  "投稿された画像を日付ごとにPCへ自動保存します。",
        "how":  "update/image_archive_config.json を設定",
    },
    {
        "key": "vcinfo", "cat": CAT_OPTIONAL, "name": "VC統計",
        "check": lambda c: bool(_json("vcinfo_data.json").get(str(c.guild.id))),
        "why":  "通話時間・参加回数・よく入る時間帯を記録します。",
        "how":  "自動で記録されます。!vcinfo で閲覧",
    },
    {
        "key": "warn", "cat": CAT_OPTIONAL, "name": "警告・制裁システム",
        "check": lambda c: bool(_guild_cfg("warn_records.json", c.guild.id)),
        "why":  "段階的な警告→タイムアウト→BANを自動化します。回数と処分を設定できます。",
        "how":  "!wn config timeout 3 / !wn @user 理由",
    },
    {
        "key": "clone", "cat": CAT_OPTIONAL, "name": "サーバー構造のバックアップ",
        "check": lambda c: False,
        "why":  "チャンネル・ロール構成を丸ごと保存し、別サーバーに複製できます。",
        "how":  "!clone backup",
    },
    {
        "key": "upscale", "cat": CAT_OPTIONAL, "name": "画像の高画質化",
        "check": lambda c: False,
        "why":  "低解像度の画像をAIで拡大します。写真用とイラスト用があります。",
        "how":  "画像を添付して !ups 2 または !ups ani 2",
    },
    {
        "key": "emoji", "cat": CAT_OPTIONAL, "name": "絵文字・スタンプの画像化",
        "check": lambda c: False,
        "why":  "他サーバーの絵文字やスタンプを画像として取り出せます。",
        "how":  "!emoji <絵文字> / !sticker",
    },
    {
        "key": "si", "cat": CAT_OPTIONAL, "name": "サーバーアイコン取得",
        "check": lambda c: False,
        "why":  "招待リンクだけで未参加サーバーのアイコンも取得できます。",
        "how":  "!si discord.gg/xxxx",
    },
]


def _snapshot_count(guild_id: int) -> int:
    d = os.path.join(BASE_DIR, "snapshots", str(guild_id))
    if not os.path.isdir(d):
        return 0
    return len([f for f in os.listdir(d) if f.endswith(".json")])


def _run_check(fn: Callable, ctx: commands.Context) -> bool:
    try:
        return bool(fn(ctx))
    except Exception:
        return False


def _run_detail(entry: dict, ctx: commands.Context) -> str | None:
    fn = entry.get("detail")
    if not fn:
        return None
    try:
        return fn(ctx)
    except Exception:
        return None


# ══════════════════════════════════════════════════════════════════
# 表示
# ══════════════════════════════════════════════════════════════════
class SetupView(discord.ui.View):
    def __init__(self, cog: "ServerSetup", ctx: commands.Context) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.ctx = ctx

    async def interaction_check(self, i: discord.Interaction) -> bool:
        if i.user.id != self.ctx.author.id:
            await i.response.send_message("この画面はあなた用ではありません。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="🔴 必須項目", style=discord.ButtonStyle.danger)
    async def b_ess(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        await i.response.edit_message(embed=self.cog.build_category(self.ctx, CAT_ESSENTIAL), view=self)

    @discord.ui.button(label="🛡️ セキュリティ", style=discord.ButtonStyle.primary)
    async def b_sec(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        await i.response.edit_message(embed=self.cog.build_category(self.ctx, CAT_SECURITY), view=self)

    @discord.ui.button(label="✨ 便利機能", style=discord.ButtonStyle.success)
    async def b_opt(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        await i.response.edit_message(embed=self.cog.build_category(self.ctx, CAT_OPTIONAL), view=self)

    @discord.ui.button(label="📋 概要に戻る", style=discord.ButtonStyle.secondary)
    async def b_sum(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        await i.response.edit_message(embed=self.cog.build_summary(self.ctx), view=self)

    async def on_timeout(self) -> None:
        for c in self.children:
            c.disabled = True


class ServerSetup(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # ── 集計 ────────────────────────────────────────────────────
    def survey(self, ctx: commands.Context) -> dict[str, list[tuple[dict, bool]]]:
        out: dict[str, list[tuple[dict, bool]]] = {
            CAT_ESSENTIAL: [], CAT_SECURITY: [], CAT_OPTIONAL: []
        }
        for entry in CHECKS:
            out[entry["cat"]].append((entry, _run_check(entry["check"], ctx)))
        return out

    def build_summary(self, ctx: commands.Context) -> discord.Embed:
        s = self.survey(ctx)
        ess_ok = sum(1 for _, ok in s[CAT_ESSENTIAL] if ok)
        sec_ok = sum(1 for _, ok in s[CAT_SECURITY] if ok)
        opt_ok = sum(1 for _, ok in s[CAT_OPTIONAL] if ok)

        pct = int(ess_ok / max(len(s[CAT_ESSENTIAL]), 1) * 100)
        if pct == 100:
            head, color = "✅ 必須項目はすべて設定済みです", discord.Color.green()
        elif pct >= 50:
            head, color = "🟡 あと少しで基本設定が完了します", discord.Color.gold()
        else:
            head, color = "🔴 まだ基本設定ができていません", discord.Color.red()

        embed = create_embed(f"🧭 Akril セットアップ診断 — {ctx.guild.name}", head, color)

        def bar(done: int, total: int) -> str:
            n = int(done / max(total, 1) * 10)
            return f"`[{'█' * n}{'░' * (10 - n)}]` {done}/{total}"

        embed.add_field(
            name=f"{CAT_LABEL[CAT_ESSENTIAL]}",
            value=bar(ess_ok, len(s[CAT_ESSENTIAL])) + "\nこれが揃っていないと Akril はほぼ何もできません。",
            inline=False,
        )
        embed.add_field(
            name=f"{CAT_LABEL[CAT_SECURITY]}",
            value=bar(sec_ok, len(s[CAT_SECURITY])) + "\n荒らし・乗っ取りへの備えです。",
            inline=False,
        )
        embed.add_field(
            name=f"{CAT_LABEL[CAT_OPTIONAL]}",
            value=bar(opt_ok, len(s[CAT_OPTIONAL])) + f"\n{len(s[CAT_OPTIONAL])} 種類の機能があります。使いたいものだけどうぞ。",
            inline=False,
        )

        todo = [e["name"] for e, ok in s[CAT_ESSENTIAL] if not ok]
        if todo:
            embed.add_field(
                name="⚠️ 未設定の必須項目",
                value="\n".join(f"・{t}" for t in todo),
                inline=False,
            )
        embed.add_field(
            name="次にやること",
            value="下のボタンで各カテゴリの詳細を見られます。\n"
                  "`!setup auto` で安全な推奨設定をまとめて適用できます。",
            inline=False,
        )
        embed.set_footer(text="!setup security / !setup options / !setup auto / !setup perms")
        return embed

    def build_category(self, ctx: commands.Context, cat: str) -> discord.Embed:
        items = [(e, _run_check(e["check"], ctx)) for e in CHECKS if e["cat"] == cat]
        done = sum(1 for _, ok in items if ok)

        intro = {
            CAT_ESSENTIAL: "Akril を動かすのに必要な項目です。上から順に設定してください。",
            CAT_SECURITY:  "有効にするほど安全になります。すべて任意ですが、上位ほど効果が大きいです。",
            CAT_OPTIONAL:  "入れなくても支障はありませんが、サーバーが便利／賑やかになる機能です。",
        }[cat]

        embed = create_embed(
            f"{CAT_LABEL[cat]}  ({done}/{len(items)})", intro, CAT_COLOR[cat]
        )
        for entry, ok in items:
            mark = "✅" if ok else "⬜"
            detail = _run_detail(entry, ctx)
            value = entry["why"]
            if detail:
                value += f"\n**現在:** {detail}"
            if not ok:
                value += f"\n**設定:** `{entry['how']}`"
            embed.add_field(name=f"{mark} {entry['name']}", value=value[:1020], inline=False)
        embed.set_footer(text="✅ = 設定済み  ⬜ = 未設定")
        return embed

    # ── コマンド ────────────────────────────────────────────────
    @commands.group(name="setup", invoke_without_command=True,
                    brief="サーバーの初期設定を診断して案内する")
    @commands.has_permissions(administrator=True)
    async def setup_cmd(self, ctx: commands.Context) -> None:
        """未設定の項目を診断し、推奨設定とおすすめ機能を案内します。"""
        await ctx.send(embed=self.build_summary(ctx), view=SetupView(self, ctx))

    @setup_cmd.command(name="security", aliases=["sec"], brief="セキュリティ項目の診断")
    @commands.has_permissions(administrator=True)
    async def setup_security(self, ctx: commands.Context) -> None:
        """セキュリティ関連の設定状況と、有効化コマンドを表示します。"""
        await ctx.send(embed=self.build_category(ctx, CAT_SECURITY), view=SetupView(self, ctx))

    @setup_cmd.command(name="options", aliases=["opt"], brief="便利なオプション機能の一覧")
    @commands.has_permissions(administrator=True)
    async def setup_options(self, ctx: commands.Context) -> None:
        """入れなくてもよいが便利な機能を一覧表示します。"""
        await ctx.send(embed=self.build_category(ctx, CAT_OPTIONAL), view=SetupView(self, ctx))

    @setup_cmd.command(name="perms", brief="Akril に足りない Discord 権限を診断")
    @commands.has_permissions(administrator=True)
    async def setup_perms(self, ctx: commands.Context) -> None:
        """Akril に不足している権限と、それによって効かなくなる機能を表示します。"""
        p = ctx.guild.me.guild_permissions
        need = [
            ("manage_messages",  "メッセージの管理", "URLフィルタ・スパム削除・NSFW削除が効きません"),
            ("moderate_members", "メンバーをタイムアウト", "アンチスパム・警告システムの制裁が効きません"),
            ("view_audit_log",   "監査ログの表示", "実行者を特定できず、管理者監視と !log が機能しません"),
            ("ban_members",      "メンバーをBAN", "自動BAN・警告からのBANが効きません"),
            ("kick_members",     "メンバーをキック", "参加時ガードの自動キック・人数制限が効きません"),
            ("manage_roles",     "ロールの管理", "認証・自動ロール・ロールショップ・権限凍結が効きません"),
            ("manage_channels",  "チャンネルの管理", "ロックダウン・一時VC・権限の巻き戻しが効きません"),
            ("manage_webhooks",  "ウェブフックの管理", "不正Webhookの削除ができません"),
        ]
        missing = [(label, why) for attr, label, why in need if not getattr(p, attr)]

        if not missing:
            await ctx.send(embed=create_embed(
                "✅ 権限は充足しています",
                "Akril に必要な Discord 権限はすべて付与されています。",
                discord.Color.green(),
            ))
            return

        embed = create_embed(
            "⚠️ 権限が不足しています",
            f"{len(missing)} 個の権限が足りません。付与しないと下記の機能が動きません。",
            discord.Color.red(),
        )
        for label, why in missing:
            embed.add_field(name=f"❌ {label}", value=why, inline=False)
        embed.add_field(
            name="付与方法",
            value="サーバー設定 → ロール → Akril のロール → 権限を有効化",
            inline=False,
        )
        await ctx.send(embed=embed)

    @setup_cmd.command(name="auto", brief="安全な推奨設定をまとめて適用")
    @commands.has_permissions(administrator=True)
    async def setup_auto(self, ctx: commands.Context) -> None:
        """ログチャンネルの作成と、安全な推奨設定の一括適用を行います。"""
        gd = _gdata(ctx.guild.id)
        need_ch = [k for k in ("gatekeeper", "report", "url_log")
                   if not gd.get("channels", {}).get(k)]
        toggles = [t for t in ("gatekeeper", "antispam", "antiraid")
                   if not gd.get("toggles", {}).get(t)]
        need_snap = _snapshot_count(ctx.guild.id) == 0

        plan: list[str] = []
        if need_ch:
            plan.append(f"🆕 非公開カテゴリ **Akril ログ** と {len(need_ch)} 個のチャンネルを作成\n"
                        f"　└ {', '.join('#akril-' + c.replace('_', '-') for c in need_ch)}"
                        "（管理者のみ閲覧可）")
        if toggles:
            plan.append("⚙️ 次の機能を有効化: " + ", ".join(f"`{t}`" for t in toggles))
        if need_snap:
            plan.append("📸 権限スナップショットを1枚取得")

        if not plan:
            await ctx.send(embed=create_embed(
                "✅ 適用できる項目がありません",
                "推奨設定はすでに適用済みです。`!setup` で全体を確認できます。",
                discord.Color.green(),
            ))
            return

        embed = create_embed(
            "🧭 推奨設定の一括適用",
            "以下を実行します。**既存の設定は上書きしません**（未設定の項目だけ埋めます）。\n\n"
            + "\n".join(f"{i}. {p}" for i, p in enumerate(plan, 1)),
            discord.Color.gold(),
        )
        embed.set_footer(text="URLフィルタなど誤爆しうる機能は自動では有効化しません")

        view = ConfirmView(ctx.author.id, label="✅ 適用する", timeout=60)
        msg = await ctx.send(embed=embed, view=view)
        await view.wait()
        if view.confirmed is not True:
            return

        done: list[str] = []
        failed: list[str] = []

        # ① チャンネル作成
        if need_ch:
            try:
                overwrites = {
                    ctx.guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    ctx.guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True),
                }
                category = await ctx.guild.create_category(
                    "Akril ログ", overwrites=overwrites, reason="Akril: 初期設定")
                for key in need_ch:
                    ch = await ctx.guild.create_text_channel(
                        f"akril-{key.replace('_', '-')}", category=category,
                        reason="Akril: 初期設定")
                    gd["channels"][key] = ch.id
                    done.append(f"{ch.mention} を作成して `{key}` に設定")
            except discord.Forbidden:
                failed.append("チャンネル作成（権限不足）")
            except discord.HTTPException as e:
                failed.append(f"チャンネル作成（{e}）")

        # ② トグル有効化
        for t in toggles:
            gd["toggles"][t] = True
            done.append(f"`{t}` を有効化")

        # data.json へ保存（bot.py の data_store を経由）
        try:
            main = get_main_module()
            save_json("data.json", getattr(main, "data_store", {}))
        except Exception as e:
            failed.append(f"設定の保存（{e}）")

        # ③ スナップショット
        if need_snap:
            try:
                from update.perm_snapshot import save_snapshot
                save_snapshot(ctx.guild, manual=True)
                done.append("権限スナップショットを取得")
            except Exception as e:
                failed.append(f"スナップショット取得（{e}）")

        result = create_embed(
            "✅ 適用しました" if not failed else "⚠️ 一部だけ適用しました",
            "\n".join(f"・{d}" for d in done) or "適用された項目はありません。",
            discord.Color.green() if not failed else discord.Color.orange(),
        )
        if failed:
            result.add_field(name="失敗した項目", value="\n".join(f"・{f}" for f in failed), inline=False)
        result.add_field(
            name="次にやること",
            value="`!setup` で残りの項目を確認してください。\n"
                  "特に **認証ロール** と **セキュリティログch** は手動設定が必要です。",
            inline=False,
        )
        await msg.reply(embed=result)

    @setup_cmd.error
    async def setup_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=create_embed(
                "🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerSetup(bot))
    print(f"[ServerSetup] セットアップ診断を読み込みました（診断項目 {len(CHECKS)} 件）")
