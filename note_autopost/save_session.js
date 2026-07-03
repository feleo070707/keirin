#!/usr/bin/env node
/**
 * note のログインセッションを保存する（storageState方式）。
 *
 * 2つの使い方がある。
 *
 * 【方法A】メール/パスワードで自動ログイン（2段階認証が無いアカウント向け）
 *   NOTE_EMAIL と NOTE_PASSWORD を環境変数に設定して実行:
 *     NOTE_EMAIL=you@example.com NOTE_PASSWORD=xxxx node save_session.js
 *
 * 【方法B】手元ブラウザのCookieを貼り付ける（推奨・2段階認証があってもOK）
 *   自分のブラウザで note にログイン済みの状態で、Cookieの値を
 *   環境変数 NOTE_COOKIE に "name=value; name2=value2" 形式で渡す:
 *     NOTE_COOKIE="note_gql_auth_token=...; _note_session_v5=..." node save_session.js
 *   （最低限 note_gql_auth_token と _note_session_v5 があれば動くことが多い）
 *
 * 成功すると .secrets/note_auth.json が作られ、post_draft.js が使えるようになる。
 */
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright");

const AUTH_PATH =
  process.env.NOTE_AUTH_PATH || path.join(__dirname, ".secrets", "note_auth.json");

async function viaCookie(context, cookieStr) {
  const cookies = cookieStr
    .split(";")
    .map((c) => c.trim())
    .filter(Boolean)
    .map((c) => {
      const idx = c.indexOf("=");
      return {
        name: c.slice(0, idx).trim(),
        value: c.slice(idx + 1).trim(),
        domain: ".note.com",
        path: "/",
        httpOnly: false,
        secure: true,
        sameSite: "Lax",
      };
    });
  await context.addCookies(cookies);
}

async function viaLogin(page, email, password) {
  await page.goto("https://note.com/login", { waitUntil: "domcontentloaded" });
  await page.fill('input[type="email"], input[name="email"]', email);
  await page.fill('input[type="password"], input[name="password"]', password);
  await page.click('button[type="submit"], button:has-text("ログイン")');
  await page.waitForTimeout(6000);
}

async function main() {
  fs.mkdirSync(path.dirname(AUTH_PATH), { recursive: true });
  const browser = await chromium.launch({ headless: true });
  const context = await browser.newContext({ locale: "ja-JP" });
  const page = await context.newPage();

  try {
    if (process.env.NOTE_COOKIE) {
      console.log("方法B: Cookieからセッションを構築します");
      await viaCookie(context, process.env.NOTE_COOKIE);
    } else if (process.env.NOTE_EMAIL && process.env.NOTE_PASSWORD) {
      console.log("方法A: メール/パスワードでログインします");
      await viaLogin(page, process.env.NOTE_EMAIL, process.env.NOTE_PASSWORD);
    } else {
      throw new Error(
        "NOTE_COOKIE か、NOTE_EMAIL/NOTE_PASSWORD を環境変数で指定してください。"
      );
    }

    // ログイン確認
    await page.goto("https://note.com/notes/new", { waitUntil: "domcontentloaded" });
    await page.waitForTimeout(3000);
    if (/\/login/.test(page.url())) {
      throw new Error("ログインに失敗しました（認証情報を確認してください）。");
    }

    await context.storageState({ path: AUTH_PATH });
    console.log(`✓ セッションを保存しました: ${AUTH_PATH}`);
    console.log("これで post_draft.js が使えます。");
  } finally {
    await browser.close();
  }
}

main().catch((e) => {
  console.error("エラー:", e.message);
  process.exit(1);
});
