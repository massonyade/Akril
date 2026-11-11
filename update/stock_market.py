"""
Akril — 仮想株式市場

サーバー内で独自の仮想株式を売買できるシステム。
コインは economy.py の共通通貨を使用する。

価格メカニズム:
  買い注文 → 価格上昇（需要増）
  売り注文 → 価格下落（供給増）
  30分ごとにランダムな市場変動（±5%）

コマンド（!stock / !st が基礎）:
  !stock                       — ヘルプ
  !stock list                  — 上場株一覧
  !stock info <SYM>            — 株の詳細・価格履歴
  !stock buy <SYM> <株数>      — 株を購入
  !stock sell <SYM> <株数>     — 株を売却
  !stock portfolio [@user]     — ポートフォリオ確認
  !stock top                   — 総資産ランキング
  管理者のみ:
  !stock create <SYM> <名前> <初期価格> [総株数]
  !stock delete <SYM>          — 上場廃止
  !stock setprice <SYM> <価格> — 価格を手動設定
  !stock dividend <SYM> <額/株>— 配当金を支払う
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import platform
import random
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

from utils import create_embed, read_json_or_bak, write_json_atomic, is_owner_id
from update.economy import eco_get, eco_add, eco_remove, eco_has

# ── matplotlib（グラフ生成）──────────────────────────────────────
try:
    import matplotlib
    matplotlib.use("Agg")   # 非対話型バックエンド（Discord Bot用）
    import matplotlib.pyplot as plt
    import matplotlib.ticker as mticker
    import numpy as np
    # Windows は Yu Gothic / MS Gothic、それ以外は DejaVu Sans
    if platform.system() == "Windows":
        plt.rcParams["font.family"] = ["Yu Gothic", "MS Gothic", "DejaVu Sans"]
    else:
        plt.rcParams["font.family"] = ["DejaVu Sans"]
    _HAS_MPL = True
    print("[Stock] matplotlib 利用可能 — グラフ機能 ON")
except ImportError:
    _HAS_MPL = False
    print("[Stock] matplotlib 未インストール — !stock info はテキストのみ")

STOCK_PATH    = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stock_data.json")
JST           = timezone(timedelta(hours=9))
HISTORY_MAX   = 24
OHLC_MAX      = 60     # 保存するローソク足の最大本数

# ── トレンド状態 ────────────────────────────────────────────────
TREND_STATES = {
    "up":       {"bias":  0.015, "vol": 0.8},
    "down":     {"bias": -0.015, "vol": 0.8},
    "sideways": {"bias":  0.000, "vol": 0.6},
    "volatile": {"bias":  0.000, "vol": 2.5},
}
TREND_TRANSITIONS = {
    "up":       {"up":0.70,"sideways":0.15,"down":0.10,"volatile":0.05},
    "down":     {"down":0.70,"sideways":0.15,"up":0.10,"volatile":0.05},
    "sideways": {"sideways":0.60,"up":0.18,"down":0.18,"volatile":0.04},
    "volatile": {"volatile":0.40,"up":0.25,"down":0.25,"sideways":0.10},
}
TREND_LABELS = {"up":"上昇","down":"下降","sideways":"横ばい","volatile":"高ボラ"}
TREND_ICONS  = {"up":"📈","down":"📉","sideways":"→","volatile":"⚡"}


# ══════════════════════════════════════════════════════════════════
# 価格推移グラフ生成
# ══════════════════════════════════════════════════════════════════
def _make_chart_sync(symbol: str, name: str, history: list[float]) -> io.BytesIO:
    """価格履歴から線グラフPNG（BytesIO）を生成する（同期処理）"""
    n      = len(history)
    x      = list(range(n))
    is_up  = history[-1] >= history[0]
    color  = "#00e676" if is_up else "#ff5252"
    bg     = "#1e1e2e"
    grid_c = "#2a2a3e"

    fig, ax = plt.subplots(figsize=(10, 4.5))
    fig.patch.set_facecolor(bg)
    ax.set_facecolor(bg)

    # ── 線 + グラデーション塗りつぶし ──
    ax.plot(x, history, color=color, linewidth=2.2, zorder=3)
    ax.fill_between(x, history,
                    min(history) * 0.97,
                    alpha=0.18, color=color)

    # ── 現在値マーカー ──
    ax.scatter([n - 1], [history[-1]],
               color=color, s=80, zorder=5, edgecolors="white", linewidth=1)

    # ── 高値・安値マーカー ──
    hi_idx = history.index(max(history))
    lo_idx = history.index(min(history))
    ax.annotate(f"高値 {_fmt_price(max(history))}",
                xy=(hi_idx, max(history)), xytext=(0, 10),
                textcoords="offset points", ha="center",
                color="#ffd54f", fontsize=8.5,
                arrowprops=dict(arrowstyle="-", color="#ffd54f", alpha=0.6))
    ax.annotate(f"安値 {_fmt_price(min(history))}",
                xy=(lo_idx, min(history)), xytext=(0, -16),
                textcoords="offset points", ha="center",
                color="#ef9a9a", fontsize=8.5,
                arrowprops=dict(arrowstyle="-", color="#ef9a9a", alpha=0.6))

    # ── 現在値ラベル（右端）──
    pct = f"{'+' if is_up else ''}{_pct(history[-1], history[0])}"
    ax.text(n - 0.3, history[-1],
            f" {_fmt_price(history[-1])} ({pct})",
            color=color, fontsize=9.5, va="center", fontweight="bold")

    # ── タイトル ──
    ax.set_title(f"{name}  ({symbol})  価格推移",
                 color="white", fontsize=13, pad=12, fontweight="bold")

    # ── 軸・グリッド ──
    ax.set_ylabel("価格 (コイン)", color="#888", fontsize=9)
    ax.tick_params(colors="#666", labelsize=8)
    for spine in ax.spines.values():
        spine.set_color(grid_c)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.grid(True, color=grid_c, linewidth=0.7, alpha=0.9)
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(
        lambda v, _: f"{int(v):,}"
    ))

    # ── X軸ラベル（期数）──
    ax.set_xlim(-0.5, n - 0.2)
    ax.set_xticks(x)
    ax.set_xticklabels(
        [str(i + 1) if i % max(1, n // 8) == 0 else "" for i in x],
        color="#666",
    )
    ax.set_xlabel("期", color="#666", fontsize=9)

    # pyplot のグローバル状態（plt.tight_layout / plt.savefig）は使わない。
    # asyncio.to_thread から複数同時に呼ばれると「現在の図」が入れ替わり、
    # 他人のリクエスト用のグラフを保存してしまうことがある。
    # Figure のメソッドを直接呼べば、必ずこの図だけを扱う。
    fig.tight_layout(pad=1.5)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110, facecolor=bg)
    buf.seek(0)
    plt.close(fig)
    return buf


# matplotlib は figure の生成・破棄にグローバルな管理表を使うため、
# スレッドから同時に叩くと壊れる。生成を1本に直列化する。
# 1枚あたり 0.2〜0.5 秒程度なので、待たせても体感に響かない。
_CHART_LOCK = asyncio.Lock()


async def _make_chart(symbol: str, name: str, history: list[float]) -> io.BytesIO | None:
    """グラフを asyncio.to_thread で非同期生成する"""
    if not _HAS_MPL or len(history) < 2:
        return None
    try:
        async with _CHART_LOCK:
            return await asyncio.to_thread(_make_chart_sync, symbol, name, history)
    except Exception as e:
        print(f"[Stock] グラフ生成エラー: {e}")
        return None

MIN_SHARES    = 1      # 1回の取引最低株数
MAX_SHARES    = 10000  # 1回の取引最大株数
PRICE_FLOOR   = 1      # 最低価格（コイン）
# 持ち主の判定は config.json の owner_ids を使う



# ══════════════════════════════════════════════════════════════════
# 市場イベントシステム
# ══════════════════════════════════════════════════════════════════

# イベントタイプ
EVENT_TYPES = {
    "spike_up":    {"label": "急上昇",    "icon": "🚀", "color": 0x00e676},
    "spike_down":  {"label": "急下降",    "icon": "💥", "color": 0xff5252},
    "gradual_up":  {"label": "緩やかに上昇","icon": "📈", "color": 0x69f0ae},
    "gradual_down":{"label": "緩やかに下降","icon": "📉", "color": 0xff7043},
}

# デフォルトイベント（20種類）
DEFAULT_EVENTS: dict[str, dict] = {
    # ── 急上昇 (+20〜50%) ──────────────────────────────────────────
    "1":  {"name":"新製品発表",     "desc":"革新的な新製品が話題を呼び市場が沸いた",          "type":"spike_up",    "min":0.20,"max":0.45},
    "2":  {"name":"好決算発表",     "desc":"予想を大幅に超える好決算を発表した",              "type":"spike_up",    "min":0.15,"max":0.35},
    "3":  {"name":"大型契約獲得",   "desc":"業界最大規模の契約を獲得した",                    "type":"spike_up",    "min":0.25,"max":0.50},
    "4":  {"name":"著名人が推薦",   "desc":"有名インフルエンサーが強く推薦し注目が集まった",   "type":"spike_up",    "min":0.20,"max":0.40},
    "5":  {"name":"業界シェア首位", "desc":"競合を抜きシェア首位に躍り出た",                  "type":"spike_up",    "min":0.20,"max":0.35},
    # ── 急下降 (-20〜50%) ──────────────────────────────────────────
    "6":  {"name":"スキャンダル発覚","desc":"経営陣の不正が内部告発で明るみに出た",            "type":"spike_down",  "min":0.25,"max":0.50},
    "7":  {"name":"製品リコール",   "desc":"主力製品の大規模リコールを余儀なくされた",          "type":"spike_down",  "min":0.20,"max":0.40},
    "8":  {"name":"決算大幅miss",   "desc":"市場予想を大きく下回る決算を発表した",             "type":"spike_down",  "min":0.15,"max":0.35},
    "9":  {"name":"CEO突然辞任",    "desc":"カリスマ的CEOが突然の辞任を表明した",             "type":"spike_down",  "min":0.20,"max":0.40},
    "10": {"name":"大型訴訟リスク", "desc":"巨額損害賠償を求める訴訟の被告となった",            "type":"spike_down",  "min":0.25,"max":0.45},
    # ── 緩やかに上昇 (+5〜15%) ───────────────────────────────────
    "11": {"name":"業界全体好調",   "desc":"業界全体が好調で追い風が吹いている",               "type":"gradual_up",  "min":0.05,"max":0.12},
    "12": {"name":"新規顧客増加",   "desc":"口コミで新規顧客が着実に増えている",               "type":"gradual_up",  "min":0.05,"max":0.10},
    "13": {"name":"コスト削減成功", "desc":"業務効率化によりコストを大幅に削減できた",           "type":"gradual_up",  "min":0.06,"max":0.13},
    "14": {"name":"海外展開順調",   "desc":"海外市場への展開が順調に進んでいる",               "type":"gradual_up",  "min":0.05,"max":0.12},
    "15": {"name":"メディア露出増加","desc":"メディアへの露出増加で知名度が向上した",           "type":"gradual_up",  "min":0.05,"max":0.10},
    # ── 緩やかに下降 (-5〜15%) ───────────────────────────────────
    "16": {"name":"競合他社台頭",   "desc":"強力な競合他社が市場シェアを侵食している",          "type":"gradual_down","min":0.05,"max":0.12},
    "17": {"name":"原材料費高騰",   "desc":"原材料費の高騰が利益を圧迫している",               "type":"gradual_down","min":0.05,"max":0.10},
    "18": {"name":"市場縮小傾向",   "desc":"対象市場が緩やかに縮小傾向にある",                 "type":"gradual_down","min":0.05,"max":0.12},
    "19": {"name":"規制強化",       "desc":"政府の新たな規制が事業に影響を与えている",          "type":"gradual_down","min":0.06,"max":0.13},
    "20": {"name":"主要人材流出",   "desc":"主要な人材が競合他社に引き抜かれた",               "type":"gradual_down","min":0.05,"max":0.10},
}


def _event_guild(data: dict, gid: int) -> dict:
    """イベント設定を取得・初期化"""
    gdata = _guild(data, gid)
    gdata.setdefault("event_settings", {
        "enabled":        True,
        "notify_channel": None,
        "frequency":      2,    # 1日の平均イベント回数 (1〜4)
    })
    gdata.setdefault("custom_events", {})
    gdata.setdefault("event_log", [])
    return gdata


def _all_events(gdata: dict) -> dict:
    """デフォルト + カスタムイベントを合算して返す"""
    events = dict(DEFAULT_EVENTS)
    events.update(gdata.get("custom_events", {}))
    return events


def _apply_market_event(
    stock: dict, event: dict
) -> tuple[float, float]:
    """
    イベントを価格に適用する。
    Returns: (変化率, 新価格)
    """
    rate = random.uniform(event["min"], event["max"])
    if event["type"] in ("spike_down", "gradual_down"):
        rate = -rate
    new_p = max(PRICE_FLOOR, round(stock["price"] * (1 + rate), 1))
    return rate, new_p




# ══════════════════════════════════════════════════════════════════
# トレンド状態管理 & OHLC 生成
# ══════════════════════════════════════════════════════════════════

def _init_trend(stock: dict) -> None:
    """銘柄のトレンド状態を初期化（新規作成時に呼ぶ）"""
    init = random.choice(["up", "down", "sideways"])
    state = TREND_STATES[init]
    stock["trend"]      = init
    stock["trend_bias"] = state["bias"]
    stock["vol_scale"]  = state["vol"]
    stock["streak"]     = 0
    stock.setdefault("ohlc", [])

def _transition_trend(stock: dict) -> None:
    """トレンド状態を確率的に遷移させる（15%の確率で呼ばれる）"""
    cur   = stock.get("trend", "sideways")
    probs = TREND_TRANSITIONS.get(cur, {"sideways": 1.0})
    new   = random.choices(list(probs.keys()), weights=list(probs.values()))[0]
    state = TREND_STATES[new]
    stock["trend"]      = new
    stock["trend_bias"] = state["bias"]
    stock["vol_scale"]  = state["vol"]

def _fluctuate_stock(st: dict) -> float:
    """
    1銘柄の価格を変動させてOHLCを生成する。
    トレンドバイアス + モメンタム + ランダムで決定。
    """
    old_p     = st["price"]
    bias      = st.get("trend_bias", 0.0)
    vol_scale = st.get("vol_scale",  1.0)
    streak    = st.get("streak",     0)

    # モメンタム（連続3期以上同方向で追加バイアス）
    if streak > 2:    momentum = bias * 0.5
    elif streak < -2: momentum = -abs(bias) * 0.5
    else:             momentum = 0.0

    # ランダム変動 + クランプ（最大±20%）
    rand  = random.uniform(-0.05, 0.05) * vol_scale
    net   = max(-0.20, min(0.20, bias + rand + momentum))
    new_p = max(PRICE_FLOOR, round(old_p * (1 + net), 1))

    # OHLC 生成（20%でフェイク）
    high = round(max(old_p, new_p) * (1 + random.uniform(0, 0.015)), 1)
    low  = round(min(old_p, new_p) * (1 - random.uniform(0, 0.015)), 1)
    fake = random.random() < 0.20
    ohlc = st.setdefault("ohlc", [])
    ohlc.append({"o": old_p, "h": high, "l": low, "c": new_p, "fake": fake})
    st["ohlc"] = ohlc[-OHLC_MAX:]

    # 終値履歴も更新
    hist = st.setdefault("history", [old_p])
    hist.append(new_p)
    st["history"] = hist[-HISTORY_MAX:]

    # ストリーク更新
    if new_p > old_p:   st["streak"] = max(0, streak) + 1
    elif new_p < old_p: st["streak"] = min(0, streak) - 1
    else:               st["streak"] = 0

    # 15%の確率でトレンド状態遷移
    if random.random() < 0.15:
        _transition_trend(st)

    st["price"] = new_p
    return new_p

def _history_to_ohlc(history: list[float]) -> list[dict]:
    """既存の終値履歴からローソク足データを合成（移行用）"""
    if len(history) < 2:
        p = history[0] if history else 100.0
        return [{"o": p, "h": p, "l": p, "c": p, "fake": False}]
    result = []
    for i in range(len(history) - 1):
        o = history[i]; c = history[i + 1]
        result.append({
            "o": o,
            "h": round(max(o, c) * (1 + random.uniform(0, 0.015)), 1),
            "l": round(min(o, c) * (1 - random.uniform(0, 0.015)), 1),
            "c": c,
            "fake": False,
        })
    return result


# ══════════════════════════════════════════════════════════════════
# ローソク足チャート生成（matplotlib 直接描画）
# ══════════════════════════════════════════════════════════════════

def _make_candlestick_sync(symbol: str, name: str, stock: dict, show_marker: bool = False, ohlc_override: list | None = None) -> io.BytesIO | None:
    """ローソク足 PNG を生成して BytesIO で返す（同期）"""
    if not _HAS_MPL:
        return None

    ohlc = ohlc_override or stock.get("ohlc", [])
    if not ohlc:
        ohlc = _history_to_ohlc(stock.get("history", [stock.get("price", 100.0)]))
    # 最低1本あれば描画（MAは本数が足りないと省略）
    if not ohlc:
        return None
    # 1〜2本しかなければ同じデータを複製して最低3本にする
    while len(ohlc) < 3:
        last = ohlc[-1]
        ohlc.append({
            "o": last["c"],
            "h": round(last["c"] * 1.001, 1),
            "l": round(last["c"] * 0.999, 1),
            "c": last["c"],
            "fake": False,
        })

    n      = len(ohlc)
    bg     = "#1e1e2e"
    grid_c = "#2a2a3e"

    # フォント設定（Windows: Yu Gothic / その他: DejaVu）
    if platform.system() == "Windows":
        plt.rcParams["font.family"] = ["Yu Gothic", "MS Gothic", "DejaVu Sans"]
    else:
        plt.rcParams["font.family"] = ["DejaVu Sans"]

    fig, ax = plt.subplots(figsize=(10, 5))
    fig.patch.set_facecolor(bg)
    ax.set_facecolor(bg)

    price_range = max(c["h"] for c in ohlc) - min(c["l"] for c in ohlc) + 1e-9

    for i, c in enumerate(ohlc):
        actual_up = c["c"] >= c["o"]
        visual_up = (not actual_up) if c.get("fake", False) else actual_up
        color = "#00e676" if visual_up else "#ff5252"

        # ヒゲ
        ax.plot([i, i], [c["l"], c["h"]], color=color, linewidth=0.8, zorder=2)

        # 実体
        body_lo = min(c["o"], c["c"])
        body_h  = max(0.3, max(c["o"], c["c"]) - body_lo)
        ax.add_patch(plt.Rectangle(
            (i - 0.35, body_lo), 0.7, body_h,
            facecolor=color, edgecolor=color, linewidth=0, zorder=3,
        ))

        # フェイクマーカー（橙の ● ）— show_marker=True のときのみ表示
        if show_marker and c.get("fake", False):
            ax.scatter(i, c["h"] + price_range * 0.04,
                      color="#ff9800", s=18, marker="o", zorder=5, linewidths=0)

    # 移動平均線（MA5 / MA10）
    closes = [c["c"] for c in ohlc]
    for window, color, label in [(5, "#4fc3f7", "MA5"), (10, "#ffb74d", "MA10")]:
        if n < window:
            continue
        xs   = list(range(window - 1, n))
        vals = [sum(closes[i - window + 1:i + 1]) / window for i in xs]
        ax.plot(xs, vals, color=color, linewidth=1.4,
               linestyle="--", label=label, zorder=4, alpha=0.9)

    # 現在値ライン
    last = ohlc[-1]["c"]
    ax.axhline(y=last, color="white", linewidth=0.5, linestyle=":", alpha=0.35)
    ax.text(n - 0.2, last, f" {_fmt_price(last)}", color="white",
           fontsize=9, va="center", ha="left", zorder=6)

    # MA クロス判定
    cross_txt = ""
    if n >= 11:
        ma5_cur  = sum(closes[-5:])  / 5
        ma10_cur = sum(closes[-10:]) / 10
        ma5_prv  = sum(closes[-6:-1]) / 5
        ma10_prv = sum(closes[-11:-1]) / 10
        if ma5_prv <= ma10_prv and ma5_cur > ma10_cur:
            cross_txt = "  GC"   # ゴールデンクロス
        elif ma5_prv >= ma10_prv and ma5_cur < ma10_cur:
            cross_txt = "  DC"   # デッドクロス

    # タイトル
    trend     = stock.get("trend", "sideways")
    t_label   = TREND_LABELS.get(trend, "")
    ax.set_title(f"{name}  ({symbol})  [{t_label}{cross_txt}]",
                color="white", fontsize=12, pad=10)

    # 軸スタイル
    ax.set_ylabel("price (coins)", color="#888", fontsize=9)
    ax.tick_params(colors="#666", labelsize=8)
    ax.set_xlim(-0.7, n - 0.3)
    ax.set_xticks([])
    for sp in ax.spines.values():
        sp.set_color(grid_c)
    ax.spines["top"].set_visible(False)
    ax.grid(True, color=grid_c, linewidth=0.5, alpha=0.8)
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{int(v):,}"))
    ax.legend(loc="upper left", fontsize=8,
             facecolor=bg, edgecolor=grid_c, labelcolor="white")

    # pyplot のグローバル状態（plt.tight_layout / plt.savefig）は使わない。
    # asyncio.to_thread から複数同時に呼ばれると「現在の図」が入れ替わり、
    # 他人のリクエスト用のグラフを保存してしまうことがある。
    # Figure のメソッドを直接呼べば、必ずこの図だけを扱う。
    fig.tight_layout(pad=1.5)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110, facecolor=bg)
    buf.seek(0)
    plt.close(fig)
    return buf


async def _make_candlestick(
    symbol: str, name: str, stock: dict,
    show_marker: bool = False,
    ohlc_override: list | None = None,
) -> io.BytesIO | None:
    """ローソク足チャートを非同期生成する"""
    if not _HAS_MPL:
        return None
    try:
        async with _CHART_LOCK:
            return await asyncio.to_thread(
                _make_candlestick_sync, symbol, name, stock, show_marker, ohlc_override
            )
    except Exception as e:
        print(f"[Stock] ローソク足生成エラー: {e}")
        return None

# ── ユーティリティ ─────────────────────────────────────────────────
def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M")

def _today() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d")

def _pct(a: float, b: float) -> str:
    """変化率を文字列で返す（例: +5.2%）"""
    if b == 0:
        return "—"
    r = (a - b) / b * 100
    s = "+" if r >= 0 else ""
    return f"{s}{r:.1f}%"

def _trend_icon(a: float, b: float) -> str:
    if a > b:   return "📈"
    if a < b:   return "📉"
    return "➡️"

def _sparkline(prices: list[float]) -> str:
    """価格リストをスパークライン（▁〜█）に変換"""
    if len(prices) < 2:
        return "▄" * len(prices) if prices else "—"
    mn, mx = min(prices), max(prices)
    blocks = "▁▂▃▄▅▆▇█"
    if mn == mx:
        return "▄" * len(prices)
    return "".join(blocks[int((p - mn) / (mx - mn + 1e-9) * 7)] for p in prices)

def _fmt_price(p: float) -> str:
    return f"{p:,.1f}" if p != int(p) else f"{int(p):,}"


# ── データ読み書き ─────────────────────────────────────────────────
def _load() -> dict:
    return read_json_or_bak(STOCK_PATH, {})

def _save(data: dict) -> None:
    write_json_atomic(STOCK_PATH, data, indent=2)

def _guild(data: dict, gid: int) -> dict:
    g = str(gid)
    data.setdefault(g, {"stocks": {}, "holdings": {}})
    data[g].setdefault("stocks",          {})
    data[g].setdefault("holdings",        {})
    data[g].setdefault("show_fake_marker", False)  # フェイクマーカー表示（制作者設定）
    return data[g]

def _stock(gdata: dict, sym: str) -> dict | None:
    return gdata["stocks"].get(sym.upper())

def _holdings(gdata: dict, uid: int) -> dict:
    return gdata["holdings"].setdefault(str(uid), {})

def _total_issued(gdata: dict, sym: str) -> int:
    """全ユーザーが保有するシンボルの株数合計"""
    sym = sym.upper()
    return sum(
        ud.get(sym, {}).get("shares", 0)
        for ud in gdata["holdings"].values()
    )

def _available(gdata: dict, sym: str) -> int:
    st = _stock(gdata, sym)
    if not st: return 0
    return st["total_shares"] - _total_issued(gdata, sym)


# ── 価格メカニズム ─────────────────────────────────────────────────
def _apply_buy_impact(stock: dict, shares: int) -> float:
    """買い注文が価格に与える影響を計算して新価格を返す"""
    impact = min(0.30, shares / stock["total_shares"] * 0.8)
    new_p  = max(PRICE_FLOOR, round(stock["price"] * (1 + impact), 1))
    return new_p

def _apply_sell_impact(stock: dict, shares: int) -> float:
    """売り注文が価格に与える影響を計算して新価格を返す"""
    impact = min(0.25, shares / stock["total_shares"] * 0.5)
    new_p  = max(PRICE_FLOOR, round(stock["price"] * (1 - impact), 1))
    return new_p

def _fluctuate_all(data: dict) -> None:
    """全サーバー・全銘柄にトレンドベース変動を適用（OHLCも生成）"""
    for gid, gdata in data.items():
        for sym, st in gdata.get("stocks", {}).items():
            # トレンド未初期化の場合は初期化
            if "trend" not in st:
                _init_trend(st)
            _fluctuate_stock(st)

def _push_history(stock: dict) -> None:
    hist = stock.setdefault("history", [])
    hist.append(stock["price"])
    stock["history"] = hist[-HISTORY_MAX:]


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class StockMarket(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.market_tick.start()
        self.market_event_tick.start()

    def cog_unload(self) -> None:
        self.market_tick.cancel()
        self.market_event_tick.cancel()

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    # ── 30分ごとの市場変動タスク ──────────────────────────────────
    @tasks.loop(minutes=30)
    async def market_tick(self) -> None:
        data = _load()
        if not data:
            return
        _fluctuate_all(data)
        _save(data)

    @market_tick.before_loop
    async def before_tick(self) -> None:
        await self.bot.wait_until_ready()

    # ── 市場イベントタスク（6時間ごと・1日1〜4回）────────────────
    @tasks.loop(hours=6)
    async def market_event_tick(self) -> None:
        data = _load()
        if not data:
            return
        for gid, gdata in data.items():
            es = gdata.get("event_settings", {})
            if not es.get("enabled", True):
                continue
            freq = es.get("frequency", 2)
            # frequency/4 の確率で発火（6時間×4=24時間で平均freq回）
            if random.random() > freq / 4:
                continue
            stocks = gdata.get("stocks", {})
            if not stocks:
                continue
            sym   = random.choice(list(stocks.keys()))
            events = _all_events(gdata)
            eid   = random.choice(list(events.keys()))
            event = events[eid]
            st    = stocks[sym]

            old_p      = st["price"]
            rate, new_p = _apply_market_event(st, event)
            st["price"] = new_p
            _push_history(st)

            # ログ追加
            # イベント時もOHLCを記録（フェイクなし）
            _ev_high = round(max(old_p, new_p) * (1 + random.uniform(0, 0.015)), 1)
            _ev_low  = round(min(old_p, new_p) * (1 - random.uniform(0, 0.015)), 1)
            _ev_ohlc = st.setdefault("ohlc", [])
            _ev_ohlc.append({"o": old_p, "h": _ev_high, "l": _ev_low, "c": new_p, "fake": False})
            st["ohlc"] = _ev_ohlc[-OHLC_MAX:]
            log_entry = {
                "ts":    _now(),
                "sym":   sym,
                "name":  st["name"],
                "event": event["name"],
                "type":  event["type"],
                "rate":  round(rate * 100, 1),
                "old_p": old_p,
                "new_p": new_p,
                "auto":  True,
            }
            gdata.setdefault("event_log", [])
            gdata["event_log"].append(log_entry)
            gdata["event_log"] = gdata["event_log"][-30:]

            _save(data)

            # 通知
            guild = self.bot.get_guild(int(gid))
            if not guild:
                continue
            ch_id = es.get("notify_channel")
            ch    = guild.get_channel(int(ch_id)) if ch_id else None
            if not ch:
                ch = next((c for c in guild.text_channels
                           if c.permissions_for(guild.me).send_messages), None)
            if ch:
                await self._send_event_embed(ch, sym, st, event, old_p, new_p, rate, auto=True)

    @market_event_tick.before_loop
    async def before_event_tick(self) -> None:
        await self.bot.wait_until_ready()
        # 起動直後はランダム待機（全員が同時にイベントを受けないよう）
        await asyncio.sleep(random.randint(60, 3600))

    async def _send_event_embed(
        self, ch, sym: str, st: dict, event: dict,
        old_p: float, new_p: float, rate: float, auto: bool = True
    ) -> None:
        """イベント通知 Embed を送信する"""
        et   = EVENT_TYPES.get(event["type"], {})
        icon = et.get("icon", "📰")
        sign = "+" if rate >= 0 else ""
        color = discord.Color.green() if rate >= 0 else discord.Color.red()
        embed = discord.Embed(
            title=f"{icon} 市場ニュース: {event['name']}",
            description=f"_{event['desc']}_",
            color=color,
        )
        embed.add_field(name="対象銘柄",  value=f"**{sym}** — {st['name']}", inline=True)
        embed.add_field(name="変動タイプ",value=et.get("label","—"),          inline=True)
        embed.add_field(name="変動率",    value=f"**{sign}{rate*100:.1f}%**", inline=True)
        embed.add_field(name="価格変動",
            value=f"{_fmt_price(old_p)} → **{_fmt_price(new_p)}コイン**",    inline=True)
        embed.set_footer(text=f"{'自動' if auto else '手動'}イベント  |  {_now()} JST  |  Akril 仮想株式市場")
        try:
            await ch.send(embed=embed)
        except discord.HTTPException:
            pass

    # ══════════════════════════════════════════════════════════════
    # コマンド群
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="stock", aliases=["st"], invoke_without_command=True)
    async def stock(self, ctx: commands.Context) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        n     = len(gdata["stocks"])
        embed = discord.Embed(
            title="📈 仮想株式市場 — ヘルプ",
            description=(
                f"サーバー内の仮想株式を売買してコインを増やそう！\n"
                f"現在 **{n}銘柄** が上場中です。"
            ),
            color=discord.Color.green(),
        )
        embed.add_field(name="👥 全員", value=(
            "`!stock list` — 上場株一覧\n"
            "`!stock info <SYM>` — 銘柄詳細\n"
            "`!stock buy <SYM> <株数>` — 購入\n"
            "`!stock sell <SYM> <株数>` — 売却\n"
            "`!stock portfolio [@user]` — ポートフォリオ\n"
            "`!stock top` — 総資産ランキング"
        ), inline=False)
        embed.add_field(name="🛡️ 管理者", value=(
            "`!stock create <SYM> <名前> <価格> [株数]` — 銘柄作成\n"
            "`!stock delete <SYM>` — 上場廃止\n"
            "`!stock setprice <SYM> <価格>` — 価格設定\n"
            "`!stock dividend <SYM> <額/株>` — 配当金支払い"
        ), inline=False)
        embed.add_field(name="⚙️ 仕組み", value=(
            "• 買い注文 → 価格上昇（需要↑）\n"
            "• 売り注文 → 価格下落（供給↑）\n"
            "• 30分ごとに市場変動（±5%）が自動適用"
        ), inline=False)
        embed.set_footer(text="Akril 仮想株式市場")
        await ctx.send(embed=embed)

    # ── list ──────────────────────────────────────────────────────
    @stock.command(name="list", aliases=["ls"])
    async def stock_list(self, ctx: commands.Context) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        stocks = gdata["stocks"]
        if not stocks:
            await ctx.send(embed=self._e("📭 上場銘柄なし",
                "`!stock create` で銘柄を作成してください（管理者のみ）。",
                discord.Color.dark_gray())); return

        embed = discord.Embed(title="📊 上場銘柄一覧", color=discord.Color.green())
        rows  = []
        for sym, st in sorted(stocks.items()):
            hist    = st.get("history", [st["price"]])
            prev    = hist[-2] if len(hist) >= 2 else st["initial_price"]
            icon    = _trend_icon(st["price"], prev)
            pct     = _pct(st["price"], prev)
            avail   = _available(gdata, sym)
            rows.append(
                f"{icon} **{sym}** — {st['name']}\n"
                f"　{_fmt_price(st['price'])}コイン  {pct}  残: {avail:,}株"
            )
        embed.description = "\n".join(rows)
        embed.set_footer(text=f"価格は30分ごとに変動  |  {_now()} JST")
        await ctx.send(embed=embed)

    # ── info ──────────────────────────────────────────────────────
    @stock.command(name="info", aliases=["i"])
    async def stock_info(self, ctx: commands.Context, sym: str) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        st    = _stock(gdata, sym)
        if not st:
            await ctx.send(embed=self._e("❌ 銘柄なし",
                f"`{sym.upper()}` は上場していません。`!stock list` で確認してください。",
                discord.Color.red())); return

        hist   = st.get("history", [st["price"]])
        prev   = hist[-2] if len(hist) >= 2 else st["initial_price"]
        avail  = _available(gdata, sym)
        issued = _total_issued(gdata, sym.upper())
        icon   = _trend_icon(st["price"], prev)
        is_up  = st["price"] >= prev

        embed = discord.Embed(
            title=f"{icon} {st['name']} ({sym.upper()})",
            color=discord.Color.green() if is_up else discord.Color.red(),
        )
        embed.add_field(name="現在値",   value=f"**{_fmt_price(st['price'])}コイン**",     inline=True)
        embed.add_field(name="前期比",   value=f"**{_pct(st['price'], prev)}**",            inline=True)
        embed.add_field(name="初期価格", value=f"{_fmt_price(st['initial_price'])}コイン",  inline=True)
        embed.add_field(name="総株数",   value=f"{st['total_shares']:,}株",                 inline=True)
        embed.add_field(name="流通株数", value=f"{issued:,}株",                               inline=True)
        embed.add_field(name="購入可能", value=f"{avail:,}株",                                inline=True)
        embed.add_field(
            name=f"📊 価格推移（{len(hist)}期分のデータ）",
            value=(
                f"最高値: **{_fmt_price(max(hist))}コイン**　"
                f"最安値: **{_fmt_price(min(hist))}コイン**"
                + (f"\n📈 グラフを生成中..." if _HAS_MPL and len(hist) >= 2 else
                   f"\n`{_sparkline(hist[-12:])}`")
            ),
            inline=False,
        )
        embed.set_footer(text=f"作成: {st.get('created_at','—')}  |  Akril 仮想株式市場")

        # ローソク足チャート生成
        ohlc_data = st.get("ohlc", [])
        if not ohlc_data:
            ohlc_data = _history_to_ohlc(hist)
        n_candles = len(ohlc_data)

        # MA クロス判定（embed 表示用）
        closes    = [c["c"] for c in ohlc_data]
        cross_str = ""
        if n_candles >= 11:
            ma5  = sum(closes[-5:])  / 5
            ma10 = sum(closes[-10:]) / 10
            ma5p = sum(closes[-6:-1]) / 5
            ma10p= sum(closes[-11:-1]) / 10
            if ma5p <= ma10p and ma5 > ma10:
                cross_str = "🔔 **ゴールデンクロス（GC）** — 上昇シグナル"
            elif ma5p >= ma10p and ma5 < ma10:
                cross_str = "🔔 **デッドクロス（DC）** — 下降シグナル"
            else:
                cross_str = f"MA5 {_fmt_price(ma5)} / MA10 {_fmt_price(ma10)}"

        # trend フィールドを更新
        trend     = st.get("trend", "sideways")
        t_label   = TREND_LABELS.get(trend, "—")
        t_icon    = TREND_ICONS.get(trend, "")
        embed.set_field_at(
            len(embed.fields) - 1,
            name="📊 ローソク足チャート",
            value=(
                f"最高値: **{_fmt_price(max(c['h'] for c in ohlc_data))}コイン**  "
                f"最安値: **{_fmt_price(min(c['l'] for c in ohlc_data))}コイン**\n"
                f"トレンド: {t_icon} **{t_label}**\n"
                + (cross_str if cross_str else "")
            ),
            inline=False,
        )

        show_marker = gdata.get("show_fake_marker", False)
        chart_buf   = await _make_candlestick(
            sym.upper(), st["name"], st, show_marker, ohlc_data
        )
        if chart_buf:
            filename = f"stock_{sym.upper()}.png"
            embed.set_image(url=f"attachment://{filename}")
            file = discord.File(chart_buf, filename=filename)
            await ctx.send(embed=embed, file=file)
        else:
            await ctx.send(embed=embed)

    # ── buy ───────────────────────────────────────────────────────
    @stock.command(name="buy", aliases=["b"])
    async def stock_buy(self, ctx: commands.Context, sym: str, shares: str) -> None:
        # "all" → 全額投資（後で実際の株数に解決）
        _all_in = str(shares).lower() == "all"
        if not _all_in:
            try: shares = int(shares)
            except ValueError:
                await ctx.send(embed=self._e("❌", "株数には整数または `all` を指定してください。", discord.Color.red())); return
        else:
            shares = MAX_SHARES  # 仮値（後で上書き）

        if not _all_in and not MIN_SHARES <= shares <= MAX_SHARES:
            await ctx.send(embed=self._e("❌ 株数エラー",
                f"{MIN_SHARES}〜{MAX_SHARES}株 の範囲で指定してください。",
                discord.Color.red())); return

        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        sym   = sym.upper()
        st    = _stock(gdata, sym)
        if not st:
            await ctx.send(embed=self._e("❌ 銘柄なし",
                f"`{sym}` は上場していません。", discord.Color.red())); return

        avail = _available(gdata, sym)

        # "all" → 所持コイン全額で買える最大株数
        if _all_in:
            bal    = eco_get(ctx.guild.id, ctx.author.id)
            shares = min(int(bal // st["price"]), avail, MAX_SHARES)
            if shares < 1:
                bal = eco_get(ctx.guild.id, ctx.author.id)
                await ctx.send(embed=self._e("❌ 購入不可",
                    f"残高 **{bal:,}コイン** では {sym}（{_fmt_price(st['price'])}コイン/株）を1株も購入できません。",
                    discord.Color.red())); return

        if shares > avail:
            await ctx.send(embed=self._e("❌ 株数不足",
                f"`{sym}` の購入可能株数は **{avail:,}株** です。",
                discord.Color.red())); return

        cost = round(st["price"] * shares)
        if not eco_has(ctx.guild.id, ctx.author.id, cost):
            bal = eco_get(ctx.guild.id, ctx.author.id)
            await ctx.send(embed=self._e("❌ コイン不足",
                f"購入に必要: **{cost:,}コイン**\n残高: {bal:,}コイン",
                discord.Color.red())); return

        # コイン消費
        eco_remove(ctx.guild.id, ctx.author.id, cost)

        # ポートフォリオ更新（平均取得単価を更新）
        h    = _holdings(gdata, ctx.author.id)
        prev = h.get(sym, {"shares": 0, "avg_cost": 0.0})
        tot_shares = prev["shares"] + shares
        tot_cost   = prev["shares"] * prev["avg_cost"] + shares * st["price"]
        h[sym]     = {"shares": tot_shares, "avg_cost": round(tot_cost / tot_shares, 2)}

        # 価格影響
        old_price   = st["price"]
        st["price"] = _apply_buy_impact(st, shares)
        _push_history(st)
        _save(data)

        bal = eco_get(ctx.guild.id, ctx.author.id)
        embed = discord.Embed(
            title=f"✅ {sym} を購入しました",
            color=discord.Color.green(),
        )
        embed.add_field(name="購入株数",   value=f"**{shares:,}株**",          inline=True)
        embed.add_field(name="取引価格",   value=f"{_fmt_price(old_price)}コイン/株", inline=True)
        embed.add_field(name="支払い額",   value=f"**{cost:,}コイン**",         inline=True)
        embed.add_field(name="保有株数",   value=f"{h[sym]['shares']:,}株",      inline=True)
        embed.add_field(name="平均取得単価",value=f"{_fmt_price(h[sym]['avg_cost'])}コイン", inline=True)
        embed.add_field(name="残高",       value=f"{bal:,}コイン",              inline=True)
        embed.add_field(name="📈 新価格",
            value=f"{_fmt_price(old_price)} → **{_fmt_price(st['price'])}** コイン",
            inline=False)
        embed.set_footer(text=_now() + " JST  |  Akril 仮想株式市場")
        await ctx.send(embed=embed)

    # ── sell ──────────────────────────────────────────────────────
    @stock.command(name="sell", aliases=["s"])
    async def stock_sell(self, ctx: commands.Context, sym: str, shares: str) -> None:
        # "all" → 保有全株売却（後で実際の株数に解決）
        _all_out = str(shares).lower() == "all"
        if not _all_out:
            try: shares = int(shares)
            except ValueError:
                await ctx.send(embed=self._e("❌", "株数には整数または `all` を指定してください。", discord.Color.red())); return

        if not _all_out and not MIN_SHARES <= shares <= MAX_SHARES:
            await ctx.send(embed=self._e("❌ 株数エラー",
                f"{MIN_SHARES}〜{MAX_SHARES}株 の範囲で指定してください。",
                discord.Color.red())); return

        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        sym   = sym.upper()
        st    = _stock(gdata, sym)
        if not st:
            await ctx.send(embed=self._e("❌ 銘柄なし",
                f"`{sym}` は上場していません。", discord.Color.red())); return

        h    = _holdings(gdata, ctx.author.id)
        held = h.get(sym, {}).get("shares", 0)
        if held < 1:
            await ctx.send(embed=self._e("❌ 保有なし",
                f"`{sym}` を保有していません。", discord.Color.red())); return

        # "all" → 保有全株数
        if _all_out:
            shares = held
        if held < shares:
            await ctx.send(embed=self._e("❌ 保有不足",
                f"`{sym}` の保有株数は **{held:,}株** です。",
                discord.Color.red())); return

        revenue  = round(st["price"] * shares)
        avg_cost = h[sym]["avg_cost"]
        profit   = revenue - round(avg_cost * shares)

        # ポートフォリオ更新
        h[sym]["shares"] -= shares
        if h[sym]["shares"] == 0:
            del h[sym]

        # コイン付与
        eco_add(ctx.guild.id, ctx.author.id, revenue)

        # 価格影響
        old_price   = st["price"]
        st["price"] = _apply_sell_impact(st, shares)
        _push_history(st)
        _save(data)

        bal  = eco_get(ctx.guild.id, ctx.author.id)
        sign = "+" if profit >= 0 else ""

        # ── 実績トリガー ──────────────────────────────────────────
        if profit > 0:
            try:
                from update.achievement import trigger as _ach
                await _ach(self.bot, ctx.guild.id, ctx.author.id,
                           "stock_profit", {"profit": profit})
                await _ach(self.bot, ctx.guild.id, ctx.author.id,
                           "eco_balance", {"balance": bal})
            except Exception:
                pass

        embed = discord.Embed(
            title=f"✅ {sym} を売却しました",
            color=discord.Color.green() if profit >= 0 else discord.Color.red(),
        )
        embed.add_field(name="売却株数",  value=f"**{shares:,}株**",           inline=True)
        embed.add_field(name="売却価格",  value=f"{_fmt_price(old_price)}コイン/株", inline=True)
        embed.add_field(name="受取額",    value=f"**{revenue:,}コイン**",       inline=True)
        embed.add_field(name="取得単価",  value=f"{_fmt_price(avg_cost)}コイン",inline=True)
        embed.add_field(name="今回の損益",value=f"**{sign}{profit:,}コイン**",  inline=True)
        embed.add_field(name="残高",      value=f"{bal:,}コイン",               inline=True)
        embed.add_field(name="📉 新価格",
            value=f"{_fmt_price(old_price)} → **{_fmt_price(st['price'])}** コイン",
            inline=False)
        embed.set_footer(text=_now() + " JST  |  Akril 仮想株式市場")
        await ctx.send(embed=embed)

    # ── portfolio ─────────────────────────────────────────────────
    @stock.command(name="portfolio", aliases=["port", "pf"])
    async def stock_portfolio(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        target = member or ctx.author
        data   = _load()
        gdata  = _guild(data, ctx.guild.id)
        h      = _holdings(gdata, target.id)
        bal    = eco_get(ctx.guild.id, target.id)

        if not h:
            embed = discord.Embed(
                title=f"💼 {target.display_name} のポートフォリオ",
                description="保有株式はありません。\n`!stock buy <SYM> <株数>` で購入できます。",
                color=discord.Color.blurple(),
            )
            embed.add_field(name="💰 コイン残高", value=f"{bal:,}コイン", inline=True)
            await ctx.send(embed=embed); return

        stock_value = 0
        rows        = []
        for sym, holding in h.items():
            st = _stock(gdata, sym)
            if not st: continue
            shares    = holding["shares"]
            avg       = holding["avg_cost"]
            cur_val   = round(st["price"] * shares)
            cost_val  = round(avg * shares)
            profit    = cur_val - cost_val
            sign      = "+" if profit >= 0 else ""
            icon      = "📈" if profit >= 0 else "📉"
            stock_value += cur_val
            rows.append(
                f"{icon} **{sym}** × {shares:,}株\n"
                f"　現在値: {_fmt_price(st['price'])}コイン  "
                f"取得単価: {_fmt_price(avg)}コイン  "
                f"損益: **{sign}{profit:,}コイン**"
            )

        total = bal + stock_value
        embed = discord.Embed(
            title=f"💼 {target.display_name} のポートフォリオ",
            description="\n".join(rows),
            color=discord.Color.gold(),
        )
        embed.add_field(name="💰 コイン残高", value=f"{bal:,}コイン",        inline=True)
        embed.add_field(name="📊 株式評価額", value=f"{stock_value:,}コイン", inline=True)
        embed.add_field(name="🏦 総資産",     value=f"**{total:,}コイン**",   inline=True)
        embed.set_thumbnail(url=target.display_avatar.url)
        embed.set_footer(text=_now() + " JST  |  Akril 仮想株式市場")
        await ctx.send(embed=embed)

    # ── top ───────────────────────────────────────────────────────
    @stock.command(name="top")
    async def stock_top(self, ctx: commands.Context) -> None:
        """株式評価額込みの総資産ランキング"""
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        members = ctx.guild.members

        ranking = []
        for m in members:
            if m.bot: continue
            bal   = eco_get(ctx.guild.id, m.id)
            h     = _holdings(gdata, m.id)
            sv    = sum(
                round(_stock(gdata, sym)["price"] * hd["shares"])
                for sym, hd in h.items()
                if _stock(gdata, sym)
            )
            total = bal + sv
            if total > 0:
                ranking.append((m, total, bal, sv))

        ranking.sort(key=lambda x: -x[1])
        top10  = ranking[:10]
        medals = ["🥇","🥈","🥉"] + [f"**{i}.**" for i in range(4, 11)]

        if not top10:
            await ctx.send(embed=self._e("📭 データなし", "まだ誰も参加していません。", discord.Color.dark_gray()))
            return

        lines = []
        for i, (m, total, bal, sv) in enumerate(top10):
            mark = " ← あなた" if m.id == ctx.author.id else ""
            lines.append(
                f"{medals[i]} **{m.display_name}** — {total:,}コイン"
                f" (現金: {bal:,} + 株: {sv:,}){mark}"
            )

        embed = discord.Embed(
            title="🏆 総資産ランキング（コイン + 株式評価額）",
            description="\n".join(lines),
            color=discord.Color.gold(),
        )
        embed.set_footer(text=f"全{len(ranking)}人  |  Akril 仮想株式市場")
        await ctx.send(embed=embed)

    # ── create（管理者）──────────────────────────────────────────
    @stock.command(name="create")
    @commands.has_permissions(administrator=True)
    async def stock_create(
        self, ctx: commands.Context,
        sym: str, name: str, initial_price: float,
        total_shares: int = 10000,
    ) -> None:
        sym = sym.upper()
        if len(sym) > 6:
            await ctx.send(embed=self._e("❌ シンボルエラー",
                "シンボルは6文字以内で指定してください。", discord.Color.red())); return
        if initial_price <= 0:
            await ctx.send(embed=self._e("❌ 価格エラー",
                "初期価格は1以上を指定してください。", discord.Color.red())); return
        if not 100 <= total_shares <= 1_000_000:
            await ctx.send(embed=self._e("❌ 株数エラー",
                "総株数は100〜1,000,000で指定してください。", discord.Color.red())); return

        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        if sym in gdata["stocks"]:
            await ctx.send(embed=self._e("⚠️ 既存シンボル",
                f"`{sym}` はすでに上場しています。", discord.Color.orange())); return

        price = round(initial_price, 1)
        new_stock = {
            "name":          name,
            "symbol":        sym,
            "price":         price,
            "initial_price": price,
            "total_shares":  total_shares,
            "history":       [price],
            "ohlc":          [],
            "streak":        0,
            "created_at":    _today(),
        }
        _init_trend(new_stock)   # トレンド状態を初期化
        gdata["stocks"][sym] = new_stock
        _save(data)

        embed = discord.Embed(
            title=f"✅ {name} ({sym}) を上場しました",
            color=discord.Color.green(),
        )
        embed.add_field(name="シンボル",  value=sym,                          inline=True)
        embed.add_field(name="初期価格",  value=f"{_fmt_price(price)}コイン", inline=True)
        embed.add_field(name="総株数",    value=f"{total_shares:,}株",        inline=True)
        embed.set_footer(text=_now() + " JST  |  Akril 仮想株式市場")
        await ctx.send(embed=embed)

    # ── delete（管理者）──────────────────────────────────────────
    @stock.command(name="delete", aliases=["delist"])
    @commands.has_permissions(administrator=True)
    async def stock_delete(self, ctx: commands.Context, sym: str) -> None:
        sym   = sym.upper()
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        if sym not in gdata["stocks"]:
            await ctx.send(embed=self._e("❌", f"`{sym}` は上場していません。", discord.Color.red())); return

        # 保有者に現在価格で自動売却・払い戻し
        st      = gdata["stocks"][sym]
        refunds = 0
        for uid, ud in gdata["holdings"].items():
            if sym in ud and ud[sym]["shares"] > 0:
                refund = round(st["price"] * ud[sym]["shares"])
                eco_add(ctx.guild.id, int(uid), refund)
                del ud[sym]
                refunds += 1

        del gdata["stocks"][sym]
        _save(data)

        await ctx.send(embed=self._e("✅ 上場廃止",
            f"`{sym}` を上場廃止しました。\n"
            f"保有者 **{refunds}人** に現在価格で自動払い戻しを行いました。",
            discord.Color.green()))

    # ── setprice（管理者）────────────────────────────────────────
    @stock.command(name="setprice")
    @commands.has_permissions(administrator=True)
    async def stock_setprice(self, ctx: commands.Context, sym: str, price: float) -> None:
        sym   = sym.upper()
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        st    = _stock(gdata, sym)
        if not st:
            await ctx.send(embed=self._e("❌", f"`{sym}` は上場していません。", discord.Color.red())); return
        if price <= 0:
            await ctx.send(embed=self._e("❌", "価格は1以上を指定してください。", discord.Color.red())); return

        old_p       = st["price"]
        st["price"] = round(price, 1)
        _push_history(st)
        _save(data)
        await ctx.send(embed=self._e("✅ 価格変更",
            f"**{sym}**: {_fmt_price(old_p)} → **{_fmt_price(st['price'])}** コイン",
            discord.Color.green()))

    # ── dividend（管理者）────────────────────────────────────────
    @stock.command(name="dividend", aliases=["div"])
    @commands.has_permissions(administrator=True)
    async def stock_dividend(self, ctx: commands.Context, sym: str, per_share: int) -> None:
        """保有者全員に配当金を支払う"""
        if per_share <= 0:
            await ctx.send(embed=self._e("❌", "1以上の値を指定してください。", discord.Color.red())); return
        sym   = sym.upper()
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        if sym not in gdata["stocks"]:
            await ctx.send(embed=self._e("❌", f"`{sym}` は上場していません。", discord.Color.red())); return

        total_paid  = 0
        recipients  = 0
        for uid, ud in gdata["holdings"].items():
            shares = ud.get(sym, {}).get("shares", 0)
            if shares > 0:
                payout = per_share * shares
                eco_add(ctx.guild.id, int(uid), payout)
                total_paid += payout
                recipients += 1

        _save(data)
        embed = discord.Embed(
            title=f"💸 {sym} 配当金を支払いました",
            color=discord.Color.gold(),
        )
        embed.add_field(name="1株あたり",   value=f"{per_share:,}コイン",    inline=True)
        embed.add_field(name="受取人数",    value=f"{recipients:,}人",       inline=True)
        embed.add_field(name="合計支払い額", value=f"{total_paid:,}コイン",   inline=True)
        embed.set_footer(text=_now() + " JST  |  Akril 仮想株式市場")
        await ctx.send(embed=embed)


    # ══════════════════════════════════════════════════════════════
    # !stock event サブグループ（市場イベント管理）
    # ══════════════════════════════════════════════════════════════
    @stock.group(name="event", aliases=["ev"], invoke_without_command=True)
    async def stock_event(self, ctx: commands.Context) -> None:
        """市場イベントのヘルプと現在設定を表示する"""
        data  = _load()
        gdata = _event_guild(data, ctx.guild.id)
        es    = gdata["event_settings"]
        embed = discord.Embed(title="📰 市場イベントシステム", color=discord.Color.blurple())
        embed.add_field(name="状態",
            value="✅ 有効" if es["enabled"] else "❌ 無効", inline=True)
        embed.add_field(name="1日の頻度",
            value=f"平均 **{es['frequency']}回**", inline=True)
        ch_id = es.get("notify_channel")
        ch    = ctx.guild.get_channel(int(ch_id)) if ch_id else None
        embed.add_field(name="通知先",
            value=ch.mention if ch else "未設定（最初のch）", inline=True)
        embed.add_field(name="コマンド（全員）", value=(
            "`!stock event list` — イベント一覧\n"
            "`!stock event log` — 最近の発生履歴"
        ), inline=False)
        embed.add_field(name="コマンド（管理者）", value=(
            "`!stock event trigger <SYM> [ID]` — 手動発動\n"
            "`!stock event add <タイプ> <名前> <説明> <最低%> <最高%>` — 追加\n"
            "`!stock event remove <ID>` — 削除\n"
            "`!stock event on/off` — 自動イベント切替\n"
            "`!stock event freq <1〜4>` — 1日の頻度設定\n"
            "`!stock event channel #ch` — 通知チャンネル設定"
        ), inline=False)
        await ctx.send(embed=embed)

    @stock_event.command(name="list")
    async def event_list(self, ctx: commands.Context) -> None:
        """利用可能な全イベント一覧を表示する"""
        data   = _load()
        gdata  = _event_guild(data, ctx.guild.id)
        events = _all_events(gdata)
        type_groups: dict[str, list] = {}
        for eid, ev in events.items():
            type_groups.setdefault(ev["type"], []).append((eid, ev))

        embed = discord.Embed(
            title=f"📰 市場イベント一覧（{len(events)}件）",
            color=discord.Color.blurple(),
        )
        for et_key, items in type_groups.items():
            et = EVENT_TYPES.get(et_key, {})
            sign = "+" if "up" in et_key else "-"
            body = "\n".join(
                f"`[{eid}]` **{ev['name']}** {sign}{int(ev['min']*100)}〜{sign}{int(ev['max']*100)}% — {ev['desc'][:20]}"
                for eid, ev in items
            )
            embed.add_field(
                name=f"{et.get('icon','📰')} {et.get('label', et_key)}",
                value=body,
                inline=False,
            )
        custom_count = len(gdata.get("custom_events", {}))
        if custom_count > 0:
            embed.set_footer(text=f"デフォルト{len(DEFAULT_EVENTS)}件 + カスタム{custom_count}件  |  Akril 仮想株式市場")
        else:
            embed.set_footer(text="Akril 仮想株式市場")
        await ctx.send(embed=embed)

    @stock_event.command(name="log")
    async def event_log(self, ctx: commands.Context) -> None:
        """最近の市場イベント履歴を表示する"""
        data  = _load()
        gdata = _event_guild(data, ctx.guild.id)
        logs  = list(reversed(gdata.get("event_log", [])))[:10]
        if not logs:
            await ctx.send(embed=create_embed("📭 履歴なし",
                "まだ市場イベントが発生していません。", discord.Color.dark_gray()))
            return
        lines = []
        for lg in logs:
            et   = EVENT_TYPES.get(lg["type"], {})
            sign = "+" if lg["rate"] >= 0 else ""
            auto = "🤖" if lg.get("auto") else "👤"
            entry = (
                f"{auto} `{lg['ts']}` **{lg['sym']}** — {lg['event']}\n"
                f"　{et.get('icon','📰')} {et.get('label','—')} {sign}{lg['rate']}%  "
                f"{_fmt_price(lg['old_p'])} → {_fmt_price(lg['new_p'])}コイン"
            )
            lines.append(entry)
        embed = discord.Embed(
            title="📰 市場イベント履歴（直近10件）",
            description="\n".join(lines),
            color=discord.Color.blurple(),
        )
        await ctx.send(embed=embed)

    @stock_event.command(name="trigger")
    @commands.has_permissions(administrator=True)
    async def event_trigger(
        self, ctx: commands.Context, sym: str, event_id: str | None = None
    ) -> None:
        """
        指定銘柄にイベントを手動発動する（管理者のみ）。
        event_id を省略するとランダムなイベントが選ばれる。
        sym に all を指定すると全銘柄に適用する。
        """
        data  = _load()
        gdata = _event_guild(data, ctx.guild.id)
        events = _all_events(gdata)

        # イベント選択
        if event_id:
            ev = events.get(str(event_id))
            if not ev:
                await ctx.send(embed=create_embed("❌ イベントなし",
                    f"ID `{event_id}` のイベントが見つかりません。`!stock event list` で確認してください。",
                    discord.Color.red())); return
            eid = str(event_id)
        else:
            eid = random.choice(list(events.keys()))
            ev  = events[eid]

        # 銘柄選択
        all_syms = [sym.upper()] if sym.lower() != "all" else list(gdata["stocks"].keys())
        results  = []
        for s in all_syms:
            st = gdata["stocks"].get(s)
            if not st:
                results.append(f"❌ `{s}` は上場していません")
                continue
            old_p       = st["price"]
            rate, new_p = _apply_market_event(st, ev)
            st["price"] = new_p
            _push_history(st)
            gdata.setdefault("event_log", []).append({
                "ts": _now(), "sym": s, "name": st["name"],
                "event": ev["name"], "type": ev["type"],
                "rate": round(rate*100,1), "old_p": old_p, "new_p": new_p, "auto": False,
            })
            gdata["event_log"] = gdata["event_log"][-30:]
            sign = "+" if rate >= 0 else ""
            results.append(f"**{s}**: {_fmt_price(old_p)} → **{_fmt_price(new_p)}コイン** ({sign}{rate*100:.1f}%)")

        _save(data)

        et   = EVENT_TYPES.get(ev["type"], {})
        embed = discord.Embed(
            title=f"{et.get('icon','📰')} 手動イベント発動: {ev['name']}",
            description=f"_{ev['desc']}_",
            color=discord.Color.green() if "up" in ev["type"] else discord.Color.red(),
        )
        embed.add_field(name="変動タイプ", value=et.get("label","—"), inline=True)
        embed.add_field(name="対象銘柄数", value=f"{len(all_syms)}銘柄", inline=True)
        embed.add_field(name="結果", value="\n".join(results[:10]), inline=False)
        embed.set_footer(text=f"👤 手動発動: {ctx.author.display_name}  |  {_now()} JST")
        await ctx.send(embed=embed)

        # 通知チャンネルにも送信
        es    = gdata["event_settings"]
        ch_id = es.get("notify_channel")
        ch    = ctx.guild.get_channel(int(ch_id)) if ch_id else None
        if ch and ch.id != ctx.channel.id and len(all_syms) == 1:
            st2 = gdata["stocks"].get(all_syms[0], {})
            await self._send_event_embed(ch, all_syms[0], st2, ev, old_p, new_p, rate, auto=False)

    @stock_event.command(name="add")
    @commands.has_permissions(administrator=True)
    async def event_add(
        self, ctx: commands.Context,
        etype: str, name: str, desc: str,
        min_pct: float, max_pct: float,
    ) -> None:
        """
        カスタムイベントを追加する（管理者のみ）。
        タイプ: spike_up / spike_down / gradual_up / gradual_down
        最低%・最高%: 0〜100 の数値（例: 20 50 で20〜50%）
        """
        if etype not in EVENT_TYPES:
            await ctx.send(embed=create_embed("❌ 無効なタイプ",
                "spike_up / spike_down / gradual_up / gradual_down のいずれかを指定してください。",
                discord.Color.red())); return
        if not (0 < min_pct < max_pct <= 100):
            await ctx.send(embed=create_embed("❌ 無効な値",
                "最低% < 最高% ≤ 100 の範囲で指定してください（例: 20 50）",
                discord.Color.red())); return

        data  = _load()
        gdata = _event_guild(data, ctx.guild.id)
        # カスタムIDは "c1", "c2", ... 形式
        existing = gdata.get("custom_events", {})
        cid  = f"c{len(existing)+1}"
        existing[cid] = {
            "name": name, "desc": desc, "type": etype,
            "min": min_pct/100, "max": max_pct/100,
        }
        gdata["custom_events"] = existing
        _save(data)

        et = EVENT_TYPES[etype]
        sign = "+" if "up" in etype else "-"
        embed = discord.Embed(
            title=f"✅ [{cid}] {et['icon']} {name} を追加しました",
            color=discord.Color.green(),
        )
        embed.add_field(name="タイプ",  value=et["label"],                               inline=True)
        embed.add_field(name="影響範囲",value=f"{sign}{int(min_pct)}〜{sign}{int(max_pct)}%", inline=True)
        embed.add_field(name="説明",    value=desc,                                       inline=False)
        await ctx.send(embed=embed)

    @stock_event.command(name="remove")
    @commands.has_permissions(administrator=True)
    async def event_remove(self, ctx: commands.Context, event_id: str) -> None:
        """カスタムイベントを削除する（デフォルトイベントは削除不可）"""
        if not event_id.startswith("c"):
            await ctx.send(embed=create_embed("❌",
                "デフォルトイベントは削除できません。カスタムイベントのみ削除可能です（ID: c1, c2…）",
                discord.Color.red())); return
        data  = _load()
        gdata = _event_guild(data, ctx.guild.id)
        ev    = gdata.get("custom_events", {}).pop(event_id, None)
        if not ev:
            await ctx.send(embed=create_embed("❌", f"ID `{event_id}` が見つかりません。", discord.Color.red())); return
        _save(data)
        await ctx.send(embed=create_embed("✅ 削除", f"カスタムイベント `{event_id}` ({ev['name']}) を削除しました。", discord.Color.green()))

    @stock_event.command(name="on")
    @commands.has_permissions(administrator=True)
    async def event_on(self, ctx: commands.Context) -> None:
        data = _load(); gdata = _event_guild(data, ctx.guild.id)
        gdata["event_settings"]["enabled"] = True; _save(data)
        await ctx.send(embed=create_embed("✅ 自動イベント有効", "市場イベントが自動的に発生します。", discord.Color.green()))

    @stock_event.command(name="off")
    @commands.has_permissions(administrator=True)
    async def event_off(self, ctx: commands.Context) -> None:
        data = _load(); gdata = _event_guild(data, ctx.guild.id)
        gdata["event_settings"]["enabled"] = False; _save(data)
        await ctx.send(embed=create_embed("✅ 自動イベント無効", "自動イベントを停止しました。手動発動は引き続き使用できます。", discord.Color.orange()))

    @stock_event.command(name="freq")
    @commands.has_permissions(administrator=True)
    async def event_freq(self, ctx: commands.Context, freq: int) -> None:
        """1日の平均イベント発生回数を設定する（1〜4）"""
        if not 1 <= freq <= 4:
            await ctx.send(embed=create_embed("❌", "1〜4 の範囲で指定してください。", discord.Color.red())); return
        data = _load(); gdata = _event_guild(data, ctx.guild.id)
        old  = gdata["event_settings"]["frequency"]
        gdata["event_settings"]["frequency"] = freq; _save(data)
        await ctx.send(embed=create_embed("✅ 頻度変更",
            f"1日の平均イベント回数: **{old}回** → **{freq}回** （6時間ごとに {freq*25}% の確率で発生）",
            discord.Color.green()))

    @stock_event.command(name="channel")
    @commands.has_permissions(administrator=True)
    async def event_channel(self, ctx: commands.Context, ch: discord.TextChannel | None = None) -> None:
        """イベント通知チャンネルを設定する（省略で解除）"""
        data  = _load(); gdata = _event_guild(data, ctx.guild.id)
        target = ch or None
        gdata["event_settings"]["notify_channel"] = target.id if target else None
        _save(data)
        msg = f"イベント通知を {target.mention} に送信します。" if target else "通知先を解除しました（サーバーの最初のchに送信）。"
        await ctx.send(embed=create_embed("✅ 通知先設定", msg, discord.Color.green()))


    # ══════════════════════════════════════════════════════════════
    # 制作者限定コマンド
    # ══════════════════════════════════════════════════════════════

    def _is_creator(self, ctx: commands.Context) -> bool:
        return is_owner_id(ctx.author.id)

    @stock.group(name="creator", aliases=["cr"], invoke_without_command=True)
    async def stock_creator(self, ctx: commands.Context) -> None:
        """制作者限定コマンドの一覧（制作者のみ）"""
        if not self._is_creator(ctx):
            await ctx.send(embed=create_embed("🔒 制作者限定",
                "このコマンドは制作者のみ使用できます。", discord.Color.red()))
            return
        embed = discord.Embed(
            title="⚙️ 制作者限定コマンド",
            color=discord.Color.dark_purple(),
        )
        embed.add_field(name="フェイクマーカー設定",
            value=(
                "`!stock creator fakemarker on` — マーカーを表示\n"
                "`!stock creator fakemarker off` — マーカーを非表示（デフォルト推奨）"
            ), inline=False)
        embed.add_field(name="時間強制進行",
            value=(
                "`!stock creator tick [N]` — N期分の変動を即時実行（最大48）\n"
                "OHLCデータを蓄積してMA5/MA10を早期に描画するために使用"
            ), inline=False)
        await ctx.send(embed=embed)

    @stock_creator.command(name="fakemarker")
    async def creator_fakemarker(self, ctx: commands.Context, mode: str) -> None:
        """
        フェイクローソク足のマーカー表示を切り替える（制作者限定）。
        on  = フェイク箇所にオレンジ ● を表示
        off = マーカーなし（プレイヤーには判別不能・デフォルト）
        """
        if not self._is_creator(ctx):
            await ctx.send(embed=create_embed("🔒","制作者限定です。",discord.Color.red())); return
        if mode.lower() not in ("on", "off"):
            await ctx.send(embed=create_embed("❌","`on` または `off` を指定してください。",discord.Color.red())); return

        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        enabled = mode.lower() == "on"
        gdata["show_fake_marker"] = enabled
        _save(data)

        if enabled:
            embed = discord.Embed(
                title="✅ フェイクマーカー: ON",
                description=(
                    "ローソク足チャートにオレンジの [M] が表示されます。\n"
                    "プレイヤーがフェイクを即座に判別できるようになります。"
                ),
            )
        else:
            embed = discord.Embed(
                title="✅ フェイクマーカー: OFF",
                description=(
                    "フェイクローソク足のマーカーを非表示にしました。\n"
                    "プレイヤーはフェイクを外見から判別できません（推奨設定）。"
                ),
            )
        embed.set_footer(text="制作者限定設定  |  Akril 仮想株式市場")
        await ctx.send(embed=embed)

    @stock_creator.command(name="tick")
    async def creator_tick(self, ctx: commands.Context, n: int = 1) -> None:
        """
        N 期分の 30 分変動を即時実行する（制作者限定）。
        OHLCデータを蓄積するために使用。最大 48 期（24時間分）。
        """
        if not self._is_creator(ctx):
            await ctx.send(embed=create_embed("🔒","制作者限定です。",discord.Color.red())); return
        if not 1 <= n <= 48:
            await ctx.send(embed=create_embed("❌",
                "1〜48 の範囲で指定してください（48 = 24時間分）。",
                discord.Color.red())); return

        prog = await ctx.send(embed=discord.Embed(
            description=f"⏳ {n}期分の変動を実行中...",
            color=discord.Color.blurple(),
        ))

        data = _load()
        gdata = _guild(data, ctx.guild.id)
        stocks = gdata.get("stocks", {})
        if not stocks:
            await prog.edit(embed=create_embed("📭 銘柄なし",
                "上場銘柄がありません。", discord.Color.dark_gray())); return

        # N期分の変動を実行
        for tick_i in range(n):
            for sym, st in stocks.items():
                if "trend" not in st:
                    _init_trend(st)
                _fluctuate_stock(st)

        _save(data)

        # 結果サマリー
        embed = discord.Embed(
            title=f"✅ {n}期分の変動を実行しました",
            description=f"（= {n * 30}分分のデータを生成）",
            color=discord.Color.green(),
        )
        for sym, st in list(stocks.items())[:8]:   # 最大8銘柄表示
            ohlc  = st.get("ohlc", [])
            trend = st.get("trend", "?")
            t_icon = TREND_ICONS.get(trend, "")
            embed.add_field(
                name=f"{sym}",
                value=(
                    f"{t_icon} {_fmt_price(st['price'])}コイン\n"
                    f"OHLC: {len(ohlc)}本"
                ),
            )
        min_ohlc = min((len(st.get("ohlc",[])) for st in stocks.values()), default=0)
        embed.add_field(
            name="MA状態",
            value=(
                f"MA5  利用可能: {chr(9989) if min_ohlc >= 5  else chr(10060)+' 蓄積中'}\n"
                f"MA10 利用可能: {chr(9989) if min_ohlc >= 10 else chr(10060)+' 蓄積中'}"
            ),
            inline=False,
        )
        await prog.edit(embed=embed)

    @stock.error
    async def stock_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e("🔒 権限エラー", "管理者権限が必要です。", discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._e("❌ 引数エラー",
                "`!stock` でヘルプを確認してください。", discord.Color.red()))
        elif isinstance(error, commands.MemberNotFound):
            await ctx.send(embed=self._e("❌ ユーザーが見つかりません",
                "@メンションで指定してください。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(StockMarket(bot))
    print("[Stock] 仮想株式市場を読み込みました")