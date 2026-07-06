"""コマンドライン入口。

例:
  # 動作確認（キー不要・擬似翻訳でレイアウトを確認）
  python -m paper_translator.cli sample/attention_is_allyouneed.pdf --mock

  # 本番（.env に ANTHROPIC_API_KEY が必要）
  python -m paper_translator.cli path/to/paper.pdf -o out.pdf
"""
from __future__ import annotations
import argparse
import sys

from .pipeline import run


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="論文PDFを段落単位の対訳PDFに変換する")
    ap.add_argument("pdf", help="入力PDF")
    ap.add_argument("-o", "--out", help="出力PDFパス")
    ap.add_argument("--work", help="中間生成物ディレクトリ")
    ap.add_argument("--mock", action="store_true",
                    help="Claude を呼ばず擬似翻訳（レイアウト検証用）")
    ap.add_argument("--columns", type=int, choices=[1, 2],
                    help="出力の段組み数（既定は原文の多数決）")
    ap.add_argument("--backend", choices=["pymupdf", "mineru"], default="pymupdf",
                    help="抽出エンジン。mineru=高精度(数式LaTeX/表HTML、要モデルDL)")
    args = ap.parse_args(argv)
    try:
        run(args.pdf, work=args.work, out=args.out, mock=args.mock,
            columns=args.columns, backend=args.backend)
    except Exception as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
