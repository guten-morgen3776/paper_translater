// HTML → PDF 描画ステージ (Chromium/puppeteer)。
// Chromium ネイティブ印刷は column-count / @page / break-inside / column-span:all を
// サポートするため、二段組みバイリニアルPDFをそのまま出力できる。
// 使い方: node render.js <input.html> <output.pdf>
const puppeteer = require('puppeteer');
const path = require('path');

(async () => {
  let [, , inPath, outPath] = process.argv;
  if (!inPath || !outPath) { console.error('usage: node render.js <in.html> <out.pdf>'); process.exit(2); }
  inPath = path.resolve(inPath);
  outPath = path.resolve(outPath);

  const browser = await puppeteer.launch({
    headless: 'new',
    args: ['--no-sandbox', '--allow-file-access-from-files', '--font-render-hinting=none'],
  });
  try {
    const page = await browser.newPage();
    const url = 'file://' + inPath;
    await page.goto(url, { waitUntil: 'networkidle0', timeout: 60000 });
    // KaTeX(数式)の描画完了を待つ（無い場合もフラグは立つ）
    await page.waitForFunction('window.__mathDone === true', { timeout: 30000 }).catch(() => {});
    // 埋め込みフォント(和文・KaTeX)のロード完了を待つ
    await page.evaluate(async () => { await document.fonts.ready; });
    await page.pdf({
      path: outPath,
      preferCSSPageSize: true,   // @page の size/margin を尊重
      printBackground: true,
      timeout: 120000,
    });
    console.log('OK ' + outPath);
  } finally {
    await browser.close();
  }
})().catch(e => { console.error('RENDER_ERROR', e && e.message); process.exit(1); });
