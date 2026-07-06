"""翻訳ステージ (Claude API)。

- 本文/見出し/キャプションのみを EN→JA 翻訳する。
- 数式プレースホルダー ⟦M#⟧ は絶対に変更させない（プロンプト指示＋事後監査）。
- ブロックIDをキーにした構造化JSONで返させ、原文↔和訳の対応を機械的に確定する。
- 用語集をシステムプロンプト(prompt cache)に入れて論文全体で用語を一貫させる。
- APIキーは .env の ANTHROPIC_API_KEY から読む（CLAUDE.md 準拠。ハードコード禁止）。
- --mock でキー無しでもパイプライン全体を検証できる。
"""
from __future__ import annotations
import json
import os
import re
from pathlib import Path

PLACEHOLDER_RE = re.compile(r"⟦M\d+⟧")
DEFAULT_MODEL = os.environ.get("TRANSLATE_MODEL", "claude-sonnet-5")

SYSTEM = """あなたは学術論文の英日翻訳の専門家です。機械学習・自然言語処理分野の\
用語に精通しています。以下の規則を厳守してください。

規則:
1. 与えられた英語テキストを、自然で正確な日本語の書き言葉（である調）に翻訳する。
2. ⟦M1⟧ ⟦M2⟧ のような記号は数式のプレースホルダーである。翻訳・改変・削除・並べ替えを
   一切せず、原文と同じ位置関係でそのまま残すこと。前後に不要な空白を足さない。
3. 数式・変数・モデル名・固有名詞・引用番号[3]・URL・メールアドレスは訳さず原形を保つ。
4. 用語は下記の用語集に従い、論文全体で一貫させる。
5. 意訳しすぎず、原文の一文を一文で対応させる。説明や注釈を加えない。

出力は必ず指定のJSON構造(translationsツール)で返す。"""

TOOL = {
    "name": "emit_translations",
    "description": "各ブロックの日本語訳を返す",
    "input_schema": {
        "type": "object",
        "properties": {
            "translations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "ja": {"type": "string"},
                    },
                    "required": ["id", "ja"],
                },
            }
        },
        "required": ["translations"],
    },
}


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    except Exception:
        pass


def _check_placeholders(src: str, out: str) -> bool:
    """原文のプレースホルダーが訳文に過不足なく残っているか。"""
    return sorted(PLACEHOLDER_RE.findall(src)) == sorted(PLACEHOLDER_RE.findall(out))


def _mock_ja(block: dict) -> str:
    """キー無し検証用の擬似和訳。プレースホルダーは温存し、和文で組版を検証する。"""
    ph = " ".join(PLACEHOLDER_RE.findall(block["text"]))
    kind = {"body": "本文", "heading": "見出し", "caption": "図表見出し"}.get(block["type"], "")
    tail = f"（数式 {ph} を含む）" if ph else ""
    return (f"〔機械翻訳プレースホルダ・{kind}〕この段落の和訳がここに入り、原文の直下に"
            f"配置される。日本語の行分割・禁則処理・二段組みでの折り返しを検証するための"
            f"十分な長さの文である{tail}。{ph}")


def _batches(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def translate_ir(ir: dict, *, mock: bool = False, glossary: dict | None = None,
                 model: str = DEFAULT_MODEL, batch_size: int = 20) -> dict:
    glossary = glossary or {}
    targets = [b for b in ir["blocks"] if b.get("translate")]
    id2ja: dict[str, str] = {}

    if mock:
        for b in targets:
            id2ja[b["id"]] = _mock_ja(b)
    else:
        _load_env()
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise RuntimeError(
                "ANTHROPIC_API_KEY が未設定です。`cp .env.example .env` で .env を作り、"
                "API キーを記入してください（https://console.anthropic.com で発行）。")
        import anthropic
        import time
        client = anthropic.Anthropic()  # ANTHROPIC_API_KEY を環境から読む
        gloss_txt = "\n".join(f"- {en} → {ja}" for en, ja in glossary.items()) or "(なし)"
        sys_blocks = [{
            "type": "text",
            "text": SYSTEM + "\n\n# 用語集\n" + gloss_txt,
            "cache_control": {"type": "ephemeral"},  # 用語集をキャッシュして全バッチで再利用
        }]

        def _call(payload: list) -> dict:
            """1バッチ翻訳。レート制限・一時エラーは指数バックオフで最大3回再試行。"""
            last = None
            for attempt in range(3):
                try:
                    msg = client.messages.create(
                        model=model, max_tokens=8000, system=sys_blocks, tools=[TOOL],
                        tool_choice={"type": "tool", "name": "emit_translations"},
                        messages=[{"role": "user", "content":
                                   "次のブロックを翻訳せよ:\n" + json.dumps(payload, ensure_ascii=False)}],
                    )
                    out = {}
                    for blk in msg.content:
                        if blk.type == "tool_use":
                            for t in blk.input.get("translations", []):
                                tid = t.get("id")
                                if tid:  # ja が基本。稀に text で返す事があるので両対応
                                    out[tid] = t.get("ja") or t.get("text") or ""
                    return out
                except Exception as e:
                    last = e
                    time.sleep(2 * (attempt + 1))
            raise RuntimeError(f"翻訳API呼び出しに失敗: {last}")

        batches = list(_batches(targets, batch_size))
        for i, batch in enumerate(batches, 1):
            print(f"      翻訳バッチ {i}/{len(batches)} ({len(batch)}件)…")
            id2ja.update(_call([{"id": b["id"], "en": b["text"]} for b in batch]))

        # プレースホルダー整合監査 → 不一致ブロックは個別に1回だけ再翻訳
        for b in targets:
            ja = id2ja.get(b["id"], "")
            if ja and not _check_placeholders(b["text"], ja):
                fixed = _call([{"id": b["id"], "en": b["text"]}])
                if _check_placeholders(b["text"], fixed.get(b["id"], "")):
                    id2ja[b["id"]] = fixed[b["id"]]
                else:
                    b["placeholder_ok"] = False

    for b in ir["blocks"]:
        if b["id"] in id2ja:
            b["ja"] = id2ja[b["id"]]
    ir["_translated"] = {"count": len(id2ja), "mock": mock, "model": None if mock else model}
    return ir


if __name__ == "__main__":
    import sys
    work = sys.argv[1] if len(sys.argv) > 1 else "/Users/aokitenju/paper_translater/work/sample"
    mock = "--real" not in sys.argv
    ir = json.loads((Path(work) / "ir.json").read_text())
    ir = translate_ir(ir, mock=mock)
    (Path(work) / "ir_translated.json").write_text(json.dumps(ir, ensure_ascii=False, indent=1))
    print(f"translated {ir['_translated']['count']} blocks (mock={mock})")
    for b in ir["blocks"]:
        if b.get("ja"):
            print(f"\n[{b['id']}/{b['type']}] EN: {re.sub(chr(0x27E6)+'/?MF'+chr(0x27E7),'',b['text'])[:80]}")
            print(f"           JA: {b['ja'][:80]}")
            break
