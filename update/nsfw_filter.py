"""
Akril — NSFWフィルターシステム v4.1（詳細ログ強化版）

モデル1: nudenet       — 部位別検出（ラベル別閾値・サーバー個別設定対応）
モデル2: Falconsai ViT — 全体NSFW判定（男女均等・transformers使用）
両モデルを並列実行し、いずれかが閾値超えで削除。

追加ログ項目:
  ユーザー情報 / アカウント年齢 / サーバー在籍期間 / 所持ロール /
  違反回数 / メッセージID・テキスト / ファイル詳細 / 画像サイズ /
  ファイルハッシュ / 全ラベルスコア / 処理時間 / 対処詳細
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from functools import partial

import discord
from discord.ext import commands

from utils import create_embed, read_json_or_bak, write_json_atomic

try:
    from nudenet import NudeDetector
    from PIL import Image as _PIL
    _nudenet = NudeDetector()
    _NUDENET = True
except Exception as _e:
    _nudenet = None; _PIL = None; _NUDENET = False
    print(f"[NSFWFilter] nudenet エラー: {_e}")

try:
    from transformers import AutoImageProcessor, AutoModelForImageClassification
    import torch
    _TORCH = True
except Exception as _e:
    _TORCH = False
    print(f"[NSFWFilter] transformers/torch エラー: {_e}")

NSFW_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nsfw_config.json")
JST       = timezone(timedelta(hours=9))

DEFAULT_LABEL_THRESHOLDS: dict[str, float] = {
    "FEMALE_GENITALIA_EXPOSED": 0.5,
    "FEMALE_BREAST_EXPOSED":    0.5,
    "MALE_GENITALIA_EXPOSED":   0.10,
    "ANUS_EXPOSED":             0.25,
    "BUTTOCKS_EXPOSED":         0.5,
}
NSFW_LABELS = frozenset(DEFAULT_LABEL_THRESHOLDS.keys())

LABEL_JP: dict[str, str] = {
    "FEMALE_GENITALIA_EXPOSED": "女性器（露出）",
    "FEMALE_BREAST_EXPOSED":    "胸部・女性（露出）",
    "MALE_GENITALIA_EXPOSED":   "男性器（露出）",
    "ANUS_EXPOSED":             "肛門（露出）",
    "BUTTOCKS_EXPOSED":         "臀部（露出）",
}

LABEL_ALIASES: dict[str, str] = {
    "1": "FEMALE_GENITALIA_EXPOSED", "female_gen":    "FEMALE_GENITALIA_EXPOSED",
    "2": "FEMALE_BREAST_EXPOSED",    "female_breast": "FEMALE_BREAST_EXPOSED",
    "3": "MALE_GENITALIA_EXPOSED",   "male_gen":      "MALE_GENITALIA_EXPOSED",
    "4": "ANUS_EXPOSED",             "anus":          "ANUS_EXPOSED",
    "5": "BUTTOCKS_EXPOSED",         "buttocks":      "BUTTOCKS_EXPOSED",
}

DEFAULT_THRESHOLD = 0.5
MAX_SIZE_MB       = 15
SUPPORTED_EXTS    = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"})


# ══════════════════════════════════════════════════════════════════
# Falconsai ViT
# ══════════════════════════════════════════════════════════════════
class FalconsaiNSFW:
    MODEL_ID = "Falconsai/nsfw_image_detection"
    def __init__(self) -> None:
        self._processor = None; self._model = None
        self._nsfw_idx = 1; self.ready = False
    def _sync_load(self) -> bool:
        try:
            print("[NSFWFilter] Falconsai: モデルをダウンロード中...")
            self._processor = AutoImageProcessor.from_pretrained(self.MODEL_ID)
            self._model     = AutoModelForImageClassification.from_pretrained(self.MODEL_ID)
            self._model.eval()
            for idx, lbl in self._model.config.id2label.items():
                if lbl.lower() == "nsfw":
                    self._nsfw_idx = idx; break
            self.ready = True
            print(f"[NSFWFilter] Falconsai: 準備完了 (NSFWラベル={self._nsfw_idx})")
            return True
        except Exception as e:
            print(f"[NSFWFilter] Falconsai: ロードエラー → {e}"); return False
    async def load(self) -> bool:
        if not _TORCH: return False
        return await asyncio.get_event_loop().run_in_executor(None, self._sync_load)
    def predict(self, image_bytes: bytes) -> float:
        if not self.ready or not _PIL: return 0.0
        try:
            img    = _PIL.open(io.BytesIO(image_bytes)).convert("RGB")
            inputs = self._processor(images=img, return_tensors="pt")
            with torch.no_grad():
                probs = torch.softmax(self._model(**inputs).logits, dim=-1)
            return float(probs[0][self._nsfw_idx].item())
        except Exception: return 0.0

_falconsai = FalconsaiNSFW() if _TORCH else None


# ── データ読み書き ─────────────────────────────────────────────────
def _load() -> dict:
    return read_json_or_bak(NSFW_PATH, {})

def _save(data: dict) -> None:
    write_json_atomic(NSFW_PATH, data, indent=4)

def _cfg(data: dict, guild_id: int) -> dict:
    gid = str(guild_id)
    data.setdefault(gid, {
        "enabled": False, "threshold": DEFAULT_THRESHOLD,
        "label_thresholds": {}, "exempt_channel_ids": [],
        "log_channel_id": None, "skip_admin": True,
        "violations": {},
    })
    for k in ("skip_admin", "label_thresholds", "violations"):
        data[gid].setdefault(k, {} if k != "skip_admin" else True)
    return data[gid]

def _get_label_threshold(cfg: dict, label: str) -> float:
    return cfg.get("label_thresholds", {}).get(
        label, DEFAULT_LABEL_THRESHOLDS.get(label, DEFAULT_THRESHOLD)
    )

def _add_violation(data: dict, cfg: dict, user_id: int) -> int:
    uid = str(user_id)
    cfg.setdefault("violations", {})
    cfg["violations"][uid] = cfg["violations"].get(uid, 0) + 1
    return cfg["violations"][uid]

def _get_violation_count(cfg: dict, user_id: int) -> int:
    return cfg.get("violations", {}).get(str(user_id), 0)

def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")

def _age_str(dt: datetime) -> str:
    days = (datetime.now(timezone.utc) - dt.replace(tzinfo=timezone.utc)).days
    if days < 1:   return "本日"
    if days < 30:  return f"{days}日前"
    if days < 365: return f"{days//30}ヶ月前"
    return f"{days//365}年{(days%365)//30}ヶ月前"


# ── nudenet 判定 ───────────────────────────────────────────────────
def _nudenet_predict(image_bytes: bytes, ext: str, cfg: dict) -> tuple[float, list[str], list[dict]]:
    suffix = ext if ext.startswith(".") else f".{ext}"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(image_bytes); tmp_path = tmp.name
    try:
        all_dets = _nudenet.detect(tmp_path)
    finally:
        try: os.unlink(tmp_path)
        except OSError: pass
    nsfw_hits = [
        d for d in all_dets
        if d.get("class") in NSFW_LABELS
        and d["score"] >= _get_label_threshold(cfg, d["class"])
    ]
    if not nsfw_hits: return 0.0, [], all_dets
    return max(d["score"] for d in nsfw_hits), list({d["class"] for d in nsfw_hits}), all_dets

async def _predict_dual(loop, image_bytes, ext, cfg):
    tasks = [
        loop.run_in_executor(None, partial(_nudenet_predict, image_bytes, ext, cfg))
        if _NUDENET else asyncio.coroutine(lambda: (0.0, [], []))(),
        loop.run_in_executor(None, partial(_falconsai.predict, image_bytes))
        if (_falconsai and _falconsai.ready) else asyncio.coroutine(lambda: 0.0)(),
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    n_res = results[0]
    n_score, n_labels, n_all = (n_res if not isinstance(n_res, Exception) else (0.0, [], []))
    o_res   = results[1]
    o_score = float(o_res) if isinstance(o_res, (int, float)) else 0.0
    return n_score, n_labels, n_all, o_score


# ══════════════════════════════════════════════════════════════════
# 詳細ログ生成
# ══════════════════════════════════════════════════════════════════
def _build_log_embeds(
    message:         discord.Message,
    att:             discord.Attachment,
    image_bytes:     bytes,
    n_score:         float,
    n_labels:        list[str],
    n_all:           list[dict],
    o_score:         float,
    threshold:       float,
    cfg:             dict,
    delete_ok:       bool,
    delete_reason:   str,
    dm_ok:           bool,
    test_mode:       bool,
    proc_sec:        float,
    violation_count: int,
) -> list[discord.Embed]:
    """詳細ログ用のembedリストを生成（最大2枚）"""

    member: discord.Member = message.author
    guild  = message.guild
    now    = _now()
    prefix = "🧪 [テスト] " if test_mode else ""

    # ── 画像情報の収集 ──────────────────────────────────────────
    img_w = img_h = 0
    try:
        img       = _PIL.open(io.BytesIO(image_bytes))
        img_w, img_h = img.size
    except Exception:
        pass

    file_hash  = hashlib.sha256(image_bytes).hexdigest()[:20]
    size_kb    = att.size / 1024
    size_str   = f"{size_kb:.1f} KB" if size_kb < 1024 else f"{size_kb/1024:.2f} MB"
    content_type = att.content_type or "不明"

    # ── ユーザー情報 ─────────────────────────────────────────────
    acct_created = member.created_at.strftime("%Y/%m/%d")
    acct_age     = _age_str(member.created_at)
    joined_at    = member.joined_at.strftime("%Y/%m/%d") if member.joined_at else "不明"
    joined_age   = _age_str(member.joined_at) if member.joined_at else "不明"
    # 上位5ロール（@everyone除く）
    roles = [r for r in reversed(member.roles) if r.name != "@everyone"][:5]
    role_str = " ".join(r.mention for r in roles) if roles else "なし"

    # ── 違反重要度 ──────────────────────────────────────────────
    if violation_count >= 5:
        severity = "🔴 常習（5回以上）"
    elif violation_count >= 3:
        severity = "🟠 要注意（3〜4回）"
    elif violation_count >= 2:
        severity = "🟡 複数回（2回）"
    else:
        severity = "🟢 初回"

    # ── メッセージテキスト ────────────────────────────────────────
    msg_text = message.content.strip()
    if len(msg_text) > 100:
        msg_text = msg_text[:100] + "…"
    msg_text = msg_text if msg_text else "（テキストなし）"

    # ── nudenet 全ラベル詳細 ──────────────────────────────────────
    nudenet_detail_lines = []
    nsfw_det = [d for d in n_all if d.get("class") in NSFW_LABELS]
    other_det = [d for d in n_all if d.get("class") not in NSFW_LABELS]

    for d in sorted(nsfw_det, key=lambda x: -x["score"]):
        lbl   = d.get("class", "?")
        sc    = d.get("score", 0)
        limit = _get_label_threshold(cfg, lbl)
        hit   = sc >= limit
        bar   = "🟥" * round(sc * 10) + "⬜" * (10 - round(sc * 10))
        nudenet_detail_lines.append(
            f"{'🚨' if hit else '⬜'} {LABEL_JP.get(lbl, lbl)}\n"
            f"　`{bar}` **{round(sc*100,1)}%**（閾値: {round(limit*100)}%）"
        )

    # その他検出（NSFW以外）
    other_top = sorted(other_det, key=lambda x: -x["score"])[:3]
    if other_top:
        nudenet_detail_lines.append("\n**その他の検出（上位3件）:**")
        for d in other_top:
            nudenet_detail_lines.append(
                f"・{d.get('class','?')}: {round(d.get('score',0)*100,1)}%"
            )

    nudenet_detail = "\n".join(nudenet_detail_lines) if nudenet_detail_lines else "検出なし"

    # Falconsai バー
    o_bar    = "🟥" * round(o_score * 10) + "⬜" * (10 - round(o_score * 10))
    o_status = "🚨 NSFW検出" if o_score >= threshold else f"✅ 安全 ({round(o_score*100,1)}%)"

    # ── Embed 1: ユーザー・メッセージ情報 ────────────────────────
    e1_color = discord.Color.orange() if test_mode else discord.Color.dark_red()
    e1 = discord.Embed(
        title=f"{prefix}🔞 NSFWコンテンツ検出 — 詳細ログ (1/2)",
        color=e1_color,
        timestamp=message.created_at,
    )

    # ユーザー情報
    e1.add_field(
        name="👤 送信者",
        value=(
            f"{member.mention}\n"
            f"ユーザー名: `{member.name}`\n"
            f"表示名: `{member.display_name}`\n"
            f"ID: `{member.id}`"
        ),
        inline=True,
    )
    e1.add_field(
        name="📅 アカウント情報",
        value=(
            f"作成日: `{acct_created}`\n"
            f"　({acct_age})\n"
            f"参加日: `{joined_at}`\n"
            f"　({joined_age})"
        ),
        inline=True,
    )
    e1.add_field(
        name="⚠️ 違反履歴",
        value=(
            f"**このサーバーで {violation_count} 回目**\n"
            f"重要度: {severity}"
        ),
        inline=True,
    )
    e1.add_field(
        name="🎭 所持ロール（上位5つ）",
        value=role_str,
        inline=False,
    )

    # メッセージ情報
    e1.add_field(
        name="💬 メッセージ情報",
        value=(
            f"チャンネル: {message.channel.mention}\n"
            f"メッセージID: `{message.id}`\n"
            f"テキスト内容:\n```{msg_text}```"
        ),
        inline=False,
    )
    e1.add_field(
        name="🖼️ ファイル情報",
        value=(
            f"ファイル名: `{att.filename}`\n"
            f"サイズ: `{size_str}`\n"
            f"種類: `{content_type}`\n"
            f"解像度: `{img_w}×{img_h}px`" if img_w else
            f"ファイル名: `{att.filename}`\n"
            f"サイズ: `{size_str}`\n"
            f"種類: `{content_type}`"
        ),
        inline=True,
    )
    e1.add_field(
        name="🔑 ファイルハッシュ",
        value=f"`SHA256: {file_hash}...`\n（重複検出・照合用）",
        inline=True,
    )
    e1.add_field(
        name="🔗 画像URL",
        value=f"[Discord CDN]({att.url})",
        inline=True,
    )

    if test_mode:
        e1.add_field(name="🧪 テストモード", value="管理者スキップが無効です", inline=False)

    e1.set_thumbnail(url=member.display_avatar.url)
    e1.set_footer(text=f"{now} JST  |  Akril NSFWフィルター v4.1")

    # ── Embed 2: 検出結果・対処 ───────────────────────────────────
    e2 = discord.Embed(
        title=f"{prefix}🔞 NSFWコンテンツ検出 — 詳細ログ (2/2)",
        color=e1_color,
    )

    e2.add_field(
        name="🔍 nudenet 検出結果（全ラベル）",
        value=nudenet_detail[:1020] if nudenet_detail else "検出なし",
        inline=False,
    )
    e2.add_field(
        name="🤖 Falconsai ViT スコア",
        value=(
            f"`{o_bar}` **{round(o_score*100,1)}%**\n"
            f"（閾値: {round(threshold*100)}%） → {o_status}"
        ),
        inline=False,
    )
    e2.add_field(
        name="⚡ 処理時間",
        value=f"`{proc_sec:.2f}秒`（両モデル並列）",
        inline=True,
    )
    e2.add_field(
        name="📊 グローバル閾値",
        value=f"`{round(threshold*100)}%`",
        inline=True,
    )
    e2.add_field(name="\u200b", value="\u200b", inline=True)

    # 対処結果
    e2.add_field(
        name="🗑️ メッセージ削除",
        value=f"{'✅ 成功' if delete_ok else f'❌ 失敗: {delete_reason}'}",
        inline=True,
    )
    e2.add_field(
        name="📩 DM通知",
        value="✅ 送信成功" if dm_ok else "❌ DM拒否または権限不足",
        inline=True,
    )
    e2.add_field(
        name="🔢 今回の違反カウント後",
        value=f"**{violation_count} 回** → {severity}",
        inline=True,
    )

    # 検出ソース
    sources = []
    if n_score > 0 and n_labels:
        label_jp = "、".join(LABEL_JP.get(lb, lb) for lb in n_labels)
        sources.append(f"nudenet: {label_jp}（{round(n_score*100,1)}%）")
    if o_score >= threshold:
        sources.append(f"Falconsai: {round(o_score*100,1)}%")
    e2.add_field(
        name="🚨 検出トリガー",
        value="\n".join(sources) if sources else "—",
        inline=False,
    )

    e2.set_footer(text=f"{now} JST  |  Akril NSFWフィルター v4.1")

    return [e1, e2]


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class NSFWFilter(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot  = bot
        self.loop = asyncio.get_event_loop()
        asyncio.ensure_future(self._startup())

    async def _startup(self) -> None:
        await self.bot.wait_until_ready()
        if _NUDENET and _PIL:
            try:
                buf = io.BytesIO()
                _PIL.new("RGB", (64, 64), (255, 255, 255)).save(buf, format="PNG")
                await self.loop.run_in_executor(
                    None, partial(_nudenet_predict, buf.getvalue(), ".png", {})
                )
                print("[NSFWFilter] nudenet: ウォームアップ完了")
            except Exception: pass
        if _falconsai:
            await _falconsai.load()

    def _e(self, t, d, c): return create_embed(t, d, c)

    async def _debug_log(self, ch, step, detail, ok=True):
        if not ch: return
        embed = discord.Embed(
            description=f"{'✅' if ok else '❌'} **[DEBUG {step}]** {detail}",
            color=discord.Color.green() if ok else discord.Color.red(),
        )
        embed.set_footer(text=_now() + " JST  |  🧪 NSFWテストモード")
        try: await ch.send(embed=embed)
        except discord.HTTPException: pass

    # ── メッセージ監視 ─────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not (message.guild and not message.author.bot): return
        if not isinstance(message.author, discord.Member): return
        if not message.attachments: return

        data      = _load()
        cfg       = _cfg(data, message.guild.id)
        test_mode = not cfg.get("skip_admin", True)

        log_id   = cfg.get("log_channel_id")
        debug_ch = None
        if test_mode and log_id:
            ch = message.guild.get_channel(int(log_id))
            if isinstance(ch, discord.TextChannel):
                debug_ch = ch

        if not cfg.get("enabled"):
            if test_mode: await self._debug_log(debug_ch, "1/7 有効チェック", "NSFWフィルターが **無効** です。", ok=False)
            return
        if message.channel.id in cfg.get("exempt_channel_ids", []):
            if test_mode: await self._debug_log(debug_ch, "2/7 除外チャンネル", f"{message.channel.mention} は除外チャンネルです。", ok=False)
            return
        if cfg.get("skip_admin", True) and message.author.guild_permissions.administrator:
            return

        threshold = float(cfg.get("threshold", DEFAULT_THRESHOLD))
        if test_mode:
            await self._debug_log(debug_ch, "1/7 受信",
                f"送信者: {message.author.mention}\nチャンネル: {message.channel.mention}\n添付数: {len(message.attachments)}個")

        for idx, att in enumerate(message.attachments, 1):
            ext     = os.path.splitext(att.filename)[1].lower()
            size_mb = att.size / (1024 * 1024)

            if test_mode:
                await self._debug_log(debug_ch, f"2/7 添付確認 [{idx}]",
                    f"ファイル名: `{att.filename}`\n"
                    f"拡張子: `{ext}` → {'✅ 対応' if ext in SUPPORTED_EXTS else '❌ 非対応'}\n"
                    f"サイズ: `{size_mb:.2f}MB` → {'✅ OK' if size_mb <= MAX_SIZE_MB else '❌ 超過'}",
                    ok=ext in SUPPORTED_EXTS and size_mb <= MAX_SIZE_MB)

            if ext not in SUPPORTED_EXTS or att.size > MAX_SIZE_MB * 1024 * 1024:
                continue

            try:
                image_bytes = await att.read()
                if test_mode: await self._debug_log(debug_ch, f"3/7 ダウンロード [{idx}]", f"成功（{len(image_bytes):,} bytes）")
            except Exception as e:
                if test_mode: await self._debug_log(debug_ch, f"3/7 ダウンロード [{idx}]", f"失敗: `{e}`", ok=False)
                continue

            if test_mode: await self._debug_log(debug_ch, f"4/7 判定開始 [{idx}]", "nudenet + Falconsai を並列実行中...")

            # 処理時間計測
            t_start = time.monotonic()
            n_score, n_labels, n_all, o_score = await _predict_dual(self.loop, image_bytes, ext, cfg)
            proc_sec = time.monotonic() - t_start

            is_nsfw_n = len(n_labels) > 0
            is_nsfw_o = o_score >= threshold
            is_nsfw   = is_nsfw_n or is_nsfw_o

            if test_mode:
                raw_lines = []
                for d in n_all:
                    lbl, sc = d.get("class","?"), d.get("score",0)
                    limit   = _get_label_threshold(cfg, lbl)
                    if lbl in NSFW_LABELS:
                        raw_lines.append(
                            f"{'🚨' if sc>=limit else '⬜'} {LABEL_JP.get(lbl,lbl)}: **{round(sc*100,1)}%**（閾値:{round(limit*100)}%）"
                        )
                o_bar = "🟥" * round(o_score*10) + "⬜" * (10-round(o_score*10))
                await self._debug_log(debug_ch, f"4/7 判定結果 [{idx}]",
                    f"**nudenet:**\n" + ("\n".join(raw_lines) or "対象ラベルなし") +
                    f"\n\n**Falconsai:** `{o_bar}` **{round(o_score*100,1)}%**\n"
                    f"処理時間: {proc_sec:.2f}秒\n\n"
                    f"**総合:** {'🚨 削除対象' if is_nsfw else '✅ 安全'}",
                    ok=is_nsfw)

            if not is_nsfw: continue

            # ── 違反カウントを増やす ──────────────────────────────
            violation_count = _add_violation(data, cfg, message.author.id)
            _save(data)

            label_jp     = "、".join(LABEL_JP.get(lb, lb) for lb in n_labels) if n_labels else "—"
            sources      = []
            if is_nsfw_n: sources.append(f"nudenet {round(n_score*100,1)}%")
            if is_nsfw_o: sources.append(f"Falconsai {round(o_score*100,1)}%")
            source_str   = " / ".join(sources)
            title_prefix = "🧪 [テスト] " if test_mode else ""

            # 削除
            delete_ok, delete_reason = False, ""
            try:
                await message.delete()
                delete_ok, delete_reason = True, "削除成功"
            except discord.Forbidden:   delete_reason = "権限不足"
            except discord.NotFound:    delete_reason = "既に存在しません"
            except Exception as e:      delete_reason = f"エラー: {e}"

            if test_mode: await self._debug_log(debug_ch, "5/7 削除", delete_reason, ok=delete_ok)

            # チャンネル警告
            warn = discord.Embed(
                title=f"{title_prefix}🔞 不適切な画像を検出しました",
                description=(
                    f"{message.author.mention} が送信した画像を削除しました。\n"
                    f"**検出内容:** {label_jp}\n**検出元:** {source_str}"
                    + ("\n\n*🧪 テストモード中の検出です*" if test_mode else "")
                ),
                color=discord.Color.orange() if test_mode else discord.Color.dark_red(),
            )
            warn.set_footer(text="この警告は 8 秒後に自動削除されます")
            try:
                wm = await message.channel.send(embed=warn)
                if test_mode: await self._debug_log(debug_ch, "6/7 チャンネル警告", "送信成功")
                await asyncio.sleep(8); await wm.delete()
            except (discord.Forbidden, discord.HTTPException, discord.NotFound):
                if test_mode: await self._debug_log(debug_ch, "6/7 チャンネル警告", "送信失敗", ok=False)

            # DM通知
            dm = discord.Embed(
                title=f"{title_prefix}🔞 送信した画像が削除されました",
                description=(
                    f"**サーバー:** {message.guild.name}\n"
                    f"**チャンネル:** {message.channel.name}\n"
                    f"**検出内容:** {label_jp}\n**検出元:** {source_str}\n"
                    f"**このサーバーでの違反回数:** {violation_count}回"
                    + ("\n\n*🧪 テストモード中の検出です*" if test_mode else
                       "\n\n不適切なコンテンツの送信はおやめください。")
                ),
                color=discord.Color.orange() if test_mode else discord.Color.red(),
            )
            dm.set_footer(text=_now() + " JST  |  Akril NSFWフィルター")
            dm_ok = False
            try:
                await message.author.send(embed=dm); dm_ok = True
            except (discord.Forbidden, discord.HTTPException): pass
            if test_mode: await self._debug_log(debug_ch, "7/7 DM通知", "送信成功" if dm_ok else "DM拒否", ok=dm_ok)

            # 詳細ログ送信（2枚のembed）
            if log_id:
                log_ch = message.guild.get_channel(int(log_id))
                if isinstance(log_ch, discord.TextChannel):
                    embeds = _build_log_embeds(
                        message, att, image_bytes,
                        n_score, n_labels, n_all, o_score,
                        threshold, cfg,
                        delete_ok, delete_reason, dm_ok,
                        test_mode, proc_sec, violation_count,
                    )
                    for emb in embeds:
                        try: await log_ch.send(embed=emb)
                        except discord.HTTPException: pass
            break

    # ══════════════════════════════════════════════════════════════
    # コマンド群（既存のまま）
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="nsfw", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def nsfw_cmd(self, ctx): data=_load(); cfg=_cfg(data, ctx.guild.id); await self._show_status(ctx, cfg)

    async def _show_status(self, ctx, cfg):
        enabled=cfg.get("enabled",False); threshold=float(cfg.get("threshold",DEFAULT_THRESHOLD))
        exempt=cfg.get("exempt_channel_ids",[]); log_id=cfg.get("log_channel_id")
        skip_admin=cfg.get("skip_admin",True); filled=round(threshold*10); bar="🟥"*filled+"⬜"*(10-filled)
        label_lines="\n".join(f"`{i}` {LABEL_JP[lb]}: **{round(_get_label_threshold(cfg,lb)*100)}%**"+(" *(カスタム)*" if lb in cfg.get("label_thresholds",{}) else "") for i,lb in enumerate(DEFAULT_LABEL_THRESHOLDS.keys(),1))
        falc_st="✅ 有効" if (_falconsai and _falconsai.ready) else "⏳ ロード中"
        embed=discord.Embed(title="🔞 NSFWフィルター v4.1（詳細ログ版） — 設定",color=discord.Color.dark_red() if enabled else discord.Color.dark_gray())
        embed.add_field(name="状態",value="🟢 有効" if enabled else "🔴 無効",inline=True)
        embed.add_field(name="閾値",value=f"`{bar}` **{round(threshold*100)}%**",inline=True)
        embed.add_field(name="ログch",value=f"<#{log_id}>" if log_id else "未設定",inline=True)
        embed.add_field(name="🧪 テスト",value="🟢 ON" if not skip_admin else "🔴 OFF",inline=True)
        embed.add_field(name="nudenet",value="✅" if _NUDENET else "❌",inline=True)
        embed.add_field(name="Falconsai",value=falc_st,inline=True)
        embed.add_field(name="📊 ラベル別閾値",value=label_lines,inline=False)
        embed.add_field(name=f"除外ch ({len(exempt)}個)",value="\n".join(f"<#{c}>" for c in exempt) if exempt else "なし",inline=False)
        embed.add_field(name="コマンド",value="`!nsfw on/off` `!nsfw threshold` `!nsfw label` `!nsfw labels` `!nsfw exempt` `!nsfw log` `!nsfw testmode` `!nsfw status`",inline=False)
        embed.set_footer(text="ログ: 2枚のembedで詳細情報を送信 | Akril v4.1")
        await ctx.send(embed=embed)

    @nsfw_cmd.command(name="on")
    @commands.has_permissions(administrator=True)
    async def nsfw_on(self, ctx):
        if not _NUDENET: await ctx.send(embed=self._e("❌ nudenet 未インストール","`pip install nudenet`",discord.Color.red())); return
        data=_load(); cfg=_cfg(data,ctx.guild.id)
        if cfg.get("enabled"): await ctx.send(embed=self._e("⚠️ 既に有効","すでに有効です。",discord.Color.orange())); return
        cfg["enabled"]=True; _save(data)
        await ctx.send(embed=self._e("✅ NSFWフィルター v4.1 有効化","2モデル方式 + 詳細ログで稼働します。",discord.Color.green()))

    @nsfw_cmd.command(name="off")
    @commands.has_permissions(administrator=True)
    async def nsfw_off(self, ctx):
        data=_load(); cfg=_cfg(data,ctx.guild.id)
        if not cfg.get("enabled"): await ctx.send(embed=self._e("⚠️ 既に無効","すでに無効です。",discord.Color.orange())); return
        cfg["enabled"]=False; _save(data)
        await ctx.send(embed=self._e("🔴 無効化","自動削除を停止しました。",discord.Color.dark_gray()))

    @nsfw_cmd.command(name="testmode")
    @commands.has_permissions(administrator=True)
    async def nsfw_testmode(self, ctx, mode:str):
        if mode not in ("on","off"): await ctx.send(embed=self._e("❌","on/offを指定",discord.Color.red())); return
        data=_load(); cfg=_cfg(data,ctx.guild.id); cfg["skip_admin"]=mode=="off"; _save(data)
        if mode=="on": await ctx.send(embed=self._e("🧪 テストモード ON","管理者スキップを無効化。`!nsfw testmode off` で戻してください。",discord.Color.orange()))
        else: await ctx.send(embed=self._e("✅ テストモード OFF","管理者スキップを再有効化しました。",discord.Color.green()))

    @nsfw_cmd.command(name="threshold")
    @commands.has_permissions(administrator=True)
    async def nsfw_threshold(self, ctx, value:float):
        if not (0.1<=value<=1.0): await ctx.send(embed=self._e("❌ 無効","0.1〜1.0",discord.Color.red())); return
        data=_load(); cfg=_cfg(data,ctx.guild.id); old=cfg.get("threshold",DEFAULT_THRESHOLD); cfg["threshold"]=value; _save(data)
        await ctx.send(embed=self._e("✅ 閾値変更",f"**{round(old*100)}%** → **{round(value*100)}%**",discord.Color.green()))

    @nsfw_cmd.command(name="label")
    @commands.has_permissions(administrator=True)
    async def nsfw_label(self, ctx, key:str, value:float):
        if not (0.01<=value<=1.0): await ctx.send(embed=self._e("❌ 無効","0.01〜1.0",discord.Color.red())); return
        label=LABEL_ALIASES.get(key.lower()) or (key.upper() if key.upper() in DEFAULT_LABEL_THRESHOLDS else None)
        if not label: await ctx.send(embed=self._e("❌ ラベルが見つかりません","1〜5の番号またはfemale_gen等の短縮名を指定してください。",discord.Color.red())); return
        data=_load(); cfg=_cfg(data,ctx.guild.id); old=_get_label_threshold(cfg,label); cfg["label_thresholds"][label]=value; _save(data)
        await ctx.send(embed=self._e("✅ ラベル別閾値変更",f"**{LABEL_JP[label]}**\n{round(old*100)}% → **{round(value*100)}%**",discord.Color.green()))

    @nsfw_cmd.command(name="labels")
    @commands.has_permissions(administrator=True)
    async def nsfw_labels(self, ctx):
        data=_load(); cfg=_cfg(data,ctx.guild.id); custom=cfg.get("label_thresholds",{})
        embed=discord.Embed(title="📊 ラベル別閾値一覧",description="変更: `!nsfw label <番号または短縮名> <閾値>`",color=discord.Color.blurple())
        for i,(lb,dv) in enumerate(DEFAULT_LABEL_THRESHOLDS.items(),1):
            cur=custom.get(lb,dv); filled=round(cur*10); bar="🟥"*filled+"⬜"*(10-filled)
            embed.add_field(name=f"{i}. {LABEL_JP[lb]}",value=f"`{bar}` **{round(cur*100)}%**"+(" *(カスタム)*" if lb in custom else " *(デフォルト)*"),inline=False)
        await ctx.send(embed=embed)

    @nsfw_cmd.command(name="exempt")
    @commands.has_permissions(administrator=True)
    async def nsfw_exempt(self, ctx, channel:discord.TextChannel):
        data=_load(); cfg=_cfg(data,ctx.guild.id); ex=cfg.setdefault("exempt_channel_ids",[])
        if channel.id in ex: ex.remove(channel.id); state,color="解除",discord.Color.dark_gray(); desc=f"{channel.mention} を**再び有効**にしました。"
        else: ex.append(channel.id); state,color="追加",discord.Color.green(); desc=f"{channel.mention} を**除外**に設定しました。"
        _save(data); lines="\n".join(f"<#{c}>" for c in ex) if ex else "なし"
        await ctx.send(embed=discord.Embed(title=f"✅ 除外チャンネルを{state}しました",description=f"{desc}\n\n**除外ch:**\n{lines}",color=color))

    @nsfw_cmd.command(name="log")
    @commands.has_permissions(administrator=True)
    async def nsfw_log(self, ctx, channel:discord.TextChannel):
        data=_load(); cfg=_cfg(data,ctx.guild.id); cfg["log_channel_id"]=channel.id; _save(data)
        await ctx.send(embed=self._e("✅ ログch設定",f"詳細ログを {channel.mention} に送信します（2枚のembedで送信）。",discord.Color.green()))

    @nsfw_cmd.command(name="status")
    @commands.has_permissions(administrator=True)
    async def nsfw_status(self, ctx): data=_load(); cfg=_cfg(data,ctx.guild.id); await self._show_status(ctx,cfg)

    @nsfw_cmd.error
    async def nsfw_error(self, ctx, error):
        if isinstance(error,commands.MissingPermissions): await ctx.send(embed=self._e("🔒 権限エラー","管理者権限が必要です。",discord.Color.red()))
        elif isinstance(error,(commands.BadArgument,commands.MissingRequiredArgument)): await ctx.send(embed=self._e("❌ 引数エラー","`!nsfw` でヘルプを確認してください。",discord.Color.red()))


async def setup(bot:commands.Bot) -> None:
    await bot.add_cog(NSFWFilter(bot))
    models=[]
    if _NUDENET: models.append("nudenet")
    if _TORCH:   models.append("Falconsai ViT")
    print(f"[NSFWFilter] NSFWフィルター v4.1（詳細ログ）を読み込みました: {' + '.join(models) or '⚠️ モデルなし'}")