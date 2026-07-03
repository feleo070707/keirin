#!/usr/bin/env node
/**
 * 記事Markdownを、noteっぽい見た目のHTML/PNGにレンダリングして確認する。
 * note認証が無くてもパイプライン（Playwright+Chromium）の動作確認ができる。
 *
 * 使い方: node preview.js articles/2026-07-03.md
 * 出力:   out/preview.html と out/preview.png
 */
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright");

function mdToHtml(md) {
  const lines = md.replace(/\r\n/g, "\n").split("\n");
  const html = [];
  let inList = false;
  const inline = (t) =>
    t
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
      .replace(/`(.+?)`/g, "<code>$1</code>");
  for (const raw of lines) {
    const line = raw.trimEnd();
    if (/^### /.test(line)) { if (inList){html.push("</ul>");inList=false;} html.push(`<h3>${inline(line.slice(4))}</h3>`); }
    else if (/^## /.test(line)) { if (inList){html.push("</ul>");inList=false;} html.push(`<h2>${inline(line.slice(3))}</h2>`); }
    else if (/^# /.test(line)) { if (inList){html.push("</ul>");inList=false;} html.push(`<h1>${inline(line.slice(2))}</h1>`); }
    else if (/^- /.test(line)) { if(!inList){html.push("<ul>");inList=true;} html.push(`<li>${inline(line.slice(2))}</li>`); }
    else if (/^> /.test(line)) { if (inList){html.push("</ul>");inList=false;} html.push(`<blockquote>${inline(line.slice(2))}</blockquote>`); }
    else if (line === "") { if (inList){html.push("</ul>");inList=false;} }
    else { if (inList){html.push("</ul>");inList=false;} html.push(`<p>${inline(line)}</p>`); }
  }
  if (inList) html.push("</ul>");
  return html.join("\n");
}

async function main() {
  const file = process.argv[2];
  if (!file) { console.error("使い方: node preview.js <記事.md>"); process.exit(1); }
  const raw = fs.readFileSync(path.resolve(file), "utf8");
  const m = raw.match(/^---\n([\s\S]*?)\n---\n?([\s\S]*)$/);
  const front = m ? m[1] : "";
  const body = m ? m[2] : raw;
  const titleMatch = front.match(/title:\s*(.+)/);
  const title = titleMatch ? titleMatch[1].trim().replace(/^["']|["']$/g, "") : "無題";

  const doc = `<!doctype html><html lang="ja"><head><meta charset="utf-8">
  <style>
    body{font-family:-apple-system,"Hiragino Kaku Gothic ProN",Meiryo,sans-serif;
      max-width:680px;margin:0 auto;padding:48px 24px;color:#1a1a1a;line-height:1.9;background:#fff}
    h1.title{font-size:30px;font-weight:700;line-height:1.5;margin:0 0 32px;border:none}
    h1{font-size:24px;margin:40px 0 16px}
    h2{font-size:21px;margin:36px 0 14px;border-bottom:1px solid #eee;padding-bottom:6px}
    h3{font-size:18px;margin:28px 0 12px}
    p{margin:0 0 20px;font-size:16px}
    ul{margin:0 0 20px;padding-left:1.4em}
    li{margin:6px 0}
    blockquote{border-left:3px solid #ddd;margin:0 0 20px;padding:4px 16px;color:#555}
    code{background:#f4f4f4;padding:2px 6px;border-radius:4px;font-size:14px}
  </style></head><body>
  <h1 class="title">${title}</h1>
  ${mdToHtml(body)}
  </body></html>`;

  fs.mkdirSync(path.join(__dirname, "out"), { recursive: true });
  const htmlPath = path.join(__dirname, "out", "preview.html");
  const pngPath = path.join(__dirname, "out", "preview.png");
  fs.writeFileSync(htmlPath, doc);

  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage({ viewport: { width: 760, height: 1200 } });
  await page.setContent(doc, { waitUntil: "networkidle" });
  await page.screenshot({ path: pngPath, fullPage: true });
  await browser.close();

  console.log(`✓ プレビュー生成: ${htmlPath}`);
  console.log(`✓ スクリーンショット: ${pngPath}`);
}

main().catch((e) => { console.error("エラー:", e.message); process.exit(1); });
