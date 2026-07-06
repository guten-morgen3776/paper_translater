"""組立ステージ: 翻訳済みIR → バイリニアルHTML。

読み順に各ブロックを並べ、テキストは「原文(EN) → 和訳(JA)」を隣接配置する。
- 図: 元ページからの切り出し画像を、元の相対幅・水平配置で配置。
- 数式: MinerUバックエンドなら LaTeX を KaTeX で描画（インライン数式も）。
       PyMuPDFバックエンドなら画像/簡易spanで表示。
- 表: MinerUの HTML(rowspan/colspan保持) を実テーブルとして描画。
出力HTMLを Chromium(render.js) に渡すと対訳PDFになる。
"""
from __future__ import annotations
import html
import json
import re
from pathlib import Path

PLACEHOLDER_RE = re.compile(r"⟦M\d+⟧")
FONT_PATH = "/Users/aokitenju/paper_translater/fonts/NotoSansJP-Regular.otf"
KATEX_DIR = "/Users/aokitenju/paper_translater/node_modules/katex/dist"


def _restore_math(text: str, placeholders: dict, katex: bool) -> str:
    """⟦M#⟧ を元の数式に戻す。katex=True なら KaTeX で描画する span、
    False なら簡易 span（PyMuPDF由来の断片文字列）。"""
    parts, last = [], 0
    for m in PLACEHOLDER_RE.finditer(text):
        parts.append(html.escape(text[last:m.start()]))
        orig = placeholders.get(m.group(0), m.group(0))
        if katex:
            parts.append(f'<span class="kim">{html.escape(orig)}</span>')
        else:
            parts.append(f'<span class="math">{html.escape(orig)}</span>')
        last = m.end()
    parts.append(html.escape(text[last:]))
    return "".join(parts)


def _dominant_columns(ir: dict) -> int:
    from collections import Counter
    c = Counter(p["columns"] for p in ir["pages"])
    return c.most_common(1)[0][0]


def _keep_style(b: dict, ncol: int) -> tuple[str, str]:
    """図表の相対幅・水平配置から (class, style) を返す。"""
    rel = float(b.get("rel_width", 1.0) or 1.0)
    align = b.get("align", "center")
    span = (ncol >= 2 and rel > 0.85)
    cls = "keep span-all" if span else "keep"
    widthpct = round(min(1.0, max(0.1, rel)) * 100, 1)
    margin = {"left": ".6em auto .6em 0", "right": ".6em 0 .6em auto",
              "center": ".6em auto"}.get(align, ".6em auto")
    return cls, f"width:{widthpct}%; margin:{margin};"


def build_html(ir: dict, out_html: str, *, columns: int | None = None,
               title: str = "翻訳論文") -> str:
    ncol = columns or _dominant_columns(ir)
    katex = ir.get("backend") == "mineru"
    parts: list[str] = []

    for b in ir["blocks"]:
        t = b["type"]

        if t == "display_eq":
            if b.get("latex"):
                parts.append(f'<div class="keq">{html.escape(b["latex"])}</div>')
            elif b.get("image"):
                cls, style = _keep_style(b, ncol)
                parts.append(f'<figure class="{cls}" style="{style}">'
                             f'<img src="{html.escape(b["image"])}" alt="eq"></figure>')
            continue

        if t == "table":
            cls, style = _keep_style(b, ncol)
            if b.get("html"):
                parts.append(f'<figure class="{cls}" style="{style}">'
                             f'<div class="mtable">{b["html"]}</div></figure>')
            elif b.get("image"):
                parts.append(f'<figure class="{cls}" style="{style}">'
                             f'<img src="{html.escape(b["image"])}" alt="table"></figure>')
            continue

        if t == "figure":
            if not b.get("image"):
                continue
            cls, style = _keep_style(b, ncol)
            parts.append(f'<figure class="{cls}" style="{style}">'
                         f'<img src="{html.escape(b["image"])}" alt="figure"></figure>')
            continue

        # テキスト系（本文/見出し/キャプション）
        ph = b.get("placeholders", {})
        en = _restore_math(b["text"], ph, katex)
        ja = _restore_math(b.get("ja", ""), ph, katex) if b.get("ja") else ""
        bad = "" if b.get("placeholder_ok", True) else " data-ph-mismatch=1"
        if t == "heading":
            parts.append(f'<h3 class="en-h">{en}</h3>')
            if ja:
                parts.append(f'<div class="ja-h"{bad}>{ja}</div>')
        elif t == "caption":
            parts.append(f'<p class="en cap">{en}</p>')
            if ja:
                parts.append(f'<p class="ja cap"{bad}>{ja}</p>')
        else:
            parts.append(f'<p class="en">{en}</p>')
            if ja:
                parts.append(f'<p class="ja"{bad}>{ja}</p>')

    col_css = f"column-count:{ncol}; column-gap:1.4em;" if ncol >= 2 else ""
    span_css = "all" if ncol >= 2 else "none"
    doc = f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><title>{html.escape(title)}</title>
<link rel="stylesheet" href="file://{KATEX_DIR}/katex.min.css">
<style>
@font-face{{ font-family:"NotoJP"; src:url("file://{FONT_PATH}"); font-weight:400; }}
@page{{ size: letter; margin: 1.8cm 1.6cm; }}
html{{ font-size: 10pt; }}
body{{ {col_css} font-family: Georgia,"Times New Roman",serif; line-height:1.38; }}
h3.en-h{{ font-size:11pt; margin:.9em 0 .1em; break-after:avoid; column-span:{span_css}; }}
.ja-h{{ font-family:"NotoJP",sans-serif; font-weight:600; color:#1a2a44; margin:0 0 .5em;
        break-after:avoid; column-span:{span_css}; }}
p{{ margin:0 0 .15em; text-align:justify; }}
p.en{{ color:#333; }}
p.ja{{ font-family:"NotoJP",serif; color:#111; margin-bottom:.7em; line-break:strict; text-align:justify; }}
p.cap{{ font-size:9pt; }}
.ja[data-ph-mismatch]{{ background:#fff3f3; outline:1px dotted #d33; }}
.math{{ font-family:"Times New Roman",serif; font-style:italic; white-space:nowrap; }}
.keq{{ text-align:center; margin:.6em 0; overflow-x:auto; break-inside:avoid; }}
figure.keep{{ break-inside:avoid; }}
figure.keep img{{ width:100%; height:auto; display:block; }}
figure.span-all{{ column-span:all; }}
.mtable{{ overflow-x:auto; }}
.mtable table{{ border-collapse:collapse; margin:.2em auto; font-size:8.5pt; width:100%; }}
.mtable td,.mtable th{{ border:1px solid #999; padding:2px 5px; text-align:center; }}
</style></head>
<body>
{chr(10).join(parts)}
<script src="file://{KATEX_DIR}/katex.min.js"></script>
<script src="file://{KATEX_DIR}/contrib/auto-render.min.js"></script>
<script>
(function(){{
  try {{
    document.querySelectorAll('.keq').forEach(function(el){{
      try {{ katex.render(el.textContent, el, {{displayMode:true, throwOnError:false}}); }} catch(e){{}}
    }});
    document.querySelectorAll('.kim').forEach(function(el){{
      try {{ katex.render(el.textContent, el, {{displayMode:false, throwOnError:false}}); }} catch(e){{}}
    }});
    if (window.renderMathInElement) {{
      document.querySelectorAll('.mtable').forEach(function(el){{
        renderMathInElement(el, {{delimiters:[{{left:'$$',right:'$$',display:true}},
          {{left:'$',right:'$',display:false}}], throwOnError:false}});
      }});
    }}
  }} catch(e){{}}
  window.__mathDone = true;
}})();
</script>
</body></html>"""
    Path(out_html).write_text(doc, encoding="utf-8")
    return doc


if __name__ == "__main__":
    import sys
    work = Path(sys.argv[1] if len(sys.argv) > 1 else "/Users/aokitenju/paper_translater/work/sample")
    ir = json.loads((work / "ir_translated.json").read_text())
    build_html(ir, str(work / "paper.html"), title="Attention Is All You Need (対訳)")
    n_fig = sum(1 for b in ir["blocks"] if b.get("image"))
    n_eq = sum(1 for b in ir["blocks"] if b.get("latex"))
    n_tbl = sum(1 for b in ir["blocks"] if b.get("html"))
    print(f"wrote {work/'paper.html'}  backend={ir.get('backend','pymupdf')} "
          f"cols={_dominant_columns(ir)} imgs={n_fig} eq_latex={n_eq} tables_html={n_tbl}")
