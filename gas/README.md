# gas

Google Apps Script。スプレッドシート（`経費レシート管理`）にバインドして使う想定。
仕様の正は `docs\design.md`（9章 返信の解析 / 10章 GAS の挙動 / 5章 シート / 11章 採番）。

## ファイル

| ファイル | 中身 |
|---|---|
| `Code.gs` | doGet / doPost の本体（V8）。LINE の返信を受けて `receipts` と `_log` を更新する |
| `appsscript.json` | マニフェスト（`Asia/Tokyo` / V8 / `USER_DEPLOYING` / `ANYONE_ANONYMOUS` / STACKDRIVER） |
| `test/run-tests.js` | Node だけで動く模擬テスト（65 ケース。外部パッケージ無し） |
| `test/mocks.js` | GAS のモック（SpreadsheetApp / PropertiesService / LockService / UrlFetchApp / DriveApp / Utilities / ContentService）。`failOn` で書き込み失敗を注入できる |

## テストの回し方

```
node gas\test\run-tests.js
```

- Node 標準モジュール（`fs` / `vm` / `path`）だけ。**npm install しない。**
- `Code.gs` を `vm` で読み込み、GAS のグローバルをモックで差し込んで `doGet` / `doPost` を直接呼ぶ。
- 外部サービス（LINE・Drive・スプレッドシート）には**つながない**。
- 出力は `PASS` / `FAIL` の行と、最後に `ケース数 / PASS / FAIL`。1 件でも失敗すると終了コード 1。

`node --check gas\Code.gs` は **Node 24 では動かない**（`.gs` という拡張子を受け付けず
`ERR_UNKNOWN_FILE_EXTENSION` になる。構文エラーではない）。構文だけ見たいときは:

```
Copy-Item gas\Code.gs $env:TEMP\Code.gs.js; node --check $env:TEMP\Code.gs.js
```

## スクリプトプロパティ

| 名前 | 必須 | 用途 |
|---|---|---|
| `WEBHOOK_TOKEN` | ○ | URL の `?t=` と照合する。未設定なら常に不一致（`ignored`） |
| `LINE_TOKEN` | ○ | 受領確認（reply）と画像取得の `Authorization: Bearer`（`docs\design.md` の 2.1） |
| `LINE_USER_ID` | 任意（値が無いならプロパティを作らない） | 送信者の許可リスト。**カンマ区切りで複数可**（`Uxxx,Uyyy,Uzzz`。前後の空白・空要素は無視）。未設定ならチェックをスキップし `_log` に warn。空の値は保存できないので、値が取れた時点で追加する |
| `IMAGE_FOLDER_ID` | 任意（値が無いならプロパティを作らない） | 画像の保存先 Drive フォルダ。空の値は保存できないので、保存したくなった時点で追加する。未設定なら保存せず `_log` に `image_skipped` |
| `CSV_FOLDER_ID` | 任意（値が無いならプロパティを作らない） | CSV の書き込み先フォルダ ID。**設定すると置き場所を固定**（2 アカウント運用では必須）。取れなければ書かず `csv_write_failed`（`bad_csv_folder_id`）。未設定なら `06_CSV` を名前で探し、無ければマイドライブ直下に作る |
| `RECENT_MSG_IDS` | 自動 | 直近 50 件の message.id（JSON 配列）。GAS が更新 |
| `PENDING` | 自動 | 番号だけの返信の保留 `{number, month, at}`（`at` は epoch ミリ秒）。GAS が更新 |
| `PENDING_TTL_MIN` | 任意 | `PENDING` の有効期間（分）。既定 30 |

実値は `docs\setup.md` の 0-3 でユーザーが入れる。このリポジトリには書かない。

## 使っている GAS の API

`SpreadsheetApp`（`getActive` / `getSheetByName` / `getLastRow` / `getRange` / `getValues` /
`getValue` / `setValues` / `setValue` / `appendRow`）、`PropertiesService.getScriptProperties`、
`LockService.getScriptLock`（`waitLock` / `releaseLock`）、`UrlFetchApp.fetch`、
`DriveApp`（`getFolderById().createFile` / `getFoldersByName` / `createFolder` /
`folder.createFile(name, content, MimeType.CSV)` / `folder.getFilesByName`）、
`Utilities.formatDate` / `Utilities.newBlob`、`ContentService.createTextOutput`、`console`。

- `ContentService` に**ステータスコードを指定する API は無い**。だから `doGet` の不一致は
  本文 `forbidden` のまま HTTP 200 で返す（403 にはできない）。
- スプレッドシートの書き込みは `E` / `L:M` / `O:P` / `P` に分ける。`E:P` の一括 `setValues` は
  F〜K・N を空で上書きするので**使わない**（模擬テストの 2 と 12 で書き込み範囲を検査している）。
- **CSV は GAS が `06_CSV` に書く**（`type=csv` の受け口）。サービスアカウントは容量を持たず
  Drive にファイルを新規作成できない（403）ため。同名は `setContent` で上書きする。

## 模擬テストで確かめていること

- `doGet` の `ok` / `forbidden`（どちらも 200 相当）
- 実在行への返信で L・M・E・O が更新され、F〜K・N が変わらないこと
- 存在しない番号では**行が増えない**（`number_not_found`）
- 同じ message.id の 2 回目は `dup_message_id` で何も変えない
- **番号が無い文（番の付け忘れ）では行を作らず**、`no_number` を残して「番を付けて」と案内する（新規行を作るのは画像だけ）
- `完了` / `対象外` 行への返信は E を巻き戻さず P に**原文**を追記・O 更新
- 番号のみ → PENDING → 番号なし文で L を `番号 説明` に再構成
- 番号は **`N番` / `N番号` / `番号N` / `No.N` / `#N`** と**数字だけ**の 2 種類だけ。`1 お茶` `1お茶` `3人…` `2名…` `11月3日` `1,980円` は番号と認めない
- `えーと11番の、…` / `あの11番 お茶` を番号として解決する
- 当月優先・前月フォールバック（B が Date でも文字列でも）
- `?t=` 不一致 / JSON 破損 / userId 不一致は 200 相当で `ignored`・シート無変化
- `L:M` は書けたが `O:P` が失敗 → **E を書かない**（巻き戻さない）
- `_log` に書けないときは受領確認を「うまく書けませんでした」に切り替える
- 20 行 / 1000 字の切り詰めと P の原文
- 画像（保存成功・失敗・既存 D を守る）、スタンプ、PENDING の TTL 超過・破損
- 上書き時に旧 L を P に `前回: <旧L>` として退避する
- 1 リクエスト複数 events、events 空、手動確認→返信あり
- **CSV の受け口**（`type=csv`）: `CSV_FOLDER_ID` があればそのフォルダ（取れなければ書かず `bad_csv_folder_id`）／無ければ `06_CSV`（無ければ作る）・同名は上書き・`name` に `/` や `..` は拒否・1MB 超は拒否・`_log` の F に `folder=<先頭12桁>`・トークン不一致は `ignored`・`events` があれば LINE 処理のまま
- **ロックが使えない環境でも処理を続ける**（`getScriptLock` / `waitLock` が例外、`waitLock` が false）。取れたときだけ `releaseLock` する。**実機（`ANYONE_ANONYMOUS`）で `LockService` が使えず、修正前は毎回 `lock_timeout` で 1 件も書けなかった**（2026-11-04）。いまは `_log` に `lock_unavailable` / `lock_timeout` を warn で残して続行する

## 模擬テストで確かめていないこと（実機でしか分からない）

- GAS の実行時間・権限承認・デプロイ（`docs\setup.md` の 0-3 / 0-6）
- LINE の Webhook 検証が通るか、受領確認が通数に数えられるか（design 12章）
- `X-Line-Signature` が読めるか（見ない前提。design 10章）
- 画像保存の実挙動（`DriveApp.createFile` の権限・容量）
