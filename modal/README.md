# modal（ReceiptFlow フェーズ1）

`01_未仕分け` のレシート画像・PDF を AI（`Qwen2.5-VL-7B-Instruct`）が判定し、
Drive のフォルダを移して `receipts` に 1 行足すまで。**通知と再判定はフェーズ2**。

設計の正: `..\docs\design.md` 14章（判定ルールは 7章、列は 5章、採番は 11章）。

## ファイル

| ファイル | 役割 |
|---|---|
| `core.py` | 純粋ロジック。Modal / Google / torch を import しない（テスト対象） |
| `app.py` | Modal の配線（Image / Volume / Secret / cron / GPU / Google API / モデル） |
| `test_core.py` | `core.py` の unittest。外部パッケージ不要・ネット接続なし |
| `test_app.py` | `app.py` の分岐の unittest（偽 modal・偽 Google・偽モデル。ネット接続なし） |
| `requirements.txt` | イメージに入れる依存 |

**モデルを載せる関数は `run` と `run_father` の 2 つだけ**（2 セット運用。2-2）。
どちらも cron で 1 回起こし、その中でモデルを 1 度だけロードして全ファイルを処理する
（ファイルごとに関数を呼ぶと毎回コールドスタートするため）。処理は共通の `_run_body`。

## 1 回の実行（`run` / `run_father`）

利用者用（`run_father`）は **① 再判定 → ② 新規判定 → ②' フォルダ反映 → ③ 通知** の順に回す（15.3）。
自分用（`run`）は通知しない（①〜②' だけ）。

1. `_meta` の A1:B5 を読み、**今日の月に同期**（月が変わっていれば `seq=0`）。
   `_meta.month` が今日より**先**（時計の巻き戻し・手編集）なら同期せず、採番もせずに
   各ファイルを `05_手動確認` へ（`_log` `stale_month`）
2. `01_未仕分け` の直下を列挙（`trashed=false`・`supportsAllDrives=true`）
3. 1 ファイルずつ:
   1. `receipts` の D 列に同じ file_id があれば**行は作らず**、既存行の E に応じた
      フォルダへ移す（完了→`02_経費` / 対象外→`03_対象外` / 未返信→`04_不明` /
      手動確認→`05_手動確認` / 空・想定外→`05_手動確認`。`02_経費`・`03_対象外` は
      既存行の I（取引日）、空なら B（受信日時）の**年フォルダ `YYYY` の直下**。
      `_log` `dup_file_id` と `dup_file_moved`。記録はどちらも初回だけ。
      移せなければ warn `move_error` で `01` に残す）
   2. PDF は 2 段で判定（`pypdfium2` で 1 ページ目のテキスト抽出 →
      足りなければ 1 ページ目を長辺 1600px 相当に画像化）。テキストが取れれば画像化しない。
      抽出・画像化の失敗は `_log` `pdf_error` で `01` に残す（次回再挑戦。記録は初回だけ）
   3. 画像以外は動かさない（`_log` `unsupported_type`。記録は初回だけ）
   4. ダウンロード（`MediaIoBaseDownload` で生データを読む）。
      失敗・**戻り値が bytes でない**・空→`_log` `download_error`、`01` に残す
   5. 画像として開けない形式は `04_不明` へ（`_log` `unsupported_image`。
      F に `mime=… type=… len=… detail=…` を残す）
   6. AI 判定（JSON が壊れていたら 1 回だけ再試行。だめなら `不明`＋`ai_parse_error`）
   7. **リネーム**: 取引日（I）・店名（J）・金額（H）の 3 つがそろったときだけ、
      ファイル名を `YYYY-MM-DD_店名_金額円.ext` にする（`_log` `renamed`。
      失敗は warn `rename_failed` で続行）。C にはこの名前を書く
   8. 判定で移動: 経費→`02_経費/YYYY` / 対象外→`03_対象外/YYYY` / 不明→`04_不明`。
      年は取引日（I）の年、空なら受信日時（B）の年。年フォルダは無ければ作る
      （作れなければ親の直下へ移し `_log` warn `year_folder_failed`）。
      **移動に失敗したらシートに書かない**（`_log` `move_error`）
   9. `_meta` に `seq+1` を**先書き** → シートに 1 行 append（`RAW`）
   10. 追記後に A・B 列を読み直し「自分の番号がちょうど 1 件・追記位置と一致」を検証。
      失敗→その行の E を `手動確認` にして `05_手動確認` へ（`_log` `seq_verify_failed`）。
      **他の番号の重複は止めない**（`warn` で 1 回だけ記録して続行）。
      追記自体の失敗→ファイルを `01` に戻す（戻せなければ `05` へ。`_log` `write_error`）
4. 例外は 1 ファイルごとに握り、他のファイルを止めない
5. **フォルダ反映**: `04_不明`・`05_手動確認` の**直下**と、`02_経費` / `03_対象外` の
   年フォルダ（`02_経費/2026` など。**当年・前年だけ**）の**直下**を走査し、
   **ファイルの所在を正**として E・F を合わせる
   （`02`→完了/経費、`03`→対象外/対象外、`04`→未返信/不明（O は空）、
   `05`→手動確認・F はそのまま）。`02_経費` の**親の直下**は対象外。行が無いファイルは
   何もしない。**`返信あり` は触らない**（再判定待ち。書き込み直前に E を読み直す）。
   変更は 20 行ずつ 1 回の `batchUpdate` にまとめ、変更した行だけ `_log` info
   `folder_sync`、失敗は warn `folder_sync_error`（実行は止めない）
6. `_log` に `run_started`（開始時・info）と `run_finished`（終了時・info）を
   1 行ずつ残す。例外で終わったときは `run_failed`（error）を残してから投げ直す
7. **通知（利用者用だけ）**: `E=未返信` かつ（O 空 or 前回から **11.5 時間**以上）の行を
   **B の古い順 → 番号順**に最大 10 件、1 通にまとめる（11 件目以降は「ほか N 件」）。
   `LINE_USER_ID` はカンマ区切りで複数可（1 人なら push、2 人以上なら multicast。通数は人数分）。
   1 人も無効なら送らず `notify_error`（`to_missing`）。送れたら O を更新し
   `_log` `notify_sent`（`month=`（実行月）`numbers=`（`行の月:番号` の並び）`others=` `prefix=` `manual=`。**本文は残さない**）。
   2 回送っても返信が無い行は列挙せず、**手動確認に落として末尾で 1 度だけ触れる**（15.1）。
   **2 か月以上前の行**も列挙せず手動確認へ回す（`too_old`。番号で答えられないため）。

**再判定（利用者用・自分用とも）**: `E=返信あり` の行を、元画像と返信（L）で判定し直す（15.2）。
経費→`完了`＋`02_経費/YYYY` / 対象外→`対象外`＋`03_対象外/YYYY` / 不明→`N+1`・`E=未返信`・`O` 空
（`N>=3` で `手動確認`）。ファイルが消えていれば `image_gone` で `手動確認`。

**シートを直接編集するときは、ファイルも同じフォルダへ移す。** フォルダの所在が正なので
（14.11）、シートだけ E/F を直すと次の同期でフォルダの状態に戻る（逆に、ファイルだけ移せば
次の実行でシートが追従する）。

**モデルの呼び出し自体の失敗（OOM・タイムアウト）は `不明` に倒さない。**
ファイルを `01_未仕分け` に残し `_log` `ai_error`（次回再挑戦）。

## 手順

すべて**リポジトリ直下**から実行する（`app.py` は `__file__` 基準で
`core.py` と `requirements.txt` を読むので、カレントディレクトリは問わない）。

### 1. 準備（1 回だけ）

- Modal アカウントを作り、`pip install modal`、`modal token new`。
- Google のサービスアカウントを作り、**スプレッドシートと Drive の 5 フォルダを
  編集者で共有**する（`01_未仕分け` `02_経費` `03_対象外` `04_不明` `05_手動確認`）。
  **`02_経費` / `03_対象外` の下の年フォルダ（`2026` など）は Modal が自動作成する**
  （先に作らなくてよい）。フォルダは**名前で検索**するので、名前は設計どおりに揃える。
  **親フォルダの ID（`DRIVE_ROOT_ID`）を入れておくと、テスト用と本番用で同名フォルダが
  2 セットあっても取り違えない**（未設定なら全体検索。`docs\design.md` 14.5）。
- シートに `receipts`（A〜R の 18 列）・`_log`・`_meta` ができていること
  （CSV の `06_CSV` フォルダは **GAS が作る**。16章）
  （`..\docs\setup.md` 0-2、確認は `..\tools\check_google.py`）。

### 2. シークレット `receiptflow`（自分用）を作る

7 つ入れる（`DRIVE_ROOT_ID` は無くても動くが、入れることを推奨。`LINE_USER_ID` は
利用者用の通知に必須、`GAS_URL` は CSV 出力に必須）。**値は `..\secrets\` にあるもの・Modal の画面にだけ置き、
チャットやコミットに貼らない。**

| 名前 | 中身 | 使うフェーズ |
|---|---|---|
| `GOOGLE_SA_JSON` | サービスアカウント鍵（JSON 文字列そのもの） | 1 |
| `SHEET_ID` | スプレッドシートの ID（URL の `/d/` と `/edit` のあいだ） | 1 |
| `DRIVE_ROOT_ID` | 親フォルダ `経費レシート` の ID（フォルダ URL の `/folders/<ここ>`）。5 フォルダの検索をこの中だけに絞る | 1 |
| `LINE_TOKEN` | LINE チャネルアクセストークン（通知の送信に使う） | 2 |
| `LINE_USER_ID` | 通知の宛先（`U` で始まる 33 文字）。**カンマ区切りで複数可**（例 `Uxxx,Uyyy`）。1 人なら push、2 人以上なら multicast。**利用者用は必須**（1 人も無効なら送らない） | 2 |
| `GAS_URL` | GAS のウェブアプリの完全な URL（`…/exec?t=…`）。CSV の書き込みに使う | 3 |
| `WEBHOOK_TOKEN` | GAS の URL の `?t=` の値（Modal からは未使用） | 2 |

`LINE_USER_ID` の取り方: GAS の受信ログ（`_log` の D 列）に出る送信者 ID をコピーする。
**`_log` から自動で読むことはしない**（なりすまし対策。15.1）。
**複数人に送ると通数も人数分増える**（2 人で月 約 120 通・3 人で月 約 180 通。無料枠は 200 通/月）。

`DRIVE_ROOT_ID` の取り方: 親フォルダ `経費レシート` をブラウザで開き、URL が
`https://drive.google.com/drive/folders/<ここ>` なら `<ここ>` が ID（`?` 以降は含めない）。
未設定だと名前で全体検索し、同名フォルダが 2 セットあるとどちらを掴むか決まらない。

PowerShell の例（値は自分のファイルから入れる。`（...）` は置き換える）:

```powershell
$env:GOOGLE_SA_JSON = Get-Content -Raw ..\secrets\google_sa.json
$env:SHEET_ID       = (Get-Content ..\secrets\sheet_id.txt).Trim()
$env:DRIVE_ROOT_ID  = "（親フォルダ 経費レシート の ID）"
$env:LINE_TOKEN     = (Get-Content ..\secrets\line_token.txt).Trim()
$env:LINE_USER_ID   = "（U で始まる 33 文字）"
$env:GAS_URL        = "（GAS のウェブアプリの完全な URL。?t= 込み）"
$env:WEBHOOK_TOKEN  = "（GAS の ?t= の値）"

modal secret create receiptflow `
  GOOGLE_SA_JSON="$env:GOOGLE_SA_JSON" `
  SHEET_ID="$env:SHEET_ID" `
  DRIVE_ROOT_ID="$env:DRIVE_ROOT_ID" `
  LINE_TOKEN="$env:LINE_TOKEN" `
  LINE_USER_ID="$env:LINE_USER_ID" `
  GAS_URL="$env:GAS_URL" `
  WEBHOOK_TOKEN="$env:WEBHOOK_TOKEN"
```

- JSON の中の `"` がシェルで壊れる場合は、**Modal の画面（Secrets → `receiptflow`）**
  で値を貼り付ける（人間の操作が 1 回だけ要る）。
- 作り直すときは `modal secret create` をもう一度実行する（同名は上書き）。

### 2-2. 2 セット運用（自分用 / 利用者用）

1 つのアプリで、**シークレット・シート・Drive フォルダの違う実行を 2 本**持てる。
処理は同じ（`_run_body`）で、違うのは読むシークレットだけ。

| 用途 | シークレット | 関数 | ローカル実行 | `_log` の F |
|---|---|---|---|---|
| **自分用**（既存） | `receiptflow` | `run` | `modal run modal\app.py` | `profile=mine` |
| **利用者用**（新規） | `receiptflow-father` | `run_father` | `modal run modal\app.py --father` | `profile=father` |

利用者用のシークレットも中身は同じ 7 つ（`GOOGLE_SA_JSON` / `SHEET_ID` / `DRIVE_ROOT_ID` /
`LINE_TOKEN` / `LINE_USER_ID` / `GAS_URL` / `WEBHOOK_TOKEN`）。**`SHEET_ID` と `DRIVE_ROOT_ID` は
利用者用のシート・フォルダ**にする。**`LINE_USER_ID` が無いと通知は送られない**（15.1）。

```powershell
modal secret create receiptflow-father `
  GOOGLE_SA_JSON="$env:GOOGLE_SA_JSON" `
  SHEET_ID="（利用者用のシート ID）" `
  DRIVE_ROOT_ID="（利用者用の親フォルダ ID）" `
  LINE_TOKEN="$env:LINE_TOKEN" `
  LINE_USER_ID="$env:LINE_USER_ID" `
  WEBHOOK_TOKEN="$env:WEBHOOK_TOKEN"
```

- **通知するのは利用者用だけ**（自分用は判定と再判定だけ。15章）。
- 利用者用の 1 回の実行は **① 再判定（E=返信あり）→ ② 新規判定 → ③ 通知** の順（15.3）。

- `modal deploy modal\app.py` すると **cron が 2 本**（`run` と `run_father`）になる。
  どちらも **JST 5:00 / 17:00** に走る。
- **GPU は実行時だけ**確保される（常時起動ではない）。2 本が同時刻に走ると
  GPU を 2 つ使うことがある（L4 の空き待ちで数分待つことがある）。
- 実行がどちら用かは `_log` の `run_started` / `run_finished` の F の
  **`profile=mine` / `profile=father`** で分かる。
- `max_containers=1` は**関数ごと**の設定なので、自分用どうし・利用者用どうしは重ならない。
- 片方のシークレットが未設定でも、もう片方は動く（関数ごとに独立）。

### 3. デプロイ（cron を有効にする）

```powershell
modal deploy modal\app.py
```

cron は **JST 5:00 / 17:00**。`modal.Cron(..., timezone="Asia/Tokyo")` を受ける版なら
これを使い、受けない版では UTC 表記 `0 20,8 * * *`（= JST 17:00 / 翌 5:00）に落ちる。
**どちらになったかは実行ログの先頭に出る**（`[info] profile=... cron: ...`）。
2 セット運用では **`run` と `run_father` の 2 本**が同じ時刻に登録される（2-2）。

`max_containers=1`（関数ごとに同時実行しない）。**モデル・GPU・timeout はプロファイルごとの定数**（今は両方同じ）:

| プロファイル | 関数 | モデル | GPU | timeout | 費用の目安 |
|---|---|---|---|---|---|
| **利用者用**（`receiptflow-father`） | `run_father` | `Qwen/Qwen2.5-VL-7B-Instruct` | `L4` → `A10G` | 1800（30 分） | L4 約 **$0.8/時** × 1 日 2 回 × 5 分 ＝ 1 セット **月 約 $4** |
| **自分用**（`receiptflow`） | `run` | `Qwen/Qwen2.5-VL-7B-Instruct` | `L4` → `A10G` | 1800（30 分） | 同上 |

**両方 L4 で 1 セット 約 $4/月**（2 セット動かすと 約 $8/月。ロード時間込みの概算）。

- **32B は実機で一旦やめた**（2026-11-04）。長辺 1600px のままだと **OCR が崩れた**
  （JPY のコンビニＡＢＣ 429 円が `不明`、`reason` も文字化け。7B では 429 円・店名まで
  読めていた）。再挑戦は **`MAX_IMAGE_SIDE = 2400` ＋ `max_new_tokens` を増やす**のを
  セットで行う（そのとき `MODEL_*` を 32B、`GPU_*` を `["A100-80GB"]`、`TIMEOUT_*` を
  2400 にする。32B は bf16 で約 64GB なので 40GB の A100 は不可）。
- **GPU は実行時だけ**確保される（常時起動ではない）。2 本が同時刻に走ると GPU を
  2 つ使うことがある。空き待ちで数分待たされることがある
  （`waiting to be scheduled on a GPU_L4 worker...` はその表示）。
- **OOM したら** `_log` の error `ai_error` に `torch.cuda.OutOfMemoryError: ...` が残り、
  ファイルは `01_未仕分け` に残る（`不明` に倒さない。次回再挑戦）。

### 4. 手動で 1 回走らせる

```powershell
modal run modal\app.py            # 自分用（receiptflow / 7B）
modal run modal\app.py --father   # 利用者用（receiptflow-father / 7B）
```

初回はモデルのダウンロード（7B で約 15GB）で時間がかかる。
HuggingFace のキャッシュは Modal Volume `receiptflow-hf` に残るので、次回以降はダウンロードしない。

最後に `counts` 付きの summary が出る（`profile` でどちら用か分かる）:

```
{"profile": "mine", "started_at": "...", "month": "YYYYMM", "listed": 1,
 "counts": {"expense": 1}}
```

### 4-2. 弥生 CSV だけを出す（フェーズ3）

```powershell
modal run modal\app.py --csv 2026                # 自分用のシートから 2026年分（年単位）
modal run modal\app.py --csv 2026-11             # 2026年11月分（月単位）
modal run modal\app.py --father --csv 2026       # 利用者用のシートから
```

- **CSV 出力だけ**をして、判定・再判定・通知はしない（過去月の出し直しで AI を走らせない。16.3）。
- 1 年（または 1 か月）× 1 支払手段（Q 列）＝1 ファイル。**GAS のウェブアプリ（`GAS_URL`）に POST し、
  GAS が `DRIVE_ROOT_ID` 直下の `06_CSV` に `yayoi_YYYY_<支払手段>.csv`（月なら `yayoi_YYYYMM_…`。Q が空なら `未設定`）
  として書く**。サービスアカウントは容量を持たず Drive にファイルを作れない（403）ため、
  Modal は Drive に直接作らない。`GAS_URL` が未設定なら `csv_error`（`gas_url_missing`）。
- **同じ月を再実行すると GAS が同名を差し替える（新規作成 → 旧をゴミ箱）**（二重に作らない）。0 行のファイルは送らない。
- cron では**毎回の実行**（5:00 / 17:00）で**当年分**を出す（差し替えなので冪等。
  年中に金額・科目を直した行も次の実行で CSV に反映される）。
- `--csv 2026` は**年**（`yayoi_2026_…`、I の年が対象）、`--csv 2026-11` は**月**（`yayoi_202611_…`、I の年月が対象）。`202611` も月。**年と月のファイルは共存してよい**（名前が違う）。
- 列は `日付,入金,出金,摘要,軽減税率,部門,請求書区分` の 7 列。**CP932（`core.CSV_CHARSET`）固定**（BOM なし）・CRLF。
  GAS が `MS932`（Java 名）で書く（Python 名 `cp932` との変換は `core.csv_charset_for_gas()` の 1 か所。16.5）。
- `_log` の `csv_created`（`year=… payment=… rows=… charset=MS932 charset_py=cp932 file=…`）/
  `csv_chars_replaced`（摘要に CP932 で書けない文字があり `?` に置換した warn）/
  `csv_skipped_row`（除外した行と理由）/ `csv_error` を見る。

### 5. ログを見る

```powershell
modal app logs receiptflow
```

`_log` シートにも同じ内容が固定コードで残る
（`run_started` / `run_finished`（1 実行 1 行。F に `month=`・`profile=` と件数の要約）/
`run_failed`（例外で終わったとき）/
`dup_file_id` / `dup_file_moved` / `dup_content` / `dup_suspect` /
`pdf_error` / `ai_judged`（判定と `ai_confidence`）/
`unsupported_image` / `unsupported_type` / `root_folder_unset` /
`folder_not_found` / `folder_ambiguous` / `year_folder_failed` /
`renamed` / `rename_failed` /
`notify_sent` / `notify_skipped` / `notify_recipient` / `notify_error` /
`rejudge_done` / `rejudge_error` / `image_gone` /
`csv_created` / `csv_chars_replaced` / `csv_skipped_row` / `csv_error` /
`folder_sync` / `folder_sync_error` /
`drive_list_error` / `download_error` /
`ai_error` / `ai_parse_error` / `move_error` / `seq_verify_failed` /
`seq_exhausted` / `stale_month` / `write_error`）。
`_log` の F（詳細）には URL を書かない（`<url>` に伏せる。シート ID・ファイル ID を残さない）。
`_log` に書けなくても実行は止まらない（標準出力に `[error] _log に書けません ...` が残る）。

### 6. テスト（ローカル・ネット不要）

```powershell
python -m py_compile modal\core.py modal\app.py modal\test_core.py modal\test_app.py
python -m unittest discover -s modal -p "test_*.py" -v
```

`core.py` は `import modal` が無い環境でも動く（Modal / Google / torch を import しない）。
`test_app.py` は偽の `modal`・`googleapiclient`・`pypdfium2` を `sys.modules` に入れてから
`app.py` を読むので、Modal アカウントもネットワークも要らない。

## デプロイ後に人間が確かめること（実機）

- `01_未仕分け` に画像を 1 枚置き、`modal run modal\app.py` で
  フォルダが移り、`receipts` に 1 行増えること。経費・対象外は
  **`02_経費/2026` のように年フォルダの直下**に入る（年は取引日 I、空なら受信日時 B）。
- 処理済みのファイルを `01_未仕分け` に戻して再実行し、**行が増えない**こと（D 列の重複）。
- PDF（テキストが埋まっているもの）がテキストだけで判定され、`receipts` に 1 行増えること
  （`counts` に `pdf_text` が 1 と出る）。
- スキャン PDF が 1 ページ目を画像化して判定されること（`counts` に `pdf_image`）。
- 壊れた PDF が `01_未仕分け` に残り、`_log` に `pdf_error` が残ること（次回も再挑戦する）。
- 月が変わったとき `_meta` の B1 が当月になり、B2 が 0 に戻ること。

### ダウンロードの不具合（JPG が `unsupported_image` になった件）の再確認手順

1. `04_不明` に移ってしまった画像を `01_未仕分け` に戻す
   （`_log` の `unsupported_image` の F に `file_id=…` がある。Drive の画面で探す）。
2. `modal run modal\app.py` を実行する。
3. 期待: `counts` に `expense` / `excluded` / `unknown` のどれかが 1 と出て、
   `_log` に **`unsupported_image` が増えない**。ファイルは判定に応じたフォルダへ移り、
   `receipts` に 1 行増える（実行時間は初回のみモデルのロードで数分）。
4. もし `unsupported_image` がまた出たら、`_log` の F を見る:
   - `type=dict` … 生データではなくメタデータを取っている（`get_media` に戻す）
   - `len=` が 0 … ダウンロードが空
   - `detail=UnidentifiedImageError` … 中身が画像でない（拡張子だけ JPG 等）
5. 直ったら、`04_不明` に残った**同じ画像の重複**を人間が片付ける（行は消さない）。

## 未確認（実機で見るまで「動く」と言わない）

- `modal.Cron(..., timezone="Asia/Tokyo")` が使える版か（使えれば JST 表記、だめなら UTC 表記）。
- **32B の再挑戦**（解像度 `MAX_IMAGE_SIDE=2400` ＋ `max_new_tokens` 増で OCR が直るか。
  2026-11-04 は長辺 1600px で崩れた）。OOM のときは `_log` の `ai_error` に
  `torch.cuda.OutOfMemoryError` が残る。
- L4 24GB に 7B bf16 ＋ 画像トークンが載るか（推測。OOM になる可能性。A10G も 24GB）。
- `gpu=["L4", "A10G"]` のフォールバックが実機で効くか（modal 1.6.3 はリストを
  rank 付きの Function として送ることはソースで確認済み。実際に A10G へ落ちるかは
  実機で見る）。
- コールドスタート込みの 1 回の実行時間と、**月の費用**（L4 約 $0.8/時 × 1 日 2 回 ×
  5 分で 1 セット 月 約 $4。2 セットで 約 $8 の見込み）。
- 手書き・感熱紙・薄い印字の日本語レシートの判定精度。
- Drive からの**実ダウンロード**（`get_media` の URI が `?alt=media` になることは
  手元の googleapiclient で確認済み。実ファイルで bytes が取れるかは実機で見る）。
- PDF の実物での挙動（`pypdfium2` はテストでは偽物に差し替えている）:
  テキスト PDF で 50 文字以上が取れるか、スキャン PDF の 1 ページ目が
  長辺 1600px 相当で読めるか。
- `values.append` が 429/5xx で再試行したとき、2 行入らないか
  （入った場合は追記後の検証が**自分の番号の重複**として検出し、E を `手動確認` にする。
  その月の他のファイルは続行する）。
- Sheets の書き込み quota（60/分）に、1 回の実行が収まるか
  （1 ファイルあたり `_meta` 更新・append・`_log`・読み直しで 3〜5 回。429 は再試行で吸収）。

## つまずきやすい点

- 共有漏れは 403 ではなく **404（見つからない）** になる。
- サービスアカウントは自分の Drive の容量を使えない。共有ドライブかフォルダ共有で回避する。
- **フォルダが共有ドライブの中にある場合**は `corpora="allDrives"` が要る
  （実装済み。`supportsAllDrives` / `includeItemsFromAllDrives` だけでは子を引けない）。
  それでも見つからないときは `_log` の `folder_not_found` の F を見る
  （`root=` は親 ID の先頭 12 桁、`root_name=` は親の名前、`children=` は親直下の
  フォルダ数）。`root_name=?` なら親の ID 違いか未共有、`children=0` なら ID は
  見えているが中身が見えない。
- シートの A 列は**書式なしテキスト**にしておく（数値化されると `11` と `"11"` が
  一致せず、番号探索（9.4）が外れる）。
- `IMAGE_FOLDER_ID`（GAS の画像保存先）に `01_未仕分け` を指定すると、
  その画像は D が既にあるため初回判定されない。別のフォルダにする。
