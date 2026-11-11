"""
Akril — ボタン式認証システム v2

2026-09-10 に全面改修。旧版は「ボタンを押す → ロール付与」だけで、
押す以外の障壁が無く、記録も残らず、custom_id が全サーバー共通の固定値だった。

── 直した4点 ──────────────────────────────────────────────────────
① custom_id をサーバーごと・パネルごとのランダム値にした。
   旧: 全サーバー共通の "akril:auth:verify"。ソースに書かれているので
       荒らしツールに直接埋め込めた。
   新: "akril:auth:<16桁のランダム>"。DynamicItem で受けるので
       パネルを貼り直すたびに変わっても動く。

② 障壁を追加した。サーバーごとに方式を選ぶ（後述の4モード）。

③ 記録を残す。誰がいつどの方式で通ったか、何回間違えたかを保存し、
   `!auth log` で見られる。監査タイムラインにも入る。

④ join_guard のリスクスコアと繋いだ。
   高リスク判定の相手は自動で通さず、管理者の承認待ちに回す。

── 障壁のモード ────────────────────────────────────────────────────
  button      … 押すだけ（旧来の挙動。互換のために残す）
  emoji       … 指示を**画像**で出し、絵文字ボタンから選ばせる（案A）
  captcha     … 歪み文字を DM に送り、DM で返答させる（案B）
  passphrase  … ルールに書いた合言葉をモーダルで入力させる（案C）

  どのモードにも「反応時間チェック」（案D）を重ねられる。
  問題を出してから答えるまでが速すぎる相手を弾く。オプションで切れる。

  指示を本文ではなく画像に描くのが要点。Discord のメッセージ本文は
  機械が読めるので、「🍎 を押して」と文字で書くと正解が漏れる。

── captcha モードと DM 通報の衝突 ──────────────────────────────────
bot.py は DM を受け取ると `handle_dm_report()` で管理者への通報として扱う。
captcha の答えを DM で受ける以上、そのままだと答えが通報として流れてしまう。
そこで bot.py 側から `handle_auth_dm()` を先に呼んでもらい、
認証セッション中の相手の DM はこちらで消費して通報に回さない。

コマンド（管理者）:
  !auth                    — 状態とヘルプ
  !auth panel [#ch]        — 認証パネルを設置（custom_id が新しくなる）
  !auth role @ロール       — 認証ロールを設定
  !auth mode <モード>      — 障壁の方式を切替
  !auth speed on|off       — 反応時間チェック（案D）の切替
  !auth wait <秒>          — 参加から認証までの最低待機時間
  !auth attempts <回数>    — 何回目の誤答で承認待ちに送るか
  !auth risk on|off        — join_guard 連動の切替
  !auth phrase <合言葉>    — 案C の合言葉
  !auth question <質問文>  — 案C の質問文
  !auth title / desc       — パネルの文面
  !auth log [ページ]       — 認証の履歴
  !auth pending            — 承認待ちの一覧
  !auth revoke @ユーザー   — 認証を取り消す
  !auth test               — 自分に対して障壁を出してみる
"""
from __future__ import annotations

import io
import os
import re
import secrets
import time
import unicodedata
from typing import Any

import discord
from discord.ext import commands, tasks

from update._captcha import (
    CODE_LEN,
    new_code,
    pick_emoji_set,
    render_code,
    render_emoji_prompt,
)
from update._lib import get_main_module
from update.audit_log import record
from update.awl import ACT_DETECT, record_action
from utils import create_embed, load_json, save_json

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "auth_config.json")

# ── モード ────────────────────────────────────────────────────────
M_BUTTON     = "button"
M_EMOJI      = "emoji"
M_CAPTCHA    = "captcha"
M_PASSPHRASE = "passphrase"
MODES = (M_BUTTON, M_EMOJI, M_CAPTCHA, M_PASSPHRASE)

MODE_LABEL = {
    M_BUTTON:     "🔘 押すだけ（障壁なし・旧来の挙動）",
    M_EMOJI:      "🖼️ 画像の指示どおり絵文字ボタンを押す（案A・摩擦ほぼゼロ）",
    M_CAPTCHA:    "🔤 歪み文字を DM で回答（案B・最も堅い）",
    M_PASSPHRASE: "📖 ルールの合言葉を入力（案C・ルールを読ませられる）",
}

CHALLENGE_TTL   = 180.0   # 問題の有効時間（秒）
EMOJI_CHOICES   = 8       # 案A の選択肢数
SESSION_SWEEP   = 60      # 期限切れセッションの掃除間隔（秒）
LOG_KEEP        = 200

DEFAULT_CONFIG: dict[str, Any] = {
    "mode":              M_EMOJI,
    "reaction_check":    True,     # 案D
    "min_reaction_sec":  1.5,      # これより速い回答は機械とみなす
    "min_join_wait_sec": 30,       # 参加から認証までの最低待機（0で無効）
    "max_attempts":      3,        # 3回目の誤答で承認待ちへ（=2回まで再挑戦）
    "risk_gate":         True,     # join_guard 連動
    "risk_deny_min":     61,       # この点数以上は自動で承認待ちへ
    "passphrase":        "",
    "passphrase_q":      "サーバーのルールに書かれている合言葉を入力してください",
    "panel_token":       "",
    "title":             "🔐 認証",
    "desc":              "",
    "log":               [],
    "pending":           {},       # user_id -> {"t":.., "name":.., "reason":..}
}


# ══════════════════════════════════════════════════════════════════
# セッション（メモリのみ。再起動で消えて構わない）
# ══════════════════════════════════════════════════════════════════
class Session:
    __slots__ = ("guild_id", "user_id", "mode", "answer", "prev_answer",
                 "issued_at", "attempts", "dm_channel_id", "choices",
                 "answer_index")

    def __init__(self, guild_id: int, user_id: int, mode: str) -> None:
        self.guild_id = guild_id
        self.user_id = user_id
        self.mode = mode
        self.answer: str = ""
        self.prev_answer: str = ""   # 出し直す前の答え。誤答に数えないため
        self.issued_at: float = time.time()
        self.attempts: int = 0
        self.dm_channel_id: int | None = None
        self.choices: list[tuple[str, str]] = []
        self.answer_index: int = -1

    @property
    def expired(self) -> bool:
        return time.time() - self.issued_at > CHALLENGE_TTL

    @property
    def elapsed(self) -> float:
        return time.time() - self.issued_at


# guild_id と user_id の両方で引けるようにする。
# DM から来たときは guild が分からないので user_id 側の索引が必要。
_sessions: dict[tuple[int, int], Session] = {}
_by_user: dict[int, tuple[int, int]] = {}


def _put(s: Session) -> None:
    key = (s.guild_id, s.user_id)
    _sessions[key] = s
    _by_user[s.user_id] = key


def _drop(guild_id: int, user_id: int) -> None:
    _sessions.pop((guild_id, user_id), None)
    if _by_user.get(user_id) == (guild_id, user_id):
        _by_user.pop(user_id, None)


def has_pending_dm(user_id: int) -> bool:
    """bot.py から参照される。DM 通報より認証を優先するかの判定。"""
    key = _by_user.get(user_id)
    if not key:
        return False
    s = _sessions.get(key)
    if not s or s.expired or s.mode != M_CAPTCHA:
        return False
    return True


# ══════════════════════════════════════════════════════════════════
# DM 認証の受け皿
# ══════════════════════════════════════════════════════════════════
# セッションはメモリのみで、CHALLENGE_TTL（既定 180 秒）で失効し、
# Akril の再起動でも消える。そこへ回答の DM が届くと has_pending_dm() が
# False を返し、bot.py がその DM を「メンバーからの通報」として
# 管理者チャンネルへ流してしまう。認証の答えが通報として晒されるうえ、
# 本人は何も起きないので詰む。
#
# そこで「この人は DM で認証している最中だった」という印だけを
# ファイルに残し、セッションが消えたあとの DM も認証側で受け止める。
PENDING_PATH = os.path.join(BASE_DIR, "auth_pending.json")
PENDING_TTL  = 6 * 3600.0   # 印の寿命（秒）
PENDING_MAX  = 8            # 1つの印で出し直せる上限
PENDING_COOLDOWN = 5.0      # 受け皿が返事をする間隔（秒）

_pending: dict[str, dict] = load_json(PENDING_PATH, {})


def _save_pending() -> None:
    save_json(PENDING_PATH, _pending)


def _prune_pending() -> None:
    now = time.time()
    dead = [k for k, v in _pending.items()
            if now - float(v.get("t", 0)) > PENDING_TTL]
    for k in dead:
        _pending.pop(k, None)
    if dead:
        _save_pending()


def _mark_pending(user_id: int, guild_id: int, *, bump: bool = False) -> None:
    """DM で問題を出したことを記録する。"""
    cur = _pending.get(str(user_id)) or {}
    n = int(cur.get("n", 0))
    _pending[str(user_id)] = {
        "g": int(guild_id),
        "t": time.time(),
        "n": n + 1 if bump else n,
        "r": float(cur.get("r", 0.0)),   # 返事の間隔は引き継ぐ
    }
    _save_pending()


def _pending_of(user_id: int) -> dict | None:
    v = _pending.get(str(user_id))
    if not v:
        return None
    if time.time() - float(v.get("t", 0)) > PENDING_TTL:
        _pending.pop(str(user_id), None)
        _save_pending()
        return None
    return v


def _clear_pending(user_id: int) -> None:
    if _pending.pop(str(user_id), None) is not None:
        _save_pending()


_CODE_SHAPE = re.compile(rf"^[A-Za-z0-9]{{{CODE_LEN}}}$")


def _looks_like_code(text: str) -> bool:
    """回答らしい見た目か。印が消えている再起動後の保険。"""
    flat = _SPACE_RE.sub("", unicodedata.normalize("NFKC", text or ""))
    return bool(_CODE_SHAPE.match(flat))


# ══════════════════════════════════════════════════════════════════
# 設定
# ══════════════════════════════════════════════════════════════════
_cfg_store: dict[str, dict] = load_json(CONFIG_PATH, {})
_cfg_dirty = False


def cfg(guild_id: int) -> dict:
    cur = _cfg_store.setdefault(str(guild_id), {})
    for k, v in DEFAULT_CONFIG.items():
        if k not in cur:
            cur[k] = (list(v) if isinstance(v, list)
                      else dict(v) if isinstance(v, dict) else v)
    return cur


def save_cfg(force: bool = False) -> None:
    global _cfg_dirty
    if _cfg_dirty or force:
        save_json(CONFIG_PATH, _cfg_store)
        _cfg_dirty = False


def touch() -> None:
    global _cfg_dirty
    _cfg_dirty = True


def _auth_role(guild: discord.Guild) -> discord.Role | None:
    """認証ロールは従来どおり data.json（bot.py の管理下）から読む。"""
    main = get_main_module()
    get_gd = getattr(main, "get_guild_data", None)
    if not get_gd:
        return None
    rid = get_gd(guild.id).get("roles", {}).get("auth_role_id")
    return guild.get_role(rid) if rid else None


def _gatekeeper(guild: discord.Guild) -> discord.TextChannel | None:
    main = get_main_module()
    get_gd = getattr(main, "get_guild_data", None)
    if not get_gd:
        return None
    cid = get_gd(guild.id).get("channels", {}).get("gatekeeper")
    ch = guild.get_channel(cid) if cid else None
    return ch if isinstance(ch, discord.TextChannel) else None


def _role_text(role: discord.Role | None, *, dm: bool = False) -> str:
    """ロールを文章に埋め込むときの表記。

    **DM の中でロールのメンション（<@&ID>）は解決できない。**
    Discord クライアントは DM チャンネルにギルドのロール情報を持たないため、
    そのまま出すと `@unknown-role` と表示される。
    captcha モードは成功通知が DM に出るので、DM では必ず名前を使う。
    サーバー内のメッセージでは従来どおりメンションのままでよい。
    """
    if role is None:
        return "**認証ロール**"
    return f"**@{role.name}**" if dm else role.mention


def _push_log(guild_id: int, member: Any, result: str, detail: str = "") -> None:
    c = cfg(guild_id)
    c["log"].append({
        "t": int(time.time()),
        "id": getattr(member, "id", None),
        "name": getattr(member, "display_name", "不明"),
        "result": result,
        "mode": c["mode"],
        "detail": detail[:200],
    })
    c["log"] = c["log"][-LOG_KEEP:]
    touch()


# ══════════════════════════════════════════════════════════════════
# 認証パネルのボタン（custom_id がサーバーごとに変わる）
# ══════════════════════════════════════════════════════════════════
class AuthDynamicButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"akril:auth:(?P<token>[0-9a-f]{16})",
):
    """パネルの「認証する」ボタン。

    DynamicItem を使う理由: custom_id をパネルごとにランダムにしたいが、
    bot.add_view() 方式だと全サーバーのトークンを起動時に登録し直す必要がある。
    テンプレートで受ければ、後から貼ったパネルもそのまま動く。
    """

    def __init__(self, token: str) -> None:
        self.token = token
        super().__init__(
            discord.ui.Button(
                label="✅  認証する",
                style=discord.ButtonStyle.success,
                custom_id=f"akril:auth:{token}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["token"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("AuthButton")
        if cog is None:
            await interaction.response.send_message(
                embed=create_embed("❌ エラー", "認証モジュールが読み込まれていません。",
                                   discord.Color.red()),
                ephemeral=True)
            return
        await cog.begin(interaction, self.token)


class AuthPanelView(discord.ui.View):
    def __init__(self, token: str) -> None:
        super().__init__(timeout=None)
        self.add_item(AuthDynamicButton(token))


# ══════════════════════════════════════════════════════════════════
# 案A: 絵文字ボタン
# ══════════════════════════════════════════════════════════════════
class EmojiChallengeView(discord.ui.View):
    def __init__(self, cog: AuthButton, session: Session) -> None:
        super().__init__(timeout=CHALLENGE_TTL)
        self.cog = cog
        self.session = session
        for i, (emoji, name) in enumerate(session.choices):
            btn = discord.ui.Button(
                emoji=emoji,
                style=discord.ButtonStyle.secondary,
                row=i // 4,
                # ラベルを付けない。名前を書くと本文から正解が読める。
                custom_id=f"akril:authpick:{secrets.token_hex(6)}:{i}",
            )
            btn.callback = self._make_cb(i)
            self.add_item(btn)

    def _make_cb(self, index: int):
        async def cb(interaction: discord.Interaction) -> None:
            if interaction.user.id != self.session.user_id:
                await interaction.response.send_message(
                    "この認証はあなた宛てではありません。", ephemeral=True)
                return
            await self.cog.answer_emoji(interaction, self.session, index)
        return cb


# ══════════════════════════════════════════════════════════════════
# 案B: DM で歪み文字を回答
# ══════════════════════════════════════════════════════════════════
class CaptchaDMView(discord.ui.View):
    """DM に付ける「読みにくい」「やめる」ボタン。"""

    def __init__(self, cog: AuthButton, session: Session) -> None:
        super().__init__(timeout=CHALLENGE_TTL)
        self.cog = cog
        self.session = session

    @discord.ui.button(label="🔄 文字が読みにくい場合",
                       style=discord.ButtonStyle.primary)
    async def reroll(self, interaction: discord.Interaction,
                     _: discord.ui.Button) -> None:
        if interaction.user.id != self.session.user_id:
            return
        await self.cog.reroll_captcha(interaction, self.session)

    @discord.ui.button(label="✖ やめる", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction,
                     _: discord.ui.Button) -> None:
        if interaction.user.id != self.session.user_id:
            return
        _drop(self.session.guild_id, self.session.user_id)
        _clear_pending(self.session.user_id)
        for c in self.children:
            c.disabled = True
        await interaction.response.edit_message(
            embed=create_embed("✖ 中止しました",
                               "サーバーの認証パネルからやり直せます。",
                               discord.Color.dark_gray()),
            attachments=[], view=self)
        self.stop()


# ══════════════════════════════════════════════════════════════════
# 案C: 合言葉モーダル
# ══════════════════════════════════════════════════════════════════
class PassphraseModal(discord.ui.Modal):
    def __init__(self, cog: AuthButton, session: Session, question: str) -> None:
        super().__init__(title="🔐 認証", timeout=CHALLENGE_TTL)
        self.cog = cog
        self.session = session
        self.field = discord.ui.TextInput(
            label=question[:45] or "合言葉",
            placeholder="ルールに書かれている合言葉",
            max_length=100,
            required=True,
        )
        self.add_item(self.field)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.answer_passphrase(interaction, self.session,
                                         str(self.field.value))


# ══════════════════════════════════════════════════════════════════
# 承認待ちキュー（管理者が押す）
# ══════════════════════════════════════════════════════════════════
class ApprovalButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"akril:authq:(?P<act>ok|ng):(?P<gid>\d+):(?P<uid>\d+)",
):
    def __init__(self, act: str, gid: int, uid: int) -> None:
        self.act, self.gid, self.uid = act, gid, uid
        super().__init__(
            discord.ui.Button(
                label="✅ 承認する" if act == "ok" else "🚫 拒否する",
                style=(discord.ButtonStyle.success if act == "ok"
                       else discord.ButtonStyle.danger),
                custom_id=f"akril:authq:{act}:{gid}:{uid}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["act"], int(match["gid"]), int(match["uid"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "この操作は管理者のみです。", ephemeral=True)
            return
        cog = interaction.client.get_cog("AuthButton")
        if cog:
            await cog.resolve_pending(interaction, self.act, self.gid, self.uid)


class ApprovalView(discord.ui.View):
    def __init__(self, gid: int, uid: int) -> None:
        super().__init__(timeout=None)
        self.add_item(ApprovalButton("ok", gid, uid))
        self.add_item(ApprovalButton("ng", gid, uid))


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class AuthButton(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        bot.add_dynamic_items(AuthDynamicButton, ApprovalButton)
        self.sweeper.start()

    def cog_unload(self) -> None:
        self.sweeper.cancel()
        save_cfg(force=True)

    @tasks.loop(seconds=SESSION_SWEEP)
    async def sweeper(self) -> None:
        for key, s in list(_sessions.items()):
            if s.expired:
                _drop(*key)
        _prune_pending()
        save_cfg()

    @sweeper.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()

    def _e(self, title: str, desc: str, color: discord.Color) -> discord.Embed:
        return create_embed(title, desc, color)

    # ── 事前チェック ──────────────────────────────────────────────
    def _risk_of(self, member: discord.Member) -> tuple[int, list[str]]:
        """join_guard のスコアをそのまま借りる。無ければ 0 点扱い。"""
        jg = self.bot.get_cog("JoinGuard")
        if jg is None:
            return 0, []
        try:
            return jg.score_member(member, count_burst=False)
        except Exception:  # noqa: BLE001 — 採点に失敗しても認証は続ける
            return 0, []

    async def _pre_check(
        self, interaction: discord.Interaction, c: dict
    ) -> tuple[bool, str]:
        """通してよいかを先に判定する。(続行するか, 断る理由)"""
        member = interaction.user
        if not isinstance(member, discord.Member):
            return False, "サーバーのメンバーとして認識できませんでした。"

        # タイムアウト中の相手は通さない。
        # 制裁を受けている最中に権限が増えるのは筋が通らない。
        if member.is_timed_out():
            until = member.communication_disabled_until
            when = f"<t:{int(until.timestamp())}:R>" if until else "解除後"
            return False, f"現在タイムアウト中です。{when} に解除されてから認証してください。"

        # 参加からの待機時間（案D の一部）
        wait = int(c.get("min_join_wait_sec", 0))
        if wait > 0 and member.joined_at:
            elapsed = time.time() - member.joined_at.timestamp()
            if elapsed < wait:
                remain = int(wait - elapsed) + 1
                return False, (
                    f"参加直後は認証できません。**あと {remain} 秒**待ってから、"
                    "もう一度ボタンを押してください。\n"
                    "この待ち時間は自動化対策です。"
                )

        # join_guard 連動（穴④）
        if c.get("risk_gate", True):
            score, hits = self._risk_of(member)
            if score >= int(c.get("risk_deny_min", 61)):
                await self._to_pending(
                    member, f"参加時のリスク判定 {score} 点",
                    detail=" / ".join(hits)[:400])
                return False, (
                    "自動での認証はできませんでした。\n"
                    "**管理者の確認待ちに入りました。** しばらくお待ちください。"
                )
        return True, ""

    # ── 入口 ──────────────────────────────────────────────────────
    async def begin(self, interaction: discord.Interaction, token: str) -> None:
        guild = interaction.guild
        if not guild:
            return
        c = cfg(guild.id)

        # パネルのトークンが今のものと違う = 古いパネル
        if c.get("panel_token") and token != c["panel_token"]:
            await interaction.response.send_message(
                embed=self._e("⚠️ 古い認証パネルです",
                              "このパネルは無効になっています。"
                              "新しいパネルから認証してください。",
                              discord.Color.orange()),
                ephemeral=True)
            return

        role = _auth_role(guild)
        if not role:
            await interaction.response.send_message(
                embed=self._e("❌ 未設定",
                              "認証ロールが設定されていません。管理者に連絡してください。",
                              discord.Color.red()),
                ephemeral=True)
            return

        member = interaction.user
        if isinstance(member, discord.Member) and role in member.roles:
            await interaction.response.send_message(
                embed=self._e("✅ 認証済み",
                              f"あなたはすでに {role.mention} を取得しています。",
                              discord.Color.green()),
                ephemeral=True)
            return

        ok, reason = await self._pre_check(interaction, c)
        if not ok:
            await interaction.response.send_message(
                embed=self._e("🚫 いま認証できません", reason, discord.Color.orange()),
                ephemeral=True)
            return

        # 進行中セッションの引き継ぎ（間違えた回数を保持したい）
        old = _sessions.get((guild.id, member.id))
        attempts = old.attempts if old and not old.expired else 0
        await self._issue(interaction, c, attempts=attempts)

    async def _issue(self, interaction: discord.Interaction, c: dict,
                     *, attempts: int = 0) -> None:
        """モードに応じて問題を出す。"""
        guild, member = interaction.guild, interaction.user
        mode = c.get("mode", M_EMOJI)

        s = Session(guild.id, member.id, mode)
        s.attempts = attempts
        _put(s)

        if mode == M_BUTTON:
            await self._grant(interaction, s, note="障壁なしモード")
            return

        if mode == M_EMOJI:
            s.choices, s.answer_index = pick_emoji_set(EMOJI_CHOICES)
            png = render_emoji_prompt(s.choices, s.answer_index,
                                      seconds=int(CHALLENGE_TTL))
            file = discord.File(_io(png), filename="auth.png")
            embed = self._e(
                "🔐 認証",
                "画像に書かれているものを、下のボタンから選んでください。",
                discord.Color.blurple())
            embed.set_image(url="attachment://auth.png")
            if s.attempts:
                embed.set_footer(
                    text=f"誤答 {s.attempts} 回目 / "
                         f"{c['max_attempts']} 回目で管理者の確認待ちになります")
            await interaction.response.send_message(
                embed=embed, file=file,
                view=EmojiChallengeView(self, s), ephemeral=True)
            return

        if mode == M_CAPTCHA:
            await self._send_captcha_dm(interaction, s, c, first=True)
            return

        if mode == M_PASSPHRASE:
            if not c.get("passphrase"):
                await self._grant(interaction, s, note="合言葉が未設定のため素通し")
                return
            await interaction.response.send_modal(
                PassphraseModal(self, s, c.get("passphrase_q", "合言葉")))
            return

    # ── 案B: DM 送信 ──────────────────────────────────────────────
    async def _send_captcha_dm(self, interaction: discord.Interaction,
                               s: Session, c: dict, *, first: bool) -> None:
        s.prev_answer = s.answer
        s.answer = new_code()
        s.issued_at = time.time()
        png, _info = render_code(s.answer)
        file = discord.File(_io(png), filename="captcha.png")

        embed = self._e(
            "🔐 認証 — 文字の回答はこちらでお願いします",
            f"**{interaction.guild.name}** の認証です。\n\n"
            "画像に写っている **6文字** を、**このDMにそのまま送ってください。**\n"
            "大文字と数字だけです。小文字で送っても大丈夫です。\n\n"
            "読みにくいときは下の **「文字が読みにくい場合」** を押すと、"
            "別の画像を出し直します。何度でも押せます。",
            discord.Color.blurple())
        embed.set_image(url="attachment://captcha.png")
        embed.set_footer(text=f"{int(CHALLENGE_TTL / 60)} 分で失効します")
        if s.attempts:
            embed.add_field(
                name="誤答回数",
                value=f"{s.attempts} 回 / {c['max_attempts']} 回目で管理者の確認待ちへ",
                inline=False)

        try:
            dm = await interaction.user.create_dm()
            msg = await dm.send(embed=embed, file=file,
                                view=CaptchaDMView(self, s))
            s.dm_channel_id = dm.id
            # セッションが失効・再起動で消えたあとに届く DM を
            # 通報へ流さないための印。回答が終われば消す。
            _mark_pending(s.user_id, s.guild_id)
        except (discord.Forbidden, discord.HTTPException):
            _drop(s.guild_id, s.user_id)
            _clear_pending(s.user_id)
            await interaction.response.send_message(
                embed=self._e(
                    "❌ DM を送れませんでした",
                    "この認証方式では Akril からの DM を使います。\n"
                    "**サーバー設定 → プライバシー設定 → ダイレクトメッセージを許可**"
                    " を有効にしてから、もう一度ボタンを押してください。",
                    discord.Color.red()),
                ephemeral=True)
            return

        note = ("Akril から **DM を送りました。**\nDM を開いて、"
                "画像の文字をそのまま返信してください。")
        if not first:
            note = "新しい画像を DM に送りました。"
        await interaction.response.send_message(
            embed=self._e("📬 DM を確認してください", note, discord.Color.blurple()),
            ephemeral=True)

    async def reroll_captcha(self, interaction: discord.Interaction,
                             s: Session) -> None:
        """「文字が読みにくい場合」。誤答回数は増やさない。"""
        if s.expired:
            _drop(s.guild_id, s.user_id)
            await interaction.response.edit_message(
                embed=self._e("⌛ 期限切れ",
                              "サーバーの認証パネルからやり直してください。",
                              discord.Color.orange()),
                attachments=[], view=None)
            return

        s.prev_answer = s.answer
        s.answer = new_code()
        s.issued_at = time.time()
        png, _ = render_code(s.answer)
        embed = self._e(
            "🔐 認証 — 作り直しました",
            "この画像の **6文字** を、このDMにそのまま送ってください。\n"
            "まだ読みにくい場合は、もう一度ボタンを押してください。",
            discord.Color.blurple())
        embed.set_image(url="attachment://captcha.png")
        embed.set_footer(text=f"{int(CHALLENGE_TTL / 60)} 分で失効します")
        await interaction.response.edit_message(
            embed=embed,
            attachments=[discord.File(_io(png), filename="captcha.png")],
            view=CaptchaDMView(self, s))

    # ── 回答の判定 ────────────────────────────────────────────────
    def _too_fast(self, c: dict, s: Session) -> bool:
        """案D。問題を出してから答えるまでが速すぎないか。"""
        if not c.get("reaction_check", True):
            return False
        return s.elapsed < float(c.get("min_reaction_sec", 1.5))

    async def answer_emoji(self, interaction: discord.Interaction,
                           s: Session, index: int) -> None:
        c = cfg(s.guild_id)
        if s.expired:
            _drop(s.guild_id, s.user_id)
            await interaction.response.edit_message(
                embed=self._e("⌛ 期限切れ", "もう一度パネルのボタンを押してください。",
                              discord.Color.orange()),
                attachments=[], view=None)
            return

        if self._too_fast(c, s):
            await self._wrong(interaction, s, c,
                              reason="反応が速すぎます（自動化の疑い）",
                              edit=True)
            return

        if index != s.answer_index:
            await self._wrong(interaction, s, c, reason="選択が違います", edit=True)
            return

        await self._grant(interaction, s, note="案A（絵文字）", edit=True)

    async def answer_passphrase(self, interaction: discord.Interaction,
                                s: Session, value: str) -> None:
        c = cfg(s.guild_id)
        if s.expired:
            _drop(s.guild_id, s.user_id)
            await interaction.response.send_message(
                embed=self._e("⌛ 期限切れ", "もう一度パネルのボタンを押してください。",
                              discord.Color.orange()),
                ephemeral=True)
            return

        if self._too_fast(c, s):
            await self._wrong(interaction, s, c,
                              reason="反応が速すぎます（自動化の疑い）")
            return

        want = str(c.get("passphrase", "")).strip().lower()
        if _norm(value) != _norm(want):
            await self._wrong(interaction, s, c, reason="合言葉が違います")
            return

        await self._grant(interaction, s, note="案C（合言葉）")

    # ── セッションが消えたあとの DM ──────────────────────────────
    def _captcha_guilds_of(self, user_id: int) -> list[discord.Guild]:
        """案B を使っていて、その人がまだ認証を終えていないサーバー。"""
        out = []
        for g in self.bot.guilds:
            m = g.get_member(user_id)
            if m is None or cfg(g.id).get("mode") != M_CAPTCHA:
                continue
            role = _auth_role(g)
            if role and role in m.roles:
                continue
            out.append(g)
        return out

    async def handle_stale_dm(self, message: discord.Message) -> bool:
        """失効・再起動でセッションが消えたあとに届いた DM を受け止める。

        ここで True を返さないと bot.py がその DM を通報として
        管理者チャンネルへ流してしまう（認証の答えが晒される）。
        """
        uid = message.author.id
        key = _by_user.get(uid)
        stale_code = ""
        if key:                       # 失効済みの残骸は捨てる
            old = _sessions.get(key)
            stale_code = old.answer if old else ""
            _drop(*key)

        mark  = _pending_of(uid)
        # 連投で画像を作らせ続けられないように。黙って飲み込む
        # （False を返すと通報として流れてしまうので返事だけ省く）
        if mark and time.time() - float(mark.get("r", 0)) < PENDING_COOLDOWN:
            return True
        if mark is not None:
            mark["r"] = time.time()
            _save_pending()

        guild = self.bot.get_guild(int(mark["g"])) if mark else None

        if guild is None:
            # 印が寿命切れ、または Akril の再起動前に出した問題。
            # 「6文字の英数字」に見えるときだけ認証として扱う。
            if not _looks_like_code(message.content):
                return False
            cands = self._captcha_guilds_of(uid)
            if len(cands) != 1:
                if not cands:
                    return False      # 通報として扱ってよい
                await message.channel.send(embed=self._e(
                    "⌛ 受け付けられませんでした",
                    "認証の期限が切れています。\n"
                    "サーバーの認証パネルのボタンを、もう一度押してください。",
                    discord.Color.orange()))
                _clear_pending(uid)
                return True
            guild = cands[0]

        member = guild.get_member(uid)
        c = cfg(guild.id)
        if member is None or c.get("mode") != M_CAPTCHA:
            _clear_pending(uid)
            return False

        role = _auth_role(guild)
        if role and role in member.roles:   # もう認証済み → 通報でよい
            _clear_pending(uid)
            return False

        if int((mark or {}).get("n", 0)) >= PENDING_MAX:
            await message.channel.send(embed=self._e(
                "⌛ 期限切れ",
                f"**{guild.name}** の認証をやり直してください。\n"
                "サーバーの認証パネルのボタンから始められます。",
                discord.Color.orange()))
            return True

        # 期限切れを知らせたうえで、その場で新しい問題を出す。
        # サーバーへ戻らせるより、ここで完結させたほうが確実。
        s = Session(guild.id, uid, M_CAPTCHA)
        # 失効した画像の答えと、いま届いた文字は誤答に数えない。
        # 本人は正しく読めていて、入れ違いになっただけのことが多い。
        s.prev_answer = stale_code or _SPACE_RE.sub(
            "", unicodedata.normalize("NFKC", message.content or ""))
        _put(s)
        await self._reissue_dm(message.channel, guild, s)
        _mark_pending(uid, guild.id, bump=True)
        return True

    async def _reissue_dm(self, channel: discord.abc.Messageable,
                          guild: discord.Guild, s: Session) -> None:
        """DM だけで問題を出し直す（interaction を持っていない経路用）。"""
        if s.answer:
            s.prev_answer = s.answer
        s.answer = new_code()
        s.issued_at = time.time()
        png, _ = render_code(s.answer)
        embed = self._e(
            "⌛ 期限が切れていました — 新しい画像を送ります",
            f"**{guild.name}** の認証です。\n\n"
            "前の画像は期限切れ（3分）です。この画像の **6文字** を、"
            "このDMにそのまま送ってください。\n"
            "読みにくいときは下のボタンで出し直せます。",
            discord.Color.blurple())
        embed.set_image(url="attachment://captcha.png")
        embed.set_footer(text=f"{int(CHALLENGE_TTL / 60)} 分で失効します")
        await channel.send(
            embed=embed,
            file=discord.File(_io(png), filename="captcha.png"),
            view=CaptchaDMView(self, s))

    async def handle_dm_answer(self, message: discord.Message) -> bool:
        """DM で来た回答を処理する。処理したら True。"""
        key = _by_user.get(message.author.id)
        if not key:
            return False
        s = _sessions.get(key)
        if not s or s.mode != M_CAPTCHA:
            return False
        if s.expired:
            _drop(*key)
            await message.channel.send(embed=self._e(
                "⌛ 期限切れ", "サーバーの認証パネルからやり直してください。",
                discord.Color.orange()))
            return True

        guild = self.bot.get_guild(s.guild_id)
        member = guild.get_member(s.user_id) if guild else None
        if not guild or not member:
            _drop(*key)
            _clear_pending(message.author.id)
            return True

        c = cfg(s.guild_id)
        given = _norm(message.content)
        if not given:
            return True

        if s.prev_answer and given == _norm(s.prev_answer):
            # 出し直す前の画像の答え。本人は間違えていないので数えない。
            await message.channel.send(embed=self._e(
                "🔁 それは古い画像の文字です",
                "あとから届いた新しい画像の **6文字** を送ってください。",
                discord.Color.orange()))
            return True
        if self._too_fast(c, s):
            await self._wrong_dm(message, s, c,
                                 reason="反応が速すぎます（自動化の疑い）")
            return True
        if given != _norm(s.answer):
            await self._wrong_dm(message, s, c, reason="文字が違います")
            return True

        # 正解
        role = _auth_role(guild)
        _drop(*key)
        _clear_pending(message.author.id)
        if role and role not in member.roles:
            try:
                await member.add_roles(role, reason="Akril 認証（案B・DM回答）")
            except (discord.Forbidden, discord.HTTPException):
                await message.channel.send(embed=self._e(
                    "❌ 権限エラー",
                    "正解でしたが、ロールを付与できませんでした。管理者に連絡してください。",
                    discord.Color.red()))
                return True
        self._log_ok(guild, member, "案B（DM）", s)
        await message.channel.send(embed=self._e(
            "🎉 認証完了",
            f"**{guild.name}** の認証が完了しました。\n"
            f"{_role_text(role, dm=True)} を付与しました。",
            discord.Color.green()))
        return True

    # ── 誤答 ──────────────────────────────────────────────────────
    async def _wrong(self, interaction: discord.Interaction, s: Session,
                     c: dict, *, reason: str, edit: bool = False) -> None:
        s.attempts += 1
        left = int(c.get("max_attempts", 3)) - s.attempts
        member = interaction.user

        if left <= 0:
            _drop(s.guild_id, s.user_id)
            await self._to_pending(member, f"認証を{s.attempts}回失敗", detail=reason)
            body = ("認証に何度も失敗したため、**管理者の確認待ち**に入りました。\n"
                    "しばらくお待ちください。")
            embed = self._e("🕓 管理者の確認待ちになりました", body,
                            discord.Color.orange())
            if edit:
                await interaction.response.edit_message(
                    embed=embed, attachments=[], view=None)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        self._log_ng(interaction.guild, member, reason, s)
        body = (f"**{reason}**\n\nあと **{left} 回** 挑戦できます。\n"
                "もう一度パネルのボタンを押すと、新しい問題が出ます。")
        embed = self._e("❌ 認証できませんでした", body, discord.Color.red())
        if edit:
            await interaction.response.edit_message(
                embed=embed, attachments=[], view=None)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    async def _wrong_dm(self, message: discord.Message, s: Session,
                        c: dict, *, reason: str) -> None:
        s.attempts += 1
        left = int(c.get("max_attempts", 3)) - s.attempts
        guild = self.bot.get_guild(s.guild_id)
        member = guild.get_member(s.user_id) if guild else None

        if left <= 0:
            _drop(s.guild_id, s.user_id)
            _clear_pending(s.user_id)
            if member:
                await self._to_pending(member, f"認証を{s.attempts}回失敗",
                                       detail=reason)
            await message.channel.send(embed=self._e(
                "🕓 管理者の確認待ちになりました",
                "認証に何度も失敗したため、管理者の確認待ちに入りました。\n"
                "しばらくお待ちください。",
                discord.Color.orange()))
            return

        self._log_ng(guild, member, reason, s)
        # 新しい画像を出し直す。同じ画像で粘られるのを避ける。
        s.prev_answer = s.answer
        s.answer = new_code()
        s.issued_at = time.time()
        png, _ = render_code(s.answer)
        embed = self._e(
            "❌ 違います",
            f"**{reason}**\n\nあと **{left} 回** 挑戦できます。\n"
            "新しい画像を出しました。この6文字を送ってください。",
            discord.Color.red())
        embed.set_image(url="attachment://captcha.png")
        await message.channel.send(
            embed=embed,
            file=discord.File(_io(png), filename="captcha.png"),
            view=CaptchaDMView(self, s))

    # ── 付与 ──────────────────────────────────────────────────────
    async def _grant(self, interaction: discord.Interaction, s: Session,
                     *, note: str, edit: bool = False) -> None:
        guild, member = interaction.guild, interaction.user
        role = _auth_role(guild)
        _drop(s.guild_id, s.user_id)
        _clear_pending(s.user_id)

        if role and isinstance(member, discord.Member) and role not in member.roles:
            try:
                await member.add_roles(role, reason=f"Akril 認証（{note}）")
            except discord.Forbidden:
                embed = self._e(
                    "❌ 権限エラー",
                    "ロールの付与に失敗しました。Bot の権限とロール順を確認してください。",
                    discord.Color.red())
                if edit:
                    await interaction.response.edit_message(
                        embed=embed, attachments=[], view=None)
                else:
                    await interaction.response.send_message(embed=embed, ephemeral=True)
                return

        self._log_ok(guild, member, note, s)
        embed = self._e(
            "🎉 認証完了",
            f"{member.mention} さん、認証が完了しました。\n"
            f"{role.mention if role else '認証ロール'} を付与しました。",
            discord.Color.green())
        if edit:
            await interaction.response.edit_message(
                embed=embed, attachments=[], view=None)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    # ── 承認待ち ──────────────────────────────────────────────────
    async def _to_pending(self, member: discord.Member, reason: str,
                          *, detail: str = "") -> None:
        c = cfg(member.guild.id)
        c["pending"][str(member.id)] = {
            "t": int(time.time()),
            "name": member.display_name,
            "reason": reason,
            "detail": detail,
        }
        touch()
        save_cfg(force=True)

        record(member.guild.id, "akril_auth_queue", target=member,
               detail=f"{reason} / {detail}"[:300])
        record_action(member.guild.id, member, ACT_DETECT,
                      reason=f"認証を通過できず承認待ち（{reason}）",
                      detail=detail, source="auth_button")

        ch = _gatekeeper(member.guild)
        if not ch:
            return
        score, hits = self._risk_of(member)
        embed = discord.Embed(
            title="🕓 認証の承認待ち",
            description=f"{member.mention}（`{member.id}`）",
            color=discord.Color.orange())
        embed.set_thumbnail(
            url=member.display_avatar.url if member.display_avatar else None)
        embed.add_field(name="理由", value=reason, inline=False)
        if detail:
            embed.add_field(name="詳細", value=detail[:900], inline=False)
        embed.add_field(name="参加時リスク", value=f"**{score}** 点", inline=True)
        embed.add_field(name="アカウント作成",
                        value=f"<t:{int(member.created_at.timestamp())}:R>",
                        inline=True)
        if hits:
            embed.add_field(name="加点項目",
                            value="\n".join(f"・{h}" for h in hits)[:900],
                            inline=False)
        embed.set_footer(text="承認すると認証ロールが付与されます")
        try:
            await ch.send(embed=embed, view=ApprovalView(member.guild.id, member.id))
        except discord.HTTPException:
            pass

    async def resolve_pending(self, interaction: discord.Interaction,
                              act: str, gid: int, uid: int) -> None:
        guild = self.bot.get_guild(gid)
        member = guild.get_member(uid) if guild else None
        c = cfg(gid)
        c["pending"].pop(str(uid), None)
        touch()
        save_cfg(force=True)

        if not member:
            await interaction.response.edit_message(
                embed=self._e("⚠️ 対象が居ません",
                              "この相手はすでにサーバーにいません。",
                              discord.Color.dark_gray()),
                view=None)
            return

        if act == "ng":
            record(gid, "akril_auth_ng", actor=interaction.user, target=member,
                   detail="管理者が承認を拒否")
            await interaction.response.edit_message(
                embed=self._e("🚫 拒否しました",
                              f"{member.mention} の認証を拒否しました。"
                              f"（操作: {interaction.user.mention}）",
                              discord.Color.dark_gray()),
                view=None)
            return

        role = _auth_role(guild)
        if role:
            try:
                await member.add_roles(
                    role, reason=f"Akril 認証（管理者 {interaction.user} が承認）")
            except (discord.Forbidden, discord.HTTPException):
                await interaction.response.edit_message(
                    embed=self._e("❌ 付与できませんでした",
                                  "Bot の権限とロール順を確認してください。",
                                  discord.Color.red()),
                    view=None)
                return
        self._log_ok(guild, member, "管理者の承認", None)
        try:
            await member.send(embed=self._e(
                "🎉 認証されました",
                f"**{guild.name}** の管理者が認証を承認しました。\n"
                f"{_role_text(role, dm=True)} を付与しました。",
                discord.Color.green()))
        except (discord.Forbidden, discord.HTTPException):
            pass
        await interaction.response.edit_message(
            embed=self._e("✅ 承認しました",
                          f"{member.mention} に認証ロールを付与しました。"
                          f"（操作: {interaction.user.mention}）",
                          discord.Color.green()),
            view=None)

    # ── 記録 ──────────────────────────────────────────────────────
    def _log_ok(self, guild: discord.Guild | None, member: Any,
                note: str, s: Session | None) -> None:
        if not guild:
            return
        detail = note
        if s:
            detail += f" / 所要 {s.elapsed:.1f}秒 / 誤答 {s.attempts}回"
        _push_log(guild.id, member, "ok", detail)
        record(guild.id, "akril_auth_ok", target=member, detail=detail[:300])
        save_cfg()

    def _log_ng(self, guild: discord.Guild | None, member: Any,
                reason: str, s: Session) -> None:
        if not guild:
            return
        detail = f"{reason} / {s.attempts}回目 / 所要 {s.elapsed:.1f}秒"
        _push_log(guild.id, member, "ng", detail)
        record(guild.id, "akril_auth_ng", target=member, detail=detail[:300])
        save_cfg()

    # ══════════════════════════════════════════════════════════════
    # コマンド
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="auth", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def auth_cmd(self, ctx: commands.Context) -> None:
        """認証システムの状態と設定を表示します。"""
        c = cfg(ctx.guild.id)
        role = _auth_role(ctx.guild)
        main = get_main_module()
        get_gd = getattr(main, "get_guild_data", None)
        chat_on = (get_gd(ctx.guild.id).get("toggles", {}).get("auth_chat", False)
                   if get_gd else False)

        ok = sum(1 for e in c["log"] if e.get("result") == "ok")
        ng = sum(1 for e in c["log"] if e.get("result") == "ng")

        embed = self._e(
            "🔐 Akril 認証システム",
            f"**認証ロール:** {role.mention if role else '未設定'}\n"
            f"**チャット制限:** {'🟢 ON' if chat_on else '🔴 OFF'}"
            f"（`!toggle auth_chat`）",
            discord.Color.blurple())
        embed.add_field(name="障壁の方式",
                        value=MODE_LABEL.get(c["mode"], c["mode"]), inline=False)
        embed.add_field(
            name="自動化対策",
            value=(f"反応時間チェック: {'🟢 ON' if c['reaction_check'] else '🔴 OFF'}"
                   f"（{c['min_reaction_sec']}秒未満は却下）\n"
                   f"参加後の待機: **{c['min_join_wait_sec']}秒**\n"
                   f"誤答の上限: **{c['max_attempts']}回目**で承認待ちへ\n"
                   f"リスク連動: {'🟢 ON' if c['risk_gate'] else '🔴 OFF'}"
                   f"（{c['risk_deny_min']}点以上は承認待ち）"),
            inline=False)
        if c["mode"] == M_PASSPHRASE:
            embed.add_field(
                name="合言葉",
                value=("🔴 **未設定**（このままだと素通しになります）"
                       if not c["passphrase"] else "🟢 設定済み"),
                inline=True)
        embed.add_field(name="実績",
                        value=f"成功 **{ok}** / 失敗 **{ng}**　"
                              f"承認待ち **{len(c['pending'])}** 人",
                        inline=True)
        embed.add_field(
            name="コマンド",
            value=("`!auth panel [#ch]` `!auth role @ロール`\n"
                   "`!auth mode <button|emoji|captcha|passphrase>`\n"
                   "`!auth speed on|off` `!auth wait <秒>` `!auth attempts <回数>`\n"
                   "`!auth risk on|off` `!auth phrase <合言葉>` `!auth question <質問>`\n"
                   "`!auth title <文>` `!auth desc <文>`\n"
                   "`!auth log [ページ]` `!auth pending` `!auth revoke @ユーザー`\n"
                   "`!auth test` — 自分で障壁を体験する"),
            inline=False)
        await ctx.send(embed=embed)

    @auth_cmd.command(name="panel", brief="認証パネルを設置（custom_idを新しくする）")
    @commands.has_permissions(administrator=True)
    async def auth_panel(self, ctx: commands.Context,
                         channel: discord.TextChannel | None = None) -> None:
        """認証パネルを設置します。設置ごとにボタンの識別子が新しくなります。"""
        target = channel or ctx.channel
        role = _auth_role(ctx.guild)
        if not role:
            await ctx.send(embed=self._e(
                "❌ 認証ロール未設定",
                "先に `!auth role @ロール` で認証ロールを設定してください。",
                discord.Color.red()))
            return

        c = cfg(ctx.guild.id)
        # 穴①: パネルを貼るたびに識別子を作り直す。
        # これで古いパネルと、そこから拾った custom_id は無効になる。
        c["panel_token"] = secrets.token_hex(8)
        touch()
        save_cfg(force=True)

        desc = c.get("desc") or (
            f"下のボタンを押すと認証が始まり、**{role.name}** が付与されます。\n"
            + {
                M_EMOJI:      "画像に出たものを選ぶだけです。入力はありません。",
                M_CAPTCHA:    "Akril から DM が届きます。DM で文字を返信してください。",
                M_PASSPHRASE: "ルールに書かれている合言葉の入力が必要です。",
                M_BUTTON:     "",
            }.get(c["mode"], ""))

        embed = discord.Embed(title=c.get("title") or "🔐 認証",
                              description=desc, color=discord.Color.blurple())
        if ctx.guild.icon:
            embed.set_thumbnail(url=ctx.guild.icon.url)
        embed.set_footer(text=f"{ctx.guild.name}  |  Akril 認証システム")

        try:
            await target.send(embed=embed, view=AuthPanelView(c["panel_token"]))
        except discord.Forbidden:
            await ctx.send(embed=self._e(
                "❌ 送信失敗", f"{target.mention} への送信権限がありません。",
                discord.Color.red()))
            return

        await ctx.send(embed=self._e(
            "✅ パネルを設置しました",
            f"{target.mention} に設置しました。\n"
            f"**方式:** {MODE_LABEL.get(c['mode'], c['mode'])}\n\n"
            "以前のパネルは無効になりました。古いものは削除してください。",
            discord.Color.green()))

    @auth_cmd.command(name="role", brief="認証ロールを設定")
    @commands.has_permissions(administrator=True)
    async def auth_role_cmd(self, ctx: commands.Context, role: discord.Role) -> None:
        """認証で付与するロールを設定します。"""
        main = get_main_module()
        ds = getattr(main, "data_store", {})
        gid = str(ctx.guild.id)
        ds.setdefault(gid, {}).setdefault("roles", {})
        ds[gid]["roles"]["auth_role_id"] = role.id
        save_json("data.json", ds)
        await ctx.send(embed=self._e(
            "✅ 認証ロール設定",
            f"認証ロールを {role.mention} にしました。\n\n"
            "次に `!auth mode` で方式を選び、`!auth panel` で設置してください。",
            discord.Color.green()))

    @auth_cmd.command(name="mode", brief="障壁の方式を切替")
    @commands.has_permissions(administrator=True)
    async def auth_mode(self, ctx: commands.Context, mode: str) -> None:
        """button / emoji / captcha / passphrase から選びます。"""
        mode = mode.lower().strip()
        if mode not in MODES:
            await ctx.send(embed=self._e(
                "❌ 不明な方式",
                "指定できる方式:\n" + "\n".join(
                    f"`{m}` — {MODE_LABEL[m]}" for m in MODES),
                discord.Color.red()))
            return
        c = cfg(ctx.guild.id)
        c["mode"] = mode
        touch()
        save_cfg(force=True)
        warn = ""
        if mode == M_PASSPHRASE and not c["passphrase"]:
            warn = "\n\n⚠️ 合言葉が未設定です。`!auth phrase <合言葉>` を実行してください。"
        if mode == M_BUTTON:
            warn = "\n\n⚠️ この方式は障壁がありません。スクリプトでも通ります。"
        await ctx.send(embed=self._e(
            "⚙️ 方式を変更しました",
            f"{MODE_LABEL[mode]}\n\n"
            "**`!auth panel` でパネルを貼り直してください。**"
            "説明文が方式に合わなくなります。" + warn,
            discord.Color.green()))

    @auth_cmd.command(name="speed", brief="反応時間チェック（案D）の切替")
    @commands.has_permissions(administrator=True)
    async def auth_speed(self, ctx: commands.Context,
                         switch: str, seconds: float | None = None) -> None:
        """on / off で切り替えます。秒数も同時に指定できます。"""
        c = cfg(ctx.guild.id)
        sw = switch.lower()
        if sw not in ("on", "off"):
            await ctx.send(embed=self._e(
                "❌ 指定エラー", "`!auth speed on` または `!auth speed off`",
                discord.Color.red()))
            return
        c["reaction_check"] = sw == "on"
        if seconds is not None:
            if not (0.2 <= seconds <= 30):
                await ctx.send(embed=self._e(
                    "❌ 範囲エラー", "0.2〜30 秒で指定してください。",
                    discord.Color.red()))
                return
            c["min_reaction_sec"] = round(float(seconds), 2)
        touch()
        save_cfg(force=True)
        await ctx.send(embed=self._e(
            "⚙️ 反応時間チェック",
            (f"🟢 **有効**。問題を出してから **{c['min_reaction_sec']} 秒**未満の"
             "回答は却下します。\n人間には気づかれない程度の閾値です。"
             if c["reaction_check"] else
             "🔴 **無効**。回答の速さでは判定しません。"),
            discord.Color.green()))

    @auth_cmd.command(name="wait", brief="参加から認証までの最低待機時間")
    @commands.has_permissions(administrator=True)
    async def auth_wait(self, ctx: commands.Context, seconds: int) -> None:
        """参加直後の認証を防ぐ待機時間を秒で設定します（0で無効）。"""
        if not (0 <= seconds <= 3600):
            await ctx.send(embed=self._e(
                "❌ 範囲エラー", "0〜3600 秒で指定してください。", discord.Color.red()))
            return
        cfg(ctx.guild.id)["min_join_wait_sec"] = seconds
        touch()
        save_cfg(force=True)
        await ctx.send(embed=self._e(
            "⚙️ 待機時間を変更しました",
            (f"参加から **{seconds} 秒**は認証できません。"
             if seconds else "待機時間の制限を**無効**にしました。"),
            discord.Color.green()))

    @auth_cmd.command(name="attempts", brief="何回目の誤答で承認待ちに送るか")
    @commands.has_permissions(administrator=True)
    async def auth_attempts(self, ctx: commands.Context, count: int) -> None:
        """誤答の上限を設定します。3 なら2回まで再挑戦できます。"""
        if not (1 <= count <= 10):
            await ctx.send(embed=self._e(
                "❌ 範囲エラー", "1〜10 で指定してください。", discord.Color.red()))
            return
        cfg(ctx.guild.id)["max_attempts"] = count
        touch()
        save_cfg(force=True)
        await ctx.send(embed=self._e(
            "⚙️ 誤答の上限を変更しました",
            f"**{count} 回目**の誤答で管理者の承認待ちに送ります。\n"
            f"（{count - 1} 回まで再挑戦できます）",
            discord.Color.green()))

    @auth_cmd.command(name="risk", brief="join_guard 連動の切替")
    @commands.has_permissions(administrator=True)
    async def auth_risk(self, ctx: commands.Context,
                        switch: str, points: int | None = None) -> None:
        """高リスク判定の相手を承認待ちに回すかを設定します。"""
        c = cfg(ctx.guild.id)
        sw = switch.lower()
        if sw not in ("on", "off"):
            await ctx.send(embed=self._e(
                "❌ 指定エラー", "`!auth risk on` または `!auth risk off`",
                discord.Color.red()))
            return
        c["risk_gate"] = sw == "on"
        if points is not None:
            if not (0 <= points <= 200):
                await ctx.send(embed=self._e(
                    "❌ 範囲エラー", "0〜200 で指定してください。", discord.Color.red()))
                return
            c["risk_deny_min"] = points
        touch()
        save_cfg(force=True)
        await ctx.send(embed=self._e(
            "⚙️ リスク連動",
            (f"🟢 **有効**。参加時のリスクが **{c['risk_deny_min']} 点**以上の相手は"
             "自動認証せず、管理者の承認待ちに送ります。\n"
             "点数の内訳は `!join weights` で確認できます。"
             if c["risk_gate"] else
             "🔴 **無効**。リスク点数に関わらず障壁だけで判定します。"),
            discord.Color.green()))

    @auth_cmd.command(name="phrase", brief="案C の合言葉を設定")
    @commands.has_permissions(administrator=True)
    async def auth_phrase(self, ctx: commands.Context, *, phrase: str) -> None:
        """合言葉を設定します。大文字小文字と全角半角は区別しません。"""
        cfg(ctx.guild.id)["passphrase"] = phrase.strip()
        touch()
        save_cfg(force=True)
        try:
            await ctx.message.delete()
        except (discord.Forbidden, discord.NotFound):
            pass
        await ctx.send(embed=self._e(
            "✅ 合言葉を設定しました",
            "合言葉をルールチャンネルに書いておいてください。\n"
            "**入力されたコマンドは、合言葉が残らないよう削除しました。**\n"
            "大文字小文字・全角半角・前後の空白は区別しません。",
            discord.Color.green()))

    @auth_cmd.command(name="question", brief="案C の質問文を設定")
    @commands.has_permissions(administrator=True)
    async def auth_question(self, ctx: commands.Context, *, text: str) -> None:
        """モーダルに出す質問文を設定します（45文字まで）。"""
        cfg(ctx.guild.id)["passphrase_q"] = text.strip()[:45]
        touch()
        save_cfg(force=True)
        await ctx.send(embed=self._e(
            "✅ 質問文を設定しました", f"「{text.strip()[:45]}」",
            discord.Color.green()))

    @auth_cmd.command(name="title", brief="パネルのタイトルを設定")
    @commands.has_permissions(administrator=True)
    async def auth_title(self, ctx: commands.Context, *, title: str) -> None:
        """認証パネルのタイトルを変更します。"""
        cfg(ctx.guild.id)["title"] = title
        touch()
        save_cfg(force=True)
        await ctx.send(embed=self._e(
            "✅ タイトル設定", f"**「{title}」**\n\n`!auth panel` で貼り直してください。",
            discord.Color.green()))

    @auth_cmd.command(name="desc", brief="パネルの説明文を設定")
    @commands.has_permissions(administrator=True)
    async def auth_desc(self, ctx: commands.Context, *, desc: str) -> None:
        """認証パネルの説明文を変更します。空にすると自動生成に戻ります。"""
        cfg(ctx.guild.id)["desc"] = desc
        touch()
        save_cfg(force=True)
        await ctx.send(embed=self._e(
            "✅ 説明文設定", "`!auth panel` で貼り直してください。",
            discord.Color.green()))

    @auth_cmd.command(name="log", brief="認証の履歴")
    @commands.has_permissions(administrator=True)
    async def auth_log(self, ctx: commands.Context, page: int = 1) -> None:
        """誰がいつ認証したか、どこで失敗したかの履歴です。"""
        c = cfg(ctx.guild.id)
        rows = list(reversed(c["log"]))
        if not rows:
            await ctx.send(embed=self._e(
                "📋 認証の履歴", "まだ記録がありません。", discord.Color.dark_gray()))
            return
        per = 10
        pages = (len(rows) + per - 1) // per
        page = max(1, min(pages, page))
        chunk = rows[(page - 1) * per: page * per]
        icon = {"ok": "✅", "ng": "❌"}
        lines = [
            f"{icon.get(r['result'], '•')} **{r['name']}** "
            f"<t:{r['t']}:R>\n　`{r.get('mode', '?')}` {r.get('detail', '')}"
            for r in chunk
        ]
        embed = self._e("📋 認証の履歴", "\n".join(lines), discord.Color.blurple())
        embed.set_footer(text=f"{page} / {pages} ページ　全 {len(rows)} 件")
        await ctx.send(embed=embed)

    @auth_cmd.command(name="pending", brief="承認待ちの一覧")
    @commands.has_permissions(administrator=True)
    async def auth_pending(self, ctx: commands.Context) -> None:
        """管理者の承認を待っている人の一覧です。"""
        c = cfg(ctx.guild.id)
        if not c["pending"]:
            await ctx.send(embed=self._e(
                "🕓 承認待ち", "承認待ちの人はいません。", discord.Color.green()))
            return
        lines = [
            f"<@{uid}> — {v.get('reason', '')} <t:{v.get('t', 0)}:R>"
            for uid, v in c["pending"].items()
        ]
        embed = self._e("🕓 承認待ちの一覧", "\n".join(lines[:25]),
                        discord.Color.orange())
        embed.set_footer(text="gatekeeper チャンネルのボタンから承認・拒否できます")
        await ctx.send(embed=embed)

    @auth_cmd.command(name="revoke", brief="認証を取り消す")
    @commands.has_permissions(administrator=True)
    async def auth_revoke(self, ctx: commands.Context,
                          member: discord.Member) -> None:
        """認証ロールを剥がして、もう一度認証させます。"""
        role = _auth_role(ctx.guild)
        if not role:
            await ctx.send(embed=self._e(
                "❌ 未設定", "認証ロールが設定されていません。", discord.Color.red()))
            return
        if role not in member.roles:
            await ctx.send(embed=self._e(
                "❓ 未認証", f"{member.mention} は認証ロールを持っていません。",
                discord.Color.dark_gray()))
            return
        try:
            await member.remove_roles(
                role, reason=f"Akril 認証の取り消し（{ctx.author}）")
        except (discord.Forbidden, discord.HTTPException):
            await ctx.send(embed=self._e(
                "❌ 失敗", "ロールを剥がせませんでした。ロール順を確認してください。",
                discord.Color.red()))
            return
        _push_log(ctx.guild.id, member, "revoke", f"{ctx.author} が取り消し")
        record(ctx.guild.id, "akril_auth_ng", actor=ctx.author, target=member,
               detail="管理者が認証を取り消し")
        save_cfg(force=True)
        await ctx.send(embed=self._e(
            "↩️ 認証を取り消しました",
            f"{member.mention} から {role.mention} を外しました。\n"
            "もう一度パネルから認証できます。",
            discord.Color.orange()))

    @auth_cmd.command(name="test", brief="自分で障壁を体験する")
    @commands.has_permissions(administrator=True)
    async def auth_test(self, ctx: commands.Context) -> None:
        """設定した障壁を自分で試します。正解してもロールは付きません。"""
        c = cfg(ctx.guild.id)
        mode = c["mode"]
        if mode == M_BUTTON:
            await ctx.send(embed=self._e(
                "🔘 押すだけモードです",
                "障壁が無いので試すものがありません。\n"
                "`!auth mode emoji` などに変更してください。",
                discord.Color.orange()))
            return

        if mode == M_EMOJI:
            choices, ans = pick_emoji_set(EMOJI_CHOICES)
            png = render_emoji_prompt(choices, ans, seconds=int(CHALLENGE_TTL))
            embed = self._e(
                "🧪 案A のプレビュー",
                f"実際にはこの画像と、絵文字だけのボタン {EMOJI_CHOICES} 個が"
                "本人にだけ表示されます。\n"
                f"（この確認用表示では正解は **{choices[ans][0]} "
                f"{choices[ans][1]}**）",
                discord.Color.blurple())
            embed.set_image(url="attachment://auth.png")
            await ctx.send(embed=embed,
                           file=discord.File(_io(png), filename="auth.png"))
            return

        if mode == M_CAPTCHA:
            code = new_code()
            png, info = render_code(code)
            embed = self._e(
                "🧪 案B のプレビュー",
                f"実際にはこの画像が **DM** に届き、DM で文字を返信させます。\n"
                f"（この確認用表示では正解は **{code}**）\n\n"
                "「文字が読みにくい場合」ボタンで何度でも作り直せます。",
                discord.Color.blurple())
            embed.set_image(url="attachment://captcha.png")
            embed.set_footer(
                text=f"{info['size'][0]}x{info['size'][1]} / "
                     f"{info['bytes'] // 1024}KB")
            await ctx.send(embed=embed,
                           file=discord.File(_io(png), filename="captcha.png"))
            return

        await ctx.send(embed=self._e(
            "🧪 案C のプレビュー",
            f"**質問文:** {c['passphrase_q']}\n"
            f"**合言葉:** {'🟢 設定済み' if c['passphrase'] else '🔴 未設定'}\n\n"
            "実際にはボタンを押すとモーダルが開き、この質問が出ます。",
            discord.Color.blurple()))

    @auth_cmd.error
    async def auth_error(self, ctx: commands.Context,
                         error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e(
                "🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。",
                discord.Color.red()))
        elif isinstance(error, commands.BadArgument):
            await ctx.send(embed=self._e(
                "❌ 引数エラー", "チャンネル・ロール・ユーザーの指定を確認してください。",
                discord.Color.red()))
        elif isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(embed=self._e(
                "❌ 引数不足", "`!auth` でヘルプを確認してください。",
                discord.Color.red()))


# ══════════════════════════════════════════════════════════════════
# ユーティリティ
# ══════════════════════════════════════════════════════════════════
def _io(data: bytes) -> io.BytesIO:
    return io.BytesIO(data)


_SPACE_RE = re.compile(r"[\s　]+")


def _norm(s: str) -> str:
    """回答の照合用。全角半角・大文字小文字・空白の違いを吸収する。"""
    return _SPACE_RE.sub("", unicodedata.normalize("NFKC", s or "")).lower()


# ── bot.py から呼ばれる入口 ────────────────────────────────────────
# setup() で入れる Cog への参照。
# bot.py 側は handle_auth_dm() 1本だけを見れば済むようにしたい。
_cog: AuthButton | None = None


async def handle_auth_dm(message: discord.Message) -> bool:
    """DM を認証の回答として処理したら True を返す。

    bot.py の on_message は DM を無条件で通報として扱うため、
    通報より先にここを通してもらう必要がある。
    """
    if _cog is None:
        return False
    try:
        if has_pending_dm(message.author.id):
            return await _cog.handle_dm_answer(message)
        # セッションが失効・再起動で消えていても、認証中だった人の DM を
        # 通報へ流してはいけない。受け皿で拾って問題を出し直す。
        return await _cog.handle_stale_dm(message)
    except Exception as e:  # noqa: BLE001 — 認証の失敗で通報経路を壊さない
        print(f"[Auth] DM 処理でエラー: {type(e).__name__}: {e}")
        return False


async def setup(bot: commands.Bot) -> None:
    global _cog
    _cog = AuthButton(bot)
    await bot.add_cog(_cog)
    print("[Auth] ボタン式認証システム v2 を読み込みました")
