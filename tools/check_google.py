#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ReceiptFlow の Google 設定を読み取りだけで確認する。

なぜこのスクリプトがあるか:
    サービスアカウントの共有・API の有効化・シート ID は、どれか 1 つ欠けると
    403 / 404 になるだけで、どこが悪いか分かりにくい。ここで 1 項目ずつ
    読み取り確認し、足りない設定を「次にやること」として出す。

安全上の約束:
    - 書き込み API（append / update / batchUpdate）は呼ばない。
      使うのは spreadsheets().get / values().get / files().list だけ。
      タイトルとタブ名は values().get では取れないため、読み取り専用の
      spreadsheets().get だけ例外的に使う（GET のみ）。
    - google_sa.json の中身・sheet_id.txt の値・アクセストークンは表示しない。
    - google 系の import は main() の中で行う。ライブラリが無い環境でも
      構文確認（ast.parse）だけは通せるようにするため。
"""

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Optional, Tuple

# secrets の場所は「スクリプトからの相対」で決める。
# なぜ: 実行時のカレントディレクトリに依存させると、どこから起動したかで
#       別のファイルを読んでしまい、事故につながるため。
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
SECRETS_DIR = REPO_ROOT / "secrets"
SA_PATH = SECRETS_DIR / "google_sa.json"
SHEET_ID_PATH = SECRETS_DIR / "sheet_id.txt"

# 表示用。実際のパスをそのまま出すと環境によって見え方が変わるため、
# リポジトリ直下からの相対表記に固定する。
SA_DISPLAY = "secrets/google_sa.json"
SHEET_ID_DISPLAY = "secrets/sheet_id.txt"

# docs/design.md 5章・schema/sheet.md の A〜R（18 列）。順番も意味を持つので固定する。
EXPECTED_HEADER = [
    "ID",
    "受信日時",
    "ファイル名",
    "DriveファイルID",
    "状態",
    "判定",
    "AI所見",
    "金額",
    "取引日",
    "取引先",
    "勘定科目",
    "返信本文",
    "返信日時",
    "再質問回数",
    "更新日時",
    "メモ",
    "支払手段",
    "内容ハッシュ",
]

# docs/design.md 5.1 の _meta の見出し。B 列の値は運用で変わるので見出しだけ検証する。
EXPECTED_META_LABELS = ["month", "seq", "prev_month", "prev_seq", "last_notify_at"]

REQUIRED_TABS = ["receipts", "_log", "_meta"]

# docs/design.md 4章の 5 フォルダ。名前で検索する（ID は secrets に無いため）。
DRIVE_FOLDERS = ["01_未仕分け", "02_経費", "03_対象外", "04_不明", "05_手動確認"]

# 読み取り専用のスコープだけを使う。
# なぜ: このスクリプトの役割は確認だけ。書き込み権限を持たせないことで、
#       バグや誤操作でシート・Drive を壊す余地をなくす。
#       Drive はフォルダ名の検索だけなので metadata の読み取りで足りる。
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/drive.metadata.readonly",
]

_TAB_ACTIONS = {
    "receipts": (
        "receipts タブを作り、1 行目に A〜R の 18 列ヘッダを入れてください"
        "（docs/setup.md 0-2）。"
    ),
    "_log": (
        "_log タブを作り、A〜F のヘッダ"
        "（日時 / 種別 / message.id / userId / 結果 / 詳細）を入れてください"
        "（docs/setup.md 0-2）。"
    ),
    "_meta": (
        "_meta タブを作り、A1:B5 を docs/design.md 5.1 のとおり設定してください"
        "（docs/setup.md 0-2）。"
    ),
}

_HEADER_ACTION = (
    "receipts の 1 行目 A1:R1 を docs/design.md 5章の 18 列に合わせてください"
    "（改名・列の増減を戻す）。"
)

# 末尾の R 列（内容ハッシュ）だけが無いときの案内。17 列のままのシートが
# いちばん多いため（2026-11 以前の手順書で作った場合）、列名で言い切る。
_MISSING_R_DETAIL = (
    "R 列（内容ハッシュ）がありません。R1 に `内容ハッシュ` と入れてください"
)
_MISSING_R_ACTION = (
    "R1 に `内容ハッシュ` と入れてください（A〜R の 18 列。docs/setup.md 0-2）。"
)


@dataclass
class Check:
    """1 項目の確認結果。

    ok=False のときは action に「次にやること」を 1 行で入れる。
    ここを空にすると、NG なのに次の一手が出ない状態になるので注意する。
    """

    name: str
    ok: bool
    detail: str = ""
    action: str = ""


def _rel(path: Path) -> str:
    """エラー表示用の相対パス。絶対パスを出すと環境依存の情報が混ざるため。"""
    try:
        return path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _cell_text(cell: Any) -> str:
    """セルの値を比較用の文字列にする。

    なぜ strip するか: シートのヘッダは手入力なので、末尾の空白だけで
    NG になると原因が分かりにくい。見た目が同じなら一致として扱う。
    """
    if cell is None:
        return ""
    return str(cell).strip()


def _import_google() -> SimpleNamespace:
    """google 系のライブラリをまとめて import する。

    なぜ main() から呼ぶか: 検証環境には google ライブラリが無い。
    トップレベルで import すると構文確認しかできず、
    「pip install してください」という案内も出せない。
    """
    from google.auth.exceptions import GoogleAuthError
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError

    return SimpleNamespace(
        service_account=service_account,
        build=build,
        HttpError=HttpError,
        GoogleAuthError=GoogleAuthError,
    )


def _read_sheet_id() -> Optional[str]:
    """secrets/sheet_id.txt から ID だけを読む。値は表示しない。"""
    try:
        raw = SHEET_ID_PATH.read_text(encoding="utf-8-sig")
    except OSError as exc:
        print(f"エラー: {SHEET_ID_DISPLAY} を読めません（{exc.strerror or exc}）。")
        return None

    # 引用符や改行が付いたまま保存されることがあるので、前後だけ落とす。
    sheet_id = raw.strip().strip('"').strip("'").strip()

    if not sheet_id:
        print(
            f"エラー: {SHEET_ID_DISPLAY} が空です。"
            "スプレッドシート URL の /d/<ID>/ の ID だけを書いてください。"
        )
        return None

    if "/" in sheet_id or any(char.isspace() for char in sheet_id):
        print(
            f"エラー: {SHEET_ID_DISPLAY} に URL か余計な文字が入っています。"
        )
        print("  URL の /d/ と /edit のあいだの ID だけを 1 行で書いてください。")
        return None

    return sheet_id


def _read_sa_json() -> Optional[dict]:
    """secrets/google_sa.json を読んで JSON として検証する。

    中身（private_key など）は絶対に表示しない。表示してよいのは
    client_email だけ（共有相手の確認に使うため）。
    """
    try:
        text = SA_PATH.read_text(encoding="utf-8-sig")
    except OSError as exc:
        print(f"エラー: {SA_DISPLAY} を読めません（{exc.strerror or exc}）。")
        return None

    try:
        info = json.loads(text)
    except json.JSONDecodeError as exc:
        # 行番号だけ出す。json のエラーメッセージに本文は含まれないが、
        # 念のため中身は出さない方針を守る。
        print(
            f"エラー: {SA_DISPLAY} が JSON として読めません"
            f"（{exc.lineno} 行目付近）。"
        )
        print("  Google Cloud でサービスアカウントの鍵（JSON）を作り直してください。")
        return None

    if not isinstance(info, dict):
        print(f"エラー: {SA_DISPLAY} の形式がサービスアカウント鍵ではありません。")
        return None

    missing = [
        key
        for key in ("type", "client_email", "private_key")
        if not info.get(key)
    ]
    if missing:
        print(f"エラー: {SA_DISPLAY} に {', '.join(missing)} がありません。")
        print("  サービスアカウント鍵の JSON か確認してください（docs/setup.md フェーズ1）。")
        return None

    if info.get("type") != "service_account":
        print(f"エラー: {SA_DISPLAY} の type が service_account ではありません。")
        return None

    return info


def _build_credentials(deps: SimpleNamespace, info: dict) -> Any:
    """サービスアカウントの認証情報を作る（この時点ではまだ通信しない）。"""
    try:
        return deps.service_account.Credentials.from_service_account_info(
            info, scopes=SCOPES
        )
    except Exception as exc:
        # 例外の本文には鍵の断片が混ざる可能性があるため、型名だけ出す。
        print("エラー: サービスアカウントの認証情報を作れませんでした。")
        print(f"  種類: {type(exc).__name__}")
        print(
            "  secrets/google_sa.json が壊れていないか、"
            "ライブラリのバージョンを確認してください。"
        )
        return None


def _http_status(exc: BaseException) -> Optional[int]:
    """HttpError から HTTP ステータスだけを取り出す。"""
    response = getattr(exc, "resp", None)
    status = getattr(response, "status", None)
    try:
        return int(status)
    except (TypeError, ValueError):
        return None


def _google_error_parts(exc: BaseException) -> Tuple[str, str]:
    """Google のエラー JSON から reason と message を取り出す。

    403 が「API 無効」なのか「共有漏れ」なのかを切り分けるために使う。
    """
    content = getattr(exc, "content", b"")
    if isinstance(content, bytes):
        text = content.decode("utf-8", errors="replace")
    else:
        text = str(content or "")

    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return "", " ".join(text.split())[:300]

    reason = ""
    message = ""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "")
            errors = error.get("errors")
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                reason = str(errors[0].get("reason") or "")
            if not reason:
                reason = str(error.get("status") or "")
    return reason, message


def _looks_like_api_disabled(reason: str, message: str) -> bool:
    """403 の内容が「API が無効」を示しているか。

    なぜ必要か: 403 は共有漏れでも API 無効でも返る。原因によって
    次にやることが違うので、文言から判定する。
    """
    text = f"{reason} {message}".lower()
    markers = (
        "accessnotconfigured",
        "service_disabled",
        "has not been used",
        "api is not enabled",
    )
    return any(marker in text for marker in markers)


def _sanitize(text: str, sheet_id: str) -> str:
    """エラーメッセージにシート ID が混ざっても表示しない。

    なぜ: secrets 配下の値はログ・画面に出さない約束（リポジトリのルール）。
    Google のエラー本文に ID が入ることがあるため、念のため置換する。
    """
    if not text:
        return ""
    if sheet_id:
        text = text.replace(sheet_id, "<sheet_id>")
    return " ".join(text.split())[:300]


def _explain_api_error(
    exc: BaseException,
    deps: SimpleNamespace,
    *,
    api_name: str,
    what: str,
    client_email: str,
    sheet_id: str,
    resource: str,
) -> Tuple[str, str]:
    """Google API の例外を、原因の切り分けができる日本語に変換する。

    戻り値は (detail, action)。例外を握りつぶさず、必ず detail に
    ステータスか例外名を残すのがこの関数の役目。
    """
    if isinstance(exc, deps.HttpError):
        status = _http_status(exc)
        reason, message = _google_error_parts(exc)
        message = _sanitize(message, sheet_id)
        hint = f"（{reason}）" if reason else ""

        if status == 404:
            if resource == "drive":
                detail = (
                    f"404: {what}が見つかりません{hint}。"
                    "共有されていないか、フォルダ名が違う可能性があります。"
                )
                action = (
                    f"{what}をサービスアカウント（{client_email}）に"
                    "共有してください（編集者）。フォルダ名も確認してください。"
                )
            else:
                detail = (
                    f"404: {what}が見つかりません{hint}。"
                    "共有されていないか、sheet_id.txt の ID が違う可能性があります。"
                )
                action = (
                    f"スプレッドシートをサービスアカウント（{client_email}）に"
                    "編集者で共有し、secrets/sheet_id.txt の ID を確認してください。"
                )
            return detail, action

        if status == 403:
            if _looks_like_api_disabled(reason, message):
                return (
                    f"403: {api_name} が無効になっています{hint}。",
                    f"Google Cloud Console で {api_name} を有効化し、"
                    "数分待ってから再実行してください。",
                )
            if (
                "quota" in reason.lower()
                or "ratelimit" in reason.lower()
                or "rate limit" in message.lower()
            ):
                return (
                    f"403: API の割り当て・レート制限に達しました{hint}。",
                    "時間をおいて再実行してください。",
                )
            return (
                f"403: {what}への権限がありません{hint}。",
                f"{what}をサービスアカウント（{client_email}）に"
                "共有してください（編集者）。",
            )

        if status == 401:
            return (
                f"401: 認証情報が拒否されました{hint}。",
                "secrets/google_sa.json のサービスアカウント鍵が有効か"
                "（失効・削除されていないか）確認してください。",
            )

        if status == 429:
            return (
                f"429: リクエストが多すぎます{hint}。",
                "数分待ってから再実行してください。",
            )

        if status is not None and status >= 500:
            return (
                f"{status}: Google 側で一時的なエラーが起きています{hint}。",
                "時間をおいて再実行してください。",
            )

        tail = f"{message}" if message else ""
        return (
            f"{status if status is not None else '?'}: Google API エラー"
            f"{hint}。{tail}".strip(),
            "Google Cloud の API 有効化・共有・シート ID を順に確認してください。",
        )

    name = type(exc).__name__
    if (
        "ServerNotFound" in name
        or "Timeout" in name
        or "Connection" in name
        or "Transport" in name
    ):
        return (
            f"接続エラー: Google に接続できません（{name}）。",
            "ネットワーク・プロキシ・ファイアウォールを確認してください。",
        )

    if isinstance(exc, deps.GoogleAuthError):
        return (
            "認証エラー: サービスアカウントの認証に失敗しました。",
            "secrets/google_sa.json の鍵が有効か"
            "（失効・削除されていないか）確認してください。",
        )

    message = _sanitize(str(exc), sheet_id)
    tail = f": {message}" if message else "。"
    return (
        f"予期しないエラー（{name}）{tail}",
        "ライブラリのバージョンとネットワークを確認し、"
        "python tools/check_google.py を再実行してください。",
    )


def _get_values(service: Any, sheet_id: str, range_a1: str) -> List[List[Any]]:
    """values().get だけを使う（読み取り専用）。"""
    response = (
        service.spreadsheets()
        .values()
        .get(
            spreadsheetId=sheet_id,
            range=range_a1,
            valueRenderOption="FORMATTED_VALUE",
        )
        .execute()
    )
    return response.get("values") or []


def _check_receipts_header(
    service: Any,
    deps: SimpleNamespace,
    sheet_id: str,
    client_email: str,
) -> Check:
    """receipts の 1 行目（A1:R1）が 18 列の定義どおりか確認する。"""
    name = "receipts のヘッダ（A1:R1）"
    width = len(EXPECTED_HEADER)
    try:
        rows = _get_values(service, sheet_id, "receipts!A1:R1")
    except Exception as exc:
        detail, action = _explain_api_error(
            exc,
            deps,
            api_name="Google Sheets API",
            what="スプレッドシート",
            client_email=client_email,
            sheet_id=sheet_id,
            resource="sheet",
        )
        return Check(name, False, detail, action)

    row = list(rows[0]) if rows else []
    actual = [_cell_text(cell) for cell in row[:width]]
    # 18 列に満たない場合は空文字で埋める。足りない列を「空」として
    # 不一致に出すため（黙って一致にしない）。
    actual.extend([""] * (width - len(actual)))

    if not any(actual):
        return Check(
            name,
            False,
            "A1:R1 が空です。",
            _HEADER_ACTION,
        )

    mismatches = []
    missing_r = False
    for index, (expected, got) in enumerate(zip(EXPECTED_HEADER, actual)):
        if expected == got:
            continue
        # 末尾の R だけが空＝A〜Q の 17 列のまま。列名を名指しして案内する。
        if index == width - 1 and not got:
            missing_r = True
            continue
        column = chr(ord("A") + index)
        mismatches.append(
            f"{column}列: 期待「{expected}」/ 実際「{got or '(空)'}」"
        )

    if mismatches:
        detail = f"不一致 {len(mismatches)} 件: " + " / ".join(mismatches[:6])
        if len(mismatches) > 6:
            detail += " ほか"
        return Check(name, False, detail, _HEADER_ACTION)

    if missing_r:
        return Check(name, False, _MISSING_R_DETAIL, _MISSING_R_ACTION)

    return Check(name, True, f"{width} 列すべて一致")


def _check_receipts_rows(
    service: Any,
    deps: SimpleNamespace,
    sheet_id: str,
    client_email: str,
) -> Check:
    """receipts のデータ行数（2 行目以降）を数える。

    なぜ空行を除くか: 書式だけ設定された空行が values().get に含まれると、
    実際の件数より多く見えてしまうため。
    """
    try:
        rows = _get_values(service, sheet_id, "receipts!A2:R")
    except Exception as exc:
        detail, action = _explain_api_error(
            exc,
            deps,
            api_name="Google Sheets API",
            what="スプレッドシート",
            client_email=client_email,
            sheet_id=sheet_id,
            resource="sheet",
        )
        return Check("receipts のデータ行数", False, detail, action)

    data_rows = [row for row in rows if any(_cell_text(cell) for cell in row)]
    blank_rows = len(rows) - len(data_rows)

    detail = f"{len(data_rows)} 行（2 行目以降、空行を除く）"
    if blank_rows:
        detail += f" / 空行 {blank_rows} 行"
    return Check("receipts のデータ行数", True, detail)


def _check_meta(
    service: Any,
    deps: SimpleNamespace,
    sheet_id: str,
    client_email: str,
) -> Tuple[List[Check], List[str]]:
    """_meta の A1:B5 を読み、見出しが 5.1 のとおりか確認する。"""
    notes: List[str] = []
    try:
        rows = _get_values(service, sheet_id, "_meta!A1:B5")
    except Exception as exc:
        detail, action = _explain_api_error(
            exc,
            deps,
            api_name="Google Sheets API",
            what="スプレッドシート",
            client_email=client_email,
            sheet_id=sheet_id,
            resource="sheet",
        )
        return [Check("「_meta」の A1:B5", False, detail, action)], notes

    meta_values: List[Tuple[str, str]] = []
    for index in range(5):
        row = rows[index] if index < len(rows) else []
        label = _cell_text(row[0]) if len(row) > 0 else ""
        value = _cell_text(row[1]) if len(row) > 1 else ""
        meta_values.append((label, value))

    for index, (label, value) in enumerate(meta_values, start=1):
        print(f"  A{index}: {label or '(空)'} / B{index}: {value or '(空)'}")

    # B 列（month / seq / 日時）は運用で変わるので、形の検証はしない。
    # 見出しだけは設計 5.1 と一致していないと、後続の読み書きが誤る。
    wrong_labels = []
    for index, ((label, _value), expected) in enumerate(
        zip(meta_values, EXPECTED_META_LABELS), start=1
    ):
        if label != expected:
            wrong_labels.append(
                f"A{index}=「{label or '(空)'}」（期待「{expected}」）"
            )

    if wrong_labels:
        check = Check(
            "「_meta」の A1:B5",
            False,
            "見出しが違います: " + " / ".join(wrong_labels),
            "_meta の A1:A5 を month / seq / prev_month / prev_seq / "
            "last_notify_at に直してください（docs/design.md 5.1）。",
        )
    else:
        check = Check("「_meta」の A1:B5", True, "見出し 5 件は期待どおり")

    if not meta_values[0][1]:
        notes.append(
            "_meta の B1（month）が空です。"
            "初回の採番で Modal が設定する想定なら問題ありません。"
        )

    return [check], notes


def _check_sheets(
    deps: SimpleNamespace,
    credentials: Any,
    sheet_id: str,
    client_email: str,
) -> Tuple[List[Check], List[str]]:
    """Sheets API 側の確認（タイトル・タブ・receipts・_meta）。"""
    results: List[Check] = []
    notes: List[str] = []

    # なぜ build をここで分けるか: Sheets が失敗しても Drive の確認は続けたいため。
    try:
        service = deps.build("sheets", "v4", credentials=credentials)
    except Exception as exc:
        detail, action = _explain_api_error(
            exc,
            deps,
            api_name="Google Sheets API",
            what="Sheets API クライアント",
            client_email=client_email,
            sheet_id=sheet_id,
            resource="sheet",
        )
        results.append(
            Check("Sheets API クライアントの初期化", False, detail, action)
        )
        notes.append("Sheets API を初期化できなかったため、シートの項目は未確認です。")
        return results, notes

    print()
    print("[1] スプレッドシート")
    try:
        spreadsheet = (
            service.spreadsheets()
            .get(
                spreadsheetId=sheet_id,
                # タイトルとタブ名だけ取る。セルの中身は values().get で読む。
                fields="properties.title,sheets.properties",
            )
            .execute()
        )
    except Exception as exc:
        detail, action = _explain_api_error(
            exc,
            deps,
            api_name="Google Sheets API",
            what="スプレッドシート",
            client_email=client_email,
            sheet_id=sheet_id,
            resource="sheet",
        )
        results.append(Check("スプレッドシートを開く", False, detail, action))
        print(f"  開けませんでした: {detail}")
        notes.append(
            "スプレッドシートを開けなかったため、"
            "タブ・ヘッダ・行数・_meta は未確認です。"
        )
        return results, notes

    properties = spreadsheet.get("properties") or {}
    title = _cell_text(properties.get("title")) or "(タイトルなし)"

    tabs: List[Tuple[str, bool]] = []
    for sheet in spreadsheet.get("sheets") or []:
        tab_properties = sheet.get("properties") or {}
        tab_name = _cell_text(tab_properties.get("title"))
        tabs.append((tab_name, bool(tab_properties.get("hidden"))))

    results.append(Check("スプレッドシートを開く", True, f"タイトル: {title}"))
    print(f"  タイトル: {title}")
    if tabs:
        shown = ", ".join(
            f"{name}{'（非表示）' if hidden else ''}" for name, hidden in tabs
        )
        print(f"  タブ: {shown}")
    else:
        print("  タブ: (なし)")

    tab_names = [name for name, _hidden in tabs]
    for tab in REQUIRED_TABS:
        exists = tab in tab_names
        results.append(
            Check(
                f"「{tab}」タブ",
                exists,
                "あります" if exists else "ありません",
                "" if exists else _TAB_ACTIONS[tab],
            )
        )

    print()
    print("[2] receipts")
    if "receipts" in tab_names:
        header_check = _check_receipts_header(
            service, deps, sheet_id, client_email
        )
        results.append(header_check)
        print(f"  1 行目: {'OK' if header_check.ok else 'NG'}")
        if not header_check.ok:
            print(f"    {header_check.detail}")

        rows_check = _check_receipts_rows(service, deps, sheet_id, client_email)
        results.append(rows_check)
        print(f"  データ行数: {'OK' if rows_check.ok else 'NG'}")
        if rows_check.detail:
            print(f"    {rows_check.detail}")
    else:
        print("  receipts タブが無いため、ヘッダとデータ行数は確認できません。")
        notes.append("receipts タブが無いため、ヘッダとデータ行数は未確認です。")

    print()
    print("[3] _meta")
    if "_meta" in tab_names:
        meta_checks, meta_notes = _check_meta(service, deps, sheet_id, client_email)
        results.extend(meta_checks)
        notes.extend(meta_notes)
        for meta_check in meta_checks:
            if not meta_check.ok:
                print(f"    {meta_check.detail}")
    else:
        print("  _meta タブが無いため、A1:B5 は確認できません。")
        notes.append("_meta タブが無いため、A1:B5 は未確認です。")

    return results, notes


def _escape_drive_query(value: str) -> str:
    """Drive の q 文字列用に値をエスケープする。

    なぜ: q は単一引用符で囲むため、値に ' や \\ が入るとクエリが壊れる。
    今回のフォルダ名には無いが、将来名前を変えても壊れないようにする。
    """
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _drive_folder_action(client_email: str) -> str:
    """Drive フォルダが見つからないときの共通アクション（1 行）。

    どのフォルダが無いかは NG の detail 側に出るので、ここでは
    「見つからないフォルダを共有する」という共通の next action だけを返す。
    こうすると 5 フォルダとも共有漏れのときに同じ行を 5 回出さずに済む。
    """
    return (
        "見つからない Drive フォルダをサービスアカウント"
        f"（{client_email}）に共有してください（編集者）。"
        "フォルダ名が違う場合も確認してください。"
    )


def _check_drive(
    deps: SimpleNamespace,
    credentials: Any,
    client_email: str,
    sheet_id: str,
) -> Tuple[List[Check], List[str]]:
    """Drive の 5 フォルダがサービスアカウントから見えるか名前で検索する。"""
    results: List[Check] = []
    notes: List[str] = []

    try:
        service = deps.build("drive", "v3", credentials=credentials)
    except Exception as exc:
        detail, action = _explain_api_error(
            exc,
            deps,
            api_name="Google Drive API",
            what="Drive API クライアント",
            client_email=client_email,
            sheet_id=sheet_id,
            resource="drive",
        )
        results.append(
            Check("Drive API クライアントの初期化", False, detail, action)
        )
        notes.append("Drive API を初期化できなかったため、フォルダは未確認です。")
        return results, notes

    print()
    print("[4] Drive フォルダ")
    stopped = False
    for name in DRIVE_FOLDERS:
        if stopped:
            continue

        query = (
            f"name = '{_escape_drive_query(name)}' "
            "and mimeType = 'application/vnd.google-apps.folder' "
            "and trashed = false"
        )
        try:
            response = (
                service.files()
                .list(
                    q=query,
                    fields="files(id,name)",
                    pageSize=10,
                    # 共有ドライブを使っていても検索できるようにする。
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
        except Exception as exc:
            detail, action = _explain_api_error(
                exc,
                deps,
                api_name="Google Drive API",
                what=f"Drive フォルダ「{name}」",
                client_email=client_email,
                sheet_id=sheet_id,
                resource="drive",
            )
            results.append(Check(f"Drive フォルダ「{name}」", False, detail, action))
            print(f"  {name}: NG（{detail}）")
            notes.append("Drive API のエラーにより、残りのフォルダは未確認です。")
            # 同じ API エラーを 5 回繰り返しても情報が増えないため、ここで止める。
            stopped = True
            continue

        files = response.get("files") or []
        if files:
            detail = "見つかりました"
            if len(files) > 1:
                detail += f"（同名 {len(files)} 件。重複に注意）"
            results.append(Check(f"Drive フォルダ「{name}」", True, detail))
            print(f"  {name}: OK（{detail}）")
        else:
            results.append(
                Check(
                    f"Drive フォルダ「{name}」",
                    False,
                    "見つかりません",
                    _drive_folder_action(client_email),
                )
            )
            print(f"  {name}: NG（見つかりません）")

    return results, notes


def _print_summary(results: List[Check], notes: List[str]) -> int:
    """[OK]/[NG] の一覧と「次にやること」を出し、終了コードを返す。"""
    if not results:
        print()
        print("チェック項目を実行できませんでした。上記のエラーを確認してください。")
        return 1

    ok_count = sum(1 for result in results if result.ok)
    ng_count = len(results) - ok_count

    print()
    print("=" * 60)
    print(f"チェック結果: {ok_count} OK / {ng_count} NG（全 {len(results)} 項目）")
    print("=" * 60)

    for result in results:
        mark = "OK" if result.ok else "NG"
        if result.detail:
            print(f"[{mark}] {result.name}: {result.detail}")
        else:
            print(f"[{mark}] {result.name}")

    if notes:
        print()
        print("未確認・補足:")
        for note in notes:
            print(f"  - {note}")

    if ng_count:
        print()
        print("次にやること:")
        actions: List[str] = []
        for result in results:
            if result.ok or not result.action:
                continue
            # 同じ原因（例: 5 フォルダとも共有漏れ）で同じ行を繰り返さない。
            if result.action in actions:
                continue
            actions.append(result.action)
        if actions:
            for index, action in enumerate(actions, start=1):
                print(f"  {index}. {action}")
        else:
            print("  上記の NG の詳細を確認してください。")
    else:
        print()
        print("すべて OK です。このスクリプトの範囲では Google 側の設定に問題ありません。")

    print()
    return 1 if ng_count else 0


def main() -> int:
    """確認を実行して終了コードを返す。

    終了コード:
        0 = 全部 OK
        1 = NG あり、またはチェックを実行できなかった
            （ライブラリ不足・secrets 欠落・JSON 不正・認証情報の作成失敗を含む）
    """
    print("ReceiptFlow Google 設定チェック（読み取り専用）")
    print("=" * 60)

    if sys.version_info < (3, 8):
        print("エラー: Python 3.8 以上が必要です。")
        return 1

    # google 系はここで import する（トップレベルでは import しない）。
    try:
        deps = _import_google()
    except ImportError as exc:
        print("エラー: Google API のライブラリが入っていません。")
        print(f"  （{exc}）")
        print("  pip install -r tools\\requirements.txt を実行してください。")
        return 1

    missing_files = [
        path for path in (SA_PATH, SHEET_ID_PATH) if not path.is_file()
    ]
    if missing_files:
        print("エラー: 必要なファイルがありません。")
        for path in missing_files:
            print(f"  - {_rel(path)}")
        print(
            "  secrets/README.md の手順で用意してください"
            "（値はチャット・ログ・コミットに貼らない）。"
        )
        return 1

    sheet_id = _read_sheet_id()
    if not sheet_id:
        return 1

    sa_info = _read_sa_json()
    if not sa_info:
        return 1

    client_email = _cell_text(sa_info.get("client_email"))
    print(f"  サービスアカウント: {client_email}（この宛先に共有されているか確認）")
    print(f"  {SA_DISPLAY}: 読み込み OK（中身は表示しません）")
    print(f"  {SHEET_ID_DISPLAY}: 読み込み OK（値は表示しません）")

    credentials = _build_credentials(deps, sa_info)
    if credentials is None:
        return 1

    print()
    print("Google に接続して読み取りチェックを行います...")

    results: List[Check] = []
    notes: List[str] = []

    sheet_results, sheet_notes = _check_sheets(
        deps, credentials, sheet_id, client_email
    )
    results.extend(sheet_results)
    notes.extend(sheet_notes)

    drive_results, drive_notes = _check_drive(
        deps, credentials, client_email, sheet_id
    )
    results.extend(drive_results)
    notes.extend(drive_notes)

    return _print_summary(results, notes)


if __name__ == "__main__":
    raise SystemExit(main())


# このスクリプトが Google に対して行う呼び出し（すべて読み取り）:
#   spreadsheets().get          ... タイトルとタブ名
#   spreadsheets().values().get ... セル値
#   files().list                ... Drive フォルダの検索
# append / update / batchUpdate / files().create などは書かない。
