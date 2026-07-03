# note 自動投稿システム（AI・業務効率化ジャンル）

毎日、Claude Code が「AI・業務効率化」ジャンルの note 記事を自動生成し、
note に **下書き保存** するための仕組みです。公開は人間が最終確認して行います
（AI量産記事の垂れ流しはアカウント凍結・信頼低下のリスクがあるため、あえて下書き止まり）。

## 全体の流れ

```
毎日決まった時刻（スケジュールトリガー）
  → 新しいClaude Codeセッションが起動
  → node pick_topic.js で今日のテーマを決定
  → Claudeが記事を執筆 (articles/YYYY-MM-DD.md)
  → node post_draft.js で note に下書き保存
  → 記事をgitにコミット＆push
```

## ファイル構成

| ファイル | 役割 |
|---|---|
| `topics.json` | テーマ・切り口・想定読者のタネ。ここを増やせばネタが増える |
| `pick_topic.js` | 日付から今日のテーマを決定論的に選ぶ |
| `preview.js` | 記事をnote風HTML/PNGにして確認（認証不要・動作確認用） |
| `save_session.js` | note ログインセッションを保存（初回1回だけ） |
| `post_draft.js` | 記事Markdownを note に下書き保存 |
| `lib/note_client.js` | Playwrightによる note 操作本体 |
| `DAILY_PROMPT.md` | 毎日のセッションに渡す指示 |
| `articles/` | 生成された記事の保存先 |

## セットアップ

### 1. 動作確認（認証なしでOK）

```bash
cd note_autopost
node pick_topic.js                          # 今日のテーマ確認
NODE_PATH=$(npm root -g) node preview.js articles/2026-07-03.md
# out/preview.png が生成され、記事の見た目を確認できる
```

> Playwright は環境にグローバル導入済みのため `NODE_PATH=$(npm root -g)` を付けて実行します。

### 2. note ログインセッションの作成（自動投稿を使う場合のみ）

note には公式APIが無いため、ログイン済みのブラウザ状態を保存して使い回します。
**推奨は方法B（Cookie貼り付け）** です。2段階認証があっても通り、パスワードを環境に置かずに済みます。

#### 方法B：Cookieを使う（推奨）

1. 自分のPCブラウザで note にログインする
2. デベロッパーツール → Application → Cookies → `https://note.com` を開く
3. `note_gql_auth_token` と `_note_session_v5` の値をコピー
4. 次を実行:

```bash
cd note_autopost
NODE_PATH=$(npm root -g) \
NOTE_COOKIE="note_gql_auth_token=<値>; _note_session_v5=<値>" \
node save_session.js
```

成功すると `.secrets/note_auth.json` が作られます（gitには含まれません）。

#### 方法A：メール/パスワード（2段階認証が無い場合）

```bash
cd note_autopost
NODE_PATH=$(npm root -g) \
NOTE_EMAIL=you@example.com NOTE_PASSWORD=xxxxx \
node save_session.js
```

### 3. 下書き投稿のテスト

```bash
cd note_autopost
NODE_PATH=$(npm root -g) node post_draft.js articles/2026-07-03.md
```

note の「下書き」一覧に記事が入っていれば成功です。

## 重要な注意点

- **公開は自動化しません。** 下書きまで自動。最終確認して手動で公開してください。
- **認証情報は絶対にコミットしないでください。** `.secrets/` は `.gitignore` 済みです。
- **noteのエディタが変わると動かなくなることがあります。** その場合は
  `lib/note_client.js` 上部の `SEL`（セレクタ定義）を調整してください。
- **この環境は毎回リセットされます。** 自動投稿を毎日動かすには、note の
  Cookie を環境変数（環境設定のシークレット）として保持し、セッション起動時に
  `save_session.js` を走らせる運用が確実です。詳細は運用メモ参照。

## 収益を伸ばすコツ（ジャンル: AI・業務効率化）

- タイトルに数字・【】・「保存版」を入れて一覧で目立たせる
- 冒頭で読者の悩みを言い当てる（共感フック）
- 無料部分でしっかり価値提供 → 有料部分は「テンプレ集」「実例」など"持ち帰れるもの"
- 週1〜2本は必ず無料で出して回遊とフォロワーを増やす
- 反応の良かったテーマを `topics.json` の上位に足していく
