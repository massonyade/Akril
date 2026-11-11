"""
Akril — 画像アーカイブシステム
サーバーに投稿された画像を update/[サーバー名]/ に自動保存。
・リアルタイム保存（on_message）
・再起動中に投稿された画像を起動時に補完（on_ready）
・バックグラウンド動作・メッセージ送信なし
・update/image_archive_config.json のみで設定可能

保存パス:
  update/[サーバー名]/[YYYY-MM-DD]/[チャンネル名]_[メッセージID]_[ファイル名]
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import unicodedata
from datetime import datetime, timezone

import discord
from discord.ext import commands
from utils import write_json_atomic

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "image_archive_config.json")
STATE_PATH  = os.path.join(BASE_DIR, "image_archive_state.json")

# ── デフォルト設定 ─────────────────────────────────────────────────
DEFAULT_CONFIG: dict = {
    # アーカイブ全体の有効/無効
    "enabled": True,

    # 保存する拡張子（小文字）
    "allowed_extensions": [".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff"],

    # 1ファイルの最大サイズ (MB) — これを超えるファイルはスキップ
    "max_file_size_mb": 8,

    # サーバー1つあたりの保存容量の上限 (MB)。
    # 1ファイルの上限しか無かったため、公開サーバーでは
    # 画像を投げ続けるだけでディスクを埋められる状態だった（= 単純なDoS）。
    # 上限に達したら保存をやめ、コンソールに1度だけ警告を出す。
    "max_total_mb_per_guild": 2048,

    # 再起動補完で遡る最大時間 (時間) — 長すぎると起動が重くなる
    "catchup_hours": 24,

    # チャンネルごとに補完する最大メッセージ数
    "catchup_limit_per_channel": 200,

    # 除外するチャンネルID (int のリスト)
    "exclude_channel_ids": [],

    # 除外するサーバーID (int のリスト)
    "exclude_guild_ids": [],

    # botのメッセージ内の画像も保存するか
    "save_bot_messages": False,

    # embedのimage/thumbnailも保存するか（外部URLは除く・添付のみ）
    "save_embed_images": False,
}

# 保存対象のContent-Typeプレフィックス
ALLOWED_CONTENT_TYPES = frozenset({
    "image/jpeg", "image/png", "image/gif",
    "image/webp", "image/bmp", "image/tiff",
})


# ── ヘルパー関数 ───────────────────────────────────────────────────
def _load_config() -> dict:
    if not os.path.exists(CONFIG_PATH):
        write_json_atomic(CONFIG_PATH, DEFAULT_CONFIG, indent=4)
        return dict(DEFAULT_CONFIG)
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        try:
            cfg = json.load(f)
            # 欠けているキーをデフォルトで補完
            for k, v in DEFAULT_CONFIG.items():
                cfg.setdefault(k, v)
            return cfg
        except json.JSONDecodeError:
            return dict(DEFAULT_CONFIG)


def _load_state() -> dict:
    if not os.path.exists(STATE_PATH):
        return {}
    with open(STATE_PATH, "r", encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return {}


def _save_state(state: dict) -> None:
    write_json_atomic(STATE_PATH, state, indent=4)


# Windows が予約しているデバイス名。フォルダ名に使うと makedirs が失敗する。
# サーバー名とチャンネル名は自由に付けられるので、「CON」という名前の
# サーバーを作られるだけで、そのサーバーのアーカイブが例外で止まっていた。
_RESERVED = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


def _sanitize(name: str, max_len: int = 40) -> str:
    """ファイルシステムで使えない文字を除去してフォルダ/ファイル名を安全にする"""
    # Unicode正規化。全角の ／ ： などを半角に寄せてから除去したいので先に行う
    name = unicodedata.normalize("NFKC", name)
    # 使用禁止文字を _ に置換
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name)
    # 連続する空白・_ を1つに。前後の . と空白も落として ".." を封じる
    name = re.sub(r"[\s_]+", "_", name).strip("_. ")
    name = name[:max_len] or "unknown"
    # 予約名は末尾に _ を付けて避ける（大文字小文字を問わない）
    if name.upper() in _RESERVED:
        name += "_"
    return name


def _guild_dir(guild: discord.Guild) -> str:
    """サーバー用のディレクトリパスを返す（なければ作成）。

    作成に失敗しても例外を外に出さない。
    ここは on_message の中から呼ばれるので、例外を投げると
    そのサーバーでは毎メッセージごとに失敗し続けることになる。
    """
    safe_name = _sanitize(guild.name)
    path = os.path.join(BASE_DIR, safe_name)
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        print(f"[ImageArchive][警告] 保存先を作れません（{safe_name}）: {e}")
        fallback = os.path.join(BASE_DIR, f"guild_{guild.id}")
        os.makedirs(fallback, exist_ok=True)
        return fallback
    return path


def _save_path(guild: discord.Guild, message: discord.Message, filename: str) -> str:
    """保存先フルパスを返す。日付ごとのサブフォルダに格納。"""
    date_str  = message.created_at.strftime("%Y-%m-%d")
    ch_safe   = _sanitize(message.channel.name, 20)
    file_safe = _sanitize(os.path.splitext(filename)[0], 30) + os.path.splitext(filename)[1].lower()
    subdir    = os.path.join(_guild_dir(guild), date_str)
    os.makedirs(subdir, exist_ok=True)
    return os.path.join(subdir, f"{ch_safe}_{message.id}_{file_safe}")


# サーバーごとの使用量キャッシュ。毎回 os.walk すると重いので、
# 起動時に1度数えてから、保存したぶんを足していく。
_usage_bytes: dict[str, int] = {}
_quota_warned: set[str] = set()


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def _quota_ok(guild: discord.Guild, cfg: dict, add_bytes: int) -> bool:
    """このサーバーの保存容量に余裕があるか。"""
    limit_mb = int(cfg.get("max_total_mb_per_guild", 2048) or 0)
    if limit_mb <= 0:
        return True
    key = _sanitize(guild.name)
    if key not in _usage_bytes:
        _usage_bytes[key] = _dir_size(os.path.join(BASE_DIR, key))
    if _usage_bytes[key] + add_bytes > limit_mb * 1024 * 1024:
        if key not in _quota_warned:
            _quota_warned.add(key)
            print(f"[ImageArchive][警告] {guild.name} の保存容量が上限 "
                  f"{limit_mb}MB に達しました。以降の保存を停止します。")
        return False
    return True


def _note_saved(guild: discord.Guild, size: int) -> None:
    key = _sanitize(guild.name)
    _usage_bytes[key] = _usage_bytes.get(key, 0) + size


def _is_allowed(attachment: discord.Attachment, cfg: dict) -> bool:
    """添付ファイルが保存対象か確認"""
    ext  = os.path.splitext(attachment.filename)[1].lower()
    size_mb = attachment.size / (1024 * 1024)

    if ext not in cfg["allowed_extensions"]:
        return False
    if size_mb > cfg["max_file_size_mb"]:
        return False
    if attachment.content_type:
        ct = attachment.content_type.split(";")[0].strip()
        if ct not in ALLOWED_CONTENT_TYPES:
            return False
    return True


async def _download(attachment: discord.Attachment, path: str) -> bool:
    """
    添付ファイルをダウンロードして保存。
    既存ファイルはスキップ。失敗してもクラッシュしない。
    """
    if os.path.exists(path):
        return False  # 重複スキップ
    try:
        data = await attachment.read()
        # 簡易整合性チェック（0バイトは保存しない）
        if not data:
            return False
        with open(path, "wb") as f:
            f.write(data)
        return True
    except (discord.HTTPException, discord.NotFound, OSError):
        return False


# ── Cog ───────────────────────────────────────────────────────────
class ImageArchive(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot   = bot
        self._lock = asyncio.Lock()  # state書き込みの競合防止

    def _is_target_guild(self, guild: discord.Guild, cfg: dict) -> bool:
        return (
            cfg["enabled"]
            and guild.id not in cfg["exclude_guild_ids"]
        )

    def _is_target_channel(self, channel: discord.abc.GuildChannel, cfg: dict) -> bool:
        return channel.id not in cfg["exclude_channel_ids"]

    # ── 起動時: 再起動中に投稿された画像を補完 ────────────────────
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        cfg   = _load_config()
        if not cfg["enabled"]:
            return

        state       = _load_state()
        catchup_h   = int(cfg.get("catchup_hours", 24))
        limit       = int(cfg.get("catchup_limit_per_channel", 200))
        now_ts      = datetime.now(timezone.utc).timestamp()
        saved_total = 0

        for guild in self.bot.guilds:
            if not self._is_target_guild(guild, cfg):
                continue

            gid      = str(guild.id)
            last_ts  = state.get(gid, {}).get("last_seen", None)

            # 初回起動: 現在時刻を記録するだけで過去分は取得しない
            if last_ts is None:
                async with self._lock:
                    state.setdefault(gid, {})["last_seen"] = now_ts
                    _save_state(state)
                print(f"[ImageArchive] 初回登録: {guild.name} — 以降の画像を保存します")
                continue

            # 再起動中の補完: last_seen 〜 現在 の範囲
            from_dt = datetime.fromtimestamp(last_ts, tz=timezone.utc)
            # catchup_hours を超えた場合は上限でクリップ
            from datetime import timedelta
            cutoff  = datetime.now(timezone.utc) - timedelta(hours=catchup_h)
            after_dt = max(from_dt, cutoff)

            for channel in guild.text_channels:
                if not self._is_target_channel(channel, cfg):
                    continue
                # 読み取り権限がなければスキップ
                perms = channel.permissions_for(guild.me)
                if not perms.read_message_history:
                    continue

                try:
                    async for msg in channel.history(
                        limit=limit, after=after_dt, oldest_first=True
                    ):
                        if not cfg["save_bot_messages"] and msg.author.bot:
                            continue
                        for att in msg.attachments:
                            if not _is_allowed(att, cfg):
                                continue
                            if not _quota_ok(guild, cfg, att.size):
                                break
                            path = _save_path(guild, msg, att.filename)
                            if await _download(att, path):
                                _note_saved(guild, att.size)
                                saved_total += 1
                except (discord.Forbidden, discord.HTTPException):
                    continue

            # last_seen を更新
            async with self._lock:
                state.setdefault(gid, {})["last_seen"] = now_ts
                _save_state(state)

        if saved_total:
            print(f"[ImageArchive] 再起動補完完了 — {saved_total} 件の画像を保存しました")

    # ── リアルタイム保存 ───────────────────────────────────────────
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not message.guild:
            return
        if not message.attachments:
            return

        cfg = _load_config()
        if not cfg["enabled"]:
            return
        if not self._is_target_guild(message.guild, cfg):
            return
        if not self._is_target_channel(message.channel, cfg):
            return
        if not cfg["save_bot_messages"] and message.author.bot:
            return

        saved = 0
        for att in message.attachments:
            if not _is_allowed(att, cfg):
                continue
            if not _quota_ok(message.guild, cfg, att.size):
                break
            path = _save_path(message.guild, message, att.filename)
            if await _download(att, path):
                _note_saved(message.guild, att.size)
                saved += 1

        # last_seen を更新
        if saved:
            async with self._lock:
                state = _load_state()
                gid   = str(message.guild.id)
                state.setdefault(gid, {})["last_seen"] = message.created_at.timestamp()
                _save_state(state)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ImageArchive(bot))
    print("[ImageArchive] 画像アーカイブシステムを読み込みました")