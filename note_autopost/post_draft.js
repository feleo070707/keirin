#!/usr/bin/env node
/**
 * 生成済み記事(Markdown)を note に下書き保存する。
 *
 * 使い方:
 *   node post_draft.js articles/2026-07-03.md
 *
 * 記事ファイルの先頭は以下のフロントマター形式:
 *   ---
 *   title: 記事タイトル
 *   ---
 *   本文（Markdown）...
 *
 * 認証セッションが無い場合はエラーになる（README参照）。
 */
const fs = require("fs");
const path = require("path");
const { postDraft } = require("./lib/note_client");

function parseArticle(raw) {
  const m = raw.match(/^---\n([\s\S]*?)\n---\n?([\s\S]*)$/);
  if (!m) {
    // フロントマター無し: 最初の見出し行をタイトルにする
    const lines = raw.split("\n");
    const titleLine = lines.find((l) => l.trim().length) || "無題";
    const title = titleLine.replace(/^#+\s*/, "").trim();
    const body = raw.replace(titleLine, "").trim();
    return { title, body };
  }
  const front = m[1];
  const body = m[2].trim();
  const titleMatch = front.match(/title:\s*(.+)/);
  const title = titleMatch ? titleMatch[1].trim().replace(/^["']|["']$/g, "") : "無題";
  return { title, body };
}

async function main() {
  const file = process.argv[2];
  if (!file) {
    console.error("使い方: node post_draft.js <記事Markdownファイル>");
    process.exit(1);
  }
  const raw = fs.readFileSync(path.resolve(file), "utf8");
  const { title, body } = parseArticle(raw);

  console.log(`記事: ${title}`);
  console.log(`本文: ${body.length}文字`);

  const headless = process.env.NOTE_HEADLESS !== "false";
  const { url } = await postDraft({ title, body, headless });
  console.log(`完了: ${url}`);
}

main().catch((e) => {
  console.error("エラー:", e.message);
  process.exit(1);
});
