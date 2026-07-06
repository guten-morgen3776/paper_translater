"""抽出・分類ステージ (PyMuPDF バックエンド)。

PDF を「読み順に並んだ意味ブロック」の中間表現(IR)に変換する。
  - 本文 / 見出し / キャプション   → 翻訳対象テキスト
  - 表示数式 / 図 / 表           → 元ページから画像として切り出し「そのまま保持」
インライン数式・引用[n]・コードはプレースホルダーに退避して翻訳段階の破壊を防ぐ。

設計メモ:
  - 段組みはページ単位で動的に検出する（サンプルは1段組みだが2段組み論文にも対応）。
  - スパン境界での空白欠落、ヘッダ/フッタ・ページ番号、回転テキスト(arXivスタンプ)を処理。
  - 図・数式は個別抽出ではなく「領域スナップショット」でラスタ/ベクター両対応。
"""
from __future__ import annotations
import dataclasses
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import fitz  # PyMuPDF

# Computer Modern 等の数式フォント名に含まれる手掛かり
MATH_FONT_HINTS = ("CM", "MSAM", "MSBM", "Symbol", "Euclid", "STIX", "rsfs", "EUSM",
                   "MathJax", "cmmi", "cmsy", "cmex", "cmr")
CAPTION_RE = re.compile(r"^\s*(figure|table|fig\.|tbl\.)\s*\d", re.I)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def is_author_block(text: str, page: int) -> bool:
    """表紙(先頭ページ)にありメールアドレスを含むブロックは著者・所属・連絡先とみなし、
    翻訳対象外にする（原文のみ表示）。"""
    if page > 0:
        return False
    clean = re.sub(r"⟦/?MF⟧|⟦M\d+⟧", "", text)
    return bool(EMAIL_RE.search(clean))

BlockType = Literal["body", "heading", "caption", "display_eq", "figure", "table"]
KEEP_TYPES = {"display_eq", "figure", "table"}   # 画像として保持するもの


@dataclass
class Block:
    id: str
    page: int
    type: BlockType
    bbox: list[float]
    column: int = 0
    text: str = ""              # マスク済みテキスト(翻訳へ渡す)。keep 型では空
    placeholders: dict = field(default_factory=dict)  # ⟦M1⟧ -> 元の文字列
    image: str | None = None    # keep 型: 切り出し画像の相対パス
    translate: bool = False
    # keep 型(図/表/数式)の元レイアウト再現用: 列幅に対する相対幅と水平配置
    rel_width: float = 1.0      # 列内容幅に対する画像の幅(0..1)。数式は列全幅=1.0
    align: str = "center"       # left | center | right（元の水平位置に対応）
    img_w: int = 0              # 切り出し画像のピクセル幅(参考)
    img_h: int = 0
    # MinerU バックエンド用: 数式LaTeX / 表HTML / キャプション本文
    latex: str = ""             # display_eq: KaTeXで描画するLaTeX
    html: str = ""              # table: セル構造HTML(rowspan/colspan保持)
    caption: str = ""           # 図表のキャプション本文(翻訳対象)


def _is_math_font(font: str) -> bool:
    return any(h in font for h in MATH_FONT_HINTS)


def _spans_to_text(block: dict) -> tuple[str, float]:
    """スパンを連結してテキスト化。スパン境界の空白欠落を x ギャップで補う。
    戻り値: (テキスト, 数式フォント文字の割合)。"""
    out: list[str] = []
    math_chars = 0
    total = 0
    prev_x1 = None
    prev_size = 10.0
    for line in block.get("lines", []):
        for span in line["spans"]:
            t = span["text"]
            if not t:
                continue
            x0, _, x1, _ = span["bbox"]
            # 直前スパンとの水平ギャップが大きければ空白を補完 ("3.1Encoder"→"3.1 Encoder")
            if (prev_x1 is not None and out and not out[-1].endswith(" ")
                    and not t.startswith(" ") and (x0 - prev_x1) > 0.2 * prev_size):
                out.append(" ")
            marked = f"⟦MF⟧{t}⟦/MF⟧" if _is_math_font(span["font"]) else t
            out.append(marked)
            if _is_math_font(span["font"]):
                math_chars += len(t.strip())
            total += len(t.strip())
            prev_x1 = x1
            prev_size = span["size"]
        out.append(" ")
    text = "".join(out)
    text = re.sub(r"\s+", " ", text).strip()
    return text, (math_chars / max(1, total))


def _dominant_font(block: dict) -> tuple[str, float]:
    from collections import Counter
    c: Counter = Counter()
    for line in block.get("lines", []):
        for span in line["spans"]:
            c[(span["font"], round(span["size"], 1))] += len(span["text"])
    return c.most_common(1)[0][0] if c else ("", 10.0)


def _is_rotated(block: dict) -> bool:
    """回転テキスト(arXivスタンプ等)を検出。dir が (1,0) 以外なら回転。"""
    for line in block.get("lines", []):
        d = line.get("dir", (1, 0))
        if abs(d[0]) < 0.99:   # 水平でない
            return True
    return False


def _detect_columns(text_blocks: list[dict], page_w: float) -> tuple[int, float]:
    """列数と(2列なら)ガター中心 x を返す。左端 x0 の分布を左右半分で見る。"""
    mid = page_w / 2
    xs = [b["bbox"][0] for b in text_blocks if (b["bbox"][2] - b["bbox"][0]) > 40]
    if len(xs) < 4:
        return 1, mid
    left_starts = [x for x in xs if x < mid]
    right_starts = [x for x in xs if x >= mid]
    # 右半分から始まる本文ブロックが十分あれば2段組みと判断
    if len(right_starts) >= 3 and len(left_starts) >= 3:
        gutter = (max(left_starts) + min(right_starts)) / 2
        return 2, gutter
    return 1, mid


def _classify(block: dict) -> tuple[BlockType, str, float] | None:
    text, math_frac = _spans_to_text(block)
    if not text:
        return None
    clean = re.sub(r"⟦/?MF⟧", "", text)  # マーカー除去した素のテキスト
    if CAPTION_RE.match(clean):
        return "caption", text, math_frac
    if math_frac > 0.5:
        return "display_eq", text, math_frac
    font, size = _dominant_font(block)
    is_bold = any(k in font for k in ("Medi", "Bold", "-B", "bold"))
    nlines = len(block.get("lines", []))
    if is_bold and nlines <= 2 and len(clean) < 90:
        return "heading", text, math_frac
    return "body", text, math_frac


def _reading_order(blocks: list[Block], page_w: float, gutter: float, ncol: int) -> list[Block]:
    """帯(バンド)方式の読み順。全幅要素を区切りに左列→右列で並べる。"""
    if ncol == 1:
        return sorted(blocks, key=lambda b: (round(b.bbox[1] / 3), b.bbox[0]))

    def side(b: Block) -> str:
        x0, _, x1, _ = b.bbox
        if x1 <= gutter + 10:
            return "L"
        if x0 >= gutter - 10:
            return "R"
        return "F"  # 全幅(段またぎ)

    ordered: list[Block] = []
    band: list[Block] = []

    def flush():
        L = sorted([b for b in band if side(b) == "L"], key=lambda b: b.bbox[1])
        R = sorted([b for b in band if side(b) == "R"], key=lambda b: b.bbox[1])
        for b in L:
            b.column = 0
        for b in R:
            b.column = 1
        return L + R

    for b in sorted(blocks, key=lambda b: b.bbox[1]):
        if side(b) == "F":
            ordered += flush()
            band = []
            ordered.append(b)
        else:
            band.append(b)
    ordered += flush()
    return ordered


def _merge_and_clean(blocks: list[Block], tol: float = 8.0) -> list[Block]:
    """PyMuPDF は1つの数式を複数ブロックに割ることがある(分子/分母など)。
    縦に重なる/近接する display_eq を1つに統合し、数式帯に重なる短い数式片テキスト
    (")V (1)" 等)を除去する。全幅クロップでの数式の二重表示を防ぐ。"""
    eqs = sorted([b for b in blocks if b.type == "display_eq"], key=lambda b: b.bbox[1])
    others = [b for b in blocks if b.type != "display_eq"]
    merged: list[Block] = []
    for b in eqs:
        if merged:
            m = merged[-1]
            gap = b.bbox[1] - m.bbox[3]                                   # 縦の隙間(負=重なり)
            same_col = not (b.bbox[2] < m.bbox[0] or b.bbox[0] > m.bbox[2])
            if same_col and gap < tol:
                m.bbox = [min(m.bbox[0], b.bbox[0]), min(m.bbox[1], b.bbox[1]),
                          max(m.bbox[2], b.bbox[2]), max(m.bbox[3], b.bbox[3])]
                continue
        merged.append(b)

    def in_eq_band(b: Block) -> bool:
        clean = re.sub(r"⟦/?MF⟧|⟦M\d+⟧", "", b.text)
        if len(clean.strip()) > 20:      # 本文は消さない。短い数式片だけ吸収
            return False
        cy = (b.bbox[1] + b.bbox[3]) / 2
        return any(m.bbox[1] - 6 <= cy <= m.bbox[3] + 6 for m in merged)

    cleaned = [b for b in others if not (b.type == "body" and in_eq_band(b))]
    return cleaned + merged


def _mask_inline_math(text: str) -> tuple[str, dict]:
    """⟦MF⟧...⟦/MF⟧ で囲まれたインライン数式を ⟦M{n}⟧ プレースホルダーに退避。"""
    ph: dict[str, str] = {}
    counter = [0]

    def repl(m: re.Match) -> str:
        counter[0] += 1
        key = f"⟦M{counter[0]}⟧"
        ph[key] = m.group(1)
        return key

    masked = re.sub(r"⟦MF⟧(.*?)⟦/MF⟧", repl, text)
    # 隣接する数式プレースホルダーを結合(d,k を1つの式として扱う)
    masked = re.sub(r"\s+", " ", masked).strip()
    return masked, ph


def extract(pdf_path: str, out_dir: str, crop_dpi: int = 300,
            header_frac: float = 0.06, footer_frac: float = 0.94) -> dict:
    pdf_path = str(pdf_path)
    out = Path(out_dir)
    crops = out / "crops"
    crops.mkdir(parents=True, exist_ok=True)

    doc = fitz.open(pdf_path)
    all_blocks: list[Block] = []
    page_meta = []

    for pno in range(doc.page_count):
        page = doc[pno]
        W, H = page.rect.width, page.rect.height
        raw = page.get_text("dict")["blocks"]
        text_blocks = [b for b in raw if b.get("type") == 0]
        ncol, gutter = _detect_columns(text_blocks, W)
        page_meta.append({"page": pno, "w": W, "h": H, "columns": ncol})

        page_blocks: list[Block] = []
        for bi, b in enumerate(raw):
            bid = f"p{pno:02d}_b{bi:03d}"
            if b.get("type") == 1:  # ラスタ画像
                page_blocks.append(Block(bid, pno, "figure", list(b["bbox"])))
                continue
            # ヘッダ/フッタ・ページ番号を除去
            y0, y1 = b["bbox"][1], b["bbox"][3]
            in_margin = (y1 < H * header_frac) or (y0 > H * footer_frac)
            if _is_rotated(b):
                continue  # 回転テキスト(arXivスタンプ等)は翻訳対象外・保持もしない
            cls = _classify(b)
            if cls is None:
                continue
            btype, text, _ = cls
            clean = re.sub(r"⟦/?MF⟧", "", text)
            if in_margin and (len(clean) < 40 or clean.strip().isdigit()):
                continue  # ランニングヘッド/ページ番号
            blk = Block(bid, pno, btype, list(b["bbox"]))
            page_blocks.append(blk)
            # 分類結果に応じた本文/マスクをこの後付与するため text を一時保持
            blk.text = text

        # ベクター図(get_drawings)が密集していれば1つの figure 領域として追加。
        # ただし数式の罫線や下線もベクターなので、本文/見出しを内包する領域は
        # 「図」ではない（本文を画像化してしまう）ため除外する。
        drawings = page.get_drawings()
        if len(drawings) >= 6:
            xs0 = [d["rect"][0] for d in drawings]
            ys0 = [d["rect"][1] for d in drawings]
            xs1 = [d["rect"][2] for d in drawings]
            ys1 = [d["rect"][3] for d in drawings]
            rect = [min(xs0), min(ys0), max(xs1), max(ys1)]
            w, h = rect[2] - rect[0], rect[3] - rect[1]

            def _center_inside(b: Block) -> bool:
                cx = (b.bbox[0] + b.bbox[2]) / 2
                cy = (b.bbox[1] + b.bbox[3]) / 2
                return rect[0] <= cx <= rect[2] and rect[1] <= cy <= rect[3]

            engulfs_text = any(b.type in ("body", "heading", "caption") and _center_inside(b)
                               for b in page_blocks)
            # 罫線だけの薄い領域や、ページの大半を覆う領域も図とはみなさない
            too_big = (w * h) > 0.55 * (W * H)
            if w > 60 and h > 60 and not engulfs_text and not too_big:
                page_blocks.append(Block(f"p{pno:02d}_vec", pno, "figure", rect))

        page_blocks = _merge_and_clean(page_blocks)   # 分割された数式を統合
        ordered = _reading_order(page_blocks, W, gutter, ncol)

        # 列の内容幅(本文の左右端)。数式の全幅クロップと図の相対幅算出に使う。
        content = [b for b in page_blocks if b.type in ("body", "heading", "caption")]
        if content:
            left_x0 = min(b.bbox[0] for b in content)
            right_x1 = max(b.bbox[2] for b in content)
        else:
            left_x0, right_x1 = W * 0.12, W * 0.88

        def _col_bounds(blk: Block) -> tuple[float, float]:
            if ncol < 2:
                return left_x0, right_x1
            cx = (blk.bbox[0] + blk.bbox[2]) / 2
            same = [b for b in content
                    if ((b.bbox[0] + b.bbox[2]) / 2 < gutter) == (cx < gutter)]
            if not same:      # 段をまたぐ要素は全幅
                return left_x0, right_x1
            return min(b.bbox[0] for b in same), max(b.bbox[2] for b in same)

        for blk in ordered:
            if blk.type in KEEP_TYPES or blk.type == "figure":
                cx0, cx1 = _col_bounds(blk)
                col_w = max(1.0, cx1 - cx0)
                x0, y0, x1, y1 = blk.bbox
                if blk.type == "display_eq":
                    # 数式は端の見切れ防止のため「列の全幅」で画像化(縦は少し余白)
                    clip = fitz.Rect(cx0, y0 - 3, cx1, y1 + 3)
                    blk.rel_width, blk.align = 1.0, "center"
                else:
                    # 図・表は元のサイズ比・水平位置を保持(端欠け防止の小余白つき)
                    pad = 2.0
                    clip = fitz.Rect(x0 - pad, y0 - pad, x1 + pad, y1 + pad)
                    blk.rel_width = max(0.1, min(1.0, (x1 - x0) / col_w))
                    rel = ((x0 + x1) / 2 - cx0) / col_w
                    blk.align = "left" if rel < 0.4 else "right" if rel > 0.6 else "center"
                clip = clip & page.rect      # ページ内にクランプ
                if clip.is_empty or clip.width < 3 or clip.height < 3:
                    continue
                pix = page.get_pixmap(clip=clip, dpi=crop_dpi)
                fn = f"crops/{blk.id}.png"
                pix.save(str(out / fn))
                blk.image = fn
                blk.img_w, blk.img_h = pix.width, pix.height
                blk.translate = False
                blk.text = ""
            else:
                masked, ph = _mask_inline_math(blk.text)
                blk.text = masked
                blk.placeholders = ph
                blk.translate = (blk.type in ("body", "heading", "caption")
                                 and not is_author_block(blk.text, blk.page))
        all_blocks.extend(ordered)

    doc.close()
    ir = {
        "source": pdf_path,
        "pages": page_meta,
        "blocks": [dataclasses.asdict(b) for b in all_blocks],
    }
    (out / "ir.json").write_text(json.dumps(ir, ensure_ascii=False, indent=1))
    return ir


if __name__ == "__main__":
    import sys
    src = sys.argv[1] if len(sys.argv) > 1 else \
        "/Users/aokitenju/paper_translater/sample/attention_is_allyouneed.pdf"
    out = sys.argv[2] if len(sys.argv) > 2 else "/Users/aokitenju/paper_translater/work/sample"
    ir = extract(src, out)
    from collections import Counter
    c = Counter(b["type"] for b in ir["blocks"])
    tr = sum(1 for b in ir["blocks"] if b["translate"])
    print(f"pages={len(ir['pages'])}  blocks={len(ir['blocks'])}  types={dict(c)}")
    print(f"columns per page: {[p['columns'] for p in ir['pages']]}")
    print(f"translatable blocks={tr}")
    print("\nsample body blocks (masked text):")
    n = 0
    for b in ir["blocks"]:
        if b["type"] == "body" and b["placeholders"]:
            print(f"  [{b['id']}] ph={list(b['placeholders'].items())[:3]}")
            print(f"    {b['text'][:150]}")
            n += 1
            if n >= 4:
                break
