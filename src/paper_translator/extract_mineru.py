"""MinerU バックエンド（高精度）: 数式=LaTeX / 表=HTML / 図=切り出し。

MinerU(pipeline) で PDF を解析し content_list.json を IR に変換する。PyMuPDF 経路との違い:
  - 数式: 2次元構造を保った **LaTeX**（表示・インライン両方）→ KaTeX で綺麗に描画
  - 表  : レイアウトモデルで検出し **HTML(rowspan/colspan保持)** で構造ごと保持
  - 図  : bbox から元PDFを高解像度で切り出し（位置・相対幅も保持）

座標系: content_list.json の bbox は 0-1000 正規化 → ×W/1000・×H/1000 で pt に戻す
(検証済み: MinerU の pt bbox は PyMuPDF page.rect と一致)。

依存: `pip install "mineru[core]"`、初回はモデル約2.5GBを自動DL。arm64/MPSで動作、node不要。
"""
from __future__ import annotations
import dataclasses
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import fitz

from .extract import Block, is_author_block  # 同じ中間表現(IR)を共有

INLINE_MATH = re.compile(r"\$([^$]+?)\$")
# 翻訳対象にするテキスト種別 / 破棄する種別
TEXT_TYPES = {"text", "list", "aside_text", "page_footnote"}
DROP_TYPES = {"page_number", "footer", "header"}


def _mineru_bin() -> str:
    cand = Path(sys.executable).parent / "mineru"
    return str(cand) if cand.exists() else "mineru"


def run_mineru(pdf: str, out_dir: str, *, force: bool = False,
               backend: str = "pipeline") -> Path:
    """MinerU を実行し、<stem>/auto ディレクトリを返す。既存出力があれば再利用。"""
    pdf = str(pdf)
    stem = Path(pdf).stem
    out = Path(out_dir)
    auto = out / stem / "auto"
    cl = auto / f"{stem}_content_list.json"
    if cl.exists() and not force:
        return auto
    out.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, MINERU_MODEL_SOURCE=os.environ.get("MINERU_MODEL_SOURCE", "huggingface"))
    cmd = [_mineru_bin(), "-p", pdf, "-o", str(out), "-b", backend, "-m", "auto"]
    print(f"    MinerU 実行中(初回はモデルDLで数分)… {' '.join(cmd)}")
    res = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if not cl.exists():
        raise RuntimeError(f"MinerU 失敗:\n{res.stdout[-2000:]}\n{res.stderr[-2000:]}")
    return auto


def _to_pt(bbox, W, H):
    x0, y0, x1, y1 = bbox
    return [x0 * W / 1000, y0 * H / 1000, x1 * W / 1000, y1 * H / 1000]


def _mask_inline_latex(text: str) -> tuple[str, dict]:
    """インライン数式 $...$ を ⟦M#⟧ に退避（復元値は LaTeX）。
    MinerU が残す <sup>/<sub> 脚注マーカーは上下付き数式に変換する。"""
    text = re.sub(r"<sup>(.*?)</sup>", r"$^{\1}$", text)
    text = re.sub(r"<sub>(.*?)</sub>", r"$_{\1}$", text)
    ph: dict[str, str] = {}
    n = [0]

    def repl(m):
        n[0] += 1
        key = f"⟦M{n[0]}⟧"
        ph[key] = m.group(1).strip()
        return key

    return INLINE_MATH.sub(repl, text).strip(), ph


def _clean_latex(text: str) -> str:
    """MinerU の $$...$$ / $...$ 囲みを外して素の LaTeX を返す。"""
    t = text.strip()
    if t.startswith("$$") and t.endswith("$$"):
        t = t[2:-2]
    elif t.startswith("$") and t.endswith("$"):
        t = t[1:-1]
    return t.strip()


def extract(pdf_path: str, out_dir: str, crop_dpi: int = 300,
            mineru_dir: str | None = None) -> dict:
    pdf_path = str(pdf_path)
    out = Path(out_dir)
    crops = out / "crops"
    crops.mkdir(parents=True, exist_ok=True)

    auto = run_mineru(pdf_path, mineru_dir or str(out / "mineru"))
    stem = Path(pdf_path).stem
    content = json.loads((auto / f"{stem}_content_list.json").read_text())

    doc = fitz.open(pdf_path)
    page_dims = {i: (doc[i].rect.width, doc[i].rect.height) for i in range(doc.page_count)}
    page_meta = [{"page": i, "w": w, "h": h, "columns": 1} for i, (w, h) in page_dims.items()]

    # ページ毎の本文左右端（図の相対幅・配置の算出用）
    col: dict[int, list[float]] = {}
    for it in content:
        if it.get("type") in TEXT_TYPES and it.get("bbox"):
            p = it["page_idx"]
            W, H = page_dims[p]
            x0, _, x1, _ = _to_pt(it["bbox"], W, H)
            lo, hi = col.get(p, (1e9, -1e9))
            col[p] = (min(lo, x0), max(hi, x1))

    def col_bounds(p):
        W, H = page_dims[p]
        return col.get(p, (W * 0.12, W * 0.88))

    def crop(p, bbox_pt, bid, pad=2.0):
        W, H = page_dims[p]
        clip = fitz.Rect(bbox_pt[0] - pad, bbox_pt[1] - pad,
                         bbox_pt[2] + pad, bbox_pt[3] + pad) & doc[p].rect
        if clip.is_empty or clip.width < 3 or clip.height < 3:
            return None, 0, 0
        pix = doc[p].get_pixmap(clip=clip, dpi=crop_dpi)
        fn = f"crops/{bid}.png"
        pix.save(str(out / fn))
        return fn, pix.width, pix.height

    def size_align(p, bbox_pt):
        cx0, cx1 = col_bounds(p)
        cw = max(1.0, cx1 - cx0)
        w = bbox_pt[2] - bbox_pt[0]
        rel = max(0.1, min(1.0, w / cw))
        center = (bbox_pt[0] + bbox_pt[2]) / 2
        r = (center - cx0) / cw
        align = "left" if r < 0.4 else "right" if r > 0.6 else "center"
        return rel, align

    blocks: list[Block] = []
    counter = 0

    def caption_block(p, text, bid):
        masked, ph = _mask_inline_latex(text)
        b = Block(bid, p, "caption", [0, 0, 0, 0], text=masked, placeholders=ph,
                  translate=True)
        return b

    for it in content:
        t = it.get("type")
        p = it.get("page_idx", 0)
        counter += 1
        bid = f"m{p:02d}_{counter:03d}"
        if t in DROP_TYPES:
            continue
        W, H = page_dims[p]
        bbox_pt = _to_pt(it["bbox"], W, H) if it.get("bbox") else [0, 0, 0, 0]

        if t in TEXT_TYPES:
            txt = it.get("text", "").strip()
            if not txt:
                continue
            masked, ph = _mask_inline_latex(txt)
            btype = "heading" if it.get("text_level") else "body"
            blocks.append(Block(bid, p, btype, bbox_pt, text=masked,
                                placeholders=ph,
                                translate=not is_author_block(txt, p)))

        elif t == "equation":
            latex = _clean_latex(it.get("text", ""))
            b = Block(bid, p, "display_eq", bbox_pt, translate=False)
            b.latex = latex
            b.rel_width, b.align = 1.0, "center"
            if not latex:  # LaTeX が無い時だけ画像フォールバック
                cx0, cx1 = col_bounds(p)
                fn, iw, ih = crop(p, [cx0, bbox_pt[1], cx1, bbox_pt[3]], bid)
                b.image, b.img_w, b.img_h = fn, iw, ih
            blocks.append(b)

        elif t == "table":
            cap = " ".join(it.get("table_caption") or []).strip()
            if cap:
                blocks.append(caption_block(p, cap, bid + "c"))   # 表キャプションは上に
            b = Block(bid, p, "table", bbox_pt, translate=False)
            b.html = it.get("table_body", "")
            b.rel_width, b.align = size_align(p, bbox_pt)
            fn, iw, ih = crop(p, bbox_pt, bid)     # 画像フォールバックも保持
            b.image, b.img_w, b.img_h = fn, iw, ih
            blocks.append(b)

        elif t in ("image", "chart"):
            b = Block(bid, p, "figure", bbox_pt, translate=False)
            b.rel_width, b.align = size_align(p, bbox_pt)
            fn, iw, ih = crop(p, bbox_pt, bid)
            b.image, b.img_w, b.img_h = fn, iw, ih
            blocks.append(b)
            cap = " ".join(it.get("image_caption") or it.get("chart_caption") or []).strip()
            if cap:
                blocks.append(caption_block(p, cap, bid + "c"))   # 図キャプションは下に

    doc.close()
    ir = {"source": pdf_path, "backend": "mineru", "pages": page_meta,
          "blocks": [dataclasses.asdict(b) for b in blocks]}
    (out / "ir.json").write_text(json.dumps(ir, ensure_ascii=False, indent=1))
    return ir


if __name__ == "__main__":
    src = sys.argv[1] if len(sys.argv) > 1 else \
        "/Users/aokitenju/paper_translater/sample/attention_is_allyouneed.pdf"
    outd = sys.argv[2] if len(sys.argv) > 2 else "/Users/aokitenju/paper_translater/work/sample_mineru"
    ir = extract(src, outd)
    from collections import Counter
    c = Counter(b["type"] for b in ir["blocks"])
    print("types:", dict(c))
    for b in ir["blocks"]:
        if b["type"] == "display_eq" and b["latex"]:
            print("eq latex:", b["latex"][:80]); break
    for b in ir["blocks"]:
        if b["type"] == "table" and b["html"]:
            print("table html:", b["html"][:90]); break
