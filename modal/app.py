# -*- coding: utf-8 -*-
"""ReceiptFlow フェーズ1 — `01_未仕分け` の画像・PDF を判定し、移動とシート追記まで行う。

なぜ「モデルを載せる関数は run 1 つ」なのか:
    Modal は呼び出しごとにコンテナを起こす。ファイルごとに関数を呼ぶと
    毎回モデルのロード（数十秒〜）が入る。cron で run を 1 回起こし、
    その中でモデルを 1 度だけロードして全ファイルを処理する（14.4）。
    2 セット運用（14.5）でも `run`（自分用）と `run_father`（利用者用）は
    同じ `_run_body` を呼ぶだけで、処理は 1 か所に保つ。

1 ファイルの順序（14.2・14.10）:
    列挙 → D 列の重複 → 種別（PDF はテキスト抽出 → だめなら 1 ページ目を画像化）
    → ダウンロード → R 列の重複（内容ハッシュ）→ 判定
    → 近似重複（金額・日付・店名）→ 移動 → 採番（_meta 先書き）→ 追記 → 検証

なぜ「移動 → 追記」の順か:
    Drive の所在を「処理済み」の正とするため。追記が失敗してもファイルは
    処理済みフォルダにあり二重計上しない。逆順だと「行あり・ファイルは
    01」が残り、次回は D の重複でスキップされて詰む（14.8）。
"""

from __future__ import annotations

import io
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

# --- core.py を見つけられるようにする ---------------------------------------
# なぜ: `modal run modal\app.py`（リポジトリ直下）でも、コンテナ内で
#       /root/app.py から import するときでも同じ 1 行で済ませるため。
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import modal  # noqa: E402  （sys.path の設定より後で読む）

import core  # noqa: E402

# ==== 設定 ====

APP_NAME = "receiptflow"
# 2 セット運用（14.5）。自分用と利用者用でシークレット・シート・フォルダを分ける。
# 処理は同じ（`_run_profile` → `_run_body`）。違うのは読むシークレットだけ。
SECRET_NAME = "receiptflow"  # 自分用（既存）
SECRET_NAME_FATHER = "receiptflow-father"  # 利用者用（新規）
PROFILE_FATHER = "father"
PROFILE_MINE = "mine"
VOLUME_NAME = "receiptflow-hf"

# モデルと GPU は**プロファイルごとの定数**にしてある（14.4）。今は両方 7B / L4。
# 32B（A100-80GB）は 2026-11-04 の実機で、長辺 1600px のままだと OCR が崩れた
# （JPY のレシートが「不明」になり reason が文字化け。7B では読めていた）。
# **再挑戦は「解像度を上げる（MAX_IMAGE_SIDE=2400）＋ max_new_tokens を増やす」と
# セットで**行う。試すときは下の 3 組（MODEL_/GPU_/TIMEOUT_）を 32B / A100-80GB / 2400
# に戻すだけでよい（関数側は定数を参照している）。
MODEL_FATHER = "Qwen/Qwen2.5-VL-7B-Instruct"
MODEL_MINE = "Qwen/Qwen2.5-VL-7B-Instruct"
MODEL_FOR_PROFILE = {
    PROFILE_MINE: MODEL_MINE,
    PROFILE_FATHER: MODEL_FATHER,
}

# 7B は bf16 で約 15GB。24GB 級の L4 で足りる（A10G は L4 の空き待ちの保険）。
# 32B を試すときは ["A100-80GB"]（bf16 で約 64GB なので 40GB の A100 には載らない）。
GPU_FATHER = ["L4", "A10G"]
GPU_MINE = ["L4", "A10G"]

# 7B はロードが短いので 1800（30 分）で足りる。32B を試すときは 2400。
TIMEOUT_FATHER = 1800
TIMEOUT_MINE = 1800

# HuggingFace のキャッシュはボリュームに置く。イメージには焼かない（再ビルドが重くなる）。
# 両プロファイルで同じボリュームを使う（7B と 32B が同居する）。
HF_CACHE = "/root/.cache/huggingface"
# 長辺。文字が読める範囲でトークンと時間を抑える（14.4）。
# 32B を試すときは 2400 に上げる（1600 のままだと OCR が崩れた。実機 2026-11-04）。
MAX_IMAGE_SIDE = 1600

# MediaIoBaseDownload の 1 回の読み取り量。レシート画像は数 MB なので 1 チャンクで
# 収まることが多いが、大きい PDF でもメモリを一気に確保しないよう区切る。
DOWNLOAD_CHUNK_SIZE = 1024 * 1024

# 書き込み権限が要る（確認用の tools/check_google.py は読み取り専用のまま）。
SCOPES = (
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
)

GOOGLE_RETRY_ATTEMPTS = 3
GOOGLE_RETRY_BASE_DELAY = 1.0

# フォルダ直下の列挙で読むページ数の上限。`nextPageToken` が返り続ける異常時に
# 無限ループしないための歯止め（1000 件/ページ × 20＝2 万件で打ち切る）。
LIST_MAX_PAGES = 20

# 判定 → 集計キー（戻り値の summary を読みやすくするためだけに使う）。
_VERDICT_COUNT_KEY = {
    core.VERDICT_EXPENSE: "expense",
    core.VERDICT_EXCLUDED: "excluded",
    core.VERDICT_UNKNOWN: "unknown",
}


# ==== cron ====


def _make_schedule():
    """JST 5:00 / 17:00 の cron を作り、どちらを使ったかを返す。

    時刻の理由: 主利用者は早起き・早寝。**寝ている間に判定を終わらせ、起きる頃
    （6 時台）には結果が揃っていてほしい**ので朝は 5:00。夕方は従来どおり 17:00。

    採用: `modal.Cron("0 5,17 * * *", timezone="Asia/Tokyo")`
          （Modal が timezone 引数を受ける版。前日跨ぎを書かずに済む）
    フォールバック: timezone 引数が無い版では UTC 表記
          `modal.Cron("0 20,8 * * *")`
          （UTC 20:00 = JST 翌 5:00 / UTC 8:00 = JST 17:00）
    どちらを使ったかは起動時に SCHEDULE_LABEL としてログに出す。
    """
    try:
        return (
            modal.Cron("0 5,17 * * *", timezone="Asia/Tokyo"),
            "0 5,17 * * * (Asia/Tokyo) = JST 5:00 / 17:00",
        )
    except (TypeError, ValueError):
        # timezone を知らない版。UTC 表記に落とす（JST と 9 時間ずれるのを防ぐ）。
        return (
            modal.Cron("0 20,8 * * *"),
            "0 20,8 * * * (UTC) = JST 17:00 / 翌 5:00",
        )


SCHEDULE, SCHEDULE_LABEL = _make_schedule()


# ==== イメージ ====


def _read_requirements() -> list:
    """requirements.txt を読む（イメージ定義＝ローカルでのみ意味がある）。

    コンテナ内でも app.py は import されるが、そのとき requirements.txt は
    無い。イメージはビルド済みなので、無ければ pip を省くだけにする。
    """
    path = _HERE / "requirements.txt"
    if not path.is_file():
        return []
    lines = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            lines.append(line)
    return lines


def _build_image() -> "modal.Image":
    image = modal.Image.debian_slim(python_version="3.11")
    requirements = _read_requirements()
    if requirements:
        image = image.pip_install(*requirements)
    # core.py を /root に置く（app.py と同じ場所。sys.path に /root が入る）。
    return image.add_local_file(str(_HERE / "core.py"), "/root/core.py")


image = _build_image()

hf_volume = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)
receiptflow_secret = modal.Secret.from_name(SECRET_NAME)
receiptflow_father_secret = modal.Secret.from_name(SECRET_NAME_FATHER)

app = modal.App(APP_NAME)


# ==== 実行中の状態 ====


@dataclass
class _Ctx:
    """1 回の実行で使い回すもの（引数を減らして関数を小さく保つ）。"""

    sheets: Any
    drive: Any
    sheet_id: str
    # 親フォルダ（`経費レシート`）の ID。空なら名前で全体検索（14.5）。
    root_folder_id: str = ""
    folders: dict = field(default_factory=dict)  # フォルダ名 → ID
    meta: dict = field(default_factory=dict)  # {"month": "YYYYMM", "seq": int}
    today_month: str = ""
    seen_at: str = ""
    d_ids: set = field(default_factory=set)  # D 列（行の一意キー）
    # R 列（内容ハッシュ）→ 既存番号。実行頭に 1 回読み、追記のたびに足す（14.10）。
    content_hashes: dict = field(default_factory=dict)
    # 近似重複（金額・日付・店名）の比較に使う既存行（A〜R）。実行頭に 1 回読む。
    sheet_rows: list = field(default_factory=list)
    # 年フォルダ（02_経費/YYYY・03_対象外/YYYY）。(親名, 年) → ID。実行内で使い回す（4章）。
    year_folders: dict = field(default_factory=dict)
    # 作れなかった年フォルダの (親名, 年)。毎回作り直さない（warn も 1 回だけ）。
    year_folder_failures: set = field(default_factory=set)
    # 同名が 2 件以上で決められなかった年フォルダの (親名, 年)（14.11）。
    # 走査の warn を同じ実行で 1 回だけにする。
    year_folder_ambiguous: set = field(default_factory=set)
    # 直前に移した実際の親 ID（年フォルダならその ID）。戻すときの removeParents に使う。
    move_targets: dict = field(default_factory=dict)
    # フェーズ2（15章）。通知は利用者用だけ（自分用は NOTIFY=False）。
    notify: bool = False
    line_token: str = ""
    line_user_id: str = ""
    # フェーズ3（16章）。CSV の書き込みを頼む GAS のウェブアプリ（?t= 込みの完全な URL）。
    gas_url: str = ""
    # _log の notify_sent を (日時, month, 番号) にしたもの。無返信の数え上げに使う。
    notify_index: list = field(default_factory=list)
    # _log の number_not_found の行（通知の前置きを 1 行作る。8.1）。
    number_not_found_rows: list = field(default_factory=list)
    # _meta の last_notify_at（前置きの「前回」の基準。8.1）。
    last_notify_at: str = ""
    # この実行で手動確認に落とした番号（N=3 か通知 3 回。15.1・15.2）。
    manual_dropped: list = field(default_factory=list)
    # 手動確認に落とした理由（(月(YYYYMM), 番号) → core.MANUAL_REASON_*。15.1・15.4）。
    # 番号は月ごとに 1 に戻るので、**月をキーに入れる**（10 月の 11 番と 11 月の
    # 11 番を上書きしない）。manual_dropped は「番号の一覧」（件数・ガード）、
    # こちらは通知文と _log（理由×月で 1 行）の材料。
    manual_reason: dict = field(default_factory=dict)
    # _log に記録済みの file_id（同じ file_id を毎回書かないため）
    logged_dups: set = field(default_factory=set)  # dup_file_id
    logged_moved_dups: set = field(default_factory=set)  # dup_file_moved
    logged_unsupported: set = field(default_factory=set)  # unsupported_type
    logged_pdf_errors: set = field(default_factory=set)  # pdf_error
    seq_dup_warned: bool = False  # 他の番号の重複警告を出したか（実行内 1 回）
    judge: Any = None
    counts: dict = field(default_factory=dict)


def _now() -> datetime:
    """JST の現在時刻。コンテナの時計は UTC なので必ず tz を付ける。"""
    return datetime.now(core.JST)


def _bump(ctx: _Ctx, key: str) -> None:
    ctx.counts[key] = ctx.counts.get(key, 0) + 1


def _run_summary_text(ctx: _Ctx, *, profile: str = "", note: str = "") -> str:
    """run_finished / run_failed の F（件数の要約を 1 行で）。

    judged は「行を足せた件数」（経費＋対象外＋不明）。dup は「二重計上しなかった
    件数」（D 列の重複でスキップ＋内容ハッシュの一致）。近似重複（dup_suspect）は
    行を足して手動確認に回すので dup には数えず、counts の内訳で追う。
    `profile`（father / mine）は 2 セット運用で、どちら用の実行かを `_log` から
    見分けるために必ず入れる（14.5）。`rejudged` / `notified` / `manual` は
    フェーズ2 の件数（15.4）。
    """
    counts = ctx.counts
    parts = []
    if profile:
        parts.append(f"profile={profile}")
    if note:
        parts.append(note)
    return core.run_summary_text(
        listed=counts.get("listed", 0),
        judged=sum(counts.get(key, 0) for key in ("expense", "excluded", "unknown")),
        dup=counts.get(core.LOG_DUP_FILE_ID, 0) + counts.get(core.LOG_DUP_CONTENT, 0),
        pdf=counts.get("pdf_text", 0) + counts.get("pdf_image", 0),
        error=sum(counts.get(code, 0) for code in core.ERROR_COUNT_KEYS),
        rejudged=counts.get("rejudged", 0),
        notified=counts.get("notified", 0),
        manual=counts.get("manual", 0),
        csv=counts.get("csv", 0),
        synced=counts.get("synced", 0),
        note=" ".join(parts),
    )


def _exc_text(exc: BaseException) -> str:
    """例外を _log 用の 1 行にする。

    実値（スプレッドシート ID・ファイル ID）を守るため URL は丸ごと伏せる。
    googleapiclient の HttpError は str() にリクエスト URL を含む。
    """
    return core.safe_exc_text(exc)


def _on_retry(attempt: int, exc: BaseException) -> None:
    delay = GOOGLE_RETRY_BASE_DELAY * (2 ** (attempt - 1))
    print(
        f"[warn] Google API {type(exc).__name__}"
        f"（status={core.http_status_of(exc)}）。{delay} 秒後に再試行する"
    )


def _call(func):
    """Sheets / Drive の 429・5xx を指数バックオフで 3 回まで再試行する。"""
    return core.retry_call(
        func,
        attempts=GOOGLE_RETRY_ATTEMPTS,
        base_delay=GOOGLE_RETRY_BASE_DELAY,
        on_retry=_on_retry,
    )


# ==== 認証・クライアント ====


def _load_secrets() -> dict:
    """Modal Secret の値を読む。値はログに出さない。

    どのシークレットを読むかは Modal の関数定義（`secrets=[...]`）が決める。
    2 セット運用（14.5）でも読むキーは同じ（自分用 `receiptflow` /
    利用者用 `receiptflow-father`）。値は環境変数として注入される。
    """
    values = {}
    for name in ("GOOGLE_SA_JSON", "SHEET_ID"):
        raw = os.environ.get(name, "")
        if not raw.strip():
            raise RuntimeError(
                f"シークレット {name} が空です。"
                "`modal secret create receiptflow ...` で設定してください"
                "（README.md 参照）。"
            )
        values[name] = raw

    # フェーズ2 で使う 2 つ。今は「読むだけ」で、未設定でも判定は動かす。
    for name in ("LINE_TOKEN", "WEBHOOK_TOKEN"):
        raw = os.environ.get(name, "")
        if raw.strip():
            values[name] = raw
        else:
            print(f"[warn] シークレット {name} が未設定（フェーズ2で使う）")

    # 通知の宛先（15.1）。**必須**。無ければ通知せず notify_error（to_missing）。
    # `_log` の D（userId）からは取らない（なりすまし対策）。
    raw = os.environ.get("LINE_USER_ID", "")
    if raw.strip():
        values["LINE_USER_ID"] = raw.strip()

    # CSV の書き込みを頼む GAS のウェブアプリ（?t= 込みの完全な URL。16.1）。
    # 未設定なら CSV は出さない（csv_error gas_url_missing）。Drive へは直接書かない。
    raw = os.environ.get("GAS_URL", "")
    if raw.strip():
        values["GAS_URL"] = raw.strip()
    else:
        print("[warn] シークレット GAS_URL が未設定（CSV は GAS 経由でしか出せない）")

    # 親フォルダ（`経費レシート`）の ID。あれば 5 フォルダの検索をその中だけに絞る。
    # 未設定でも動くが、同名フォルダが 2 セットあるとどちらを掴むか決まらない（14.5）。
    raw = os.environ.get("DRIVE_ROOT_ID", "")
    if raw.strip():
        values["DRIVE_ROOT_ID"] = raw.strip()
    else:
        print(
            "[warn] シークレット DRIVE_ROOT_ID が未設定 "
            "（名前で全体検索する。同名フォルダがあると誤動作する）"
        )
    return values


def _google_clients(sa_json: str):
    """Sheets v4 と Drive v3 のクライアントを作る。"""
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    try:
        info = json.loads(sa_json)
    except json.JSONDecodeError as exc:
        # 中身は出さない。JSON のエラーは行番号しか持たない。
        raise RuntimeError(
            f"GOOGLE_SA_JSON が JSON として読めません（{exc.lineno} 行目付近）"
        ) from exc
    if not isinstance(info, dict):
        raise RuntimeError("GOOGLE_SA_JSON がサービスアカウント鍵の形ではありません")

    credentials = service_account.Credentials.from_service_account_info(
        info, scopes=list(SCOPES)
    )
    sheets = build("sheets", "v4", credentials=credentials, cache_discovery=False)
    drive = build("drive", "v3", credentials=credentials, cache_discovery=False)
    return sheets, drive


# ==== シート ====


def _values_get(sheets, sheet_id: str, range_a1: str) -> dict:
    def call():
        return (
            sheets.spreadsheets()
            .values()
            .get(
                spreadsheetId=sheet_id,
                range=range_a1,
                valueRenderOption="FORMATTED_VALUE",
            )
            .execute()
        )

    return _call(call)


def _values_update(sheets, sheet_id: str, range_a1: str, values: list) -> dict:
    def call():
        return (
            sheets.spreadsheets()
            .values()
            .update(
                spreadsheetId=sheet_id,
                range=range_a1,
                valueInputOption="RAW",
                body={"values": values},
            )
            .execute()
        )

    return _call(call)


def _log(ctx: _Ctx, level: str, code: str, detail: str) -> bool:
    """_log に 1 行足す（C・D は空、F に詳細）。

    _log 自体の失敗で本処理を止めない。ただし黙って捨てない（標準出力に残す）。
    """
    row = core.build_log_row(core.format_jst(_now()), level, code, detail)

    def call():
        return (
            ctx.sheets.spreadsheets()
            .values()
            .append(
                spreadsheetId=ctx.sheet_id,
                range=f"{core.SHEET_LOG}!A:F",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": [row]},
            )
            .execute()
        )

    try:
        _call(call)
        return True
    except Exception as exc:  # noqa: BLE001 - 記録の失敗で処理を止めない
        print(
            f"[error] _log に書けません level={level} code={code} "
            f"detail={detail} / {_exc_text(exc)}"
        )
        return False


def _read_meta(sheets, sheet_id: str) -> dict:
    """_meta の A1:B5 を読む（month / seq / last_notify_at）。

    prev_month / prev_seq（A3:B4）は予約・未使用なので読まない（11.2）。
    last_notify_at（B5）は通知の前置きの基準に使う（8.1・15.1）。
    """
    response = _values_get(sheets, sheet_id, f"{core.SHEET_META}!A1:B5")
    rows = response.get("values") or []
    meta = {}
    for index, key in enumerate(("month", "seq", "prev_month", "prev_seq", "last_notify_at")):
        row = rows[index] if index < len(rows) else []
        meta[key] = row[1] if len(row) > 1 else ""
    return meta


def _write_meta_slot(ctx: _Ctx, month: str, seq: int) -> None:
    """_meta の B1（month）と B2（seq）を書く。"""
    _values_update(
        ctx.sheets,
        ctx.sheet_id,
        f"{core.SHEET_META}!B1:B2",
        [[str(month)], [int(seq)]],
    )


def _read_receipts_rows(sheets, sheet_id: str) -> list:
    """receipts の A2:R（18 列）を実行頭に 1 回だけ読む。

    なぜ 1 回で済ませるか: D 列（行の一意キー）・R 列（内容ハッシュ）・近似重複の
    比較（H・I・J・E）は同じ行から作れる。範囲を分けると読み取りの回数だけが増える。
    R 列が空の行（2026-11 以前の行）が混ざっていても落ちない。
    """
    response = _values_get(sheets, sheet_id, f"{core.SHEET_RECEIPTS}!A2:R")
    return response.get("values") or []


def _read_logged_ids(sheets, sheet_id: str) -> dict:
    """_log を 1 回だけ読み、実行の頭で使うものをまとめて作る。

    なぜ読むか: 01 に残ったままのファイル（dup されたもの・画像でないもの・
    壊れた PDF）は毎回列挙される。そのまま書くと _log が同じ行で埋まるので、
    「同じ file_id は初回だけ記録する」を守る。
    同じ 1 回の読みから、通知の数え上げ（notify_sent）と前置き（number_not_found）
    も作る（15.1）。
    """
    try:
        # A:F で読む。E・F だけ読むと列番号がずれ、コードの判定ができない。
        response = _values_get(sheets, sheet_id, f"{core.SHEET_LOG}!A2:F")
    except Exception as exc:  # noqa: BLE001 - 読めなくても処理は続ける
        print(f"[warn] _log を読めません（記録が重複しうる）: {_exc_text(exc)}")
        return {}
    rows = response.get("values") or []
    found = {
        code: core.extract_logged_file_ids(rows, code)
        for code in (
            core.LOG_DUP_FILE_ID,
            core.LOG_DUP_FILE_MOVED,
            core.LOG_UNSUPPORTED_TYPE,
            core.LOG_PDF_ERROR,
        )
    }
    found["notify_index"] = core.index_notify_sends(rows)
    found["number_not_found_rows"] = [
        row for row in rows if core.cell_text(row, 4) == "number_not_found"
    ]
    return found


# ==== Drive ====


class _FolderError(Exception):
    """5 フォルダのどれかを 1 つに決められない（0 件 / 2 件以上）。

    なぜ例外にするか: どのフォルダか決まらないまま進むと、テスト用と本番用の
    どちらかに書き込む。勝手に選ばず、その実行を何もせず終わらせる（14.5）。
    """

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(detail)


def _find_folder(drive, name: str, root_id: str = "") -> str:
    """フォルダを名前で探して ID を返す（ID は secrets に持たない）。

    root_id があれば**その直下だけ**を探す（14.5）。0 件・2 件以上は
    `_FolderError` にして、呼ぶ側がその実行を終わらせる。
    """
    response = _call(
        lambda: drive.files()
        .list(
            q=core.folder_query(name, root_id=root_id),
            fields="files(id,name,createdTime)",
            pageSize=10,
            orderBy="createdTime",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
            # 共有ドライブの中の子を引くには corpora が要る（実機。14.5）。
            # supportsAllDrives / includeItemsFromAllDrives だけでは足りない。
            corpora="allDrives",
        )
        .execute()
    )
    files = response.get("files") or []
    if not files:
        raise _FolderError(
            core.LOG_FOLDER_NOT_FOUND,
            f"name={name} root={'あり' if root_id else 'なし'} 見つかりません",
        )
    if len(files) > 1:
        raise _FolderError(
            core.LOG_FOLDER_AMBIGUOUS, f"name={name} 件数={len(files)}"
        )
    return str(files[0]["id"])


def _root_diagnostics(ctx: _Ctx) -> str:
    """`folder_not_found` の切り分け用の情報を 1 行にする（14.5）。

    なぜ必要か（実機）: 共有ドライブの中にフォルダがあると、`supportsAllDrives`
    だけでは子を引けない。`root`（ID の先頭 12 桁）・`root_name`（親の名前）・
    `children`（親の直下のフォルダ数）が分かると、
    「共有されていない」「ID が違う」「共有ドライブで見えない」を切り分けられる。
    取得に失敗しても本処理は止めない（`?` にする）。
    """
    root_id = str(ctx.root_folder_id or "")
    if not root_id:
        return "root=なし root_name=- children=-"

    root_name = "?"
    try:
        meta = _call(
            lambda: ctx.drive.files()
            .get(
                fileId=root_id,
                fields="id,name,mimeType",
                supportsAllDrives=True,
            )
            .execute()
        )
        root_name = str((meta or {}).get("name") or "?")
    except Exception as exc:  # noqa: BLE001 - 診断の失敗で本処理を止めない
        print(f"[warn] 親フォルダの情報を取れません: {_exc_text(exc)}")

    children = "?"
    try:
        response = _call(
            lambda: ctx.drive.files()
            .list(
                q=(
                    f"'{core.escape_drive_query(root_id)}' in parents "
                    f"and mimeType = '{core.MIME_FOLDER}' "
                    "and trashed = false"
                ),
                fields="files(id,name)",
                pageSize=1000,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
                corpora="allDrives",
            )
            .execute()
        )
        children = str(len(response.get("files") or []))
    except Exception as exc:  # noqa: BLE001 - 診断の失敗で本処理を止めない
        print(f"[warn] 親フォルダの子を数えられません: {_exc_text(exc)}")

    return (
        f"root={root_id[:12]} root_name={root_name} children={children}"
    )


def _require_folders(ctx: _Ctx) -> dict:
    """5 フォルダをすべて 1 つに決める。決められなければ _FolderError。"""
    return {
        name: _find_folder(ctx.drive, name, root_id=ctx.root_folder_id)
        for name in core.FOLDER_NAMES
    }


def _list_children(drive, folder_id: str, *, corpora: bool = False) -> list:
    """フォルダ直下をページングで全部列挙する（01_未仕分け・14.11 で共用）。

    `01_未仕分け` は種別で絞らずに取り、画像 / PDF / それ以外の振り分けは呼ぶ側で
    行う。そうしないと unsupported_type（人間が置いた別のもの）を記録できない。
    共有ドライブのフォルダを走査するとき（14.11）は `corpora="allDrives"` を付ける
    （`01` の列挙は従来どおり付けない＝quota・fields・pageSize を変えない）。
    `nextPageToken` が返り続ける異常時に無限ループしないよう、ページ数に上限を置く。
    """
    files = []
    token = ""
    for _page in range(LIST_MAX_PAGES):
        params = {
            "q": core.children_query(folder_id),
            "fields": "nextPageToken, files(id,name,mimeType)",
            "pageSize": 1000,
            "supportsAllDrives": True,
            "includeItemsFromAllDrives": True,
        }
        if corpora:
            params["corpora"] = "allDrives"
        if token:
            params["pageToken"] = token
        response = _call(lambda p=params: drive.files().list(**p).execute())
        files.extend(response.get("files") or [])
        token = str(response.get("nextPageToken") or "")
        if not token:
            break
    else:
        # 上限に達した（異常）。打ち切ったことを 1 行だけ残す（本処理は止めない）。
        print(
            f"[warn] 一覧のページが上限（{LIST_MAX_PAGES}）に達しました。"
            f"打ち切ります folder={str(folder_id)[:12]}"
        )
    return core.dedupe_files(files)


def _media_request(drive, file_id: str):
    """ダウンロード用の HttpRequest を作る（共有ドライブにも対応する）。

    なぜ `get_media` だけなのか（実測）: `files().get(..., alt="media")` は
    `alt` をメソッドの引数として受け取らず、URI が `?alt=json` のままになる
    （＝メタデータの JSON を取りに行く）。実機で JPG が unsupported_image に
    なったのはこれ。`get_media` なら URI が `?alt=media` になり、生データを取る。

    `supportsAllDrives` を知らない版のためのフォールバックだけ用意する
    （共有ドライブでは取れないことがあるが、マイドライブのファイルは取れる）。
    """
    try:
        return drive.files().get_media(fileId=file_id, supportsAllDrives=True)
    except TypeError:
        return drive.files().get_media(fileId=file_id)


def _read_all(request) -> bytes:
    """HttpRequest の中身を最後まで読んで bytes で返す。

    なぜ execute() ではないか: 生データの取得に `execute()` を使うと、環境や
    API の版によって戻り値が bytes にならない（dict などが返る）。実機で JPG が
    unsupported_image になった一因。MediaIoBaseDownload は HttpRequest が持つ
    http で直接 Range リクエストを送るので、JSON のデコードを通らない。
    """
    from googleapiclient.http import MediaIoBaseDownload

    buffer = io.BytesIO()
    downloader = MediaIoBaseDownload(buffer, request, chunksize=DOWNLOAD_CHUNK_SIZE)
    done = False
    while not done:
        # next_chunk() は (status, done) を返す。中身は buffer に書かれる。
        _, done = downloader.next_chunk()
    return buffer.getvalue()


def _download(ctx: _Ctx, file_id: str, name: str) -> Optional[bytes]:
    """ファイルの中身を取る。bytes でなければ None（01 に残し、次回再挑戦）。"""
    try:
        data = _call(lambda: _read_all(_media_request(ctx.drive, file_id)))
    except Exception as exc:  # noqa: BLE001 - 1 ファイルの失敗で実行を止めない
        _bump(ctx, "download_error")
        _log(
            ctx,
            "error",
            core.LOG_DOWNLOAD_ERROR,
            core.log_detail(file_id=file_id, name=name, extra=_exc_text(exc)),
        )
        return None

    # 型を確かめる。bytes でないものを _to_image に渡すと TypeError になり、
    # 「画像として開けない」＝ unsupported_image として 04_不明 に移されてしまう。
    # ダウンロードの失敗は 01 に残すのが正しい（次回再挑戦できる）。
    if not isinstance(data, bytes):
        _bump(ctx, "download_error")
        _log(
            ctx,
            "error",
            core.LOG_DOWNLOAD_ERROR,
            core.log_detail(
                file_id=file_id,
                name=name,
                extra=f"戻り値の型が bytes でない: {type(data).__name__}",
            ),
        )
        return None
    if not data:
        _bump(ctx, "download_error")
        _log(
            ctx,
            "error",
            core.LOG_DOWNLOAD_ERROR,
            core.log_detail(file_id=file_id, name=name, extra="中身が空 len=0"),
        )
        return None
    return data


def _to_image(data: bytes) -> tuple:
    """EXIF の回転を直し、長辺 1600px に縮小した PIL 画像にする。

    戻り値は (画像 or None, 理由)。開けない形式（HEIC 等）は (None, 例外の 1 行)
    を返し、呼ぶ側が _log に残して 04_不明 へ移す（捨てない）。

    理由まで返すのは、実機で JPG が開けなかったときに「なぜ開けなかったか」を
    _log だけで分かるようにするため（原因追跡に実行のやり直しが要らない）。
    """
    from PIL import Image, ImageOps

    try:
        image = Image.open(io.BytesIO(data))
        image.load()
        try:
            image = ImageOps.exif_transpose(image)
        except Exception:  # noqa: BLE001 - EXIF が壊れていても判定は続ける
            pass
        image = image.convert("RGB")

        width, height = image.size
        long_side = max(width, height)
        if long_side <= MAX_IMAGE_SIDE:
            return image, ""
        scale = MAX_IMAGE_SIDE / float(long_side)
        size = (max(1, round(width * scale)), max(1, round(height * scale)))
        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
        return image.resize(size, resample), ""
    except Exception as exc:  # noqa: BLE001 - 形式不明は「開けない」として扱う
        return None, core.safe_exc_text(exc)


def _pdf_first_page_text(data: bytes) -> str:
    """PDF の 1 ページ目からテキストを取る（取れなければ空文字）。

    なぜ 1 ページ目だけか: レシート・領収書は 1 枚（1 ページ）ものが大半。
    請求書の 2 ページ目以降は明細の続きで、判定（経費か・税込合計いくらか）を
    変えないことが多い。全ページを読むと抽出とトークンが増えるだけなので、
    1 ページ目に絞る。判定が決まらない PDF は 04_不明（または 05_手動確認）で
    人間が見る（14.2）。

    例外は握らない（壊れた PDF・暗号化は呼ぶ側が pdf_error にする）。
    """
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(data)
    try:
        page = document[0]
        try:
            text_page = page.get_textpage()
            try:
                return text_page.get_text_bounded() or ""
            finally:
                text_page.close()
        finally:
            page.close()
    finally:
        document.close()


def _pdf_first_page_image(data: bytes):
    """PDF の 1 ページ目を、長辺 MAX_IMAGE_SIDE 相当の PIL 画像にする。

    スキャン PDF（テキストが取れない）用。ページ寸法（pt）から倍率を出し、
    長辺を 1600px 相当に揃える（14.4。文字が読める範囲でトークンを抑える）。
    1 ページ目だけなのは _pdf_first_page_text と同じ理由。
    """
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(data)
    try:
        page = document[0]
        try:
            width, height = page.get_size()
            long_side = max(float(width), float(height))
            scale = MAX_IMAGE_SIDE / long_side if long_side > 0 else 1.0
            bitmap = page.render(scale=scale)
            try:
                # to_pil() はビットマップのメモリを共有する（コピーしない）。
                # close すると画像が壊れるので、close の前に convert("RGB") で
                # コピーを作る。この順序を入れ替えない。
                return bitmap.to_pil().convert("RGB")
            finally:
                bitmap.close()
        finally:
            page.close()
    finally:
        document.close()


def _content_hash_and_dup(ctx: _Ctx, data: bytes) -> tuple:
    """生バイトの SHA-256 と、同じ内容の既存番号（無ければ空）を返す。"""
    digest = core.content_hash(data)
    return digest, ctx.content_hashes.get(digest, "")


def _finish_content_dup(
    ctx: _Ctx, *, file_id: str, name: str, content_hash: str, existing_number: str
) -> None:
    """内容が同じファイルを 1 行残して `03_対象外` へ移す（14.10 の①）。

    なぜ行を作るか: 「見たが対象外にした」ことをシートに残すため。黙って
    `03_対象外` に置くと、なぜそこにあるか分からなくなる。
    AI は見ていないので ai_judged は書かず、`dup_content`（info）だけを残す。
    通知はしない（フェーズ1は通知そのものをしない。フェーズ2でもここは通知しない）。
    """
    result = core.content_dup_result(existing_number)
    # 移動 → 追記の順（14.8）。移動に失敗したらシートに書かない。
    # 内容重複の行は判定していないので I は空。年フォルダは B（受信日時）の年（4章）。
    year = core.folder_year("", ctx.seen_at)
    if not _move(
        ctx,
        file_id,
        core.FOLDER_EXCLUDED,
        current_name=core.FOLDER_UNSORTED,
        year=year,
    ):
        return
    if not _append_row(
        ctx,
        file_id=file_id,
        name=name,
        result=result,
        current_folder=core.FOLDER_EXCLUDED,
        content_hash=content_hash,
        log_judged=False,
    ):
        return

    _bump(ctx, core.LOG_DUP_CONTENT)
    _log(
        ctx,
        "info",
        core.LOG_DUP_CONTENT,
        core.log_detail(
            file_id=file_id,
            name=name,
            extra=(
                f"hash={content_hash[: core.HASH_LOG_CHARS]} "
                f"既存番号={existing_number}"
            ),
        ),
    )
    print(f"[ok] {name} → {core.FOLDER_EXCLUDED}（{existing_number}番と同じ内容）")


def _rename(
    ctx: _Ctx, *, file_id: str, old_name: str, new_name: str
) -> str:
    """Drive 上のファイル名を変える（14.2）。戻り値は**実際の名前**。

    判定がそろっているときだけ呼ぶ（呼ぶ側が `core.receipt_filename` で作る）。
    失敗しても処理は止めない（移動・追記は続ける）。そのときは旧名のまま返す。
    """
    if not new_name or new_name == old_name:
        return old_name
    try:
        _call(
            lambda: ctx.drive.files()
            .update(
                fileId=file_id,
                body={"name": new_name},
                fields="id,name",
                supportsAllDrives=True,
            )
            .execute()
        )
    except Exception as exc:  # noqa: BLE001 - 名前が変えられなくても処理は続ける
        _log(
            ctx,
            "warn",
            core.LOG_RENAME_FAILED,
            f"file_id={file_id} old={old_name} {_exc_text(exc)}",
        )
        print(f"[warn] リネームできません {old_name} → {new_name}: {_exc_text(exc)}")
        return old_name

    _log(
        ctx,
        "info",
        core.LOG_RENAMED,
        f"file_id={file_id} old={old_name} new={new_name}",
    )
    return new_name


def _judge_and_finish(
    ctx: _Ctx,
    *,
    file_id: str,
    name: str,
    generate,
    content_hash: str = "",
    mime: str = "",
) -> None:
    """判定 → リネーム → 近似重複 → 移動 → 採番・追記（14.2・14.10）。

    `generate` は引数なしで (正規化した判定, パースに失敗したか) を返す関数。
    モデルの呼び出し失敗（OOM・タイムアウト）は「不明」に倒さず 01 に残す。
    """
    try:
        result, parse_failed = generate()
    except Exception as exc:  # noqa: BLE001 - モデルの失敗で実行を止めない
        _bump(ctx, "ai_error")
        _log(
            ctx,
            "error",
            core.LOG_AI_ERROR,
            core.log_detail(file_id=file_id, name=name, extra=_exc_text(exc)),
        )
        return
    if parse_failed:
        _bump(ctx, "ai_parse_error")
        _log(
            ctx,
            "error",
            core.LOG_AI_PARSE_ERROR,
            core.log_detail(file_id=file_id, name=name),
        )

    # 外貨の書類で **H に金額が入らなかった**行は、金額を確定できていない（5.2・14.3）。
    # 換算額が印字されていれば H に入っていて amount は None でないため、ここでは
    # 出さない（「確定できなかった」と誤解されるログを増やさない）。`currency` が
    # 空でも reason に外貨の痕跡があれば同じく出す（`currency=?`）。
    if core.foreign_amount_missing(result):
        _bump(ctx, core.LOG_FOREIGN_CURRENCY)
        _log(
            ctx,
            "warn",
            core.LOG_FOREIGN_CURRENCY,
            core.log_detail(
                file_id=file_id,
                name=name,
                extra=(
                    "currency="
                    f"{core.foreign_currency_label(result.get('currency'))}"
                ),
            ),
        )

    # 判定がそろっていれば、Drive 上でファイル名を `YYYY-MM-DD_店名_金額円.ext` に
    # 変える（14.2）。取引日・店名・金額のどれかが読めなければ**元の名前のまま**。
    # 失敗しても処理は続ける（C には実際の名前＝旧名を書く）。
    new_name = core.receipt_filename(
        name,
        date=result.get("date"),
        vendor=result.get("vendor"),
        amount=result.get("amount"),
        mime=mime,
    )
    if new_name:
        name = _rename(ctx, file_id=file_id, old_name=name, new_name=new_name)

    # 近似重複（金額・日付・店名）は**移動の前**に見る（14.10 の②）。
    # 一致したら、経費／不明 は 不明・E=手動確認 で 05_手動確認 へ回す。
    # **対象外は昇格しない**（E・F は 対象外 のまま G に 1 文だけ足す）。モデルが
    # 正しく対象外にしたものを手作業に戻さないため（手動確認は通知対象外で静かに溜まる）。
    # 移動の後にすると、いったん 02_経費 へ動かしたものを移し直すことになる。
    suspect = core.find_near_duplicate(
        ctx.sheet_rows,
        amount=result.get("amount"),
        date=result.get("date"),
        vendor=result.get("vendor"),
    )
    state = ""
    folder = core.folder_for_verdict(result["verdict"])
    promote = suspect is not None and result["verdict"] != core.VERDICT_EXCLUDED
    if suspect is not None:
        result = core.mark_duplicate_suspect(
            result, suspect["number"], promote=promote
        )
        if promote:
            folder = core.FOLDER_MANUAL
            state = core.STATE_MANUAL

    # 判定に応じて移動。失敗したらシートに書かない（14.8）。
    # 02_経費 / 03_対象外 は年フォルダ（YYYY）の直下に置く（4章）。年は取引日（I）、
    # 空なら受信日時（B）の年。
    year = ""
    if core.needs_year_folder(folder):
        year = core.folder_year(result.get("date"), ctx.seen_at)
    if not _move(
        ctx, file_id, folder, current_name=core.FOLDER_UNSORTED, year=year
    ):
        return

    # 採番して 1 行追記。
    if not _append_row(
        ctx,
        file_id=file_id,
        name=name,
        result=result,
        current_folder=folder,
        content_hash=content_hash,
        state=state,
    ):
        return

    if suspect is not None:
        _bump(ctx, core.LOG_DUP_SUSPECT)
        extra = (
            f"既存番号={suspect['number']} 金額={suspect['amount']} "
            f"日付={suspect['date']}"
        )
        if not promote:
            extra = f"{extra} 昇格なし"  # 対象外のまま（14.10）
        _log(
            ctx,
            "info",
            core.LOG_DUP_SUSPECT,
            core.log_detail(file_id=file_id, name=name, extra=extra),
        )


def _log_pdf_error(ctx: _Ctx, *, file_id: str, name: str, extra: str) -> None:
    """pdf_error を記録する。_log へは同じ file_id につき初回だけ書く。

    なぜ初回だけか: 壊れた・暗号化された PDF は 01 に残す設計（次回再挑戦）なので、
    毎回書くと 1 日 2 回の実行で同じ行が増え続ける。件数（counts）は毎回数える。
    """
    _bump(ctx, "pdf_error")
    if file_id in ctx.logged_pdf_errors:
        return
    _log(
        ctx,
        "error",
        core.LOG_PDF_ERROR,
        core.log_detail(file_id=file_id, name=name, extra=extra),
    )
    ctx.logged_pdf_errors.add(file_id)


def _handle_pdf(ctx: _Ctx, *, file_id: str, name: str) -> None:
    """PDF を「テキスト抽出 → だめなら 1 ページ目を画像化」で判定する（14.2）。

    テキストが十分（core.pdf_route == "text"）なら**画像化しない**。文字が潰れず、
    画像トークンも付かないので速く正確になる。スキャン PDF だけ画像にする。
    抽出・画像化の失敗は pdf_error にしてファイルを 01 に残す（次回再挑戦）。
    ダウンロード直後に内容ハッシュを見て、完全一致ならモデルを動かさない（14.10）。
    """
    data = _download(ctx, file_id, name)
    if data is None:
        return

    # 内容ハッシュ（PDF はファイルのバイト）で完全一致を見る（14.10 の①）。
    # 抽出・画像化より先に見るので、同じ PDF の 2 枚目はモデルを動かさない。
    digest, existing_number = _content_hash_and_dup(ctx, data)
    if existing_number:
        _finish_content_dup(
            ctx,
            file_id=file_id,
            name=name,
            content_hash=digest,
            existing_number=existing_number,
        )
        return

    try:
        text = _pdf_first_page_text(data)
    except Exception as exc:  # noqa: BLE001 - 壊れた PDF は 01 に残す
        _log_pdf_error(
            ctx, file_id=file_id, name=name, extra=f"抽出に失敗 {_exc_text(exc)}"
        )
        return

    if core.pdf_route(text) == core.PDF_ROUTE_TEXT:
        _bump(ctx, "pdf_text")
        _judge_and_finish(
            ctx,
            file_id=file_id,
            name=name,
            generate=lambda: ctx.judge.judge_text(text),
            content_hash=digest,
            mime=core.MIME_PDF,
        )
        return

    try:
        image = _pdf_first_page_image(data)
    except Exception as exc:  # noqa: BLE001 - 画像化できない PDF も 01 に残す
        _log_pdf_error(
            ctx, file_id=file_id, name=name, extra=f"画像化に失敗 {_exc_text(exc)}"
        )
        return

    _bump(ctx, "pdf_image")
    _judge_and_finish(
        ctx,
        file_id=file_id,
        name=name,
        generate=lambda: ctx.judge.judge(image),
        content_hash=digest,
        mime=core.MIME_PDF,
    )


def _year_folder_failed(
    ctx: _Ctx,
    *,
    file_id: str,
    name: str,
    parent_name: str,
    year: str,
    exc: BaseException,
) -> str:
    """年フォルダを作れなかったことを warn で残し、空文字（＝親の直下へ）を返す。

    同じ (親, 年) で毎回 warn を出さない（実行内 1 回）。移動自体は成功として扱い、
    ファイルは親（02_経費 / 03_対象外）の直下に置く（4章）。
    """
    ctx.year_folder_failures.add((parent_name, year))
    reason = _exc_text(exc)
    _log(
        ctx,
        "warn",
        core.LOG_YEAR_FOLDER_FAILED,
        core.log_detail(
            file_id=file_id,
            name=name,
            extra=f"year={year} parent={parent_name} {reason}",
        ),
    )
    print(
        f"[warn] 年フォルダ {parent_name}/{year} を作れません: {reason}"
        "（親の直下へ移す）"
    )
    return ""


def _year_folder_id(
    ctx: _Ctx,
    *,
    file_id: str,
    name: str,
    parent_name: str,
    parent_id: str,
    year: str,
) -> str:
    """`02_経費/YYYY` などの年フォルダの ID を返す（無ければ作る）。4章。

    1 実行内で同じ (親, 年) は 1 回だけ探す（結果も失敗もキャッシュする）。
    作れない・探せないときは空文字を返し、呼ぶ側は親の直下へ移す。
    """
    key = (parent_name, year)
    if key in ctx.year_folders:
        return ctx.year_folders[key]
    if key in ctx.year_folder_failures:
        return ""

    # (1) 既にあるか（共有ドライブの中も見るので corpora を付ける）
    try:
        response = _call(
            lambda: ctx.drive.files()
            .list(
                q=core.year_folder_query(parent_id, year),
                fields="files(id,name)",
                pageSize=10,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
                corpora="allDrives",
            )
            .execute()
        )
    except Exception as exc:  # noqa: BLE001 - 年フォルダが無くても移動は続ける
        return _year_folder_failed(
            ctx,
            file_id=file_id,
            name=name,
            parent_name=parent_name,
            year=year,
            exc=exc,
        )
    files = response.get("files") or []
    if files:
        ctx.year_folders[key] = str(files[0]["id"])
        return ctx.year_folders[key]

    # (2) 無ければ作る（共有ドライブでも作れるように supportsAllDrives）
    try:
        created = _call(
            lambda: ctx.drive.files()
            .create(
                body={
                    "name": year,
                    "mimeType": core.MIME_FOLDER,
                    "parents": [parent_id],
                },
                fields="id",
                supportsAllDrives=True,
            )
            .execute()
        )
    except Exception as exc:  # noqa: BLE001 - 作れなくても親の直下へ移せばよい
        return _year_folder_failed(
            ctx,
            file_id=file_id,
            name=name,
            parent_name=parent_name,
            year=year,
            exc=exc,
        )

    folder_id = str((created or {}).get("id") or "")
    if not folder_id:
        return _year_folder_failed(
            ctx,
            file_id=file_id,
            name=name,
            parent_name=parent_name,
            year=year,
            exc=RuntimeError("作成したフォルダの ID が返らない"),
        )
    ctx.year_folders[key] = folder_id
    return folder_id


def _move(
    ctx: _Ctx,
    file_id: str,
    target_name: str,
    *,
    current_name: Optional[str] = None,
    current_id: str = "",
    current_ids: Optional[list] = None,
    level: str = "error",
    name: str = "",
    year: str = "",
) -> bool:
    """親フォルダを付け替える。失敗したら move_error を残して False。

    `level` は失敗ログの種別。処理済みファイルを戻すだけの移動（dup_file_id）は
    `warn` にする（本人の置き場所の問題で、判定の失敗ではない）。
    `year` を渡すと、`02_経費` / `03_対象外` のときだけ**その年のサブフォルダ**へ
    移す（4章）。年フォルダを作れないときは親の直下へ移す（warn 済み）。
    `current_id` は「いま居る実際の親 ID」。年フォルダへ移したあとに戻すとき、
    名前（02_経費）から引くと年フォルダが親のまま残るので、実際の ID を渡す。
    `current_ids` は複数の親（再判定で 04/05 のどちらに居るか分からないとき。15.2）。
    """
    target_id = ctx.folders.get(target_name)
    if not target_id:
        _log(
            ctx,
            level,
            core.LOG_MOVE_ERROR,
            core.log_detail(
                file_id=file_id,
                name=name,
                extra=f"移動先「{target_name}」の ID が不明",
            ),
        )
        return False

    target_label = target_name
    if year and core.needs_year_folder(target_name):
        year_id = _year_folder_id(
            ctx,
            file_id=file_id,
            name=name,
            parent_name=target_name,
            parent_id=target_id,
            year=year,
        )
        if year_id:
            target_id = year_id
            target_label = f"{target_name}/{year}"

    remove_ids = [str(item) for item in (current_ids or []) if item]
    if not remove_ids:
        single = current_id or (ctx.folders.get(current_name) if current_name else "")
        if single:
            remove_ids = [single]
    if len(remove_ids) == 1 and remove_ids[0] == target_id:
        ctx.move_targets[file_id] = target_id
        return True

    params = {
        "fileId": file_id,
        "addParents": target_id,
        "fields": "id,parents",
        "supportsAllDrives": True,
    }
    if remove_ids:
        params["removeParents"] = ",".join(remove_ids)

    try:
        _call(lambda: ctx.drive.files().update(**params).execute())
        # 戻すときに使う「実際に居る親」。年フォルダならその ID を覚える。
        ctx.move_targets[file_id] = target_id
        return True
    except Exception as exc:  # noqa: BLE001 - 移動の失敗は記録して次のファイルへ
        _bump(ctx, "move_error")
        _log(
            ctx,
            level,
            core.LOG_MOVE_ERROR,
            core.log_detail(
                file_id=file_id,
                name=name,
                extra=f"to={target_label} {_exc_text(exc)}",
            ),
        )
        return False


def _move_to_manual(ctx: _Ctx, file_id: str, current_name: Optional[str]) -> bool:
    # 年フォルダへ移した直後なら、実際の親 ID（年フォルダ）を外す。
    return _move(
        ctx,
        file_id,
        core.FOLDER_MANUAL,
        current_name=current_name,
        current_id=ctx.move_targets.get(file_id, ""),
    )


def _relocate_duplicate(ctx: _Ctx, *, file_id: str, name: str) -> None:
    """D 列に既にあるファイルを、既存行の E に応じたフォルダへ移す（14.2・14.8）。

    なぜ移すか: 処理済みファイルを `01_未仕分け` に戻されると、毎回列挙されて
    `_log` が増え、`01` が荒れる。行は作らない（既にある）。
    既存行は実行頭に読んだ A2:R から引く（追加の読み取りはしない）。
    E が空・想定外・行が見つからないときは `05_手動確認`（勝手に経費へ入れない）。
    """
    row = core.find_row_by_file_id(ctx.sheet_rows, file_id)
    state = core.cell_text(row, 4) if row else ""
    number = core.cell_text(row, 0) if row else ""
    target = core.folder_for_state(state)
    # 年フォルダは 02_経費 / 03_対象外 だけ。年は既存行の I（取引日）、空なら B（受信日時）。
    year = ""
    if core.needs_year_folder(target):
        year = core.folder_year(
            core.cell_text(row, 8) if row else "",
            core.cell_text(row, 1) if row else "",
        )

    if _move(
        ctx,
        file_id,
        target,
        current_name=core.FOLDER_UNSORTED,
        level="warn",
        name=name,
        year=year,
    ):
        # 同じ file_id につき初回だけ（毎回の移動で _log を増やさない）。
        if file_id not in ctx.logged_moved_dups:
            # 年フォルダを作れなかったときは親の直下に居る（実際の置き場を書く）。
            where = target
            if (
                year
                and core.needs_year_folder(target)
                and (target, year) not in ctx.year_folder_failures
            ):
                where = f"{target}/{year}"
            _log(
                ctx,
                "info",
                core.LOG_DUP_FILE_MOVED,
                core.log_detail(
                    file_id=file_id,
                    name=name,
                    extra=f"移動先={where} 既存番号={number or '-'}",
                ),
            )
            ctx.logged_moved_dups.add(file_id)
        return
    # 移動に失敗したら 01 に残す（次回の実行で再挑戦）。記録は _move が warn で残す。


def _return_to_unsorted(
    ctx: _Ctx, file_id: str, current_name: Optional[str]
) -> None:
    """シートに書けなかったファイルを 01 に戻す（best effort）。

    戻せなければ 05_手動確認 へ移す。行が無いまま 01 以外に置くと、
    次回の列挙に出ず、誰も気づかないまま消える。
    年フォルダ（02_経費/YYYY）へ移したあとでも、**実際の親 ID** を外して戻す。
    """
    current_id = ctx.move_targets.get(file_id, "")
    if _move(
        ctx,
        file_id,
        core.FOLDER_UNSORTED,
        current_name=current_name,
        current_id=current_id,
    ):
        return
    _move_to_manual(ctx, file_id, current_name)


# ==== 判定（モデル） ====


class _Judge:
    """1 件（画像 1 枚 または PDF の抽出テキスト）を判定する。

    モデルは実行あたり 1 回だけロードする。モデル ID は**プロファイルごとの定数**
    として渡される（今は両方 7B。32B は保留。14.4）。別モデル・API に替えるときは、
    このクラスの load / judge / judge_text だけ差し替える（呼ぶ側は core の
    契約しか知らない。14.4）。
    """

    def __init__(self, model_id: str = MODEL_FATHER) -> None:
        self.model_id = model_id
        self._model = None
        self._processor = None
        self._torch = None

    def load(self) -> None:
        if self._model is not None:
            return

        # HF_HOME は transformers を import する前に決める。
        os.environ.setdefault("HF_HOME", HF_CACHE)
        import torch
        from transformers import AutoProcessor, Qwen2_5_VLForConditionalGeneration

        print(
            f"[info] {self.model_id} を読み込む"
            "（初回はダウンロードで数分かかる）"
        )
        self._model = Qwen2_5_VLForConditionalGeneration.from_pretrained(
            self.model_id,
            torch_dtype=torch.bfloat16,
            device_map="auto",
            cache_dir=HF_CACHE,
        )
        self._processor = AutoProcessor.from_pretrained(
            self.model_id, cache_dir=HF_CACHE
        )
        self._torch = torch

        # 落としたモデルをボリュームに残す。commit しないと次回また落とす。
        try:
            hf_volume.commit()
        except Exception as exc:  # noqa: BLE001 - commit 失敗で判定は止めない
            print(f"[warn] ボリュームの commit に失敗: {_exc_text(exc)}")

    def judge(self, image) -> tuple:
        """画像 1 枚を判定し、(正規化した判定, パースに失敗したか) を返す。"""
        return self._judge_with(lambda retry: self._generate(image, retry=retry))

    def judge_text(self, text: str) -> tuple:
        """PDF から抽出したテキストを判定する（画像化しない経路）。"""
        return self._judge_with(lambda retry: self._generate_text(text, retry=retry))

    def judge_rejudge(
        self, context: str, *, image=None, pdf_text: str = ""
    ) -> tuple:
        """再判定（返信を踏まえた判定し直し。15.2）。戻り値は judge と同じ。"""
        modality = (
            core.PDF_ROUTE_TEXT if image is None else core.PDF_ROUTE_IMAGE
        )
        return self._judge_with(
            lambda retry: self._generate_rejudge(
                context, modality=modality, image=image,
                pdf_text=pdf_text, retry=retry,
            )
        )

    @property
    def loaded(self) -> bool:
        """この実行でモデルをロード済みか（通知の一言を AI に頼むかの判断。15.1）。"""
        return self._model is not None

    def comment(self, reason: str) -> str:
        """通知の一言を 1 文だけ作る（15.1）。使えなければ空文字。

        モデル未ロードのときは呼ばない（新着 0 件の実行でロードしない）。
        """
        if self._model is None:
            return ""
        messages = [
            {
                "role": "system",
                "content": [{"type": "text", "text": COMMENT_SYSTEM_PROMPT}],
            },
            {
                "role": "user",
                "content": [{"type": "text", "text": str(reason or "")}],
            },
        ]
        try:
            text = self._run(messages)
        except Exception:  # noqa: BLE001 - 文面の都合で通知を止めない
            return ""
        return " ".join(str(text or "").split())[:80]

    def _judge_with(self, generate) -> tuple:
        """JSON が壊れていたら 1 回だけ再試行し、だめなら「不明」に倒す。

        生成そのものの失敗（OOM・タイムアウト）は例外で呼ぶ側へ投げる
        （「不明」に倒さない。AI が見ていないものを人間に聞かない）。
        """
        text = generate(retry=False)
        parsed = core.parse_model_output(text)
        if parsed is None:
            print("[warn] AI の応答が JSON として読めない。1 回だけ再試行する")
            text = generate(retry=True)
            parsed = core.parse_model_output(text)
        if parsed is None:
            return core.unknown_result(), True
        return core.normalize_result(parsed), False

    def _generate(self, image, *, retry: bool) -> str:
        self.load()
        messages = core.build_messages(retry=retry)
        # core は画像を持たない。プレースホルダに実物を差し込むのはここ。
        for item in messages[-1]["content"]:
            if item.get("type") == "image":
                item["image"] = image
        return self._run(messages)

    def _generate_text(self, pdf_text: str, *, retry: bool) -> str:
        self.load()
        messages = core.build_messages(
            modality=core.PDF_ROUTE_TEXT, pdf_text=pdf_text, retry=retry
        )
        return self._run(messages)

    def _generate_rejudge(
        self, context: str, *, modality: str, image, pdf_text: str, retry: bool
    ) -> str:
        self.load()
        messages = core.build_rejudge_messages(
            context=context,
            modality=modality,
            pdf_text=pdf_text,
            retry=retry,
        )
        if image is not None:
            for item in messages[-1]["content"]:
                if item.get("type") == "image":
                    item["image"] = image
        return self._run(messages)

    def _run(self, messages: list) -> str:
        from qwen_vl_utils import process_vision_info

        text = self._processor.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True
        )
        image_inputs, video_inputs = process_vision_info(messages)
        # テキスト経路は画像が無い。images/videos を渡さずにテキストだけで動かす。
        kwargs = {"text": [text], "padding": True, "return_tensors": "pt"}
        if image_inputs:
            kwargs["images"] = image_inputs
        if video_inputs:
            kwargs["videos"] = video_inputs
        inputs = self._processor(**kwargs).to(self._model.device)

        with self._torch.inference_mode():
            generated = self._model.generate(
                **inputs, max_new_tokens=512, do_sample=False
            )
        trimmed = [
            output[len(prompt):]
            for prompt, output in zip(inputs.input_ids, generated)
        ]
        return self._processor.batch_decode(
            trimmed, skip_special_tokens=True, clean_up_tokenization_spaces=False
        )[0]


# ==== 1 ファイルの処理 ====


def _handle_file(ctx: _Ctx, file: dict) -> None:
    """1 ファイルを処理する。失敗しても例外を外へ出さない（次のファイルを止めない）。"""
    file_id = str(file.get("id") or "").strip()
    name = str(file.get("name") or "")
    mime = str(file.get("mimeType") or "")
    if not file_id:
        return

    # (1) D 列に同じ file_id があれば行は作らない。**既存行の E に応じたフォルダへ移す**
    #     （14.2・14.8）。処理済みファイルを 01 に戻されても、毎回列挙して _log が
    #     増え続けないようにする。記録は同じ file_id につき初回だけ。
    if file_id in ctx.d_ids:
        _bump(ctx, "dup_file_id")
        if file_id not in ctx.logged_dups:
            _log(
                ctx,
                "info",
                core.LOG_DUP_FILE_ID,
                core.log_detail(file_id=file_id, name=name, extra=f"mime={mime}"),
            )
            ctx.logged_dups.add(file_id)
        _relocate_duplicate(ctx, file_id=file_id, name=name)
        return

    # (2) PDF は 2 段で判定する（テキスト抽出 → だめなら 1 ページ目を画像化）。
    if mime == core.MIME_PDF:
        _handle_pdf(ctx, file_id=file_id, name=name)
        return

    # (3) 画像以外は動かさない（人間が置いたものかもしれない）。
    if not mime.startswith("image/"):
        _bump(ctx, "unsupported_type")
        # 01 に残るので毎回列挙される。記録は同じ file_id につき初回だけ。
        if file_id not in ctx.logged_unsupported:
            _log(
                ctx,
                "warn",
                core.LOG_UNSUPPORTED_TYPE,
                core.log_detail(file_id=file_id, name=name, extra=f"mime={mime}"),
            )
            ctx.logged_unsupported.add(file_id)
        return

    # (4) ダウンロード。失敗したら 01 に残す（次回再挑戦）。
    data = _download(ctx, file_id, name)
    if data is None:
        return

    # (5) 内容ハッシュ（生バイトの SHA-256）で完全一致を見る（14.10 の①）。
    # 画像を開く前に見るので、同じ画像の 2 枚目はデコードも判定もしない。
    digest, existing_number = _content_hash_and_dup(ctx, data)
    if existing_number:
        _finish_content_dup(
            ctx,
            file_id=file_id,
            name=name,
            content_hash=digest,
            existing_number=existing_number,
        )
        return

    # (6) 画像として開けない形式（HEIC 等）は判定せず 04_不明 へ。捨てない。
    image, image_error = _to_image(data)
    if image is None:
        _bump(ctx, "unsupported_image")
        # 何が届いて何バイトだったかを残す。次に別の原因で落ちたとき、
        # 「取れていない」のか「形式が違う」のかを _log だけで切り分けられる。
        _log(
            ctx,
            "warn",
            core.LOG_UNSUPPORTED_IMAGE,
            core.log_detail(
                file_id=file_id,
                name=name,
                extra=(
                    f"mime={mime} type={type(data).__name__} len={len(data)}"
                    + (f" detail={image_error}" if image_error else "")
                ),
            ),
        )
        _move(ctx, file_id, core.FOLDER_UNKNOWN, current_name=core.FOLDER_UNSORTED)
        return

    # (7)〜(9) AI 判定 → 近似重複の確認 → 移動 → 採番・追記（共通処理）。
    # 呼び出し自体の失敗は「不明」に倒さず 01 に残す（次回再挑戦）。
    _judge_and_finish(
        ctx,
        file_id=file_id,
        name=name,
        generate=lambda: ctx.judge.judge(image),
        content_hash=digest,
        mime=mime,
    )


def _mark_manual(ctx: _Ctx, index: Optional[int], name: str) -> bool:
    """追記した行の E を 手動確認 に更新する（Modal が E を書く唯一の例外）。

    O（更新日時）も一緒に更新する。行番号が取れないときは何もできないので、
    その旨を残して False を返す。
    """
    if index is None:
        print(f"[warn] 追記した行番号が取れないため E を更新できません: {name}")
        return False
    sheet_row = index + 2
    data = [
        {
            "range": f"{core.SHEET_RECEIPTS}!E{sheet_row}",
            "values": [[core.STATE_MANUAL]],
        },
        {
            "range": f"{core.SHEET_RECEIPTS}!O{sheet_row}",
            "values": [[core.format_jst(_now())]],
        },
    ]

    def call():
        return (
            ctx.sheets.spreadsheets()
            .values()
            .batchUpdate(
                spreadsheetId=ctx.sheet_id,
                body={"valueInputOption": "RAW", "data": data},
            )
            .execute()
        )

    try:
        _call(call)
        return True
    except Exception as exc:  # noqa: BLE001 - 更新の失敗は残して続ける
        print(f"[error] E を手動確認に更新できません（{sheet_row} 行目）: {_exc_text(exc)}")
        return False


def _read_ab(ctx: _Ctx) -> list:
    response = _values_get(ctx.sheets, ctx.sheet_id, f"{core.SHEET_RECEIPTS}!A2:B")
    return response.get("values") or []


def _append_row(
    ctx: _Ctx,
    *,
    file_id: str,
    name: str,
    result: dict,
    current_folder: str,
    content_hash: str = "",
    state: str = "",
    log_judged: bool = True,
) -> bool:
    """採番して 1 行追記し、書けたかを読み直して確かめる（11.2）。

    戻り値は「追記して検証まで通ったか」。呼ぶ側は、通ったときだけ
    重複の記録（`dup_content` / `dup_suspect`）を書く。
    `content_hash` は R 列（14.10）、`state` は E の上書き（近似重複の手動確認）。
    `log_judged=False` は AI が見ていない行（内容ハッシュの一致）で使う。
    """
    verdict = result["verdict"]

    # 同期できていない月のまま採番すると、先月の続きの番号が振られる。
    # 通常は実行頭の同期で必ず当月になるので、ここは防御（同期が失敗した場合）。
    if ctx.meta.get("month") != ctx.today_month:
        _bump(ctx, "stale_month")
        _log(
            ctx,
            "error",
            core.LOG_STALE_MONTH,
            core.log_detail(
                file_id=file_id,
                name=name,
                extra=f"meta_month={ctx.meta.get('month')} today={ctx.today_month}",
            ),
        )
        _move_to_manual(ctx, file_id, current_folder)
        return False

    number = core.next_seq(ctx.meta.get("seq"))
    if number is None:
        # 999 を超えたら止める。翌月に繰り越さない（11.2）。
        _bump(ctx, "seq_exhausted")
        _log(
            ctx,
            "error",
            core.LOG_SEQ_EXHAUSTED,
            core.log_detail(
                file_id=file_id, name=name, extra=f"seq={ctx.meta.get('seq')}"
            ),
        )
        _move_to_manual(ctx, file_id, current_folder)
        return False

    row = core.build_row(
        number=number,
        seen_at=ctx.seen_at,
        filename=name,
        file_id=file_id,
        result=result,
        updated_at=core.format_jst(_now()),
        content_hash=content_hash,
        state=state,
    )

    # (a) _meta に先書き（追記より先。番号を二重に使わないため）
    try:
        _write_meta_slot(ctx, ctx.today_month, number)
    except Exception as exc:  # noqa: BLE001 - 書けなければ追記しない
        _bump(ctx, "write_error")
        _log(
            ctx,
            "error",
            core.LOG_WRITE_ERROR,
            f"_meta を更新できません {_exc_text(exc)} {core.planned_row_detail(row)}",
        )
        _return_to_unsorted(ctx, file_id, current_folder)
        return False
    ctx.meta["seq"] = number

    # (b) 1 行追記（RAW）。
    # 注意: append は冪等ではない。5xx で再試行して 2 行入ることがあるが、
    #       その場合は (c) の検証が同月の重複を検出し、E を手動確認にする。
    def append_call():
        return (
            ctx.sheets.spreadsheets()
            .values()
            .append(
                spreadsheetId=ctx.sheet_id,
                range=f"{core.SHEET_RECEIPTS}!A:R",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": [row]},
            )
            .execute()
        )

    try:
        response = _call(append_call)
    except Exception as exc:  # noqa: BLE001 - 追記の失敗はファイルを戻す
        _bump(ctx, "write_error")
        _log(
            ctx,
            "error",
            core.LOG_WRITE_ERROR,
            f"追記に失敗 {_exc_text(exc)} {core.planned_row_detail(row)}",
        )
        _return_to_unsorted(ctx, file_id, current_folder)
        return False

    # (c) A・B を読み直して「自分の番号がちょうど 1 件・追記位置と一致」を検証
    index = core.parse_appended_index(
        (response.get("updates") or {}).get("updatedRange")
    )
    warning = ""
    try:
        rows = _read_ab(ctx)
    except Exception as exc:  # noqa: BLE001 - 読めないなら検証できない
        rows = None
        detail = f"追記後の読み直しに失敗 {_exc_text(exc)}"
    if rows is not None:
        ok, detail, warning = core.verify_seq(
            rows, number=number, month=ctx.today_month, appended_index=index
        )
    else:
        ok = False

    if not ok:
        _bump(ctx, "seq_verify_failed")
        _log(
            ctx,
            "error",
            core.LOG_SEQ_VERIFY_FAILED,
            f"{detail} {core.planned_row_detail(row)}",
        )
        # 行は消さない。E を手動確認にして人間に見せる（11.2 の 5）。
        _mark_manual(ctx, index, name)
        _move_to_manual(ctx, file_id, current_folder)
        return False

    # 他の番号の重複は致命にしない（自分の行は壊れていない）。記録は実行内 1 回。
    if warning and not ctx.seq_dup_warned:
        ctx.seq_dup_warned = True
        print(f"[warn] {warning}（採番は続ける）")
        _log(ctx, "warn", core.LOG_SEQ_VERIFY_FAILED, warning)

    ctx.d_ids.add(file_id)
    # 同じ実行の次のファイルが R 列・近似重複で拾えるように、足した行を覚える。
    core.remember_content_hash(ctx.content_hashes, content_hash, row[0])
    ctx.sheet_rows.append(row)
    _bump(ctx, _VERDICT_COUNT_KEY.get(verdict, "unknown"))
    if log_judged:
        # confidence は判定に使わないが、監査用に _log へ残す（14.3）。
        _log(
            ctx,
            "info",
            core.LOG_AI_JUDGED,
            core.log_detail(
                file_id=file_id,
                name=name,
                extra=(
                    f"番号={number} 判定={verdict} 金額={row[7] or '-'} "
                    f"ai_confidence={float(result.get('confidence') or 0.0):.2f}"
                ),
            ),
        )
    print(f"[ok] {name} → {current_folder} #{number}（{verdict}）")
    return True


# ==== フェーズ2: 再判定・通知（15章）====

# 再判定で「不明」が続いたら手動確認に落とす回数は core.REJUDGE_MAX_N を使う
# （15.2・6章。値の正は core の 1 か所で、文面の「3回」と二重管理しない。15.1）。
# 通知に列挙する上限。11 件目以降は「ほか N 件」（15.1）。
NOTIFY_MAX_ITEMS = 10
# 無返信の打ち切り: この回数**以上**送っていて返信が無い行は列挙せず手動確認へ（15.1）。
# （初回＋再質問 2 回で 3 通目に当たる。E=手動確認 にする経路はこの他に
#   再判定で N=3 になる経路がある。15.2）
NOTIFY_MAX_SENDS = 2
# AI の一言が使えないときの固定文（G の生文は使わない。15.1）。
NOTIFY_FIXED_COMMENT = "使い道を教えてください"
LINE_PUSH_URL = "https://api.line.me/v2/bot/message/push"
# 2 人以上に送るとき（宛先は配列。上限 500。通数は人数分）。15.1。
LINE_MULTICAST_URL = "https://api.line.me/v2/bot/message/multicast"
LINE_TIMEOUT_SEC = 30
# CSV は GAS のウェブアプリに渡す（サービスアカウントに容量が無いため。16.1）。
GAS_TIMEOUT_SEC = 60
# 一言を作るための指示（通知の文面用。判定のプロンプトとは別。15.1）。
COMMENT_SYSTEM_PROMPT = """あなたは経理担当者です。渡された所見を、本人への短い確認の 1 文
（40 文字以内）にしてください。質問だけを書き、前置き・あいさつ・番号・金額は書かず、
1 行だけ出力してください。"""


def _write_row_values(ctx: _Ctx, sheet_row: int, values: dict) -> bool:
    """行の指定列だけを 1 回の batchUpdate で書く（再判定・通知。15.1・15.2）。

    列は `{"E": "完了", "O": "..."}` のように渡す。失敗は `write_error` を残して False。
    """
    if not values:
        return True

    data = [
        {
            "range": f"{core.SHEET_RECEIPTS}!{column}{sheet_row}",
            "values": [[value]],
        }
        for column, value in values.items()
    ]

    def call():
        return (
            ctx.sheets.spreadsheets()
            .values()
            .batchUpdate(
                spreadsheetId=ctx.sheet_id,
                body={"valueInputOption": "RAW", "data": data},
            )
            .execute()
        )

    try:
        _call(call)
        return True
    except Exception as exc:  # noqa: BLE001 - 書けなくても次の行へ
        _bump(ctx, "write_error")
        _log(
            ctx,
            "error",
            core.LOG_WRITE_ERROR,
            f"行 {sheet_row} を更新できません {_exc_text(exc)}",
        )
        return False


def _read_row_state(ctx: _Ctx, sheet_row: int) -> tuple:
    """書き込み直前に E と L を読み直す（14.7・15.2）。

    戻り値は (E, L)。GAS が返信を書いた直後なら L が変わっている。
    """
    response = _values_get(
        ctx.sheets, ctx.sheet_id, f"{core.SHEET_RECEIPTS}!E{sheet_row}:L{sheet_row}"
    )
    rows = response.get("values") or []
    row = rows[0] if rows else []
    return core.cell_text(row, 0), core.cell_text(row, 7)


def _image_gone(
    ctx: _Ctx, *, sheet_row: int, number: str, file_id: str, reason: str
) -> None:
    """D のファイルが消えている・読めない（15.2）。E=手動確認 にして次の行へ。"""
    _bump(ctx, core.LOG_IMAGE_GONE)
    _log(
        ctx,
        "error",
        core.LOG_IMAGE_GONE,
        f"number={number} file_id={file_id[: core.HASH_LOG_CHARS]} {reason}",
    )
    _write_row_values(ctx, sheet_row, {"E": core.STATE_MANUAL})


def _rejudge_input(
    ctx: _Ctx, *, sheet_row: int, number: str, file_id: str
):
    """再判定の材料（画像 or PDF の抽出テキスト）を取る。読めなければ image_gone。"""
    try:
        meta = _call(
            lambda: ctx.drive.files()
            .get(
                fileId=file_id,
                fields="id,name,mimeType",
                supportsAllDrives=True,
            )
            .execute()
        )
        mime = str((meta or {}).get("mimeType") or "")
    except Exception as exc:  # noqa: BLE001 - 消えた・見えない
        _image_gone(
            ctx,
            sheet_row=sheet_row,
            number=number,
            file_id=file_id,
            reason=f"メタデータを取れません {_exc_text(exc)}",
        )
        return None

    try:
        data = _call(lambda: _read_all(_media_request(ctx.drive, file_id)))
    except Exception as exc:  # noqa: BLE001 - 消えた・見えない
        _image_gone(
            ctx,
            sheet_row=sheet_row,
            number=number,
            file_id=file_id,
            reason=f"ダウンロードできません {_exc_text(exc)}",
        )
        return None
    if not isinstance(data, bytes) or not data:
        _image_gone(
            ctx,
            sheet_row=sheet_row,
            number=number,
            file_id=file_id,
            reason="中身が空",
        )
        return None

    if mime == core.MIME_PDF:
        try:
            text = _pdf_first_page_text(data)
        except Exception as exc:  # noqa: BLE001 - 壊れた PDF
            _image_gone(
                ctx,
                sheet_row=sheet_row,
                number=number,
                file_id=file_id,
                reason=f"PDF の抽出に失敗 {_exc_text(exc)}",
            )
            return None
        if core.pdf_route(text) == core.PDF_ROUTE_TEXT:
            return (core.PDF_ROUTE_TEXT, text)
        try:
            return (core.PDF_ROUTE_IMAGE, _pdf_first_page_image(data))
        except Exception as exc:  # noqa: BLE001 - 画像化できない PDF
            _image_gone(
                ctx,
                sheet_row=sheet_row,
                number=number,
                file_id=file_id,
                reason=f"PDF の画像化に失敗 {_exc_text(exc)}",
            )
            return None

    image, image_error = _to_image(data)
    if image is None:
        _image_gone(
            ctx,
            sheet_row=sheet_row,
            number=number,
            file_id=file_id,
            reason=f"画像を開けません {image_error}",
        )
        return None
    return (core.PDF_ROUTE_IMAGE, image)


def _move_rejudged(
    ctx: _Ctx, *, file_id: str, folder: str, year: str
) -> bool:
    """再判定の移動。いまの親が分からないので Drive から取って付け替える（15.2）。"""
    try:
        meta = _call(
            lambda: ctx.drive.files()
            .get(fileId=file_id, fields="id,parents", supportsAllDrives=True)
            .execute()
        )
        parents = [str(item) for item in ((meta or {}).get("parents") or [])]
    except Exception as exc:  # noqa: BLE001 - 親が読めないと移動できない
        _bump(ctx, "move_error")
        _log(
            ctx,
            "error",
            core.LOG_MOVE_ERROR,
            core.log_detail(
                file_id=file_id, extra=f"parents を読めません {_exc_text(exc)}"
            ),
        )
        return False
    return _move(ctx, file_id, folder, current_ids=parents, year=year)


def _rejudge_row(ctx: _Ctx, *, index: int, row: list) -> None:
    """E=返信あり の 1 行を判定し直す（15.2）。"""
    sheet_row = index + 2
    number = core.cell_text(row, 0)
    file_id = core.cell_text(row, 3)
    reply = core.cell_text(row, 11)  # L
    n = core.coerce_int(core.cell_text(row, 13), 0)  # N
    # その行の番号が属する月＝B（受信日時）の JST YYYYMM（15.4）。番号は月ごとに
    # 1 に戻るので、手動確認の理由は (月, 番号) で持つ。B が読めないときは
    # 通知側（_notify）と同じく今日の月に寄せる。
    month = core.parse_sheet_month(core.cell_text(row, 1)) or ctx.today_month

    if not file_id:
        _image_gone(
            ctx,
            sheet_row=sheet_row,
            number=number,
            file_id="",
            reason="D（ファイル ID）が空",
        )
        return
    if not reply:
        # 9.6 の書き込み順（L → E）を守っていれば起きない（防御。15.2）。
        _bump(ctx, core.LOG_REJUDGE_ERROR)
        _log(ctx, "error", core.LOG_REJUDGE_ERROR, f"number={number} L 空")
        _write_row_values(ctx, sheet_row, {"E": core.STATE_MANUAL})
        return

    material = _rejudge_input(
        ctx, sheet_row=sheet_row, number=number, file_id=file_id
    )
    if material is None:
        return  # image_gone 済み（E=手動確認）
    modality, payload = material

    context = core.build_rejudge_context(
        number=number,
        verdict=row[5],
        reason=row[6],
        amount=row[7],
        date=row[8],
        vendor=row[9],
        n=n,
        reply=reply,
    )
    try:
        if modality == core.PDF_ROUTE_TEXT:
            result, _parse_failed = ctx.judge.judge_rejudge(
                context, pdf_text=payload
            )
        else:
            result, _parse_failed = ctx.judge.judge_rejudge(context, image=payload)
    except Exception as exc:  # noqa: BLE001 - 1 行の失敗で次へ
        _bump(ctx, core.LOG_REJUDGE_ERROR)
        _log(ctx, "error", core.LOG_REJUDGE_ERROR, f"number={number} {_exc_text(exc)}")
        return

    # 書き込み直前に E と L を読み直す（GAS の返信を巻き戻さない。14.7）。
    state, current_reply = _read_row_state(ctx, sheet_row)
    if state != core.STATE_REPLIED or current_reply != reply:
        return

    verdict = str(result.get("verdict") or core.VERDICT_UNKNOWN)
    now = core.format_jst(_now())
    if verdict in (core.VERDICT_EXPENSE, core.VERDICT_EXCLUDED):
        folder = core.folder_for_verdict(verdict)
        year = core.folder_year(
            result.get("date") or core.cell_text(row, 8),
            core.cell_text(row, 1),
        )
        if not _move_rejudged(ctx, file_id=file_id, folder=folder, year=year):
            return  # move_error。E は 返信あり のまま（次回再挑戦）
        amount = result.get("amount")
        values = {
            "F": verdict,
            "G": result.get("reason") or "",
            "I": result.get("date") or "",
            "J": result.get("vendor") or "",
            "K": result.get("category") or "",
            "O": now,
            "E": core.VERDICT_STATE[verdict],
        }
        if isinstance(amount, int) and not isinstance(amount, bool):
            values["H"] = amount
        elif core.foreign_result(result.get("currency"), result.get("reason")):
            # 外貨で円額を確定できなかった（amount が None）。**既存の H を空で
            # 上書きしない**（前回の円換算額を消すと、返信しても金額が失われる。
            # 15.2）。円の行は従来どおり空にする。
            pass
        else:
            values["H"] = ""
        if not _write_row_values(ctx, sheet_row, values):
            return
    else:
        n_next = n + 1
        # E=手動確認 に落ちる経路は 2 つ: ここ（N>=3）と、通知の打ち切り
        # （NOTIFY_MAX_SENDS 回送っても返信が無い）。15.1・15.2。
        manual = n_next >= core.REJUDGE_MAX_N
        values = {
            "G": result.get("reason") or "",
            "N": n_next,
            "O": now if manual else "",
            "E": core.STATE_MANUAL if manual else core.STATE_UNREPLIED,
        }
        if not _write_row_values(ctx, sheet_row, values):
            return
        if manual:
            ctx.manual_dropped.append(number)
            # 落ちた理由を残す（通知文と _log。15.1・15.4）。月までキーに入れる。
            ctx.manual_reason[(month, number)] = core.MANUAL_REASON_REASK
            _bump(ctx, "manual")

    _bump(ctx, "rejudged")
    _log(
        ctx,
        "info",
        core.LOG_REJUDGE_DONE,
        f"number={number} verdict={verdict} n={n}",
    )


def _rejudge_rows(ctx: _Ctx) -> None:
    """E=返信あり の行をすべて再判定する（①。15.2・15.3）。"""
    for index, row in enumerate(list(ctx.sheet_rows)):
        if core.cell_text(row, 4) != core.STATE_REPLIED:
            continue
        try:
            _rejudge_row(ctx, index=index, row=row)
        except Exception as exc:  # noqa: BLE001 - 1 行の失敗で次へ
            _bump(ctx, core.LOG_REJUDGE_ERROR)
            _log(
                ctx,
                "error",
                core.LOG_REJUDGE_ERROR,
                f"number={core.cell_text(row, 0)} {_exc_text(exc)}",
            )


def _notify_row_month(ctx: _Ctx, row: list) -> str:
    """その行の月（B の受信日時から作る YYYYMM。読めなければ当月。8.2）。"""
    return core.parse_sheet_month(core.cell_text(row, 1)) or ctx.today_month


def _notify_item_line(row: list, month: str = "", today_month: str = "") -> str:
    """通知の 1 項目（番号・店名・日付・金額は機械が作る。8.2・15.1）。

    `month` はその行の月（B の YYYYMM）、`today_month` は実行時の当月。
    **前月の行だけ**番号が `先月11番` になる（8.2）。省略時は B から読み、
    `today_month` が空なら印を付けない（既存の呼び方を壊さない）。
    """
    number = core.cell_text(row, 0)
    if not month:
        month = core.parse_sheet_month(core.cell_text(row, 1)) or today_month
    vendor = core.cell_text(row, 9)
    date_text = ""
    printed = core.parse_receipt_date(core.cell_text(row, 8))
    if printed:
        printed_at = core.parse_sheet_time(printed)
        if printed_at:
            date_text = f"{printed_at.month}月{printed_at.day}日"
    if not date_text:
        received = core.parse_sheet_time(core.cell_text(row, 1))
        if received:
            date_text = f"{received.month}月{received.day}日"

    text = core.notify_number_label(number, month, today_month)
    if vendor:
        text += f" {vendor}"
    if date_text:
        text += f"（{date_text}）"
    amount = core.parse_amount(core.cell_text(row, 7))
    if amount:
        text += ("" if date_text else " ") + f"{amount}円"
    return text


def _notify_comment(ctx: _Ctx, reason: str) -> str:
    """各項目の一言（AI。使えなければ固定文。15.1）。"""
    if ctx.judge is None or not getattr(ctx.judge, "loaded", False):
        return NOTIFY_FIXED_COMMENT
    try:
        text = ctx.judge.comment(reason)
    except Exception:  # noqa: BLE001 - 文面の都合で通知を止めない
        text = ""
    return " ".join(str(text or "").split()) or NOTIFY_FIXED_COMMENT


def _compose_notify_text(ctx: _Ctx, shown: list, others: int) -> str:
    """通知の本文（8.2・15.1）。番号・店名・日付・金額は機械、一言だけ AI。"""
    labels = []
    count = len(shown) or len(ctx.manual_dropped)
    lines = [f"【使い道を教えてください {count}件】", ""]
    for _index, row in shown:
        month = _notify_row_month(ctx, row)
        # 前月の行だけ `先月` を付ける（8.2）。2 か月以上前の行は _notify が
        # そもそも列挙しない（手動確認へ。15.1）。
        labels.append(
            core.notify_number_label(core.cell_text(row, 0), month, ctx.today_month)
        )
        lines.append(_notify_item_line(row, month, ctx.today_month))
        lines.append("　" + _notify_comment(ctx, core.cell_text(row, 6)))
        lines.append("")
    if others:
        lines.append(f"ほか {others} 件あります。シートを見てください。")
        lines.append("")
    # 手動確認に回した行は理由ごとに 1 行
    # （2 か月以上前 → 返事が無い → 3 回聞いて分からない。15.1）。
    # 同じ番号が別の月にあっても 1 つに畳む（利用者には番号しか見えない）。
    # 該当が無ければ何も出さない。理由の行の間は空行を入れる（読みやすさ）。
    for line in core.manual_drop_lines(ctx.manual_reason, max_n=core.REJUDGE_MAX_N):
        lines.append(line)
        lines.append("")
    # 締めは**列挙がある回だけ**。手動確認に回した行しか無い回で「返信してください」と
    # 書くと、もう手動確認へ回した番号に返信を促すことになる（15.1）。
    # その回は上の理由の行（「シートを見てください。」）で終える。
    # 例文は先頭の項目に合わせる（前月なら `先月11番 …`。8.2）。
    if labels:
        lines.append(f"「{labels[0]} お客さんとの打ち合わせ」のように返信してください。")
    return "\n".join(lines).strip()


def _log_manual_drops(ctx: _Ctx, recordable: set) -> None:
    """手動確認に落とした理由を、**理由×月ごとに 1 行** `_log` に残す（15.4）。

    通知文（`_compose_notify_text`）と同じ順
    （too_old → no_reply → reask_limit）で、
    月は小さい順に書く。`run_finished` の `manual=` は件数だけなので、どの番号が
    どちらの理由で落ちたかを後から追うにはこの行が要る。番号は月ごとに 1 に
    戻るので、**月をまたいだ同じ番号は畳まず、月ごとに残す**（通知文は畳む）。

    `recordable` は **E を書けて、かつ通知を送れた行**のキー `(月, 番号)` の集合。
    ここに無い行は記録しない（E を書けなかった行は `write_error` 側に残る）。
    再審質問の経路は E を先に書いているので、呼ぶ側がそのキーを入れる。
    """
    grouped = {}  # (理由, 月) → [番号]
    for key, reason in (ctx.manual_reason or {}).items():
        if key not in recordable:
            continue
        month, number = core.manual_reason_key(key)
        grouped.setdefault((str(reason), str(month)), []).append(number)

    for reason in core.MANUAL_REASONS:
        months = sorted(month for value, month in grouped if value == reason)
        for month in months:
            _log(
                ctx,
                "info",
                core.LOG_MANUAL_DROPPED,
                core.manual_dropped_detail(
                    reason, month, grouped[(reason, month)]
                ),
            )


def _line_request(recipients: list, text: str) -> tuple:
    """LINE の送信先と body を決める（15.1）。

    宛先 1 人なら push（`to` は文字列）、2 人以上なら multicast（`to` は配列。
    上限 500 人）。**通数は受信者数で数えられる**（2 人なら 2 通）。
    """
    messages = [{"type": "text", "text": text}]
    targets = list(recipients or [])
    if len(targets) == 1:
        return LINE_PUSH_URL, {"to": targets[0], "messages": messages}
    return LINE_MULTICAST_URL, {"to": targets, "messages": messages}


def _line_push(ctx: _Ctx, text: str, recipients: list = ()) -> None:
    """LINE で 1 通送る（宛先 1 人なら push、2 人以上なら multicast。15.1）。

    失敗は例外（呼ぶ側が notify_error にして O を更新しない）。
    """
    targets = list(recipients or [])
    if not targets:
        raise RuntimeError("宛先がありません")
    url, payload = _line_request(targets, text)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {ctx.line_token}",
        },
    )
    with urllib.request.urlopen(request, timeout=LINE_TIMEOUT_SEC) as response:
        status = getattr(response, "status", 200)
        response.read()
    if status >= 400:
        raise RuntimeError(f"LINE status={status}")


def _write_meta_last_notify(ctx: _Ctx, stamp: str) -> None:
    """`_meta` の B5（last_notify_at）を送信時刻にする（8.1・15.1）。"""
    try:
        _values_update(
            ctx.sheets, ctx.sheet_id, f"{core.SHEET_META}!B5", [[stamp]]
        )
    except Exception as exc:  # noqa: BLE001 - 通知自体は成功している
        _bump(ctx, "write_error")
        _log(
            ctx,
            "error",
            core.LOG_WRITE_ERROR,
            f"last_notify_at を更新できません {_exc_text(exc)}",
        )


def _notify(ctx: _Ctx) -> None:
    """E=未返信 を 1 通にまとめて送る（③。15.1・15.3）。

    0 件なら送らない。手動確認に落とした行がある回だけは 1 通送る。
    送信に失敗したら O を更新しない（次回送り直す。二重送信は許容）。
    """
    try:
        rows = _read_receipts_rows(ctx.sheets, ctx.sheet_id)
    except Exception as exc:  # noqa: BLE001 - 通知できなくても判定結果は残す
        _bump(ctx, core.LOG_NOTIFY_ERROR)
        _log(ctx, "error", core.LOG_NOTIFY_ERROR, f"read_error {_exc_text(exc)}")
        return

    now = _now()
    stamp = core.format_jst(now)
    targets = []
    # 手動確認へ落とす行（送れた回に E=手動確認 にする）。月と理由も持つ（15.4 のキー）。
    drops = []  # (index, 番号, 月(YYYYMM), 理由 core.MANUAL_REASON_*)
    for index, row in enumerate(rows):
        if core.cell_text(row, 4) != core.STATE_UNREPLIED:
            continue
        number = core.cell_text(row, 0)
        if not number:
            continue
        month = core.parse_sheet_month(core.cell_text(row, 1)) or ctx.today_month
        # 2 か月以上前の行は**列挙しない**（受け側は当月/前月しか探さない。9.2）。
        # 番号で答えられないので、送れた回に手動確認へ落とす（15.1）。
        # 送信回数より先に見て、理由を too_old に寄せる（返信では解決できないため）。
        if core.notify_month_state(month, ctx.today_month) == core.NOTIFY_MONTH_OLD:
            drops.append((index, number, month, core.MANUAL_REASON_TOO_OLD))
            continue
        sent = core.notify_send_count(
            ctx.notify_index,
            number=number,
            month=month,
            since=core.cell_text(row, 12),  # M 返信日時（空なら全件）
        )
        if sent >= NOTIFY_MAX_SENDS:
            # 3 通目は列挙しない。送れた回に手動確認へ落とし、末尾で 1 度だけ触れる。
            drops.append((index, number, month, core.MANUAL_REASON_NO_REPLY))
            continue
        if not core.notify_due(core.cell_text(row, 14), now):
            continue
        targets.append((index, row))

    targets.sort(key=lambda item: core.notify_sort_key(item[1]))
    shown = targets[:NOTIFY_MAX_ITEMS]
    others = max(0, len(targets) - len(shown))
    ctx.manual_dropped.extend(
        number for _index, number, _month, _reason in drops
    )
    # 理由も同じタイミングで積む（通知文に出すため。送信に失敗した回は
    # manual_dropped と同じく _log にも E にも出さない。15.1・15.4）。
    for _index, number, month, reason in drops:
        ctx.manual_reason[(month, number)] = reason

    if not shown and not ctx.manual_dropped:
        _bump(ctx, core.LOG_NOTIFY_SKIPPED)
        _log(ctx, "info", core.LOG_NOTIFY_SKIPPED, "count=0")
        return

    # 宛先はカンマ区切りで複数可（15.1）。形式が違う要素は除き、件数だけ warn に残す。
    recipients, excluded = core.parse_line_recipients(ctx.line_user_id)
    if excluded:
        _bump(ctx, core.LOG_NOTIFY_RECIPIENT)
        _log(
            ctx,
            "warn",
            core.LOG_NOTIFY_RECIPIENT,
            f"invalid={excluded}",
        )
    if not recipients:
        _bump(ctx, core.LOG_NOTIFY_ERROR)
        _log(ctx, "error", core.LOG_NOTIFY_ERROR, "to_missing")
        return

    prefix = core.notify_prefix_number(ctx.number_not_found_rows, ctx.last_notify_at)
    text = _compose_notify_text(ctx, shown, others)
    if prefix:
        text = f"前回 {prefix} は見つかりませんでした\n\n{text}"
    try:
        _line_push(ctx, text, recipients)
    except Exception as exc:  # noqa: BLE001 - 通知の失敗で実行を止めない
        _bump(ctx, core.LOG_NOTIFY_ERROR)
        status = core.http_status_of(exc)
        count = len(shown) + len(ctx.manual_dropped)
        detail = f"count={count} to={len(recipients)}" + (
            f" status={status}" if status else f" {_exc_text(exc)}"
        )
        _log(ctx, "error", core.LOG_NOTIFY_ERROR, detail)
        return

    # 送れたら O を送信時刻にする（1 回の batchUpdate にまとめる。15.1）。
    update_data = [
        {
            "range": f"{core.SHEET_RECEIPTS}!O{index + 2}",
            "values": [[stamp]],
        }
        for index, _row in shown
    ]
    update_data += [
        {"range": f"{core.SHEET_RECEIPTS}!E{index + 2}", "values": [[core.STATE_MANUAL]]}
        for index, _number, _month, _reason in drops
    ]
    written = False  # drops の E を書けたか（失敗した行は記録しない。15.4）
    if update_data:
        def call():
            return (
                ctx.sheets.spreadsheets()
                .values()
                .batchUpdate(
                    spreadsheetId=ctx.sheet_id,
                    body={"valueInputOption": "RAW", "data": update_data},
                )
                .execute()
            )

        try:
            _call(call)
            written = True
        except Exception as exc:  # noqa: BLE001 - 通知は成功・O/E 未更新（次回再送）
            _bump(ctx, "write_error")
            _log(
                ctx,
                "error",
                core.LOG_WRITE_ERROR,
                f"通知は成功・O/E 未更新 {_exc_text(exc)}",
            )

    # 手動確認へ落とした行: **E を書けた回だけ**件数に数える（書けなかった行は
    # E が 未返信 のままなので、落としたことにしない。次回また試す。15.4）。
    if written:
        for _index, _number, _month, _reason in drops:
            _bump(ctx, "manual")

    # 記録してよい行＝E を書けて、かつ通知を送れた行（15.4）。
    # 再審質問（reask_limit）は E を通知より前に書いているので常に対象。
    # 通知の打ち切り（no_reply）と 2 か月以上前（too_old）は上の batchUpdate が
    # 成功した行だけ。
    recordable = {
        key
        for key, reason in (ctx.manual_reason or {}).items()
        if reason == core.MANUAL_REASON_REASK
    }
    if written:
        recordable.update(
            (month, number) for _index, number, month, _reason in drops
        )

    # 理由×月ごとに 1 行残す（送れた回だけ。15.4）。
    _log_manual_drops(ctx, recordable)

    # `numbers=` は**行の月**:番号（15.4）。`month=` は実行月で、行の月とは違う。
    # 月を付けないと、月をまたいだ同じ番号を送信回数で区別できない（2026-11-06 修正）。
    numbers_pairs = [
        (_notify_row_month(ctx, row), core.cell_text(row, 0))
        for _index, row in shown
    ]
    for _month, number in numbers_pairs:
        _bump(ctx, "notified")
    _log(
        ctx,
        "info",
        core.LOG_NOTIFY_SENT,
        (
            f"month={ctx.today_month} numbers={core.notify_numbers_text(numbers_pairs)} "
            f"others={others} prefix={1 if prefix else 0} "
            f"manual={','.join(number for _index, number, _month, _reason in drops)} "
            f"to={len(recipients)}"
        ),
    )
    _write_meta_last_notify(ctx, stamp)


# ==== フェーズ3: 弥生 CSV（16章）====


def _csv_error(
    ctx: _Ctx, *, period: str, kind: str, reason: str, payment: str = ""
) -> None:
    """CSV 出力の失敗を 1 行残す（16.3。実行は止めない）。"""
    _bump(ctx, core.LOG_CSV_ERROR)
    detail = core.csv_period_log(period, kind) if period else "value=-"
    if payment:
        detail += f" payment={payment}"
    _log(ctx, "error", core.LOG_CSV_ERROR, f"{detail} {reason}")


def _csv_skip(
    ctx: _Ctx, *, period: str, kind: str, row: list, reason: str
) -> None:
    """CSV に出さない行を warn で残す（16.4。行ごと。他の行は落とさない）。"""
    _bump(ctx, core.LOG_CSV_SKIPPED_ROW)
    _log(
        ctx,
        "warn",
        core.LOG_CSV_SKIPPED_ROW,
        (
            f"number={core.cell_text(row, 0)} "
            f"{core.csv_period_log(period, kind)} reason={reason}"
        ),
    )


def _csv_chars_replaced(
    ctx: _Ctx, *, period: str, kind: str, payment: str, replaced: int
) -> None:
    """摘要に CP932 で書けない文字があり `?` に置換した（warn。行は捨てない。16.2）。

    なぜ warn を出すか: GAS の `setDataFromString` は符号化できない文字を黙って
    `?` に置換する。Python 側で置換して件数を残さないと、摘要だけが静かに壊れる。
    """
    _bump(ctx, core.LOG_CSV_CHARS_REPLACED)
    _log(
        ctx,
        "warn",
        core.LOG_CSV_CHARS_REPLACED,
        (
            f"{core.csv_period_log(period, kind)} payment={payment} "
            f"replaced={replaced}"
        ),
    )


def _gas_post_json(ctx: _Ctx, payload: dict) -> tuple:
    """GAS のウェブアプリへ JSON を POST し、(HTTP ステータス, 本文) を返す。

    `muteHttpExceptions` 相当。4xx/5xx も例外にせずステータスで返す（16.1）。
    """
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        ctx.gas_url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(request, timeout=GAS_TIMEOUT_SEC) as response:
            status = int(getattr(response, "status", 200) or 200)
            text = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:  # 4xx / 5xx（GAS のエラー）
        status = int(getattr(exc, "code", 0) or 0)
        text = ""
    return status, text


def _post_csv_to_gas(
    ctx: _Ctx,
    *,
    period: str,
    kind: str,
    payment: str,
    name: str,
    content: str,
    rows_count: int,
) -> bool:
    """CSV を GAS に渡して `06_CSV` に書いてもらう（16.1）。

    サービスアカウントは容量を持たず Drive にファイルを新規作成できない
    （`403: Service Accounts do not have storage quota`）ため、書き込みは GAS が行う。
    `GAS_URL` が無ければ送らない（Drive への直接作成もしない）。
    **文字コードは渡す側が決める**: 本文は文字列のまま送り、GAS が `charset`
    （弥生向け＝CP932。16.2）で Blob にして書く。JSON は UTF-8 で送るので、この
    経路では文字化けしない。Python 名 `cp932` は GAS（Java）では通らないため、
    `core.csv_charset_for_gas()` が返す `MS932` を渡す（変換は core の 1 か所）。
    """
    if not ctx.gas_url:
        _csv_error(
            ctx, period=period, kind=kind, payment=payment,
            reason="gas_url_missing",
        )
        return False

    payload = {
        "type": "csv",
        "name": name,
        "content": content,
        "charset": core.csv_charset_for_gas(),
    }
    try:
        status, text = _gas_post_json(ctx, payload)
    except Exception as exc:  # noqa: BLE001 - 1 ファイルの失敗で他を止めない
        _csv_error(
            ctx,
            period=period,
            kind=kind,
            payment=payment,
            reason=f"request_error {_exc_text(exc)}",
        )
        return False

    if status != 200:
        _csv_error(
            ctx, period=period, kind=kind, payment=payment,
            reason=f"status={status}",
        )
        return False
    if str(text).strip() != "ok":
        # 本文は残さない（内容を _log に書かない）。
        _csv_error(
            ctx, period=period, kind=kind, payment=payment,
            reason=f"status={status} not_ok",
        )
        return False

    _bump(ctx, "csv")
    _log(
        ctx,
        "info",
        core.LOG_CSV_CREATED,
        (
            f"{core.csv_period_log(period, kind)} payment={payment} "
            f"rows={rows_count} charset={core.csv_charset_for_gas()} "
            f"charset_py={core.CSV_CHARSET} file={name}"
        ),
    )
    print(f"[ok] CSV {name}（{rows_count} 行）を GAS に渡した")
    return True


def _export_csv(ctx: _Ctx, period: str, kind: str) -> int:
    """指定した期間（年 or 月）を支払手段ごとにまとめ、GAS に渡す（16章）。

    `period` は年なら `2026`、月なら `2026-11`。戻り値はファイル数。
    """
    try:
        rows = _read_receipts_rows(ctx.sheets, ctx.sheet_id)
    except Exception as exc:  # noqa: BLE001
        _csv_error(ctx, period=period, kind=kind, reason=f"read_error {_exc_text(exc)}")
        return 0

    groups = {}  # 支払手段（ファイル名に使う形）→ [(行, 7 列)]
    replaced_by_payment = {}  # 支払手段 → 摘要で `?` に置換した文字数（16.2）
    for row in rows:
        if core.cell_text(row, 4) != core.STATE_DONE:
            continue
        if core.cell_text(row, 5) != core.VERDICT_EXPENSE:
            continue
        if not core.receipt_matches_period(
            core.cell_text(row, 8), period, kind
        ):
            # 取引日が読めない行は期間が決まらない。B（受信日時）が期間に入るときだけ warn。
            if not core.parse_receipt_date(core.cell_text(row, 8)) and (
                core.sheet_month_matches_period(
                    core.parse_sheet_month(core.cell_text(row, 1)), period, kind
                )
            ):
                reason = (
                    "date_empty"
                    if not core.cell_text(row, 8)
                    else "date_unreadable"
                )
                _csv_skip(ctx, period=period, kind=kind, row=row, reason=reason)
            continue
        values, reason = core.csv_row_values(row)
        if values is None:
            _csv_skip(ctx, period=period, kind=kind, row=row, reason=reason)
            continue
        payment = core.csv_payment_name(core.cell_text(row, 16))
        groups.setdefault(payment, []).append((row, values))
        # 摘要は CP932 で書けない文字を `?` に置換して出す（行は捨てない。16.2）。
        _summary, replaced = core.csv_summary_detail(row)
        if replaced:
            replaced_by_payment[payment] = (
                replaced_by_payment.get(payment, 0) + replaced
            )

    created = 0
    for payment in sorted(groups):
        items = groups[payment]
        items.sort(key=lambda item: core.csv_row_sort_key(item[0]))
        name = core.csv_filename(period, kind, payment)
        content = core.csv_text([values for _row, values in items])
        if _post_csv_to_gas(
            ctx,
            period=period,
            kind=kind,
            payment=payment,
            name=name,
            content=content,
            rows_count=len(items),
        ):
            created += 1
            replaced = replaced_by_payment.get(payment, 0)
            if replaced:
                _csv_chars_replaced(
                    ctx,
                    period=period,
                    kind=kind,
                    payment=payment,
                    replaced=replaced,
                )
    return created


# ==== フォルダ移動の反映（14.11）====


# 1 回の batchUpdate にまとめる行数。Drive で数十ファイルを整理した回に
# 1 行 1 回で書くと、Sheets の書き込み quota（60/分。14.8）へ届く。
SYNC_BATCH_ROWS = 20


@dataclass
class _SyncChange:
    """フォルダ反映で 1 行に書く予定（14.11）。成功した行だけ控えとログを更新する。"""

    index: int  # rows（A2:R）の位置。0 始まり
    sheet_row: int  # シートの行番号。2 始まり
    values: dict  # 書く列（E・F・O）
    file_id: str
    folder: str  # ログ用の所在（`02_経費/2026` など）
    before_state: str
    before_verdict: str
    after_state: str
    after_verdict: Optional[str]  # None は「F を書いていない」（05_手動確認）


def _find_year_folder(ctx: _Ctx, parent_name: str, year: str) -> str:
    """年フォルダ（`02_経費/2026` など）の ID を探す。**作らない**（14.11）。

    同期は「人間が置いた場所」を読むだけなので、無い年フォルダを作らない
    （`_year_folder_id` は判定時の移動で必要なときだけ作る）。
    0 件（まだ無い）は静かに諦める。2 件以上（決められない）は、その実行で
    1 回だけ warn を残す（毎回同じ warn を並べない）。
    """
    key = (parent_name, str(year))
    if key in ctx.year_folders:
        return ctx.year_folders[key]
    if key in ctx.year_folder_failures:
        # 判定側で作れなかった組（4章）。同じ失敗を 2 回記録しない。
        return ""
    parent_id = ctx.folders.get(parent_name)
    if not parent_id or not year:
        return ""

    try:
        response = _call(
            lambda: ctx.drive.files()
            .list(
                q=core.year_folder_query(parent_id, year),
                fields="files(id,name)",
                pageSize=10,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
                corpora="allDrives",
            )
            .execute()
        )
    except Exception as exc:  # noqa: BLE001 - 同期は諦めて次のフォルダへ
        _bump(ctx, core.LOG_FOLDER_SYNC_ERROR)
        _log(
            ctx,
            "warn",
            core.LOG_FOLDER_SYNC_ERROR,
            f"folder={parent_name}/{year} {_exc_text(exc)}",
        )
        return ""

    files = response.get("files") or []
    if len(files) > 1:
        # 2 件以上は「どれが正か」を決められない。走査しない。
        if key not in ctx.year_folder_ambiguous:
            ctx.year_folder_ambiguous.add(key)
            _bump(ctx, core.LOG_FOLDER_SYNC_ERROR)
            _log(
                ctx,
                "warn",
                core.LOG_FOLDER_SYNC_ERROR,
                f"folder={parent_name}/{year} reason=year_folder_ambiguous "
                f"count={len(files)}",
            )
        return ""
    if not files:
        return ""  # まだ無い（走査しないだけ。warn は出さない）
    folder_id = str(files[0].get("id") or "")
    if folder_id:
        ctx.year_folders[key] = folder_id
    return folder_id


def _write_row_changes(ctx: _Ctx, changes: list) -> bool:
    """`_SyncChange` の塊を 1 回の batchUpdate でまとめて書く（14.11）。

    `_notify` の O/E のまとめ書き（15.1）と同じ流儀。失敗したら `write_error` を
    1 行だけ残して False（呼ぶ側は行の控えもログも更新しない）。
    """
    if not changes:
        return True

    data = [
        {
            "range": f"{core.SHEET_RECEIPTS}!{column}{change.sheet_row}",
            "values": [[value]],
        }
        for change in changes
        for column, value in change.values.items()
    ]

    def call():
        return (
            ctx.sheets.spreadsheets()
            .values()
            .batchUpdate(
                spreadsheetId=ctx.sheet_id,
                body={"valueInputOption": "RAW", "data": data},
            )
            .execute()
        )

    try:
        _call(call)
        return True
    except Exception as exc:  # noqa: BLE001 - 書けなくても次の塊へ
        _bump(ctx, "write_error")
        rows = sorted(change.sheet_row for change in changes)
        if len(rows) == 1:
            span = f"行 {rows[0]}"
        else:
            # 塊はフォルダをまたぐので行番号は連続しない。件数も添える。
            span = f"行 {rows[0]}〜{rows[-1]}（{len(rows)} 行）"
        _log(
            ctx,
            "error",
            core.LOG_WRITE_ERROR,
            f"{span} を更新できません {_exc_text(exc)}",
        )
        return False


def _verify_sync_changes(ctx: _Ctx, changes: list) -> list:
    """書く直前に E を読み直し、まだ書いてよい行だけ返す（14.7・15.2）。"""
    verified = []
    for change in changes:
        try:
            state, _reply = _read_row_state(ctx, change.sheet_row)
        except Exception as exc:  # noqa: BLE001 - 1 行の失敗で他を止めない
            _bump(ctx, core.LOG_FOLDER_SYNC_ERROR)
            _log(
                ctx,
                "warn",
                core.LOG_FOLDER_SYNC_ERROR,
                f"folder={change.folder} row={change.sheet_row} "
                f"file_id={change.file_id} {_exc_text(exc)}",
            )
            continue
        if state == core.STATE_REPLIED:
            continue  # 返信が来た。触らない（ログも出さない）
        if state != change.before_state:
            continue  # 他の書き手が動かした。触らない
        verified.append(change)
    return verified


def _sync_folders(ctx: _Ctx) -> None:
    """Drive 上の所在を正として、シートの E・F を合わせる（14.11）。

    走査するのは `04_不明`・`05_手動確認` の**直下**と、`02_経費` / `03_対象外` の
    **当年・前年**の年フォルダ（`02_経費/2026` など）の**直下**だけ。親の直下や
    3 年以上前は見ない（全期間を毎回見ると重い）。
    行が無いファイルは何もしない。`返信あり` は再判定待ちなので触らない。
    書き込みは 20 行ずつ 1 回の batchUpdate にまとめる（quota 対策）。
    """
    try:
        rows = _read_receipts_rows(ctx.sheets, ctx.sheet_id)
    except Exception as exc:  # noqa: BLE001 - 同期できなくても判定・通知は続ける
        _bump(ctx, core.LOG_FOLDER_SYNC_ERROR)
        _log(ctx, "warn", core.LOG_FOLDER_SYNC_ERROR, f"read_error {_exc_text(exc)}")
        return
    # 行引きは索引を 1 回作って引く（ファイル数 × 行数で走査しない。14.11）。
    row_index = core.file_id_row_index(rows)

    year = str(ctx.today_month or "")[:4]
    previous = str(int(year) - 1) if year.isdigit() else ""
    targets = [
        (
            core.FOLDER_UNKNOWN,
            ctx.folders.get(core.FOLDER_UNKNOWN),
            core.FOLDER_UNKNOWN,
        ),
        (
            core.FOLDER_MANUAL,
            ctx.folders.get(core.FOLDER_MANUAL),
            core.FOLDER_MANUAL,
        ),
    ]
    for parent_name in (core.FOLDER_EXPENSE, core.FOLDER_EXCLUDED):
        for value in (year, previous):
            if not value:
                continue
            folder_id = _find_year_folder(ctx, parent_name, value)
            if folder_id:
                targets.append((parent_name, folder_id, f"{parent_name}/{value}"))

    now = core.format_jst(_now())
    # 行（index）で畳む。1 ファイルが 2 つの走査対象（例: `04_不明` と
    # `02_経費/2026`）にあると、同じ行の変更が 2 件積まれ、1 つの batchUpdate に
    # 同じレンジ（E5 など）が重複して載る（synced の二重計上・成立しない遷移の
    # ログ・塊ごとの失敗）。**後の走査で上書き**＝「後から見た所在が勝つ」。
    changes_by_row = {}
    for parent_name, folder_id, label in targets:
        if not folder_id:
            continue
        try:
            files = _list_children(ctx.drive, folder_id, corpora=True)
        except Exception as exc:  # noqa: BLE001 - 1 フォルダの失敗で他を止めない
            _bump(ctx, core.LOG_FOLDER_SYNC_ERROR)
            _log(
                ctx,
                "warn",
                core.LOG_FOLDER_SYNC_ERROR,
                f"folder={label} {_exc_text(exc)}",
            )
            continue

        for file in files:
            file_id = str((file or {}).get("id") or "")
            if not file_id:
                continue
            index = core.find_row_index_by_file_id(rows, file_id, index=row_index)
            if index is None:
                continue  # 行が無ければ何もしない（勝手に行を作らない）
            row = rows[index]
            if not core.needs_folder_sync(row, parent_name):
                # 多親（同じファイルが 2 つの走査対象にある）では、**最後に走査した
                # フォルダの判断**を採る。後のフォルダが「変更不要」なら、前の
                # フォルダで積んだ変更を取り消す（所在が 2 つあるのに片方の判断だけ
                # 残さない）。走査順は 04 → 05 → 02 → 03 で変えない。
                changes_by_row.pop(index, None)
                continue

            target_state, target_verdict = core.sync_target_for_folder(parent_name)
            values = {
                "E": target_state,
                # 04 に戻すときは O を空にする（未通知扱い。同じ実行の通知で送れる。
                # 6章・15.2 の再判定と同じ扱い）。
                "O": "" if target_state == core.STATE_UNREPLIED else now,
            }
            if target_verdict:
                values["F"] = target_verdict
            changes_by_row[index] = _SyncChange(
                index=index,
                sheet_row=index + 2,
                values=values,
                file_id=file_id,
                folder=label,
                before_state=core.cell_text(row, 4),
                before_verdict=core.cell_text(row, 5),
                after_state=target_state,
                after_verdict=values.get("F"),
            )

    changes = list(changes_by_row.values())

    for start in range(0, len(changes), SYNC_BATCH_ROWS):
        chunk = changes[start : start + SYNC_BATCH_ROWS]
        verified = _verify_sync_changes(ctx, chunk)
        if not verified:
            continue
        if not _write_row_changes(ctx, verified):
            continue  # write_error は塊ごとに 1 行（成功した行だけ数える）
        for change in verified:
            row = rows[change.index]
            if len(row) <= 14:  # 末尾が空の行は短く返る（O まで伸ばしてから書く）
                row.extend([""] * (15 - len(row)))
            row[4] = change.after_state
            if change.after_verdict is not None:
                row[5] = change.after_verdict
            row[14] = change.values["O"]
            _bump(ctx, "synced")
            _log(
                ctx,
                "info",
                core.LOG_FOLDER_SYNC,
                core.folder_sync_detail(
                    file_id=change.file_id,
                    before_state=change.before_state,
                    before_verdict=change.before_verdict,
                    after_state=change.after_state,
                    after_verdict=change.after_verdict,
                    folder=change.folder,
                ),
            )


# ==== 実行 ====

def _run_profile(profile: str, *, csv_year: Optional[str] = None) -> dict:
    """1 回の実行（`run` / `run_father` で共通）。違うのはシークレットとモデル/GPU。

    2 セット運用（14.5）: 自分用（`receiptflow`）と利用者用（`receiptflow-father`）で
    処理内容は同じ。片方だけ直して食い違うのを避けるため、実行の中身は
    `_run_body` に集約し、ここは記録で挟むだけにする。
    モデルは**プロファイルごと**に選び、`_Judge` に 1 つだけ渡す（実行内で 1 回ロード。
    14.4）。どちらが動いたかは `run_started` の F の `model=` で分かる。
    `csv_year` を渡すと **CSV 出力だけ**をする（`--csv 2026`。16.3）。
    """
    model_id = MODEL_FOR_PROFILE.get(profile, MODEL_FATHER)
    secrets_ = _load_secrets()
    sheets, drive = _google_clients(secrets_["GOOGLE_SA_JSON"])
    sheet_id = secrets_["SHEET_ID"]

    now = _now()
    today_month = core.month_key(now)
    seen_at = core.format_jst(now)
    print(f"[info] profile={profile} model={model_id} cron: {SCHEDULE_LABEL}")
    print(f"[info] 開始 {seen_at}（採番スロット {today_month}）")

    ctx = _Ctx(
        sheets=sheets,
        drive=drive,
        sheet_id=sheet_id,
        root_folder_id=secrets_.get("DRIVE_ROOT_ID", ""),
        today_month=today_month,
        seen_at=seen_at,
        judge=_Judge(model_id=model_id),
        # 通知は利用者用だけ（15章。自分用は判定・再判定のみ）。
        notify=(profile == PROFILE_FATHER),
        line_token=str(secrets_.get("LINE_TOKEN") or ""),
        line_user_id=str(secrets_.get("LINE_USER_ID") or ""),
        gas_url=str(secrets_.get("GAS_URL") or ""),
    )

    # 実行の記録（開始）。_log に書けなくても実行は止めない（_log 自身が握る）。
    _log(
        ctx,
        "info",
        core.LOG_RUN_STARTED,
        f"month={today_month} profile={profile} model={model_id}",
    )

    if csv_year is not None:
        # `--csv YYYY` / `--csv YYYY-MM`: **CSV 出力だけ**（判定・再判定・通知を
        # しない。16.3）。年なら年単位、月なら月単位。
        period, kind = core.csv_period(csv_year)
        if not period:
            # 解釈できない値は動かさずに止める（渡された値を F に残す）。
            _bump(ctx, core.LOG_CSV_ERROR)
            _log(ctx, "error", core.LOG_CSV_ERROR, f"value={csv_year}")
        else:
            try:
                _export_csv(ctx, period, kind)
            except Exception as exc:  # noqa: BLE001 - 記録して終わる
                _csv_error(
                    ctx, period=period, kind=kind,
                    reason=f"unexpected {_exc_text(exc)}",
                )
        _log(
            ctx,
            "info",
            core.LOG_RUN_FINISHED,
            _run_summary_text(ctx, profile=profile),
        )
        summary = {
            "profile": profile,
            "started_at": ctx.seen_at,
            "period": period or str(csv_year),
            "listed": 0,
            "counts": dict(sorted(ctx.counts.items())),
        }
        print("[done] " + json.dumps(summary, ensure_ascii=False, sort_keys=True))
        return summary

    try:
        summary = _run_body(ctx, profile=profile)
    except BaseException as exc:  # noqa: BLE001 - 記録してから投げ直す
        # 途中で落ちたことも 1 行残す。残してから投げ直すので、
        # 例外そのものの扱い（Modal のリトライ等）は変えない。
        _log(
            ctx,
            "error",
            core.LOG_RUN_FAILED,
            _run_summary_text(ctx, profile=profile, note=_exc_text(exc)),
        )
        raise
    _log(
        ctx,
        "info",
        core.LOG_RUN_FINISHED,
        _run_summary_text(ctx, profile=profile),
    )
    print("[done] " + json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return summary


@app.function(
    image=image,
    # 自分用は 7B（bf16 で約 15GB）。24GB 級の L4 → A10G の優先順（14.4）。
    gpu=GPU_MINE,
    timeout=TIMEOUT_MINE,
    # cron と手動実行が重なっても 2 つ目のコンテナを作らない（採番の前提。14.6）。
    max_containers=1,
    volumes={HF_CACHE: hf_volume},
    secrets=[receiptflow_secret],
    schedule=SCHEDULE,
)
def run(csv: str = "") -> dict:
    """自分用（既存の `receiptflow`）。7B / L4・A10G。`01_未仕分け` を全部処理する。

    `csv`（`2026`）を渡すと CSV 出力だけをする（16.3）。
    """
    return _run_profile(PROFILE_MINE, csv_year=csv or None)


@app.function(
    image=image,
    # 利用者用も 7B（32B は実機で OCR が崩れたため保留。14.4）。
    gpu=GPU_FATHER,
    timeout=TIMEOUT_FATHER,
    # 関数ごとの設定なので、自分用と利用者用は同時に 1 本ずつ走れる（14.5）。
    max_containers=1,
    volumes={HF_CACHE: hf_volume},
    secrets=[receiptflow_father_secret],
    schedule=SCHEDULE,
)
def run_father(csv: str = "") -> dict:
    """利用者用（`receiptflow-father`）。7B / L4・A10G。処理は自分用と同じ（14.4・14.5）。

    `csv`（`2026`）を渡すと CSV 出力だけをする（16.3）。
    """
    return _run_profile(PROFILE_FATHER, csv_year=csv or None)


def _run_body(ctx: _Ctx, *, profile: str = PROFILE_MINE) -> dict:
    """1 回の実行の中身（列挙 → 判定 → 追記）。`_run_profile` から呼ぶ。

    実行を「記録で挟むだけ」に保つため、処理はここに置く（関数を小さく）。
    `profile` は戻り値に入れて、呼んだ側（run / run_father）を取り違えないようにする。
    """
    sheets = ctx.sheets
    drive = ctx.drive
    sheet_id = ctx.sheet_id
    today_month = ctx.today_month

    # (1) _meta を読み、今日の月に同期する（月が変わっていれば seq=0）。
    try:
        ctx.meta = _read_meta(sheets, sheet_id)
    except Exception as exc:  # noqa: BLE001 - ここで止める（採番できない）
        _log(ctx, "error", core.LOG_WRITE_ERROR, f"_meta を読めません {_exc_text(exc)}")
        raise
    plan = core.plan_meta_sync(ctx.meta, today_month)
    # last_notify_at（B5）は通知の前置きの基準。meta を採番用に縮める前に控える（8.1）。
    ctx.last_notify_at = str(ctx.meta.get("last_notify_at") or "")
    ctx.meta = {"month": plan["month"], "seq": plan["seq"]}
    if plan["stale"]:
        # _meta.month が今日より先（時計の巻き戻し・シートの手編集）。
        # ここで seq=0 にすると、その未来月に既にある番号と衝突する。
        # 同期せず、各ファイルは採番せずに 05_手動確認 へ回す（実行は続ける）。
        print(
            f"[error] _meta.month={plan['month']} が今日 {today_month} より先です。"
            "採番せず 05_手動確認 へ回します（_meta を確認してください）"
        )
    if plan["changed"]:
        try:
            _write_meta_slot(ctx, plan["month"], plan["seq"])
        except Exception as exc:  # noqa: BLE001 - 同期できないまま採番しない
            _log(
                ctx,
                "error",
                core.LOG_WRITE_ERROR,
                f"_meta の同期に失敗 {_exc_text(exc)}",
            )
            raise
        print(f"[info] _meta を {plan['month']} に同期した（seq=0）")

    # (2) フォルダは名前で探す（ID は持たない）。DRIVE_ROOT_ID があればその中だけ。
    if not ctx.root_folder_id:
        _log(
            ctx,
            "warn",
            core.LOG_ROOT_FOLDER_UNSET,
            "DRIVE_ROOT_ID 未設定のため名前で全体検索。"
            "同名フォルダがあると誤動作する",
        )
    try:
        ctx.folders = _require_folders(ctx)
    except _FolderError as exc:
        # 0 件・2 件以上は勝手に選ばない。何も処理せずこの実行を終える
        # （run_finished は run() が残す）。0 件のときは切り分け用の情報を足す。
        detail = exc.detail
        if exc.code == core.LOG_FOLDER_NOT_FOUND:
            detail = f"{detail} {_root_diagnostics(ctx)}"
        _bump(ctx, exc.code)
        _log(ctx, "error", exc.code, detail)
        return {
            "profile": profile,
            "started_at": ctx.seen_at,
            "month": today_month,
            "listed": 0,
            "counts": dict(sorted(ctx.counts.items())),
        }
    except Exception as exc:  # noqa: BLE001 - 5 つ揃わないと移動先が決まらない
        _log(
            ctx,
            "error",
            core.LOG_DRIVE_LIST_ERROR,
            f"フォルダ検索に失敗 {_exc_text(exc)}",
        )
        raise

    # (3) receipts の A2:R と、_log に記録済みの file_id を 1 回だけ読む。
    #     A2:R から D 列（行の一意キー）・R 列（内容ハッシュ）・近似重複の比較
    #     （E・H・I・J）を作る。R が空の行があっても落ちない（14.10）。
    try:
        receipt_rows = _read_receipts_rows(sheets, sheet_id)
    except Exception as exc:  # noqa: BLE001 - 読めなければ重複検出ができない
        _log(
            ctx,
            "error",
            core.LOG_WRITE_ERROR,
            f"receipts を読めません {_exc_text(exc)}",
        )
        raise
    ctx.sheet_rows = receipt_rows
    ctx.d_ids = {
        core.cell_text(row, 3)
        for row in receipt_rows
        if core.cell_text(row, 3)
    }
    ctx.content_hashes = core.index_content_hashes(receipt_rows)
    logged = _read_logged_ids(sheets, sheet_id)
    ctx.logged_dups = logged.get(core.LOG_DUP_FILE_ID, set())
    ctx.logged_moved_dups = logged.get(core.LOG_DUP_FILE_MOVED, set())
    ctx.logged_unsupported = logged.get(core.LOG_UNSUPPORTED_TYPE, set())
    ctx.logged_pdf_errors = logged.get(core.LOG_PDF_ERROR, set())
    # 通知の数え上げ（送信回数）と前置きの材料も、同じ _log の読みから作る（15.1）。
    ctx.notify_index = logged.get("notify_index", [])
    ctx.number_not_found_rows = logged.get("number_not_found_rows", [])

    # (4) ① 再判定: E=返信あり の行を先に片づける（15.3）。
    #     再判定で 完了/対象外 になった行は ③ の通知対象から外れる（通数を使わない）。
    _rejudge_rows(ctx)

    # (5) ② 新規判定: 01_未仕分け を列挙。ここだけ失敗したら実行を終える（次回再試行）。
    try:
        files = _list_children(drive, ctx.folders[core.FOLDER_UNSORTED])
    except Exception as exc:  # noqa: BLE001
        _log(
            ctx,
            "error",
            core.LOG_DRIVE_LIST_ERROR,
            f"一覧の取得に失敗 {_exc_text(exc)}",
        )
        raise
    ctx.counts["listed"] = len(files)
    print(f"[info] 01_未仕分け: {len(files)} 件")

    # (6) 1 ファイルずつ。例外は 1 ファイルごとに握って次へ（他のファイルを止めない）。
    for file in files:
        try:
            _handle_file(ctx, file)
        except Exception as exc:  # noqa: BLE001 - 想定外。記録して次へ
            _log(
                ctx,
                "error",
                core.LOG_WRITE_ERROR,
                core.log_detail(
                    file_id=str((file or {}).get("id") or ""),
                    name=str((file or {}).get("name") or ""),
                    extra=f"unexpected {_exc_text(exc)}",
                ),
            )

    # (7) ②' フォルダ移動の反映: Drive の所在を正として E/F を合わせる（14.11）。
    #     通知の対象を最新の状態にするため、通知の前に置く。失敗しても止めない。
    try:
        _sync_folders(ctx)
    except Exception as exc:  # noqa: BLE001
        _bump(ctx, core.LOG_FOLDER_SYNC_ERROR)
        _log(
            ctx,
            "warn",
            core.LOG_FOLDER_SYNC_ERROR,
            f"unexpected {_exc_text(exc)}",
        )

    # (8) ③ 通知: 最後に 1 通（15.1・15.3）。自分用は送らない（NOTIFY=False）。
    if ctx.notify:
        try:
            _notify(ctx)
        except Exception as exc:  # noqa: BLE001 - 通知の失敗で実行を止めない
            _bump(ctx, core.LOG_NOTIFY_ERROR)
            _log(ctx, "error", core.LOG_NOTIFY_ERROR, f"unexpected {_exc_text(exc)}")

    # (9) CSV（16.3）: **毎回**当年分を出す。上書きなので冪等で、費用もほぼゼロ。
    #     年中に金額・科目を直した行も、次の実行で CSV に反映される。
    #     月次は手動（`--csv 2026-11`）で出す。判定・通知を失わないよう最後に置く。
    try:
        _export_csv(ctx, today_month[:4], core.CSV_PERIOD_YEAR)
    except Exception as exc:  # noqa: BLE001 - CSV の失敗で実行を止めない
        _csv_error(
            ctx,
            period=today_month[:4],
            kind=core.CSV_PERIOD_YEAR,
            reason=f"unexpected {_exc_text(exc)}",
        )

    return {
        "profile": profile,
        "started_at": ctx.seen_at,
        "month": today_month,
        "listed": len(files),
        "counts": dict(sorted(ctx.counts.items())),
    }


@app.local_entrypoint()
def main(father: bool = False, csv: Optional[str] = None) -> None:
    """手動実行。引数なしは自分用（`receiptflow`）、`--father` で利用者用（14.5）。

    `--csv 2026` を付けると **CSV 出力だけ**（判定・再判定・通知をしない。16.3）。
    年単位で出す（`2026-11` のような月付きも 2026 として扱う）。
    `--father` と併用できる（読むシートはプロファイルで決まる）。
    Modal はローカルエントリポイントの引数を CLI フラグにする（bool は
    `--father` / `--no-father`、文字列は `--csv 2026`）。
    """
    if father:
        summary = run_father.remote(csv=csv or "")
    else:
        summary = run.remote(csv=csv or "")
    print("---- 実行結果 ----")
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
