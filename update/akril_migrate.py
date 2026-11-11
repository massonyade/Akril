"""
Akril — 機能引き継ぎシステム
Akrilの設定・データを別サーバーへ引き継ぐ。
エクスポート・インポート: 管理者

引き継ぎ対象（format_version 2 で大幅に拡張）:

  個別に処理しているもの:
    data.json          → モジュールON/OFF・チャンネル・ロール設定
    security_config    → セキュリティ設定
    warn_records       → 警告設定・レコード
    ban_list           → 自動BANリスト
    bump_data          → Bump通知設定
    kuzi_data          → おみくじ設定
    member_limit       → 人数制限設定
    dashboard_data     → ダッシュボード設定
    errlog_config      → エラーログ設定

  EXTRA_CONFIGS で宣言的に引き継ぐもの（v4 対応で追加）:
    guard_config / admin_watch_config / join_guard_config / ai_chat_config /
    economy_link / welcome_config / nsfw_config / earthquake_config /
    achievement_data / shop_data / farm_data / lottery_data /
    economy（コイン残高）/ blackjack_data / vcinfo_data / tts_config

チャンネル・ロールは **ID ではなく名前** で保存し、引き継ぎ先で同名のものに
繋ぎ直す。見つからなければ None にして、未マッチ件数を報告する。

**過去のメンバーへの招待送信などは一切行わない。** 設定とデータのみを移す。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import discord
from discord.ext import commands

from utils import create_embed, read_json_or_bak, write_json_atomic, is_owner_id

UPD_DIR  = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(UPD_DIR)

# 各JSONファイルのパス
_P = {
    "data":      os.path.join(BASE_DIR, "data.json"),
    "security":  os.path.join(UPD_DIR,  "security_config.json"),
    "warn":      os.path.join(UPD_DIR,  "warn_records.json"),
    "ban":       os.path.join(UPD_DIR,  "ban_list.json"),
    "bump":      os.path.join(UPD_DIR,  "bump_data.json"),
    "kuzi":      os.path.join(UPD_DIR,  "kuzi_data.json"),
    "limit":     os.path.join(UPD_DIR,  "member_limit.json"),
    "dashboard": os.path.join(UPD_DIR,  "dashboard_data.json"),
    "errlog":    os.path.join(UPD_DIR,  "errlog_config.json"),
}

JST = timezone(timedelta(hours=9))

# ══════════════════════════════════════════════════════════════════
# 追加で引き継ぐ設定（v4 対応で拡張）
#
# 上の _P は個別にコードを書いて引き継いでいるもの。
# こちらは「ギルドIDをキーに持つ JSON」を宣言だけで引き継げるようにした登録簿。
# 新しい機能を足したらここに1行足すだけで移行対象に入る。
#
#   file         : update/ 内のファイル名
#   label        : 結果表示に使う名前
#   ch_keys      : チャンネルIDを持つキー（名前で解決し直す）
#   ch_list_keys : チャンネルIDのリストを持つキー
#   role_keys    : ロールIDを持つキー
#   role_paths   : 入れ子の中にあるロールID（"*" は全要素）
#   drop         : 引き継がないキー（旧サーバー固有の履歴・実体参照）
# ══════════════════════════════════════════════════════════════════
EXTRA_CONFIGS: list[dict[str, Any]] = [
    # ── v4 で追加された設定（従来まったく引き継げていなかった）──
    {"file": "guard_config.json",       "label": "コマンドガード"},
    {"file": "admin_watch_config.json", "label": "管理者監視"},
    {"file": "join_guard_config.json",  "label": "参加時ガード",
     "drop": ["log"]},                       # 旧サーバーの参加判定履歴は持ち込まない
    {"file": "ai_chat_config.json",     "label": "AIチャットのモード指定"},
    {"file": "economy_link.json",       "label": "活動報酬・特典",
     "drop": ["owned"]},                     # 買った特典は旧サーバーのロール/VCを指すので無効

    # ── v3 以前からあるが引き継ぎ対象から漏れていた設定 ──
    {"file": "welcome_config.json",     "label": "ウェルカムメッセージ",
     "ch_keys": ["channel_id"]},
    {"file": "nsfw_config.json",        "label": "NSFWフィルター",
     "ch_keys": ["log_channel_id"], "ch_list_keys": ["exempt_channel_ids"]},
    {"file": "earthquake_config.json",  "label": "地震・津波速報",
     "ch_keys": ["channel_id"]},
    {"file": "achievement_data.json",   "label": "実績",
     "ch_keys": ["notify_channel"]},
    {"file": "shop_data.json",          "label": "ロールショップ",
     "role_paths": [("items", "*", "role_id")]},
    {"file": "farm_data.json",          "label": "畑"},
    {"file": "lottery_data.json",       "label": "宝くじ"},
    {"file": "economy.json",            "label": "コイン残高"},
    {"file": "blackjack_data.json",     "label": "ブラックジャック成績"},
    {"file": "vcinfo_data.json",        "label": "VC統計"},
    {"file": "tts_config.json",         "label": "読み上げ設定",
     "drop": ["utau_permissions", "aivoice_permitted"]},
]

# 引き継がないもの（意図的に除外）
#   stock_data.json      … 市場シミュレーションの実行時状態。新サーバーで新規に始まる
#   audit_timeline.json  … 旧サーバーの監査ログ
#   image_archive_*      … ローカルの保存パスに依存
#   gmail_config.json    … ギルド単位ではなく個人の設定
#   snapshots/           … 旧サーバーのロールID前提のため復元しても意味がない




def _extra_path(filename: str) -> str:
    return os.path.join(UPD_DIR, filename)


def _rj_at(path: str) -> dict:
    return read_json_or_bak(path, {})


def _wj_at(path: str, data: dict) -> None:
    write_json_atomic(path, data, indent=4)


def _walk(obj: Any, path: tuple, fn) -> None:
    """path の末端に fn を適用して置き換える。"*" は dict/list の全要素を辿る。"""
    if not path:
        return
    head, rest = path[0], path[1:]
    if head == "*":
        items = (obj.values() if isinstance(obj, dict)
                 else obj if isinstance(obj, list) else [])
        for v in items:
            _walk(v, rest, fn)
        return
    if not isinstance(obj, dict) or head not in obj:
        return
    if rest:
        _walk(obj[head], rest, fn)
    else:
        obj[head] = fn(obj[head])


# ── ファイルI/O ───────────────────────────────────────────────────
def _rj(key: str) -> dict:
    p = _P[key]
    return read_json_or_bak(p, {})

def _wj(key: str, data: dict) -> None:
    os.makedirs(os.path.dirname(_P[key]), exist_ok=True)
    write_json_atomic(_P[key], data, indent=4)

def _migrate_path(guild_id: int) -> str:
    return os.path.join(UPD_DIR, f"migrate_{guild_id}.json")

def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")


# ── チャンネル・ロール 名前引き引き ──────────────────────────────────
def _ch_ref(guild: discord.Guild, ch_id: int | None) -> dict | None:
    """チャンネルIDを {id, name} 形式で保存"""
    if not ch_id:
        return None
    ch = guild.get_channel(ch_id)
    return {"id": ch_id, "name": ch.name if ch else None}

def _role_ref(guild: discord.Guild, role_id: int | None) -> dict | None:
    """ロールIDを {id, name} 形式で保存"""
    if not role_id:
        return None
    r = guild.get_role(role_id)
    return {"id": role_id, "name": r.name if r else None}

def _role_refs(guild: discord.Guild, role_ids: list) -> list:
    return [ref for rid in role_ids if (ref := _role_ref(guild, int(rid)))]

def _resolve_ch(guild: discord.Guild, ref: dict | None) -> int | None:
    """名前でチャンネルを探してIDを返す"""
    if not ref:
        return None
    name = ref.get("name")
    if not name:
        return None
    for ch in guild.channels:
        if ch.name.lower() == name.lower():
            return ch.id
    return None

def _resolve_role(guild: discord.Guild, ref: dict | None) -> int | None:
    """名前でロールを探してIDを返す"""
    if not ref:
        return None
    name = ref.get("name")
    if not name:
        return None
    for r in guild.roles:
        if r.name.lower() == name.lower():
            return r.id
    return None

def _resolve_roles(guild: discord.Guild, refs: list) -> list:
    return [rid for ref in refs if (rid := _resolve_role(guild, ref))]


# ══════════════════════════════════════════════════════════════════
# エクスポート
# ══════════════════════════════════════════════════════════════════
def _scrub_tts(cfg: dict) -> dict:
    """読み上げ設定から、持ち出してはいけないものを落とす。

    プライベートボイスの許可・設定がサーバーをまたいで移植されると、
    許可していないサーバーで使われてしまう。引き継ぎの対象外にする。
    廃止した UTAU の話者ID（1000番台）もここで既定へ倒す。
    """
    try:
        from update._voice_private import LEGACY_ID_MIN
    except Exception:  # noqa: BLE001
        LEGACY_ID_MIN = 1000
    cfg.pop("utau_permissions", None)
    cfg.pop("aivoice_permitted", None)
    default_id = cfg.get("speaker_id", 3)
    for sp in (cfg.get("user_speakers") or {}).values():
        if not isinstance(sp, dict):
            continue
        sp.pop("aivoice_preset", None)
        sp.pop("voice_token", None)
        if int(sp.get("speaker_id", -1)) >= LEGACY_ID_MIN:
            sp["speaker_id"]   = default_id
            sp["speaker_name"] = cfg.get("speaker_name", "ずんだもん")
            sp["style_name"]   = cfg.get("style_name", "ノーマル")
    return cfg


def _export_extra(guild: discord.Guild) -> dict[str, Any]:
    """EXTRA_CONFIGS に登録された設定を、チャンネル/ロールを名前に置き換えて取り出す。"""
    gid = str(guild.id)
    out: dict[str, Any] = {}
    for spec in EXTRA_CONFIGS:
        raw = _rj_at(_extra_path(spec["file"])).get(gid)
        if not raw:
            continue
        cfg = json.loads(json.dumps(raw, ensure_ascii=False))   # 深いコピー
        for k in spec.get("drop", []):
            cfg.pop(k, None)
        for k in spec.get("ch_keys", []):
            if k in cfg:
                cfg[k] = _ch_ref(guild, cfg[k])
        for k in spec.get("ch_list_keys", []):
            if k in cfg:
                cfg[k] = [_ch_ref(guild, c) for c in (cfg[k] or [])]
        for k in spec.get("role_keys", []):
            if k in cfg:
                cfg[k] = _role_ref(guild, cfg[k])
        for path in spec.get("role_paths", []):
            _walk(cfg, path, lambda v: _role_ref(guild, v))
        if spec["file"] == "tts_config.json":
            cfg = _scrub_tts(cfg)
        out[spec["file"]] = cfg
    return out


def _import_extra(guild: discord.Guild, extra: dict[str, Any]) -> dict[str, Any]:
    """_export_extra で書き出したものを、このサーバーのIDに解決し直して書き戻す。"""
    gid = str(guild.id)
    applied: list[str] = []
    unmatched = 0
    for spec in EXTRA_CONFIGS:
        cfg = (extra or {}).get(spec["file"])
        if not cfg:
            continue
        cfg = json.loads(json.dumps(cfg, ensure_ascii=False))

        def _ch(ref):
            nonlocal unmatched
            cid = _resolve_ch(guild, ref)
            if ref and ref.get("name") and not cid:
                unmatched += 1
            return cid

        def _rl(ref):
            nonlocal unmatched
            rid = _resolve_role(guild, ref)
            if ref and ref.get("name") and not rid:
                unmatched += 1
            return rid

        for k in spec.get("ch_keys", []):
            if k in cfg:
                cfg[k] = _ch(cfg[k])
        for k in spec.get("ch_list_keys", []):
            if k in cfg:
                cfg[k] = [c for c in (_ch(r) for r in (cfg[k] or [])) if c]
        for k in spec.get("role_keys", []):
            if k in cfg:
                cfg[k] = _rl(cfg[k])
        for path in spec.get("role_paths", []):
            _walk(cfg, path, _rl)

        if spec["file"] == "tts_config.json":
            cfg = _scrub_tts(cfg)   # 古いエクスポートを取り込むときの保険
        path = _extra_path(spec["file"])
        whole = _rj_at(path)
        whole[gid] = cfg          # ルートの他キー（tts_config の aivoice_dll 等）は残す
        _wj_at(path, whole)
        applied.append(spec["label"])
    return {"applied": applied, "unmatched": unmatched}


def _may_import(ctx: commands.Context, export_id: int) -> bool:
    """このエクスポートを取り込んでよい人か。

    引き継ぎは「同じ人が引っ越す」ための機能なので、
    **作成元サーバーでも管理者であること**を条件にする。
    作成元がこのサーバー自身のとき、制作者のときは通す。
    作成元を確認できない（Akril が居ない）ときは通さない。
    """
    if is_owner_id(ctx.author.id):
        return True
    if ctx.guild and int(export_id) == ctx.guild.id:
        return True
    src = ctx.bot.get_guild(int(export_id))
    if src is None:
        return False
    m = src.get_member(ctx.author.id)
    return bool(m and m.guild_permissions.administrator)



def _export(guild: discord.Guild) -> dict[str, Any]:
    gid = str(guild.id)
    d: dict[str, Any] = {
        "source_guild_id":   guild.id,
        "source_guild_name": guild.name,
        "exported_at":       _now(),
        "format_version":    1,
    }

    # ── data.json ──
    main = _rj("data").get(gid, {})
    d["toggles"]  = dict(main.get("toggles", {}))
    raw_ch        = main.get("channels", {})
    d["channels"] = {k: _ch_ref(guild, v) for k, v in raw_ch.items()}
    raw_roles     = main.get("roles", {})
    d["roles"]    = {k: _role_ref(guild, v) for k, v in raw_roles.items()}

    # ── security_config.json ──
    sec_file  = _rj("security")
    sec_guild = sec_file.get("guilds", {}).get(gid, {})
    sec_exp: dict[str, Any] = {}
    ch_keys  = {"security_log_channel_id", "honeypot_channel_id"}
    rol_keys = {"immune_role_ids", "url_bypass_role_ids", "trusted_role_ids"}
    for k, v in sec_guild.items():
        if k in ch_keys:
            sec_exp[k] = _ch_ref(guild, v)
        elif k in rol_keys:
            sec_exp[k] = _role_refs(guild, v or [])
        else:
            sec_exp[k] = v
    d["security"] = sec_exp

    # ── warn_records.json ──
    warn = _rj("warn").get(gid, {})
    ws   = dict(warn.get("settings", {}))
    d["warn"] = {
        "settings":    {k: v for k, v in ws.items() if k != "log_channel_id"},
        "log_channel": _ch_ref(guild, ws.get("log_channel_id")),
        "users":       warn.get("users", {}),
    }

    # ── ban_list.json ──
    d["ban_list"] = _rj("ban").get(gid, {}).get("entries", [])

    # ── bump_data.json ──
    bump = _rj("bump").get(gid, {})
    d["bump"] = {
        "enabled":      False,    # 新サーバーでは手動でONにする
        "channel":      _ch_ref(guild, bump.get("channel_id")),
        "mention_type": bump.get("mention_type"),
        "mention":      _role_ref(guild, bump.get("mention_id"))
                        if bump.get("mention_type") == "role"
                        else {"id": bump.get("mention_id"), "name": None},
    }

    # ── kuzi_data.json ──
    kuzi = _rj("kuzi").get(gid, {})
    d["kuzi"] = {"daily_limit": kuzi.get("daily_limit", 1)}

    # ── member_limit.json ──
    lim = _rj("limit").get(gid, {})
    d["member_limit"] = {
        "limit":   lim.get("limit"),
        "enabled": False,          # 新サーバーでは手動でONにする
        "message": lim.get("message"),
    }

    # ── dashboard_data.json ──
    dash = _rj("dashboard").get(gid, {})
    d["dashboard"] = {
        "enabled": False,          # 新サーバーでは手動でONにする
        "channel": _ch_ref(guild, dash.get("channel_id")),
    }

    # ── errlog_config.json ──
    errlog = _rj("errlog").get(gid, {})
    d["errlog"] = {
        "channel":  _ch_ref(guild, errlog.get("log_channel_id")),
        "suppress": errlog.get("suppress", []),
    }

    # ── EXTRA_CONFIGS（v4 対応で追加した設定群）──
    d["extra"] = _export_extra(guild)
    d["format_version"] = 2

    return d


# ══════════════════════════════════════════════════════════════════
# インポート
# ══════════════════════════════════════════════════════════════════
def _import(guild: discord.Guild, data: dict[str, Any]) -> dict[str, int]:
    gid   = str(guild.id)
    stats: dict[str, Any] = {k: 0 for k in (
        "toggles", "channels", "roles", "security", "warn", "ban", "bump",
        "kuzi", "limit", "dashboard", "errlog", "extra",
        "unmatched_ch", "unmatched_role")}
    stats["extra_labels"] = []

    # ── data.json: toggles ──
    main = _rj("data")
    main.setdefault(gid, {})
    if data.get("toggles"):
        main[gid]["toggles"] = dict(data["toggles"])
        stats["toggles"] = len(data["toggles"])

    # ── data.json: channels ──
    new_channels: dict[str, int | None] = {}
    for k, ref in (data.get("channels") or {}).items():
        cid = _resolve_ch(guild, ref)
        new_channels[k] = cid
        if ref and ref.get("name"):
            if cid: stats["channels"] += 1
            else:   stats["unmatched_ch"] += 1
    main[gid]["channels"] = new_channels

    # ── data.json: roles ──
    new_roles: dict[str, int | None] = {}
    for k, ref in (data.get("roles") or {}).items():
        rid = _resolve_role(guild, ref)
        new_roles[k] = rid
        if ref and ref.get("name"):
            if rid: stats["roles"] += 1
            else:   stats["unmatched_role"] += 1
    main[gid]["roles"] = new_roles
    _wj("data", main)

    # ── security_config.json ──
    sec_file = _rj("security")
    sec_file.setdefault("guilds", {})
    new_sec: dict[str, Any] = {}
    ch_keys  = {"security_log_channel_id", "honeypot_channel_id"}
    rol_keys = {"immune_role_ids", "url_bypass_role_ids", "trusted_role_ids"}
    for k, v in (data.get("security") or {}).items():
        if k in ch_keys:
            cid = _resolve_ch(guild, v)
            new_sec[k] = cid
            if v and v.get("name"):
                if cid: stats["security"] += 1
                else:   stats["unmatched_ch"] += 1
        elif k in rol_keys:
            rids = _resolve_roles(guild, v or [])
            new_sec[k] = rids
            stats["security"] += len(rids)
        else:
            new_sec[k] = v
            stats["security"] += 1
    sec_file["guilds"][gid] = new_sec
    _wj("security", sec_file)

    # ── warn_records.json ──
    warn_file = _rj("warn")
    warn_file.setdefault(gid, {"settings": {}, "users": {}})
    ws = dict(data.get("warn", {}).get("settings", {}))
    log_ch = _resolve_ch(guild, data.get("warn", {}).get("log_channel"))
    ws["log_channel_id"] = log_ch
    warn_file[gid]["settings"] = ws
    warn_file[gid]["users"]    = data.get("warn", {}).get("users", {})
    _wj("warn", warn_file)
    stats["warn"] = len(warn_file[gid]["users"])

    # ── ban_list.json ──
    ban_file = _rj("ban")
    ban_file.setdefault(gid, {"entries": []})
    ban_file[gid]["entries"] = data.get("ban_list", [])
    _wj("ban", ban_file)
    stats["ban"] = len(ban_file[gid]["entries"])

    # ── bump_data.json ──
    bump_file = _rj("bump")
    bump_d    = data.get("bump", {})
    ch_id     = _resolve_ch(guild, bump_d.get("channel"))
    mt        = bump_d.get("mention_type")
    mid       = (_resolve_role(guild, bump_d.get("mention"))
                 if mt == "role" else
                 (bump_d.get("mention") or {}).get("id"))
    bump_file[gid] = {
        "enabled":         False,
        "channel_id":      ch_id,
        "mention_type":    mt,
        "mention_id":      mid,
        "next_notify_at":  None,
    }
    _wj("bump", bump_file)
    stats["bump"] = 1

    # ── kuzi_data.json ──
    kuzi_file = _rj("kuzi")
    kuzi_file.setdefault(gid, {})
    kuzi_file[gid]["daily_limit"] = data.get("kuzi", {}).get("daily_limit", 1)
    kuzi_file[gid].setdefault("draws", {})
    _wj("kuzi", kuzi_file)
    stats["kuzi"] = 1

    # ── member_limit.json ──
    lim_file = _rj("limit")
    ld       = data.get("member_limit", {})
    lim_file[gid] = {
        "limit":   ld.get("limit"),
        "enabled": False,
        "message": ld.get("message"),
    }
    _wj("limit", lim_file)
    stats["limit"] = 1

    # ── dashboard_data.json ──
    dash_file = _rj("dashboard")
    dd        = data.get("dashboard", {})
    ch_id     = _resolve_ch(guild, dd.get("channel"))
    dash_file[gid] = {
        "enabled":     False,
        "channel_id":  ch_id,
        "message_ids": [],
    }
    _wj("dashboard", dash_file)
    stats["dashboard"] = 1

    # ── errlog_config.json ──
    err_file = _rj("errlog")
    ed       = data.get("errlog", {})
    ch_id    = _resolve_ch(guild, ed.get("channel"))
    err_file[gid] = {
        "log_channel_id": ch_id,
        "suppress":       ed.get("suppress", []),
    }
    _wj("errlog", err_file)
    stats["errlog"] = 1

    # ── EXTRA_CONFIGS ──
    ex = _import_extra(guild, data.get("extra") or {})
    stats["extra"]           = len(ex["applied"])
    stats["extra_labels"]    = ex["applied"]
    stats["unmatched_ch"]   += ex["unmatched"]

    return stats


# ── 確認View ──────────────────────────────────────────────────────
class ConfirmView(discord.ui.View):
    def __init__(self, author_id: int) -> None:
        super().__init__(timeout=30)
        self.confirmed = None
        self.author_id = author_id

    async def interaction_check(self, i: discord.Interaction) -> bool:
        if i.user.id != self.author_id:
            await i.response.send_message("操作できません。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="✅ 引き継ぎ実行", style=discord.ButtonStyle.success)
    async def yes(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        self.confirmed = True
        for c in self.children: c.disabled = True
        await i.response.edit_message(view=self)
        self.stop()

    @discord.ui.button(label="❌ キャンセル", style=discord.ButtonStyle.secondary)
    async def no(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        self.confirmed = False
        for c in self.children: c.disabled = True
        await i.response.edit_message(
            embed=create_embed("↩️ キャンセル", "引き継ぎをキャンセルしました。", discord.Color.dark_gray()),
            view=self,
        )
        self.stop()

    async def on_timeout(self) -> None:
        self.confirmed = False
        for c in self.children: c.disabled = True
        self.stop()


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class AkrilMigrate(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    @commands.group(name="akrilmove", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def akrilmove(self, ctx: commands.Context) -> None:
        files   = [f for f in os.listdir(UPD_DIR) if f.startswith("migrate_") and f.endswith(".json")]
        await ctx.send(embed=discord.Embed(
            title="🔄 Akril 機能引き継ぎ — ヘルプ",
            description=(
                "Akrilの設定・データを別サーバーへ引き継ぎます。\n\n"
                "**`!akrilmove export`** — このサーバーの設定をエクスポート\n"
                "**`!akrilmove import <エクスポートID>`** — 設定をこのサーバーに引き継ぎ\n"
                "**`!akrilmove list`** — エクスポート一覧を表示\n"
                "**`!akrilmove info <エクスポートID>`** — エクスポートの詳細を確認\n"
                "**`!akrilmove delete <エクスポートID>`** — エクスポートを削除\n\n"
                "💡 チャンネル・ロールは **名前で照合** して引き継ぎます。\n"
                f"💾 現在のエクスポート数: **{len(files)}件**"
            ),
            color=discord.Color.blurple(),
        ))

    # ── export ────────────────────────────────────────────────────
    @akrilmove.command(name="export")
    @commands.has_permissions(administrator=True)
    async def akrilmove_export(self, ctx: commands.Context) -> None:
        """現在のサーバーの設定をエクスポートする"""
        prog = await ctx.send(embed=self._e("⏳ エクスポート中...", "設定を収集しています。", discord.Color.blurple()))
        try:
            data = _export(ctx.guild)
        except Exception as e:
            await prog.edit(embed=self._e("❌ エクスポート失敗", f"`{e}`", discord.Color.red()))
            return

        path = _migrate_path(ctx.guild.id)
        write_json_atomic(path, data, indent=2)

        size_kb = os.path.getsize(path) / 1024
        embed   = discord.Embed(title="✅ エクスポート完了", color=discord.Color.green())
        embed.add_field(name="エクスポートID", value=f"`{ctx.guild.id}`",       inline=True)
        embed.add_field(name="保存日時",       value=data["exported_at"],       inline=True)
        embed.add_field(name="ファイルサイズ", value=f"{size_kb:.1f} KB",       inline=True)
        embed.add_field(name="トグル設定",     value=f"{len(data.get('toggles', {}))}個",        inline=True)
        embed.add_field(name="セキュリティ設定",value=f"{len(data.get('security', {}))}項目",   inline=True)
        embed.add_field(name="警告レコード",   value=f"{len(data.get('warn', {}).get('users', {}))}人分", inline=True)
        embed.add_field(name="自動BANリスト",  value=f"{len(data.get('ban_list', []))}件",      inline=True)
        embed.set_footer(text="引き継ぎ先で !akrilmove import を実行してください")
        await prog.edit(embed=embed)

    # ── import ────────────────────────────────────────────────────
    @akrilmove.command(name="import")
    @commands.has_permissions(administrator=True)
    async def akrilmove_import(self, ctx: commands.Context, export_id: int) -> None:
        """エクスポートされた設定をこのサーバーに引き継ぐ"""
        path = _migrate_path(export_id)
        if not os.path.exists(path):
            await ctx.send(embed=self._e("❌ 見つかりません", f"エクスポートID `{export_id}` が見つかりません。\n`!akrilmove list` で一覧を確認してください。", discord.Color.red()))
            return

        # 取り込めるのは「自分が管理者であるサーバー」の設定だけ。
        # これが無いと、他人のサーバーの設定を誰でも引き込めてしまう。
        if not _may_import(ctx, export_id):
            await ctx.send(embed=self._e(
                "🔒 取り込めません",
                "このエクスポートの作成元サーバーで、あなたが管理者である必要があります。\n"
                "引き継ぎ元のサーバーで `!akrilmove export` を実行してから、"
                "同じアカウントでこのサーバーの `!akrilmove import` を実行してください。",
                discord.Color.red()))
            return

        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        # 引き継ぎ内容のプレビュー
        toggles   = data.get("toggles", {})
        sec       = data.get("security", {})
        warn_u    = data.get("warn", {}).get("users", {})
        ban_e     = data.get("ban_list", [])
        channels  = {k: v for k, v in data.get("channels", {}).items() if v and v.get("name")}
        roles     = {k: v for k, v in data.get("roles", {}).items() if v and v.get("name")}

        # チャンネル照合可否チェック（プレビュー）
        ch_ok   = sum(1 for ref in channels.values() if _resolve_ch(ctx.guild, ref))
        ch_ng   = len(channels) - ch_ok
        role_ok = sum(1 for ref in roles.values() if _resolve_role(ctx.guild, ref))
        role_ng = len(roles) - role_ok

        confirm = discord.Embed(
            title="🔄 Akril 機能引き継ぎの確認",
            description=(
                f"**エクスポート元:** {data.get('source_guild_name', '不明')}\n"
                f"**エクスポート日時:** {data.get('exported_at', '不明')}\n\n"
                "以下の設定をこのサーバーに引き継ぎます。"
            ),
            color=discord.Color.blurple(),
        )
        confirm.add_field(name="🔘 トグル設定",     value=f"{len(toggles)}個", inline=True)
        confirm.add_field(name="🛡️ セキュリティ",   value=f"{len(sec)}項目",  inline=True)
        confirm.add_field(name="⚠️ 警告レコード",   value=f"{len(warn_u)}人分",inline=True)
        confirm.add_field(name="🔨 自動BANリスト",  value=f"{len(ban_e)}件",  inline=True)
        confirm.add_field(
            name="📣 チャンネル照合",
            value=f"✅ {ch_ok}個マッチ / ❌ {ch_ng}個未マッチ",
            inline=True,
        )
        confirm.add_field(
            name="🎭 ロール照合",
            value=f"✅ {role_ok}個マッチ / ❌ {role_ng}個未マッチ",
            inline=True,
        )
        if ch_ng or role_ng:
            confirm.add_field(
                name="⚠️ 注意",
                value="未マッチのチャンネル・ロールは `None` として保存されます。\n引き継ぎ後に手動で再設定してください。",
                inline=False,
            )
        confirm.add_field(
            name="📋 引き継ぎ後の状態",
            value="Bump通知・人数制限・ダッシュボードは**無効状態**で引き継がれます。\n必要に応じて手動で有効化してください。",
            inline=False,
        )
        confirm.set_footer(text="30秒以内に選択してください")

        view = ConfirmView(ctx.author.id)
        msg  = await ctx.send(embed=confirm, view=view)
        await view.wait()
        if not view.confirmed:
            return

        try:
            stats = _import(ctx.guild, data)
        except Exception as e:
            await msg.edit(embed=self._e("❌ 引き継ぎ中にエラー", f"`{e}`", discord.Color.red()))
            return

        result = discord.Embed(
            title="✅ 引き継ぎ完了",
            description=f"**{data.get('source_guild_name', '不明')}** の設定をこのサーバーに引き継ぎました。",
            color=discord.Color.green(),
        )
        result.add_field(name="✅ トグル設定",     value=f"{stats['toggles']}個",  inline=True)
        result.add_field(name="✅ チャンネル",     value=f"{stats['channels']}個", inline=True)
        result.add_field(name="✅ ロール",         value=f"{stats['roles']}個",    inline=True)
        result.add_field(name="✅ セキュリティ",   value=f"{stats['security']}項目",inline=True)
        result.add_field(name="✅ 警告レコード",   value=f"{stats['warn']}人分",   inline=True)
        result.add_field(name="✅ 自動BANリスト",  value=f"{stats['ban']}件",      inline=True)
        if stats.get("extra"):
            labels = stats.get("extra_labels") or []
            result.add_field(
                name=f"✅ 追加設定（{stats['extra']}種）",
                value=("・" + "\n・".join(labels[:20])) if labels else "なし",
                inline=False,
            )
        if stats["unmatched_ch"] or stats["unmatched_role"]:
            result.add_field(
                name="⚠️ 未マッチ",
                value=f"チャンネル: {stats['unmatched_ch']}個 / ロール: {stats['unmatched_role']}個\n`!settings` で再設定してください。",
                inline=False,
            )
        result.add_field(
            name="💡 手動で有効化が必要なもの",
            value="Bump通知 → `!bump on`\n人数制限 → `!limit on`\nダッシュボード → `!dashboard setup`",
            inline=False,
        )
        result.set_footer(text=_now() + " JST  |  Akril 機能引き継ぎ")
        await msg.edit(embed=result, view=view)

    # ── list ──────────────────────────────────────────────────────
    @akrilmove.command(name="list")
    @commands.has_permissions(administrator=True)
    async def akrilmove_list(self, ctx: commands.Context) -> None:
        files = [f for f in os.listdir(UPD_DIR) if f.startswith("migrate_") and f.endswith(".json")]
        if not files:
            await ctx.send(embed=self._e("📭 エクスポートなし", "`!akrilmove export` で作成してください。", discord.Color.dark_gray()))
            return
        lines = []
        for fn in sorted(files):
            eid = fn.replace("migrate_", "").replace(".json", "")
            try:
                with open(os.path.join(UPD_DIR, fn), "r", encoding="utf-8") as f:
                    d = json.load(f)
                size_kb = os.path.getsize(os.path.join(UPD_DIR, fn)) / 1024
                lines.append(f"**ID: `{eid}`** — {d.get('source_guild_name', '不明')}\n保存: {d.get('exported_at', '不明')}　{size_kb:.0f}KB")
            except Exception:
                lines.append(f"**ID: `{eid}`** — 読み込みエラー")
        embed = discord.Embed(title=f"🔄 エクスポート一覧 ({len(files)}件)", color=discord.Color.blurple())
        for chunk in [lines[i:i+5] for i in range(0, len(lines), 5)]:
            embed.add_field(name="\u200b", value="\n\n".join(chunk), inline=False)
        await ctx.send(embed=embed)

    # ── info ──────────────────────────────────────────────────────
    @akrilmove.command(name="info")
    @commands.has_permissions(administrator=True)
    async def akrilmove_info(self, ctx: commands.Context, export_id: int) -> None:
        path = _migrate_path(export_id)
        if not os.path.exists(path):
            await ctx.send(embed=self._e("❌ 見つかりません", f"エクスポートID `{export_id}` が見つかりません。", discord.Color.red()))
            return
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        size_kb = os.path.getsize(path) / 1024
        tg      = d.get("toggles", {})
        on_cnt  = sum(1 for v in tg.values() if v)
        off_cnt = len(tg) - on_cnt
        embed   = discord.Embed(
            title=f"📋 エクスポート詳細 — {d.get('source_guild_name', '不明')}",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="エクスポートID",   value=f"`{export_id}`",                       inline=True)
        embed.add_field(name="保存日時",         value=d.get("exported_at", "不明"),           inline=True)
        embed.add_field(name="ファイルサイズ",   value=f"{size_kb:.1f} KB",                    inline=True)
        embed.add_field(name="トグル ON",        value=f"{on_cnt}個",                           inline=True)
        embed.add_field(name="トグル OFF",       value=f"{off_cnt}個",                          inline=True)
        embed.add_field(name="セキュリティ設定", value=f"{len(d.get('security', {}))}項目",    inline=True)
        embed.add_field(name="警告レコード",     value=f"{len(d.get('warn', {}).get('users', {}))}人分", inline=True)
        embed.add_field(name="自動BANリスト",    value=f"{len(d.get('ban_list', []))}件",      inline=True)
        embed.add_field(name="チャンネル設定",   value=f"{len(d.get('channels', {}))}個",      inline=True)
        # トグル状態を一覧表示
        tg_lines = [f"{'🟢' if v else '🔴'} {k}" for k, v in tg.items()]
        if tg_lines:
            embed.add_field(name="トグル状態", value="\n".join(tg_lines), inline=False)
        await ctx.send(embed=embed)

    # ── delete ────────────────────────────────────────────────────
    @akrilmove.command(name="delete")
    @commands.has_permissions(administrator=True)
    async def akrilmove_delete(self, ctx: commands.Context, export_id: int) -> None:
        path = _migrate_path(export_id)
        if not os.path.exists(path):
            await ctx.send(embed=self._e("❌ 見つかりません", f"エクスポートID `{export_id}` が見つかりません。", discord.Color.red()))
            return
        os.remove(path)
        await ctx.send(embed=self._e("🗑️ 削除完了", f"エクスポート `{export_id}` を削除しました。", discord.Color.green()))

    # ── エラーハンドラ ────────────────────────────────────────────
    @akrilmove.error
    async def akrilmove_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e("🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._e("❌ 引数エラー", "`!akrilmove` でヘルプを確認してください。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AkrilMigrate(bot))
    print("[AkrilMigrate] 機能引き継ぎシステムを読み込みました")