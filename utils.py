"""
Akril 共通ユーティリティ（設定・データ・セキュリティ検証）
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict
from typing import Any
from urllib.parse import urlparse

import discord

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SECURITY_CONFIG_PATH = os.path.join(BASE_DIR, "update", "security_config.json")

CONFIG_DEFAULTS: dict[str, Any] = {
    "token": "",
    "vt_api_key": "",
    "prefix": "!",
    "owner_ids": [],
    "dm_report_cooldown_sec": 120,
    "dm_report_mode": "all",
}

SECURITY_DEFAULTS: dict[str, Any] = {
    "invite_block": True,
    "mention_limit": 5,
    "everyone_ping_block": True,
    "scam_filter": True,
    "token_leak_block": True,
    "dangerous_files": True,
    "advanced_url": True,
    "dm_report_limit": True,
    "command_rate_limit": True,
    "command_burst": 6,
    "command_window_sec": 8.0,
    "restore_requires_manage_messages": True,
    "dangerous_role_alert": True,
    "webhook_alert": True,
    "channel_nuke_alert": True,
    "channel_nuke_threshold": 3,
    "channel_nuke_window_sec": 12.0,
    "new_account_days_warn": 7,
    "max_message_length": 2000,
    "honeypot_enabled": False,
    "honeypot_channel_id": None,
    "security_log_channel_id": None,
    "immune_role_ids": [],
    "trusted_role_ids": [],
    "url_bypass_role_ids": [],
}

URL_RE = re.compile(
    r"(?i)(?:https?://|www\.)[^\s<>\[\](){}\"']+"
    r"|(?:https?://)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}(?:/[^\s]*)?"
)
INVITE_RE = re.compile(
    r"(?i)(?:https?://)?(?:www\.)?"
    r"(?:discord\.(?:gg|io|me|li|com/invite|com/events)|discordapp\.com/invite)"
    r"/[a-z0-9-]+"
)
TOKEN_RE = re.compile(
    r"\b(?:mfa\.[A-Za-z0-9_-]{20,}|[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{27,})\b"
)
MENTION_RE = re.compile(r"<@!?\d+>|<@&\d+>")

DANGEROUS_EXTENSIONS = frozenset({
    ".exe", ".bat", ".cmd", ".com", ".scr", ".pif", ".msi", ".msp",
    ".jar", ".vbs", ".js", ".jse", ".wsf", ".wsh", ".ps1", ".psm1",
    ".reg", ".hta", ".cpl", ".dll", ".dmg", ".pkg", ".deb", ".rpm",
    ".apk", ".iso", ".lnk", ".inf",
})

SCAM_PATTERNS = re.compile(
    r"(?i)(?:"
    r"free\s*nitro|nitro\s*giveaway|discord\s*nitro\s*gift|"
    r"steam\s*community\s*gift|airdrop|claim\s*your\s*reward|"
    r"verify\s*your\s*account|login\s*to\s*claim|"
    r"公式\s*配布|無料\s*ニトロ|ニトロ\s*配布|"
    r"認証\s*してください|アカウント\s*確認|"
    r"discord\s*app\s*com\s*gift|discordgift"
    r")"
)

SUSPICIOUS_TLDS = frozenset({
    "zip", "mov", "top", "xyz", "click", "link", "gq", "tk", "ml", "cf", "ga",
})

DANGEROUS_PERMISSIONS = discord.Permissions(
    administrator=True,
    manage_guild=True,
    manage_roles=True,
    manage_channels=True,
    ban_members=True,
    kick_members=True,
    manage_webhooks=True,
    mention_everyone=True,
)


def write_json_atomic(path: str, data: Any, indent: int = 4) -> bool:
    """JSON を原子的に書き出す。成功したら True。

    各 Cog が持っている独自の `_save()` から呼ぶための公開ヘルパー。
    監査で分かったこと: economy / blackjack / stock / farm / lottery など
    **25 個のモジュールが自前で `open(path,"w")` + `json.dump()` をしていた。**
    この書き方だと書き込み中に落ちた時点でファイルが途中までになり、
    次の `_load()` が JSONDecodeError を掴んで `{}` を返す。
    つまり **残高や戦績が丸ごと消えたのと同じ状態**になる。

    手順は save_json と同じ。一時ファイルへ書き切ってから差し替える。
    """
    directory = os.path.dirname(path) or "."
    tmp = f"{path}.tmp"
    try:
        os.makedirs(directory, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
    except (OSError, TypeError, ValueError) as e:
        print(f"[utils][エラー] {os.path.basename(path)} の書き込みに失敗: {e}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False

    try:
        if os.path.exists(path):
            try:
                os.replace(path, f"{path}.bak")
            except OSError:
                pass
        os.replace(tmp, path)
        return True
    except OSError as e:
        print(f"[utils][エラー] {os.path.basename(path)} の差し替えに失敗: {e}")
        return False


def read_json_or_bak(path: str, default: Any) -> Any:
    """JSON を読む。壊れていたら .bak を試し、それも駄目なら default。

    各 Cog の `_load()` が `except: return {}` で全損を黙って受け入れていた。
    そこを差し替えるための公開ヘルパー。
    """
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
        print(f"[utils][警告] {os.path.basename(path)} を読めません: {e}")

    bak = f"{path}.bak"
    if os.path.exists(bak):
        try:
            with open(bak, "r", encoding="utf-8") as f:
                data = json.load(f)
            print(f"[utils] {os.path.basename(bak)} から復元しました")
            return data
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            pass
    print(f"[utils][警告] {os.path.basename(path)} は復元できませんでした")
    return default


def load_json(filename: str, default: Any) -> Any:
    """JSON を読む。壊れていたら直前の正常な内容（.bak）へ自動で戻す。

    なぜ .bak を見るか:
      旧実装は JSONDecodeError を掴んだら黙って default を返していた。
      書き込み中に落ちてファイルが途中までしか書かれていると、
      次の起動で **economy.json などが丸ごと初期化されたように見える**。
      しかも save_json が上からその default を書き戻すので、
      壊れたことに誰も気づかないまま全データが消える。
      save_json 側を原子的にした上で、読み側でも .bak に退避できるようにする。
    """
    path = filename if os.path.isabs(filename) else os.path.join(BASE_DIR, filename)
    if not os.path.exists(path):
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(default, f, indent=4, ensure_ascii=False)
        except OSError as e:
            print(f"[utils] {path} を作成できませんでした: {e}")
        return default

    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
        print(f"[utils][警告] {os.path.basename(path)} を読めません: {e}")

    # 壊れたファイルは消さずに退避しておく。原因を後から追えるようにする。
    try:
        broken = f"{path}.broken"
        if os.path.exists(broken):
            os.remove(broken)
        os.replace(path, broken)
        print(f"[utils] 壊れたファイルを {os.path.basename(broken)} に退避しました")
    except OSError:
        pass

    bak = f"{path}.bak"
    if os.path.exists(bak):
        try:
            with open(bak, "r", encoding="utf-8") as f:
                data = json.load(f)
            print(f"[utils] {os.path.basename(bak)} から復元しました")
            save_json(path, data)
            return data
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
            print(f"[utils][警告] バックアップも読めません: {e}")

    print(f"[utils][警告] {os.path.basename(path)} を初期値で作り直します")
    return default


def save_json(filename: str, data: Any) -> None:
    """JSON を**原子的に**書く。

    旧実装は開いたファイルへ直接 json.dump していた。
    停電・強制終了・書き込み中の例外でファイルが途中までになり、
    次回起動時に読めなくなる（= データ全損）経路があった。

    手順:
      ① 同じフォルダの一時ファイルに書き切って flush + fsync
      ② 既存ファイルを .bak へ退避（1世代）
      ③ os.replace で差し替える（同一ボリュームなら Windows でも原子的）
    途中で落ちても、元ファイルか .bak のどちらかは必ず無傷で残る。
    """
    path = filename if os.path.isabs(filename) else os.path.join(BASE_DIR, filename)
    directory = os.path.dirname(path) or "."
    tmp = f"{path}.tmp"

    try:
        os.makedirs(directory, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
    except (OSError, TypeError, ValueError) as e:
        # シリアライズ失敗でも元ファイルは触っていないので無傷
        print(f"[utils][エラー] {os.path.basename(path)} の書き込みに失敗: {e}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return

    try:
        if os.path.exists(path):
            bak = f"{path}.bak"
            try:
                os.replace(path, bak)
            except OSError:
                pass
        os.replace(tmp, path)
    except OSError as e:
        print(f"[utils][エラー] {os.path.basename(path)} の差し替えに失敗: {e}")


def owner_ids() -> set[int]:
    """Bot の持ち主（config.json の owner_ids）。

    以前はここに制作者の Discord ID を直接書いていたが、
    公開にあたって設定へ移した。空なら「持ち主は居ない」扱いになり、
    持ち主専用の機能は**誰も使えない**。
    """
    try:
        raw = load_config().get("owner_ids", []) or []
    except Exception:  # noqa: BLE001 — 設定が壊れていても止めない
        return set()
    out = set()
    for x in raw:
        try:
            out.add(int(x))
        except (TypeError, ValueError):
            continue
    return out


def is_owner_id(user_id: Any) -> bool:
    """この人は Bot の持ち主か。owner_ids が空なら常に False。"""
    try:
        return int(user_id) in owner_ids()
    except (TypeError, ValueError):
        return False


def load_config() -> dict[str, Any]:
    """config.json を読み込み、欠けているキーのみ補完。環境変数で上書き可能。"""
    cfg = load_json("config.json", dict(CONFIG_DEFAULTS))
    for key, value in CONFIG_DEFAULTS.items():
        cfg.setdefault(key, value)

    env_token = os.environ.get("DISCORD_TOKEN", "").strip()
    if env_token:
        cfg["token"] = env_token

    env_vt = os.environ.get("VT_API_KEY", "").strip()
    if env_vt:
        cfg["vt_api_key"] = env_vt

    return cfg


#  Discord 側の上限。超えると送信時に HTTPException で落ちる。
EMBED_TITLE_LIMIT = 256
EMBED_DESC_LIMIT  = 4096


def create_embed(title: str, description: str, color=discord.Color.blue()) -> discord.Embed:
    """埋め込みを作る。**上限を超えた分はここで切り詰める。**

    なぜここで切るか:
      この関数は 170 箇所以上から呼ばれており、
      引数にユーザーの入力（コマンドの文字列引数やメッセージ本文）が
      そのまま入る箇所がいくつもある。Discord のメッセージは最大 4000 文字
      あるので、長い入力を渡されると description の上限 4096 を超えて
      送信が例外になり、**コマンドが応答を返せなくなる**。
      呼び出し側を全部直すより、出口で必ず収まるようにするほうが確実。
    """
    t = str(title) if title is not None else ""
    d = str(description) if description is not None else ""
    if len(t) > EMBED_TITLE_LIMIT:
        t = t[:EMBED_TITLE_LIMIT - 1] + "…"
    if len(d) > EMBED_DESC_LIMIT:
        d = d[:EMBED_DESC_LIMIT - 20] + "\n…（以下省略）"
    return discord.Embed(title=t, description=d, color=color)


def load_security_file() -> dict[str, Any]:
    if not os.path.exists(SECURITY_CONFIG_PATH):
        return {"defaults": dict(SECURITY_DEFAULTS), "guilds": {}}
    with open(SECURITY_CONFIG_PATH, "r", encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return {"defaults": dict(SECURITY_DEFAULTS), "guilds": {}}


def save_security_file(data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(SECURITY_CONFIG_PATH), exist_ok=True)
    with open(SECURITY_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)


def get_guild_security_settings(
    guild_id: int,
    *,
    data_store: dict | None = None,
    config: dict | None = None,
) -> dict[str, Any]:
    merged = dict(SECURITY_DEFAULTS)
    file_cfg = load_security_file()
    merged.update(file_cfg.get("defaults", {}))

    if config:
        if config.get("dm_report_cooldown_sec") is not None:
            merged["dm_report_cooldown_sec"] = config["dm_report_cooldown_sec"]

    if data_store is not None and guild_id:
        g = data_store.get(str(guild_id), {})
        merged.update(g.get("security", {}))

    merged.update(file_cfg.get("guilds", {}).get(str(guild_id), {}))
    return merged


def set_guild_security_toggle(
    guild_id: int,
    key: str,
    value: Any,
    *,
    data_store: dict | None = None,
) -> dict[str, Any]:
    file_cfg = load_security_file()
    gid = str(guild_id)
    file_cfg.setdefault("guilds", {})
    file_cfg["guilds"].setdefault(gid, {})
    file_cfg["guilds"][gid][key] = value
    save_security_file(file_cfg)

    if data_store is not None:
        data_store.setdefault(gid, {})
        data_store[gid].setdefault("security", {})
        data_store[gid]["security"][key] = value
        save_json("data.json", data_store)

    return get_guild_security_settings(guild_id, data_store=data_store)


def is_trusted_member(member: discord.Member, settings: dict[str, Any]) -> bool:
    if member.guild_permissions.administrator:
        return True
    immune = {int(r) for r in settings.get("immune_role_ids", []) if r}
    role_ids = {r.id for r in member.roles}
    return bool(immune & role_ids)


def count_mentions(content: str) -> int:
    return len(MENTION_RE.findall(content))


def extract_urls(content: str) -> list[str]:
    return URL_RE.findall(content)


def normalize_host(url: str) -> str | None:
    raw = url if "://" in url else f"http://{url}"
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        return host or None
    except ValueError:
        return None


def host_matches_whitelist(host: str, whitelist: list[str]) -> bool:
    host = host.lower()
    for entry in whitelist:
        domain = entry.lower().strip().lstrip(".")
        if not domain:
            continue
        if host == domain or host.endswith("." + domain):
            return True
    return False


def is_url_allowed(url: str, whitelist: list[str]) -> bool:
    host = normalize_host(url)
    if not host:
        return False
    if host_matches_whitelist(host, whitelist):
        return True
    if re.match(r"^\d{1,3}(\.\d{1,3}){3}$", host):
        return False
    tld = host.rsplit(".", 1)[-1] if "." in host else ""
    if tld in SUSPICIOUS_TLDS:
        return False
    try:
        host.encode("ascii")
    except UnicodeEncodeError:
        return False
    if host != host.encode("ascii", "ignore").decode("ascii"):
        return False
    return False


def has_invite(content: str) -> bool:
    return bool(INVITE_RE.search(content))


def has_scam_pattern(content: str) -> bool:
    return bool(SCAM_PATTERNS.search(content))


def has_token_leak(content: str) -> bool:
    return bool(TOKEN_RE.search(content))


def dangerous_attachment(filename: str) -> bool:
    lower = filename.lower()
    return any(lower.endswith(ext) for ext in DANGEROUS_EXTENSIONS)


def role_has_dangerous_permissions(role: discord.Role) -> bool:
    return bool(role.permissions.value & DANGEROUS_PERMISSIONS.value)


def bot_can_manage_role(guild: discord.Guild, role: discord.Role) -> bool:
    me = guild.me
    if not me:
        return False
    return me.top_role > role and not role.managed


class SlidingWindowCounter:
    def __init__(self) -> None:
        self._events: dict[Any, list[float]] = defaultdict(list)

    def hit(self, key: Any, window: float, limit: int) -> bool:
        now = time.time()
        bucket = self._events[key]
        bucket.append(now)
        self._events[key] = [t for t in bucket if now - t <= window]
        return len(self._events[key]) >= limit

    def clear(self, key: Any) -> None:
        self._events.pop(key, None)


async def resolve_security_log_channel(
    guild: discord.Guild,
    settings: dict[str, Any],
    get_guild_data_fn,
) -> discord.TextChannel | None:
    log_id = settings.get("security_log_channel_id")
    if log_id:
        ch = guild.get_channel(int(log_id))
        if isinstance(ch, discord.TextChannel):
            return ch
    g_data = get_guild_data_fn(guild.id)
    for feature in ("gatekeeper", "report", "url_log", "tracer"):
        cid = g_data.get("channels", {}).get(feature)
        if cid:
            ch = guild.get_channel(cid)
            if isinstance(ch, discord.TextChannel):
                return ch
    return None


async def send_security_alert(
    guild: discord.Guild,
    settings: dict[str, Any],
    title: str,
    description: str,
    get_guild_data_fn,
    *,
    color: discord.Color = discord.Color.dark_red(),
) -> None:
    channel = await resolve_security_log_channel(guild, settings, get_guild_data_fn)
    if not channel:
        return
    try:
        await channel.send(embed=create_embed(title, description, color))
    except discord.HTTPException:
        pass
