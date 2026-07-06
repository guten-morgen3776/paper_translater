# paper_translater — 論文PDF 段落対訳ツール

学術論文のPDFを読み込み、**本文の各段落の直下に日本語訳を差し込んだ「対訳PDF」**を生成する。
数式・図・表は元のまま画像として保持し、2段組みなどのレイアウトは「見た目のスタイル」を再現する。

サンプル `sample/attention_is_allyouneed.pdf`（"Attention Is All You Need"）で
抽出→翻訳→組立→描画の全工程が通ることを確認済み。

---

## アーキテクチャ：リフロー型・バイリニアル再構成（「ピクセルではなくスタイルを保つ」）

要件の本質的な矛盾 —「和訳を原段落の直下に入れる(=テキスト量が倍→再フロー)」と
「元のレイアウトを厳密に保つ」は両立しない —を、
**元座標は捨て／段落対訳と図表数式の内容は保持／2段組みの見た目は組み直す**、で解決する。

```
PDF
 └▶ 抽出・分類（2つのバックエンドを選択可）
 │    ├ pymupdf  extract.py       … 軽量・依存少・高速。数式/図は元ページから画像で切り出し
 │    └ mineru   extract_mineru.py … 高精度。数式=LaTeX / 表=HTML(構造保持) / 図=bbox切り出し
 │    どちらも「本文/見出し/キャプション/数式/図/表」を bbox・相対幅・読み順つきの中間表現(IR)にする
 └▶ (mask)       インライン数式を ⟦M#⟧ に退避（翻訳での破壊を防止。mineruでは復元値がLaTeX）
 └▶ translate.py 本文/見出し/キャプションのみ Claude API で EN→JA（ブロックID付き構造化JSON）
 └▶ (audit)      プレースホルダー整合を検査してから復元（数式の安全保証）
 └▶ assemble.py  「原文(EN)→和訳(JA)」を段落ごとに並べたHTML。数式=KaTeX / 表=HTMLテーブル
 └▶ render.js    Chromium(puppeteer) で 対訳PDF を描画（CJKフォント埋め込み／KaTeX描画待ち）
```

**図表・数式の再構成**: 各 keep 要素は元の **bbox・列幅に対する相対幅・水平配置** を保存し、
再構成でそのサイズ感・配置を再現する（例: 半幅の図は半幅・中央、数式は列全幅）。
PyMuPDF 経路では**数式クロップを列の全幅で撮り**、端の見切れを防ぐ。

**バックエンドの使い分け**
| | pymupdf（既定） | mineru（高精度） |
|---|---|---|
| 依存 | 軽い | torch＋モデル2.5GB DL |
| 数式 | 画像切り出し（インラインは断片化） | **LaTeX→KaTeX**（インラインも綺麗） |
| 表 | 検出不可（本文に混ざる） | **レイアウトモデルで検出＋HTML構造保持** |
| 速度 | 速い | 約5秒/ページ(MPS) |

**なぜこの全体構成か（調査で7手法を比較した結論）**
- 既存の主要ツール **pdf2zh / BabelDOC** はレイアウト完全保持だが、対訳は「置換」か「ページ単位」で、
  **段落単位の交互差し込みはしない** → 要件④を満たせない。
- 段落対訳が要件なので、**リフロー再構成**が唯一の正解。
- 描画は Chromium ネイティブ印刷（`column-count` / `column-span:all` / `@page` 対応）。**LaTeX エンジン不要**。

---

## セットアップ（macOS / Apple Silicon）

```bash
# Python 依存
python -m venv .venv && ./.venv/bin/pip install -r requirements.txt

# 描画用（重要: arm64 の node が必須。Rosetta の x64 node だと Chromium がハングする）
brew install node            # /opt/homebrew/bin/node (arm64)
npm install                  # puppeteer(arm64 Chrome自動DL) と katex(数式描画) を取得

# 和文フォント（同梱: fonts/NotoSansJP-Regular.otf）

# 高精度バックエンド mineru を使う場合のみ（数式LaTeX・表検出）
./.venv/bin/python -m pip install "mineru[core]"
MINERU_MODEL_SOURCE=huggingface ./.venv/bin/mineru-models-download -s huggingface -m pipeline  # 約2.5GB

# APIキー（機密情報はハードコード禁止・.env は .gitignore 済み）
cp .env.example .env         # ANTHROPIC_API_KEY を記入
```

## 使い方

```bash
# レイアウト確認（キー不要・擬似翻訳）
PYTHONPATH=src ./.venv/bin/python -m paper_translator.cli sample/attention_is_allyouneed.pdf --mock

# 高精度バックエンド（数式LaTeX・表HTML）。初回はモデルDLで数分
PYTHONPATH=src ./.venv/bin/python -m paper_translator.cli sample/attention_is_allyouneed.pdf --mock --backend mineru

# 本番翻訳（.env の ANTHROPIC_API_KEY を使用）
PYTHONPATH=src ./.venv/bin/python -m paper_translator.cli sample/attention_is_allyouneed.pdf --backend mineru -o out.pdf

# 出力の段組みを固定したい場合: --columns 2
```

中間生成物は `work/<name>/`（`ir.json`, `crops/`, `paper.html`, `*_bilingual.pdf`）に残る。

---

## 現状と既知の制約

**動作確認済み（サンプルで全工程）**
- 抽出・分類・読み順・図/数式/表の判定、段落対訳HTML、Chromium描画、和文組版。
- **図表・数式の位置・相対サイズ・配置を保持して再構成**（半幅図は半幅・中央など）。
- **数式の全幅クロップ**（PyMuPDF経路）で端の見切れを解消、分割数式の統合で二重表示も解消。
- **mineru バックエンド**: 数式=LaTeX→KaTeX（インラインも綺麗）、表=レイアウトモデル検出＋HTML構造保持。
- 翻訳は擬似モードで全工程を検証。Claude 実翻訳は `.env` にキーを入れれば有効化。

**既知の制約 / 今後の改善（ロードマップ）**
1. **表セルの文字精度**: mineru の表セルは OCR 経由のため軽微な誤字が出うる（例: `O(1)`→`0(1)`）。
   ボーンデジタルPDFなら「MinerUのセルbbox内をPyMuPDFテキストで埋める」ハイブリッドで改善余地あり。
2. **2段組み論文での検証**: サンプルは実は1段組み。CVPR/ACL等の2段組み論文での検証が必要
   （`column-span:all` の全幅図は Chromium で対応済み。mineruのcolumns検出は現状1固定→要拡張）。
3. **著者ブロック等**: 現状は本文扱い。訳出対象の細かな制御を追加予定。
4. **段組み検出（pymupdf経路）**: 表紙・図ページで誤検出あり（実害は小）。

## セキュリティ（CLAUDE.md 準拠）
- APIキー等の機密情報は `.env`（`.gitignore` 済み）で扱い、コミットしない。
- `.env.example` はダミー値のみ。外部翻訳API以外に情報送信はしない（mineruはローカル実行）。
