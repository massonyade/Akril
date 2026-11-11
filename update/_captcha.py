"""
Akril — 認証用チャレンジ画像の生成（ライブラリ）

`_` 始まりのため bot.py の setup_hook では Cog としてロードされない。
使うのは auth_button.py。

外部サービスを使わない自前生成。追加インストールは不要で、
Pillow と numpy、それに OS 同梱のフォントだけで動く。

── 設計の考え方 ────────────────────────────────────────────────
人間と OCR の「見え方の違い」を突く。

  ・OCR（Tesseract など）はほぼ必ず**グレースケールに変換してから2値化**する。
    そこで **ノイズの明度を文字の明度に寄せ、色相だけを大きく離す**。
    人間は色で文字とノイズを切り分けられるが、
    グレースケールにすると両者が同じ濃さになり、2値化で文字が埋もれる。
    「フォントの色に近い色は使わない」という指定と両立する
    （色相は遠い＝見た目の色は似ていない。近いのは明るさだけ）。

  ・文字の周りを**背景色で縁取る**。隣の文字と繋がって見えないので人間は読めるが、
    連結成分でグリフを切り出す処理は境界がぼやける。

  ・文字ごとに**サイン波でうねらせ、細かい凹凸を足す**。
    形が一定でなくなるのでテンプレート照合が効かない。

  ・**遮蔽線は太くする**。人間は文字の一部が隠れても補完して読めるが、
    2値化後の輪郭抽出には効く。

── 案A（絵文字ボタン用）の指示画像 ──────────────────────────────
「どれを押すか」を本文に書くと、メッセージを読めるスクリプトに正解が漏れる。
指示そのものを画像に描くことで、画像を読まないと分からないようにする。
"""
from __future__ import annotations

import colorsys
import io
import os
import random
from typing import Iterable

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

# ── フォント探索 ──────────────────────────────────────────────────
# Windows で動かしているが、環境が変わっても落ちないように候補を並べる。
_MONO_CANDIDATES = [
    r"C:\Windows\Fonts\consolab.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
]
_JP_CANDIDATES = [
    r"C:\Windows\Fonts\meiryob.ttc",
    r"C:\Windows\Fonts\meiryo.ttc",
    r"C:\Windows\Fonts\NotoSansJP-VF.ttf",
    r"C:\Windows\Fonts\msgothic.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
]
_EMOJI_CANDIDATES = [
    r"C:\Windows\Fonts\seguiemj.ttf",
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
]


def _font(paths: Iterable[str], size: int) -> ImageFont.FreeTypeFont:
    for p in paths:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                continue
    return ImageFont.load_default(size)


# ── コードに使う文字 ──────────────────────────────────────────────
# 見間違えやすい 0/O・1/I/l・2/Z・5/S・8/B は最初から入れない。
# 読めない文字で弾かれるのは認証としての失敗なので、字種は削る側に振る。
ALPHABET = "34679ACDEFGHJKLMNPQRTUVWXY"
CODE_LEN = 6

W, H = 660, 220           # 画像サイズ
GLYPH_BOX = (100, 170)    # 1文字あたりの作業領域
OCCLUDE_WIDTH = (5, 8)    # 遮蔽線の太さ（人間は太くても読める）


def new_code(length: int = CODE_LEN) -> str:
    return "".join(random.choice(ALPHABET) for _ in range(length))


# ── 色の組み立て ──────────────────────────────────────────────────
def _rgb(h: float, s: float, v: float) -> tuple[int, int, int]:
    r, g, b = colorsys.hsv_to_rgb(h % 1.0, s, v)
    return int(r * 255), int(g * 255), int(b * 255)


def _luma(c: tuple[int, int, int]) -> float:
    return 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]


def _match_luma(target: float, h: float, s: float) -> tuple[int, int, int]:
    """色相と彩度を固定したまま、輝度が target になる色を返す。

    輝度は V に対して単調増加なので二分探索で足りる。
    """
    lo, hi = 0.0, 1.0
    for _ in range(24):
        mid = (lo + hi) / 2
        if _luma(_rgb(h, s, mid)) < target:
            lo = mid
        else:
            hi = mid
    return _rgb(h, s, (lo + hi) / 2)


def _palette() -> dict:
    """文字・ノイズ・背景の色をまとめて決める。

    ノイズは**文字と同じ明るさ・遠い色相**にする。これが要点。
    グレースケールに落とすと文字と同じ濃さになるので OCR の2値化が破綻し、
    人間は色相の差で読み分けられる。
    """
    text_h = random.random()
    text_s = random.uniform(0.75, 0.95)
    text_v = random.uniform(0.34, 0.46)          # 暗め
    text = _rgb(text_h, text_s, text_v)

    # 文字・ノイズ・遮蔽線の色相を**色相環の3等分**に置く。
    # ランダムに散らすと、たまたま近い色が隣り合って
    # 「フォントの色に近い色は使わない」という条件を破ることがあった。
    # 3等分に固定すれば、どの組み合わせでも必ず離れる。
    spin = random.choice([1, -1])
    noise_h = text_h + spin * (1 / 3) + random.uniform(-0.03, 0.03)
    occ_h   = text_h + spin * (2 / 3) + random.uniform(-0.03, 0.03)

    # ノイズは**グレースケールにしたときの明るさを文字とほぼ同じ**にする。
    # HSV の V を揃えるだけでは駄目で、同じ V でも緑は青よりずっと明るく写る。
    # 実際の輝度で合わせないと、色相によって差が 50 近くまで開いた。
    noise = _match_luma(_luma(text), noise_h, random.uniform(0.70, 0.90))
    # 遮蔽線は中間の明るさ。半透明で重ねるので、濃すぎると文字が消える。
    occ = _rgb(occ_h, random.uniform(0.55, 0.80), random.uniform(0.55, 0.70))

    bg = _rgb(random.random(), random.uniform(0.02, 0.07), random.uniform(0.95, 0.99))
    return {"text": text, "noise": noise, "occlude": occ, "bg": bg,
            "luma_gap": abs(_luma(text) - _luma(noise))}


# ── 背景の敵対的テクスチャ ────────────────────────────────────────
def _adversarial_bg(size: tuple[int, int], pal: dict) -> Image.Image:
    """細かい網目と波紋を敷く。

    人間は「規則的な模様」として無視できるが、
    2値化のしきい値決定を狂わせるので OCR には効く。
    """
    w, h = size
    img = Image.new("RGB", size, pal["bg"])
    d = ImageDraw.Draw(img)
    nz = pal["noise"]

    # ① 斜めの網目（2方向）。
    #    **線は 2px 引く。** 1px だとアンチエイリアスで薄まり、
    #    グレースケールにしたとき文字より明るくなってしまう。
    #    2px なら本来の輝度が出るので、文字と同じ濃さで潰れてくれる。
    step = random.randint(13, 17)
    for x in range(-h, w + h, step):
        d.line([(x, 0), (x + h, h)], fill=nz, width=2)
    for x in range(-h, w + h, step + random.randint(3, 6)):
        d.line([(x + h, 0), (x, h)], fill=nz, width=2)

    # ② 同心円の波紋。網目と周期が違うのでモアレになり、
    #    画素単位の統計から文字を切り出しにくくなる。
    cx, cy = random.randint(0, w), random.randint(0, h)
    for r in range(14, int((w ** 2 + h ** 2) ** 0.5), random.randint(24, 34)):
        d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=nz, width=2)

    # ③ ごま塩ノイズ
    arr = np.array(img, dtype=np.int16)
    salt = np.random.default_rng().integers(-14, 15, size=arr.shape, dtype=np.int16)
    arr = np.clip(arr + salt, 0, 255).astype(np.uint8)
    # ここでぼかすと網目の輝度が下がって①の狙いが崩れるので、ぼかさない。
    return Image.fromarray(arr, "RGB")


# ── 文字のうねり・凹凸 ────────────────────────────────────────────
def _warp(layer: Image.Image, strength: float) -> Image.Image:
    """サイン波で縦横に押し出し、さらに細かい凹凸を重ねる。

    numpy の座標マップを作って一括で引き直す。
    Image.transform だと1文字ごとに関数呼び出しが増えて遅いため。
    """
    a = np.array(layer)
    h, w = a.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)

    rng = np.random.default_rng()
    # うねり（大きい周期）
    px = rng.uniform(0, 2 * np.pi)
    py = rng.uniform(0, 2 * np.pi)
    fx = rng.uniform(0.8, 1.5)
    fy = rng.uniform(0.9, 1.7)
    dx = np.sin(yy / h * fy * 2 * np.pi + py) * strength
    dy = np.sin(xx / w * fx * 2 * np.pi + px) * strength * 0.7

    # 凹凸（小さい周期を2つ重ねる）
    for f, amp in ((rng.uniform(3.5, 6.0), strength * 0.45),
                   (rng.uniform(7.0, 11.0), strength * 0.22)):
        dx += np.sin(yy / h * f * 2 * np.pi + rng.uniform(0, 6)) * amp
        dy += np.sin(xx / w * f * 2 * np.pi + rng.uniform(0, 6)) * amp

    sx = np.clip(xx + dx, 0, w - 1).astype(np.int32)
    sy = np.clip(yy + dy, 0, h - 1).astype(np.int32)
    return Image.fromarray(a[sy, sx], layer.mode)


def _glyph(ch: str, font: ImageFont.FreeTypeFont, pal: dict) -> Image.Image:
    """1文字を描いて、背景色で縁取り、うねらせる。"""
    bw, bh = GLYPH_BOX
    layer = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # 背景色の縁取り（halo）。隣の文字と地続きに見えないようにする。
    # stroke_width で字を太らせるのが要点。細いままうねらせると人間にも読めなくなる。
    d.text((bw // 2, bh // 2), ch, font=font, anchor="mm",
           fill=pal["text"] + (255,),
           stroke_width=3, stroke_fill=pal["bg"] + (225,))

    layer = _warp(layer, strength=random.uniform(1.6, 3.0))
    layer = layer.rotate(random.uniform(-16, 16), expand=False,
                         resample=Image.BICUBIC)
    return layer


# ── 案B: コード画像 ───────────────────────────────────────────────
def render_code(code: str) -> tuple[bytes, dict]:
    """コード画像を PNG のバイト列で返す。(png, 診断情報)"""
    pal = _palette()
    img = _adversarial_bg((W, H), pal)
    d = ImageDraw.Draw(img)

    # 文字より下に遮蔽線を数本
    for _ in range(random.randint(2, 3)):
        pts = [(random.randint(0, W), random.randint(0, H)) for _ in range(3)]
        d.line(pts, fill=pal["occlude"], width=random.randint(*OCCLUDE_WIDTH))

    size = random.randint(92, 104)
    font = _font(_MONO_CANDIDATES, size)
    n = len(code)
    pitch = (W - 80) // n
    for i, ch in enumerate(code):
        g = _glyph(ch, font, pal)
        x = 40 + i * pitch + random.randint(-6, 6)
        y = (H - GLYPH_BOX[1]) // 2 + random.randint(-14, 14)
        img.paste(g, (x, y), g)

    # 文字より上にも太い遮蔽線。ただし**半透明**にする。
    # 不透明で重ねると文字が丸ごと消えて人間にも読めなくなる。
    # 必ず文字帯（画像の中央あたり）を横切らせて、隠す位置が偏らないようにする。
    over = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    od = ImageDraw.Draw(over)
    band = (int(H * 0.28), int(H * 0.72))
    for _ in range(random.randint(2, 3)):
        y0 = random.randint(*band)
        pts = [(0, y0)]
        for k in range(1, 5):
            pts.append((W * k // 4,
                        max(8, min(H - 8, y0 + random.randint(-46, 46)))))
        od.line(pts, fill=pal["occlude"] + (random.randint(135, 175),),
                width=random.randint(*OCCLUDE_WIDTH), joint="curve")
    img = Image.alpha_composite(img.convert("RGBA"), over).convert("RGB")
    d = ImageDraw.Draw(img)

    img = img.filter(ImageFilter.GaussianBlur(0.3))

    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue(), {
        "size": img.size,
        "bytes": buf.tell(),
        "luma_gap": round(pal["luma_gap"], 1),
        "text_rgb": pal["text"],
        "noise_rgb": pal["noise"],
    }


# ── 案A: 絵文字を選ばせる指示画像 ─────────────────────────────────
# 名前と絵文字の対応。押させたいものを日本語名で画像に描く。
EMOJI_POOL: list[tuple[str, str]] = [
    ("🍎", "りんご"), ("🍇", "ぶどう"), ("🍊", "みかん"), ("🍌", "バナナ"),
    ("🍓", "いちご"), ("🍑", "もも"), ("🍍", "パイナップル"), ("🥝", "キウイ"),
    ("🐶", "いぬ"), ("🐱", "ねこ"), ("🐰", "うさぎ"), ("🐻", "くま"),
    ("🐧", "ペンギン"), ("🐸", "かえる"), ("🦊", "きつね"), ("🐢", "かめ"),
    ("⭐", "ほし"), ("🌙", "つき"), ("☀️", "たいよう"), ("☁️", "くも"),
    ("⚽", "サッカーボール"), ("🚗", "くるま"), ("✈️", "ひこうき"), ("🚀", "ロケット"),
    ("🍰", "ケーキ"), ("🍜", "ラーメン"), ("🍣", "すし"), ("🍕", "ピザ"),
]


def pick_emoji_set(count: int = 8) -> tuple[list[tuple[str, str]], int]:
    """(選択肢, 正解のindex) を返す。"""
    chosen = random.sample(EMOJI_POOL, count)
    return chosen, random.randrange(count)


def render_emoji_prompt(
    choices: list[tuple[str, str]], answer_index: int, *, seconds: int = 60
) -> bytes:
    """「◯◯ を押してください」を画像で描く。

    本文に書くとスクリプトに正解が読まれるので、指示は必ず画像側に置く。
    選択肢の絵文字も並べて、押すべきものを目で確かめられるようにする。
    """
    bg, fg, acc, sub = (26, 26, 30), (235, 235, 238), (245, 102, 13), (132, 132, 142)
    img = Image.new("RGB", (700, 250), bg)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 699, 5], fill=acc)

    jp = _font(_JP_CANDIDATES, 30)
    jpb = _font(_JP_CANDIDATES, 40)
    small = _font(_JP_CANDIDATES, 19)
    em = _font(_EMOJI_CANDIDATES, 44)

    name = choices[answer_index][1]
    d.text((36, 30), "下のボタンから", font=jp, fill=fg)
    d.text((36, 72), f"「{name}」", font=jpb, fill=acc)
    x = 36 + int(d.textlength(f"「{name}」", font=jpb)) + 14
    d.text((x, 80), "を押してください", font=jp, fill=fg)

    row = "  ".join(e for e, _n in choices)
    try:
        d.text((36, 148), row, font=em, fill=fg, embedded_color=True)
    except TypeError:
        d.text((36, 148), row, font=em, fill=fg)

    d.text((36, 214), f"問題は毎回変わります / {seconds}秒で失効",
           font=small, fill=sub)

    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
