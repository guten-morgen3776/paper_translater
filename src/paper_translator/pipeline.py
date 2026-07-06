"""パイプライン統合: PDF → 対訳PDF。

  extract → translate → assemble → render
各ステージの中間生成物は work/<name>/ に残す（再実行・デバッグ用）。
"""
from __future__ import annotations
import json
import os
import platform
import shutil
import subprocess
from pathlib import Path

from . import extract as _extract
from . import translate as _translate
from . import assemble as _assemble
from . import extract_mineru as _extract_mineru

ROOT = Path(__file__).resolve().parents[2]


def _node_bin() -> str:
    """arm64 node を優先（Apple Silicon で Rosetta の x64 node だと Chromium がハングする）。"""
    if platform.machine() == "arm64":
        for cand in ("/opt/homebrew/bin/node", "/usr/local/bin/node"):
            if Path(cand).exists():
                # arch 判定
                try:
                    a = subprocess.check_output([cand, "-p", "process.arch"], text=True).strip()
                    if a == "arm64":
                        return cand
                except Exception:
                    pass
    return shutil.which("node") or "node"


def render(html_path: str, pdf_path: str) -> None:
    node = _node_bin()
    script = str(Path(__file__).parent / "render.js")
    res = subprocess.run([node, script, str(html_path), str(pdf_path)],
                         cwd=str(ROOT), capture_output=True, text=True)
    if res.returncode != 0 or not Path(pdf_path).exists():
        raise RuntimeError(f"render failed (node={node}):\n{res.stdout}\n{res.stderr}")


def run(pdf: str, *, work: str | None = None, out: str | None = None,
        mock: bool = False, columns: int | None = None,
        backend: str = "pymupdf", glossary: dict | None = None) -> str:
    name = Path(pdf).stem
    workdir = Path(work or (ROOT / "work" / name))
    workdir.mkdir(parents=True, exist_ok=True)

    print(f"[1/4] 抽出・分類 (backend={backend}) … {pdf}")
    if backend == "mineru":
        ir = _extract_mineru.extract(pdf, str(workdir))
    else:
        ir = _extract.extract(pdf, str(workdir))

    print(f"[2/4] 翻訳 (mock={mock}) …")
    ir = _translate.translate_ir(ir, mock=mock, glossary=glossary)
    (workdir / "ir_translated.json").write_text(json.dumps(ir, ensure_ascii=False, indent=1))

    print("[3/4] 組立 (HTML) …")
    _assemble.build_html(ir, str(workdir / "paper.html"),
                         columns=columns, title=f"{name} (対訳)")

    print("[4/4] 描画 (Chromium) …")
    out_pdf = out or str(workdir / f"{name}_bilingual.pdf")
    render(str(workdir / "paper.html"), out_pdf)
    print(f"✓ 完成: {out_pdf}")
    return out_pdf
