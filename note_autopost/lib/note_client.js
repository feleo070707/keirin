/**
 * note.com への下書き投稿クライアント（Playwright）。
 *
 * noteには公式の投稿APIが無いため、ブラウザ自動操作でエディタを操作する。
 * 認証は「保存済みログインセッション(storageState)」を使う方式。
 * パスワードを毎回渡す必要がなく、2段階認証も一度通せば再利用できる。
 *
 * セッションの作り方は README と save_session.js を参照。
 *
 * 注意: noteのエディタDOMは変更されることがある。セレクタは定数で
 * まとめてあるので、動かなくなったらここを調整する。
 */
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright");

const AUTH_PATH =
  process.env.NOTE_AUTH_PATH || path.join(__dirname, "..", ".secrets", "note_auth.json");

// noteエディタのセレクタ（変わったらここを直す）
const SEL = {
  titleInput: 'textarea[placeholder*="タイトル"], textarea[placeholder*="タイトル"]',
  titleFallback: '[contenteditable="true"][data-placeholder*="タイトル"]',
  body: '.ProseMirror, [contenteditable="true"]',
  savedIndicator: 'text=/保存|下書き/',
};

/**
 * markdown文字列を、noteエディタで打鍵する行の配列に変換する。
 * noteはエディタ内でmarkdownショートカット（#+空白で見出し 等）を解釈する。
 *  - "## 見出し"  -> note大見出し  ("# " を打鍵)
 *  - "### 小見出し" -> note小見出し ("## " を打鍵)
 *  - "- 箇条書き" -> そのまま
 *  - "**強調**"   -> 記号を除去（リテラルの*が残らないように）
 */
function toEditorLines(markdown) {
  return markdown
    .replace(/\r\n/g, "\n")
    .split("\n")
    .map((line) => {
      let text = line;
      // 太字/斜体マーカーは除去（noteでは自動変換されないため）
      text = text.replace(/\*\*(.+?)\*\*/g, "$1").replace(/(?<!\*)\*(?!\*)(.+?)\*/g, "$1");
      if (/^#### /.test(text)) return text.replace(/^#### /, "## ");
      if (/^### /.test(text)) return text.replace(/^### /, "## ");
      if (/^## /.test(text)) return text.replace(/^## /, "# ");
      if (/^# /.test(text)) return text.replace(/^# /, "# ");
      return text;
    });
}

async function postDraft({ title, body, headless = true, keepOpen = false }) {
  if (!fs.existsSync(AUTH_PATH)) {
    throw new Error(
      `ログインセッションが見つかりません: ${AUTH_PATH}\n` +
        `README の「セッションの作成」に従って note_auth.json を用意してください。`
    );
  }

  const browser = await chromium.launch({ headless });
  const context = await browser.newContext({
    storageState: AUTH_PATH,
    viewport: { width: 1280, height: 900 },
    locale: "ja-JP",
  });
  const page = await context.newPage();

  try {
    console.log("→ 新規記事エディタを開いています...");
    await page.goto("https://note.com/notes/new", { waitUntil: "domcontentloaded" });

    // ログイン切れ検知
    if (/\/login/.test(page.url())) {
      throw new Error("セッションが失効しています。save_session.js で再作成してください。");
    }

    // タイトル入力
    console.log("→ タイトルを入力...");
    const titleLoc = page.locator(SEL.titleInput).first();
    await titleLoc.waitFor({ state: "visible", timeout: 30000 });
    await titleLoc.click();
    await titleLoc.fill(title);

    // 本文入力
    console.log("→ 本文を入力...");
    const bodyLoc = page.locator(SEL.body).last();
    await bodyLoc.waitFor({ state: "visible", timeout: 30000 });
    await bodyLoc.click();

    const lines = toEditorLines(body);
    for (const line of lines) {
      if (line.length) {
        await page.keyboard.type(line, { delay: 3 });
      }
      await page.keyboard.press("Enter");
    }

    // noteは自動保存。保存が走る猶予を与える。
    console.log("→ 自動保存を待機...");
    await page.waitForTimeout(6000);

    // 下書き一覧で確認できるよう、明示保存ボタンがあれば押す
    const saveBtn = page.locator('button:has-text("下書き保存"), button:has-text("保存")').first();
    if (await saveBtn.count()) {
      try {
        await saveBtn.click({ timeout: 4000 });
        await page.waitForTimeout(2000);
      } catch (_) {
        /* 自動保存に任せる */
      }
    }

    const url = page.url();
    console.log(`✓ 下書きを保存しました: ${url}`);

    if (keepOpen) {
      console.log("keepOpen=true のためブラウザを開いたままにします。Ctrl+Cで終了。");
      await page.waitForTimeout(600000);
    }
    return { url };
  } finally {
    if (!keepOpen) await browser.close();
  }
}

module.exports = { postDraft, toEditorLines };
