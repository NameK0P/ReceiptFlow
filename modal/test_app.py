# -*- coding: utf-8 -*-
"""app.py の分岐の検証（偽 modal・偽 Google・偽 pypdfium2・偽モデル。ネットワークにも実アカウントにも出ない）。

なぜ core と分けるか:
    「stale_month で採番しない」「他の番号の重複では止めない」「PDF のテキスト経路
    では画像化しない」「ダウンロードの戻り値が bytes でなければ 01 に残す」は
    core の関数だけでは通らない（run / _handle_pdf / _download の分岐）。
    ここで実際に run() を通す。

実行（リポジトリ直下から）:
    python -m unittest discover -s modal -p "test_*.py" -v

外部パッケージは要らない。modal / googleapiclient（MediaIoBaseDownload）/ pypdfium2
は sys.modules に偽物を入れてから app を読む（実物の API も PDF も使わない）。
Pillow も使わない（画像のデコードは app._to_image を差し替えて省く。ここで見たい
のは配線であって画像処理ではない）。
"""

from __future__ import annotations

import contextlib
import inspect
import io
import os
import re
import sys
import types
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import core  # noqa: E402


# ==== 偽 googleapiclient（MediaIoBaseDownload だけ使う）====


class FakeMediaRequest:
    """`files().get_media()` が返す HttpRequest の代わり（URI の代わりに payload を持つ）。"""

    def __init__(self, payload):
        self.payload = payload


class FakeMediaIoBaseDownload:
    """MediaIoBaseDownload の代わり。chunksize ごとに fd へ書く（実物と同じ手順）。"""

    def __init__(self, fd, request, chunksize=1024 * 1024):
        self._fd = fd
        self._request = request
        self._chunksize = chunksize
        self._offset = 0

    def next_chunk(self):
        payload = self._request.payload
        chunk = payload[self._offset:self._offset + self._chunksize]
        self._fd.write(chunk)
        self._offset += len(chunk)
        return None, self._offset >= len(payload)


def _install_fake_googleapiclient() -> None:
    http = types.ModuleType("googleapiclient.http")
    http.MediaIoBaseDownload = FakeMediaIoBaseDownload
    package = types.ModuleType("googleapiclient")
    package.http = http
    sys.modules["googleapiclient"] = package
    sys.modules["googleapiclient.http"] = http


# ==== 偽 modal（import より先に入れる）====


def _install_fake_modal() -> None:
    module = types.ModuleType("modal")

    class Image:
        def __init__(self, *args, **kwargs):
            self.pip_args = ()
            self.local_files = ()

        @staticmethod
        def debian_slim(python_version=None):
            return Image()

        def pip_install(self, *args):
            self.pip_args = args
            return self

        def add_local_file(self, *args, **kwargs):
            self.local_files = args
            return self

    class Cron:
        def __init__(self, cron_string, timezone="UTC"):
            self.cron_string = cron_string
            self.timezone = timezone

    class Volume:
        def __init__(self, name):
            self.name = name

        @staticmethod
        def from_name(name, create_if_missing=False):
            return Volume(name)

        def commit(self):
            return None

    class Secret:
        def __init__(self, name):
            self.name = name

        @staticmethod
        def from_name(name, **kwargs):
            return Secret(name)

    class App:
        def __init__(self, name):
            self.name = name
            self.function_kwargs = {}

        def function(self, **kwargs):
            def decorator(func):
                self.function_kwargs[func.__name__] = kwargs
                return func

            return decorator

        def local_entrypoint(self, **kwargs):
            def decorator(func):
                return func

            return decorator

    module.Image = Image
    module.Cron = Cron
    module.Volume = Volume
    module.Secret = Secret
    module.App = App
    sys.modules["modal"] = module


_install_fake_modal()
_install_fake_googleapiclient()

import app  # noqa: E402

# 固定の「今日」。テストが実行日の月に左右されないようにする。
TODAY = datetime(2026, 11, 4, 9, 0, 0, tzinfo=core.JST)
MONTH = "202611"


# ==== 偽 pypdfium2（実 PDF を使わない）====


class FakePdfium:
    """pypdfium2 の代わり。テキスト・失敗・描画回数をテストが差し替える。

    app は `import pypdfium2` を関数の中で行うので、sys.modules に入れておけば
    差し替わる。実 PDF・実ライブラリ・Pillow は要らない（描画結果は目印だけ）。
    """

    def __init__(self):
        self.text = ""
        self.page_size = (595.0, 842.0)  # A4（pt）
        self.fail_open = None
        self.fail_text = None
        self.fail_render = None
        self.opens = 0
        self.closes = 0  # 閉じた回数（opens == closes をテストで見る）
        self.renders = []  # render に渡された scale

    def install(self):
        sys.modules["pypdfium2"] = self._module()

    @staticmethod
    def uninstall():
        sys.modules.pop("pypdfium2", None)

    def _module(self):
        source = self

        class TextPage:
            def __init__(self, src):
                self._src = src

            def get_text_bounded(self):
                if self._src.fail_text:
                    raise self._src.fail_text
                return self._src.text

            def close(self):
                return None

        class Bitmap:
            def to_pil(self):
                return RenderedPage()

            def close(self):
                return None

        class RenderedPage:
            """`to_pil()` の戻り値。convert("RGB") だけ真似る。"""

            def __init__(self):
                self.mode = ""

            def convert(self, mode):
                self.mode = mode
                return self

        class Page:
            def __init__(self, src, index):
                self._src = src
                self.index = index

            def get_size(self):
                return self._src.page_size

            def get_textpage(self):
                return TextPage(self._src)

            def render(self, scale=1):
                if self._src.fail_render:
                    raise self._src.fail_render
                self._src.renders.append(scale)
                return Bitmap()

            def close(self):
                return None

        class PdfDocument:
            def __init__(self, data):
                source.opens += 1
                if source.fail_open:
                    raise source.fail_open
                self._src = source

            def __getitem__(self, index):
                # 2 ページ目以降を読み始めたら落とす（1 ページ目だけの約束の見張り）。
                if index != 0:
                    raise AssertionError(f"2 ページ目以降を読んでいる: index={index}")
                return Page(self._src, index)

            def __len__(self):
                return 1

            def close(self):
                source.closes += 1
                return None

        module = types.ModuleType("pypdfium2")
        module.PdfDocument = PdfDocument
        return module


# ==== 偽 Google ====


class FakeHttpError(Exception):
    """HttpError の代わり。str() にリクエスト URL を含める（実物と同じ）。"""

    def __init__(self, status=404, url="https://sheets.googleapis.com/v4/x"):
        self.url = url
        self.resp = SimpleNamespace(status=status)
        super().__init__(
            f"<HttpError {status} when requesting {url} returned "
            '"Requested entity was not found.">'
        )


class Req:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


HEADER = [
    "ID", "受信日時", "ファイル名", "DriveファイルID", "状態", "判定", "AI所見",
    "金額", "取引日", "取引先", "勘定科目", "返信本文", "返信日時", "再質問回数",
    "更新日時", "メモ", "支払手段", "内容ハッシュ",
]


class Book:
    """スプレッドシートの状態。"""

    COLUMN_COUNT = len(HEADER)  # 18（A〜R）

    def __init__(self, meta_month=MONTH, meta_seq=0, extra_rows=()):
        self.meta = [["month", meta_month], ["seq", meta_seq]]
        self.rows = [list(HEADER)] + [list(row) for row in extra_rows]
        self.log = []
        self.meta_writes = []
        self.fail_ab = None
        self.fail_meta = None
        self.fail_append = False  # receipts への追記を失敗させる（write_error）
        self.fail_log = False  # _log への追記を失敗させる（実行が止まらないこと）
        self.fail_batch = None  # values.batchUpdate を失敗させる（例外を入れる）
        # values.batchUpdate の呼び出し（成功・失敗を問わず 1 回ごとに data を残す）。
        # 「3 行変わっても 1 回にまとまる」を数えるために使う（14.11）。
        self.batch_calls = []
        self.last_notify_at = ""  # _meta B5（通知の前置きの基準）

    def _padded(self, row):
        """R 列まで空で埋める（17 列の古い行が混ざっていても読めること）。"""
        values = list(row)
        values.extend([""] * (self.COLUMN_COUNT - len(values)))
        return values

    def get(self, range_a1):
        if range_a1.startswith("_meta"):
            if self.fail_meta is not None:
                raise self.fail_meta
            return [
                list(row) for row in self.meta
            ] + [
                ["prev_month", ""],
                ["prev_seq", ""],
                ["last_notify_at", self.last_notify_at],
            ]
        if range_a1 == "receipts!A2:R":
            return [self._padded(row) for row in self.rows[1:]]
        if range_a1 == "receipts!A2:B":
            if self.fail_ab is not None:
                raise self.fail_ab
            return [[row[0], row[1]] for row in self.rows[1:]]
        if range_a1.startswith("receipts!E"):
            cells = range_a1.split("!")[1].split(":")
            if len(cells) == 2 and cells[0].startswith("E") and cells[1].startswith("L"):
                sheet_row = int(cells[0][1:])
                row = self.rows[sheet_row - 1]
                values = list(row) + [""] * 12
                return [values[4:12]]
        if range_a1 == "_log!A2:F":
            return [list(row) for row in self.log]
        raise AssertionError(f"想定外の range: {range_a1}")

    def append(self, range_a1, row):
        if range_a1.startswith("_log"):
            if self.fail_log:
                raise FakeHttpError(400, "https://sheets.googleapis.com/v4/log")
            self.log.append(list(row))
            number = len(self.log) + 1
            return {"updates": {"updatedRange": f"_log!A{number}:F{number}"}}
        if self.fail_append:
            raise FakeHttpError(400, "https://sheets.googleapis.com/v4/values")
        self.rows.append(list(row))
        number = len(self.rows)
        return {"updates": {"updatedRange": f"receipts!A{number}:R{number}"}}

    def update(self, range_a1, values):
        if range_a1.endswith("B5"):  # _meta の last_notify_at（15.1）
            self.last_notify_at = values[0][0]
            self.meta_writes.append((range_a1, values))
            return {}
        self.meta_writes.append((range_a1, values))
        self.meta = [["month", values[0][0]], ["seq", values[1][0]]]
        return {}

    def batch_update(self, data):
        self.batch_calls.append(list(data))
        if self.fail_batch is not None:
            raise self.fail_batch
        for item in data:
            cell = item["range"].split("!")[1]
            column = ord(cell[0]) - ord("A")
            sheet_row = int(cell[1:])
            row = self.rows[sheet_row - 1]
            while len(row) <= column:
                row.append("")
            row[column] = item["values"][0][0]
        return {}


class Drive:
    def __init__(self, book, files):
        self.book = book
        self.listing = files
        self.media = {}
        self.moves = []
        self.fail_move = set()
        # フォルダ検索の観測用。folder_results[名前]=0 で「見つからない」、
        # =2 で「同名が 2 件」を再現する（既定は 1 件）。
        self.folder_results = {}
        self.folder_calls = []  # [(q, kwargs)]
        # 診断情報（folder_not_found）用。親の名前・直下のフォルダ数・取得失敗。
        self.root_name = "経費レシート"
        self.root_child_count = 5
        self.fail_root_get = False
        self.folder_children_calls = []  # [(q, kwargs)]
        self.metadata_calls = []  # [(fileId, kwargs)]
        # 年フォルダ（4章）。(親ID, 年) → フォルダ ID。create の記録と失敗の再現。
        self.year_folders = {}
        # 同名の年フォルダが 2 件ある状態（14.11 の warn を見る）。
        self.year_folder_duplicates = set()  # {(親ID, 年)}
        self.year_calls = []  # [(q, kwargs)]
        self.year_creates = []  # [(body, supportsAllDrives)]
        self.fail_year_create = False
        # リネーム（14.2）。renames は成功した (file_id, 新名, supportsAllDrives)。
        self.renames = []
        self.fail_rename = False
        # 実ファイルのメタデータ（再判定。15.2）。file_id → {name, mimeType, parents}。
        self.file_meta = {}
        # フォルダ直下のファイル（14.11）。folder_id → [{"id","name"}]。
        self.folder_files = {}
        self.fail_list_folders = set()  # このフォルダ ID の一覧を 403 にする
        # 一覧を返す直前に呼ぶフック（14.11 の競合＝スナップショット後の E 変更を再現）。
        self.on_list_folder = None
        self.folder_ids = {
            "01_未仕分け": "F01",
            "02_経費": "F02",
            "03_対象外": "F03",
            "04_不明": "F04",
            "05_手動確認": "F05",
        }

    @property
    def folder_queries(self):
        return [q for q, _kwargs in self.folder_calls]

    def files(self):
        return self

    def list(self, q=None, **kwargs):
        def run():
            for name, folder_id in self.folder_ids.items():
                if f"name = '{name}'" in q:
                    self.folder_calls.append((q, dict(kwargs)))
                    count = self.folder_results.get(name, 1)
                    return {
                        "files": [
                            {
                                "id": folder_id if index == 0
                                else f"{folder_id}-{index}",
                                "name": name,
                                "createdTime": "2026-01-01T00:00:00Z",
                            }
                            for index in range(count)
                        ]
                    }
            # 年フォルダ（02_経費/YYYY など）: `'<親ID>' in parents and name = 'YYYY'`。
            # 5 フォルダや診断クエリより先に判定する（name が 4 桁のときだけ）。
            year_match = re.search(r"name = '(\d{4})'", q)
            parent_match = re.match(r"'([^']+)' in parents", q)
            if year_match and parent_match:
                self.year_calls.append((q, dict(kwargs)))
                key = (parent_match.group(1), year_match.group(1))
                if key in self.year_folder_duplicates:
                    return {
                        "files": [
                            {"id": f"DUP{index}", "name": key[1]}
                            for index in range(2)
                        ]
                    }
                if key in self.year_folders:
                    return {
                        "files": [
                            {"id": self.year_folders[key], "name": key[1]}
                        ]
                    }
                return {"files": []}
            # 診断用: 親フォルダ直下のフォルダ一覧（name 条件なし・mimeType のみ）。
            # ここを 01 の列挙と取り違えると children= の件数がずれる。
            if "in parents" in q and "application/vnd.google-apps.folder" in q:
                self.folder_children_calls.append((q, dict(kwargs)))
                return {
                    "files": [
                        {"id": f"CHILD{index}", "name": f"f{index}"}
                        for index in range(self.root_child_count)
                    ]
                }
            if "in parents" in q:
                parent = re.match(r"'([^']+)' in parents", q)
                parent_id = parent.group(1) if parent else ""
                if parent_id == "F01":
                    return {"files": list(self.listing)}
                if parent_id in self.fail_list_folders:
                    # 403 は再試行しない（429/5xx だけ再試行する）。
                    raise FakeHttpError(
                        403, "https://www.googleapis.com/drive/v3/files"
                    )
                if self.on_list_folder is not None:
                    self.on_list_folder(parent_id)
                return {"files": list(self.folder_files.get(parent_id, []))}
            raise AssertionError(q)

        return Req(run)

    def create(self, body=None, fields=None, supportsAllDrives=None):
        """年フォルダの作成（4章）。body={"name": "YYYY", "parents": [親ID]}。"""
        self.year_creates.append((dict(body or {}), supportsAllDrives))

        def run():
            if self.fail_year_create:
                # 403 は再試行しない（429/5xx だけ再試行する）。
                raise FakeHttpError(403, "https://www.googleapis.com/drive/v3/files")
            name = str((body or {}).get("name") or "")
            parent = str(((body or {}).get("parents") or [""])[0])
            folder_id = f"{parent}-{name}"
            self.year_folders[(parent, name)] = folder_id
            return {"id": folder_id}

        return Req(run)

    def get_media(self, fileId, supportsAllDrives=None):
        # 共有ドライブ対応（supportsAllDrives）が渡っていることも見る（C5）。
        assert supportsAllDrives is True, supportsAllDrives
        # 既定の中身は**ファイルごとに変える**。同じにすると内容ハッシュが
        # 一致し、別ファイルが重複として扱われてしまう（14.10）。
        return FakeMediaRequest(
            self.media.get(fileId, f"image-bytes:{fileId}".encode())
        )

    def get(self, fileId, alt=None, fields=None, supportsAllDrives=None):
        # 使ってはいけない経路。`get(alt="media")` は alt を無視して
        # `?alt=json`（メタデータ）を取りに行く（実測）。ここに戻ったら落とす。
        if alt is not None:
            raise AssertionError(
                "files().get(alt='media') は alt を無視して JSON を取る。"
                "ダウンロードは get_media を使うこと"
            )
        self.metadata_calls.append((fileId, dict(supportsAllDrives=supportsAllDrives)))
        if fileId == "ROOT1":
            # 親フォルダのメタデータ（folder_not_found の診断）。
            if self.fail_root_get:
                raise FakeHttpError(
                    404, "https://www.googleapis.com/drive/v3/files/R"
                )
            return Req(
                lambda: {
                    "id": fileId,
                    "name": self.root_name,
                    "mimeType": "application/vnd.google-apps.folder",
                }
            )
        # 実ファイル（再判定の材料。15.2）。登録が無ければ 404（消えた扱い）。
        info = self.file_meta.get(fileId)
        if info is None:
            raise FakeHttpError(
                404, f"https://www.googleapis.com/drive/v3/files/{fileId}"
            )

        def payload():
            values = {
                "id": fileId,
                "name": info.get("name", ""),
                "mimeType": info.get("mimeType", "image/png"),
            }
            if fields and "parents" in fields:
                values["parents"] = list(info.get("parents") or [])
            return values

        return Req(payload)

    def update(
        self,
        fileId,
        addParents=None,
        removeParents=None,
        body=None,
        fields=None,
        supportsAllDrives=None,
        **kwargs,
    ):
        # 名前の変更（リネーム。14.2）は body={"name": ...} で来る。
        if body and "name" in body:
            new_name = body["name"]

            def rename():
                if self.fail_rename:
                    # 403 は再試行しない（429/5xx だけ再試行する）。
                    raise FakeHttpError(
                        403, "https://www.googleapis.com/drive/v3/files/X"
                    )
                self.renames.append((fileId, new_name, supportsAllDrives))
                return {"id": fileId, "name": new_name}

            return Req(rename)

        def run():
            if fileId in self.fail_move:
                # 400 は再試行しない（429/5xx だけ再試行する）。
                raise FakeHttpError(400, "https://www.googleapis.com/drive/v3/files/X")
            self.moves.append((fileId, addParents, removeParents))
            return {"id": fileId}

        return Req(run)


class StrictDrive(Drive):
    """`get_media` が `supportsAllDrives` を受けない版の Drive（古い discovery）。"""

    def get_media(self, fileId, **kwargs):
        if "supportsAllDrives" in kwargs:
            raise TypeError(
                "Got an unexpected keyword argument 'supportsAllDrives'"
            )
        return FakeMediaRequest(
            self.media.get(fileId, f"image-bytes:{fileId}".encode())
        )


class Sheets:
    def __init__(self, book):
        self.book = book

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def get(self, spreadsheetId, range, valueRenderOption=None):
        return Req(lambda: {"values": self.book.get(range)})

    def append(self, spreadsheetId, range, valueInputOption=None,
               insertDataOption=None, body=None):
        return Req(lambda: self.book.append(range, body["values"][0]))

    def update(self, spreadsheetId, range, valueInputOption=None, body=None):
        return Req(lambda: self.book.update(range, body["values"]))

    def batchUpdate(self, spreadsheetId, body=None):
        return Req(lambda: self.book.batch_update(body["data"]))


class Judge:
    """常に「経費・548円・2026-11-03」を返す偽モデル。

    `calls` に「どちらの経路で何を渡されたか」を残す（テキスト経路で画像化して
    いないこと・画像経路でテキストを渡していないことをテストで見る）。
    `result` を差し替えると、近似重複のテストで金額・日付・店名を変えられる。
    """

    calls = []  # [( "image" | "text", 渡されたもの )]
    result = None  # None なら _RESULT
    queue = []  # 先頭から 1 件ずつ使う（同じ実行で別の判定を返したいとき）
    last_model_id = ""  # 最後に渡されたモデル ID（14.4）
    model_ids = []  # 生成された順のモデル ID
    # フェーズ2（15章）。再判定の戻り値・通知の一言・ロード済みかどうか。
    rejudge_result = None
    rejudge_calls = []
    comment_text = ""
    comments = []
    is_loaded = False
    on_rejudge = None  # 再判定の直前に呼ぶフック（E の変化を再現）
    events = []  # 呼び出し順（rejudge / judge / notify。15.3）

    def __init__(self, model_id=""):
        self.model_id = model_id
        Judge.last_model_id = model_id
        Judge.model_ids.append(model_id)

    _RESULT = {
        "is_receipt": True,
        "verdict": "経費",
        "amount": 548,
        "date": "2026-11-03",
        "vendor": "コンビニＡＢＣ",
        "category": "会議費",
        "reason": "打ち合わせ用のお茶",
        "confidence": 0.83,
    }

    @classmethod
    def _current(cls):
        if cls.queue:
            return cls.queue.pop(0)
        return cls.result if cls.result is not None else cls._RESULT

    @property
    def loaded(self):
        return Judge.is_loaded

    def judge(self, image):
        Judge.calls.append(("image", image))
        Judge.events.append("judge")
        return core.normalize_result(dict(self._current())), False

    def judge_text(self, text):
        Judge.calls.append(("text", text))
        Judge.events.append("judge")
        return core.normalize_result(dict(self._current())), False

    def judge_rejudge(self, context, *, image=None, pdf_text=""):
        Judge.calls.append(("rejudge", context))
        Judge.rejudge_calls.append(context)
        Judge.events.append("rejudge")
        if Judge.on_rejudge is not None:
            Judge.on_rejudge()
        raw = Judge.rejudge_result or Judge._RESULT
        return core.normalize_result(dict(raw)), False

    def comment(self, reason):
        Judge.comments.append(reason)
        return Judge.comment_text


def _image(file_id, name="a.png"):
    return {"id": file_id, "name": name, "mimeType": "image/png"}


def _pdf(file_id, name="invoice.pdf"):
    return {"id": file_id, "name": name, "mimeType": "application/pdf"}


# レシート 1 枚相当の抽出テキスト（50 文字以上・数字あり → テキスト経路）。
PDF_TEXT = """コンビニＡＢＣ 〇〇店
〇〇県〇〇市〇〇 1-2-3
TEL 00-0000-0000
2026年11月3日 14:32
おにぎり 158
お茶 128
小計 286
消費税 28
合計 314 円
クレジットカード
"""


class AppTest(unittest.TestCase):
    """run() を偽物だけで通す。"""

    def setUp(self):
        self._orig = (app._now, app._Judge, app._to_image, app._read_all,
                      app._load_secrets, app._google_clients, app._line_push,
                      app._gas_post_json)
        app._now = lambda: TODAY
        app._Judge = Judge
        # 画像のデコードは Pillow が要る。ここで見たいのは配線なので省く。
        # _to_image は (画像, 理由) を返す契約。
        app._to_image = lambda data: (object(), "")
        app._load_secrets = lambda: {
            "GOOGLE_SA_JSON": "{}",
            "SHEET_ID": "SHEET_ID_LEAK",
            "DRIVE_ROOT_ID": "ROOT1",
            "LINE_TOKEN": "TOKEN",
            "LINE_USER_ID": "U1234567890",
            "GAS_URL": "https://script.google.com/macros/s/test/exec?t=1",
        }
        # 通知は実ネットワークに出さない。呼ばれた本文と宛先を残す（15.1）。
        self.pushes = []
        self.push_targets = []
        self.fail_push = False

        def fake_push(ctx, text, recipients=()):
            self.pushes.append(text)
            self.push_targets.append(list(recipients))
            Judge.events.append("notify")
            if self.fail_push:
                raise FakeHttpError(
                    429, "https://api.line.me/v2/bot/message/push"
                )

        app._line_push = fake_push
        # CSV は GAS に渡す（16.1）。実ネットワークに出さない。
        self.gas_posts = []
        self.gas_status = 200
        self.gas_body = "ok"

        def fake_gas(ctx, payload):
            self.gas_posts.append(dict(payload))
            return self.gas_status, self.gas_body

        app._gas_post_json = fake_gas
        # PDF は実物を使わない（pypdfium2 を偽物に差し替える）。
        self.pdfium = FakePdfium()
        self.pdfium.install()
        Judge.calls = []
        Judge.result = None
        Judge.queue = []
        Judge.last_model_id = ""
        Judge.model_ids = []
        Judge.rejudge_result = None
        Judge.rejudge_calls = []
        Judge.comment_text = ""
        Judge.comments = []
        Judge.is_loaded = False
        Judge.on_rejudge = None
        Judge.events = []
        # run() は経過を標準出力に出す。テストの出力を汚さないように黙らせる。
        self._stdout = io.StringIO()
        self._redirect = contextlib.redirect_stdout(self._stdout)
        self._redirect.__enter__()

    def tearDown(self):
        self._redirect.__exit__(None, None, None)
        FakePdfium.uninstall()
        (app._now, app._Judge, app._to_image, app._read_all,
         app._load_secrets, app._google_clients, app._line_push,
         app._gas_post_json) = self._orig

    def _run(self, files, meta_month=MONTH, meta_seq=0, extra_rows=(), media=None,
             drive_cls=Drive):
        book = Book(meta_month=meta_month, meta_seq=meta_seq, extra_rows=extra_rows)
        drive = drive_cls(book, files)
        if media:
            drive.media = media
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run()
        return book, drive, summary

    @staticmethod
    def _codes(book):
        """実行の記録（run_started / run_finished / run_failed）を除いた E の並び。

        実行の記録は 1 実行につき必ず 1 行ずつ増えるので、各テストの関心
        （そのファイルで何が起きたか）からは外して比べる。
        """
        skip = {core.LOG_RUN_STARTED, core.LOG_RUN_FINISHED, core.LOG_RUN_FAILED}
        return [row[4] for row in book.log if row[4] not in skip]

    @classmethod
    def _log_rows(cls, book, code=None):
        """実行の記録を除いた _log の行（code を指定すればそのコードだけ）。"""
        skip = {core.LOG_RUN_STARTED, core.LOG_RUN_FINISHED, core.LOG_RUN_FAILED}
        rows = [row for row in book.log if row[4] not in skip]
        if code is not None:
            rows = [row for row in rows if row[4] == code]
        return rows

    # --- 正常系 ---

    def test_expense_row_is_appended(self):
        book, drive, summary = self._run([_image("IMG1")])
        self.assertEqual(len(book.rows), 2)
        row = book.rows[1]
        self.assertEqual(row[0], "1")  # A は文字列
        self.assertEqual(row[1], "2026-11-04 09:00:00")  # B は JST
        self.assertEqual(row[4], "完了")  # E
        self.assertEqual(row[5], "経費")
        self.assertEqual(row[13], 0)  # N
        self.assertEqual(row[16], "")  # Q
        self.assertEqual(book.meta[1][1], 1)
        self.assertEqual(drive.moves[-1][1], "F02-2026")
        self.assertEqual(summary["counts"].get("expense"), 1)

    def test_ai_confidence_is_logged(self):
        # confidence は判定に使わないが、_log に残す（14.3）。
        book, _drive, _summary = self._run([_image("IMG1")])
        rows = [row for row in book.log if row[4] == core.LOG_AI_JUDGED]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "info")
        self.assertIn("ai_confidence=0.83", rows[0][5])
        self.assertIn("判定=経費", rows[0][5])
        self.assertIn("file_id=IMG1", rows[0][5])

    # --- 外貨（14.3）---

    def test_foreign_receipt_with_printed_jpy_uses_it(self):
        # カード明細のように円換算額が印字されている外貨は、その円額を H に使う。
        # 換算額があるので「確定できなかった」の warn は出さない。
        Judge.result = dict(
            Judge._RESULT, amount=10.0, currency="USD", amount_jpy=1480
        )
        book, drive, summary = self._run([_image("IMG1", "us_receipt.png")])
        row = book.rows[1]
        self.assertEqual(row[7], 1480)  # H
        self.assertEqual(row[5], "経費")  # F
        self.assertEqual(row[4], "完了")  # E
        self.assertIn("¥1,480（書類の表記 10.0）", row[6])  # G
        self.assertEqual(
            drive.renames[-1][1], "2026-11-03_コンビニＡＢＣ_1480円.png"
        )
        self.assertEqual(self._log_rows(book, core.LOG_FOREIGN_CURRENCY), [])
        self.assertEqual(summary["counts"].get("expense"), 1)

    def test_foreign_receipt_without_jpy_is_unknown_and_not_renamed(self):
        # 円換算額の印字が無い外貨は、H を空にして不明。ファイル名も変えない。
        Judge.result = dict(
            Judge._RESULT, amount=10.0, currency="USD", amount_jpy=None
        )
        book, drive, summary = self._run([_image("IMG1", "us_receipt.png")])
        row = book.rows[1]
        self.assertEqual(row[7], "")  # H は空（10 円として入れない）
        self.assertEqual(row[5], "不明")  # F
        self.assertEqual(row[4], "未返信")  # E（不明なので）
        self.assertIn("外貨（USD）のため金額を確定できません", row[6])
        self.assertEqual(drive.renames, [])  # 3 項目がそろわないのでリネームしない
        self.assertEqual(row[2], "us_receipt.png")  # C は元の名前
        logs = self._log_rows(book, core.LOG_FOREIGN_CURRENCY)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0][1], "warn")
        self.assertIn("currency=USD", logs[0][5])
        self.assertIn("file_id=IMG1", logs[0][5])
        self.assertEqual(summary["counts"].get("unknown"), 1)

    def test_missing_currency_with_foreign_trace_is_not_yen(self):
        # モデルが $ を落として amount=12・currency="" を返しても 12 円で通さない
        # （必須4。G に痕跡があれば外貨として扱う）。
        Judge.result = dict(
            Judge._RESULT, amount=12, currency="", amount_jpy=None,
            reason="切符 $10.00",
        )
        book, _drive, _summary = self._run([_image("IMG1", "us_receipt.png")])
        row = book.rows[1]
        self.assertEqual(row[7], "")  # H は空（12 円として入れない）
        self.assertEqual(row[5], "不明")
        self.assertIn("外貨（?）", row[6])
        logs = self._log_rows(book, core.LOG_FOREIGN_CURRENCY)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0][1], "warn")
        self.assertIn("currency=?", logs[0][5])  # 通貨は分からないことを明示

    # --- C2: _meta が未来月 ---

    def test_future_month_does_not_number_and_moves_to_manual(self):
        book, drive, _summary = self._run(
            [_image("IMG1")], meta_month="202612", meta_seq=9
        )
        # 採番しない＝行も増えない、_meta も書かない。
        self.assertEqual(len(book.rows), 1)
        self.assertEqual(book.meta_writes, [])
        codes = self._codes(book)
        # 判定後にリネームしてから採番で止まる（14.2 の順序）。
        self.assertEqual(codes, [core.LOG_RENAMED, core.LOG_STALE_MONTH])
        stale = self._log_rows(book, core.LOG_STALE_MONTH)[0]
        self.assertEqual(stale[1], "error")
        self.assertIn("file_id=IMG1", stale[5])
        # 判定のあと 05_手動確認 へ移す。
        self.assertEqual(drive.moves[-1][1], "F05")

    # --- C3: 他の番号の重複では止めない ---

    def test_other_number_duplicate_warns_once_and_continues(self):
        extra = [
            ["5", "2026-11-04 09:00:00", "old1.png", "OLD1", "完了", "経費",
             "", 500, "2026-11-03", "A店", "", "", "", 0, "", "", ""],
            ["5", "2026-11-04 09:00:01", "old2.png", "OLD2", "完了", "経費",
             "", 600, "2026-11-03", "B店", "", "", "", 0, "", "", ""],
        ]
        # 2 ファイルとも採番できている（重複 5 で止まらない）。
        # 判定はファイルごとに変える（同じ金額・日付・店名だと近似重複になる）。
        Judge.queue = [
            dict(Judge._RESULT, amount=548),
            dict(Judge._RESULT, amount=680),
        ]
        book, _drive, summary = self._run(
            [_image("IMG1"), _image("IMG2", "b.png")], extra_rows=extra
        )
        self.assertEqual([row[0] for row in book.rows[1:]],
                         ["5", "5", "1", "2"])
        self.assertEqual(summary["counts"].get("expense"), 2)
        warnings = [row for row in book.log
                    if row[4] == core.LOG_SEQ_VERIFY_FAILED]
        self.assertEqual(len(warnings), 1)  # 実行内 1 回だけ
        self.assertEqual(warnings[0][1], "warn")
        self.assertIn("他の番号の重複", warnings[0][5])

    # --- C4: unsupported_type は初回だけ ---

    def test_unsupported_type_is_logged_once(self):
        files = [{"id": "ZIP1", "name": "a.zip", "mimeType": "application/zip"}]
        book, drive, summary = self._run(files)
        # 1 回目
        self.assertEqual(len([r for r in book.log
                              if r[4] == core.LOG_UNSUPPORTED_TYPE]), 1)
        self.assertEqual(summary["counts"].get("unsupported_type"), 1)
        # 2 回目（同じファイルが 01 に残っている＝毎回列挙される）
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run()
        self.assertEqual(len([r for r in book.log
                              if r[4] == core.LOG_UNSUPPORTED_TYPE]), 1)
        self.assertEqual(drive.moves, [])  # 動かさない

    # --- ダウンロード（実機で JPG が unsupported_image になった件）---

    def test_download_passes_bytes_to_to_image(self):
        # MediaIoBaseDownload 経由で生の bytes が _to_image に渡ること。
        seen = []
        app._to_image = lambda data: (seen.append(data) or object(), "")
        book, _drive, summary = self._run(
            [_image("IMG1")], media={"IMG1": b"\xff\xd8\xff\xe0jpeg-bytes"}
        )
        self.assertEqual(seen, [b"\xff\xd8\xff\xe0jpeg-bytes"])
        self.assertEqual(len(book.rows), 2)  # 判定まで進んで 1 行追記
        self.assertEqual(summary["counts"].get("expense"), 1)

    def test_non_bytes_download_is_download_error_and_leaves_file(self):
        # 戻り値が bytes でない（dict 等）→ download_error。04 へは動かさない。
        app._read_all = lambda request: {"error": "not media"}
        book, drive, summary = self._run([_image("IMG1")])
        self.assertEqual(self._codes(book), [core.LOG_DOWNLOAD_ERROR])
        self.assertEqual(self._log_rows(book)[0][1], "error")
        self.assertIn("bytes でない", self._log_rows(book)[0][5])
        self.assertIn("dict", self._log_rows(book)[0][5])
        self.assertEqual(drive.moves, [])  # 01 に残す（次回再挑戦）
        self.assertEqual(len(book.rows), 1)
        self.assertEqual(summary["counts"].get("download_error"), 1)

    def test_empty_download_is_download_error(self):
        book, drive, _summary = self._run(
            [_image("IMG1")], media={"IMG1": b""}
        )
        self.assertEqual(self._codes(book), [core.LOG_DOWNLOAD_ERROR])
        self.assertIn("len=0", self._log_rows(book)[0][5])
        self.assertEqual(drive.moves, [])

    def test_unsupported_image_detail_has_type_len_and_reason(self):
        # 次に別の原因で落ちたとき _log だけで切り分けられるようにする。
        app._to_image = lambda data: (
            None,
            "UnidentifiedImageError: cannot identify image file",
        )
        book, drive, _summary = self._run(
            [_image("IMG1", "IMG_5014.JPG")], media={"IMG1": b"x" * 1234}
        )
        self.assertEqual(self._codes(book), [core.LOG_UNSUPPORTED_IMAGE])
        detail = self._log_rows(book)[0][5]
        self.assertIn("mime=image/png", detail)
        self.assertIn("type=bytes", detail)
        self.assertIn("len=1234", detail)
        self.assertIn("detail=UnidentifiedImageError", detail)
        self.assertEqual(drive.moves[-1][1], "F04")  # 04_不明 へ

    def test_get_media_without_supports_all_drives_falls_back(self):
        # 古い discovery（get_media が supportsAllDrives を受けない）でも取れる。
        book = Book()
        drive = StrictDrive(book, [_image("IMG1")])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run()
        self.assertEqual(len(book.rows), 2)
        self.assertEqual(summary["counts"].get("expense"), 1)

    # --- C1: 例外の詳細に URL（＝シート ID）を残さない ---

    def test_error_detail_hides_sheet_id(self):
        book = Book()
        drive = Drive(book, [_image("IMG1")])
        book.fail_ab = FakeHttpError(
            404,
            "https://sheets.googleapis.com/v4/spreadsheets/SHEET_ID_LEAK/values/x",
        )
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run()
        details = " ".join(row[5] for row in book.log)
        self.assertNotIn("SHEET_ID_LEAK", details)
        self.assertIn("<url>", details)

    # --- 実行の記録（run_started / run_finished / run_failed）---

    def test_schedule_is_jst_5_and_17(self):
        # 朝は 5:00（寝ている間に判定を終え、起きる頃には結果が揃う）、夕方は 17:00。
        self.assertEqual(app.SCHEDULE.cron_string, "0 5,17 * * *")
        self.assertEqual(app.SCHEDULE.timezone, "Asia/Tokyo")
        self.assertIn("5:00", app.SCHEDULE_LABEL)
        self.assertIn("17:00", app.SCHEDULE_LABEL)

    def test_gpu_and_timeout_are_configured(self):
        # 32B は実機で OCR が崩れたため、両プロファイルとも 7B / L4・A10G / 1800。
        mine = app.app.function_kwargs["run"]
        father = app.app.function_kwargs["run_father"]
        for kwargs in (mine, father):
            self.assertEqual(kwargs["gpu"], ["L4", "A10G"])
            self.assertEqual(kwargs["timeout"], 1800)
            self.assertEqual(kwargs["max_containers"], 1)
            # 高価な GPU は並べない（32B を試すときだけ手順どおり切り替える）。
            self.assertNotIn("A100", kwargs["gpu"])
            self.assertNotIn("H100", kwargs["gpu"])

    def test_run_started_and_finished_are_logged(self):
        book, _drive, _summary = self._run([_image("IMG1")])
        first, last = book.log[0], book.log[-1]
        self.assertEqual(first[4], core.LOG_RUN_STARTED)
        self.assertEqual(first[1], "info")
        # 2 セット運用: どちら用の実行か・どのモデルかを F で見分けられる。
        # 既存の run は自分用（profile=mine）。
        self.assertEqual(
            first[5], f"month={MONTH} profile=mine model={app.MODEL_MINE}"
        )
        self.assertEqual(last[4], core.LOG_RUN_FINISHED)
        self.assertEqual(last[1], "info")
        self.assertIn("listed=1", last[5])
        self.assertIn("judged=1", last[5])
        self.assertIn("dup=0", last[5])
        self.assertIn("error=0", last[5])
        self.assertIn("profile=mine", last[5])
        # 実行の記録は 1 回ずつ（増え続けない）。
        codes = [row[4] for row in book.log]
        self.assertEqual(codes.count(core.LOG_RUN_STARTED), 1)
        self.assertEqual(codes.count(core.LOG_RUN_FINISHED), 1)

    def test_run_failed_is_logged_before_reraising(self):
        # 途中で落ちても 1 行残してから投げ直す（例外の扱いは変えない）。
        book = Book()
        # 400 は再試行しない（429/5xx だけ再試行する）ので、テストが待たされない。
        book.fail_meta = FakeHttpError(400, "https://sheets.googleapis.com/v4/meta")
        app._google_clients = lambda sa_json: (Sheets(book), Drive(book, []))
        with self.assertRaises(FakeHttpError):
            app.run()
        codes = [row[4] for row in book.log]
        self.assertEqual(codes[0], core.LOG_RUN_STARTED)
        self.assertEqual(codes[-1], core.LOG_RUN_FAILED)
        self.assertEqual(book.log[-1][1], "error")
        self.assertIn("error=", book.log[-1][5])
        self.assertIn("FakeHttpError", book.log[-1][5])

    def test_log_failure_does_not_stop_the_run(self):
        # _log が書けなくても（シートに _log が無い等）判定と追記は続く。
        book = Book()
        book.fail_log = True
        drive = Drive(book, [_image("IMG1")])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run()
        self.assertEqual(len(book.rows), 2)  # receipts には 1 行増える
        self.assertEqual(book.rows[1][4], "完了")
        self.assertEqual(book.log, [])  # 記録は残らないが止まらない
        self.assertEqual(summary["counts"].get("expense"), 1)

    # --- 2 セット運用（自分用 / 利用者用。14.5）---

    def test_run_is_mine_and_uses_existing_secret(self):
        # 既存の `run` は自分用（`receiptflow`）。`_log` の profile は mine。
        self.assertEqual(app.SECRET_NAME, "receiptflow")
        self.assertEqual(app.receiptflow_secret.name, "receiptflow")
        kwargs = app.app.function_kwargs["run"]
        self.assertEqual(
            [secret.name for secret in kwargs["secrets"]], ["receiptflow"]
        )
        self.assertEqual(kwargs["timeout"], app.TIMEOUT_MINE)
        self.assertEqual(kwargs["max_containers"], 1)
        self.assertEqual(kwargs["gpu"], app.GPU_MINE)
        self.assertEqual(kwargs["volumes"], {app.HF_CACHE: app.hf_volume})

    def test_run_father_uses_father_secret(self):
        # 利用者用は新規の `receiptflow-father`。モデルと GPU は 32B / A100-80GB。
        self.assertEqual(app.SECRET_NAME_FATHER, "receiptflow-father")
        self.assertEqual(app.receiptflow_father_secret.name, "receiptflow-father")
        kwargs = app.app.function_kwargs["run_father"]
        self.assertEqual(
            [secret.name for secret in kwargs["secrets"]], ["receiptflow-father"]
        )
        self.assertIs(kwargs["schedule"], app.SCHEDULE)
        self.assertEqual(kwargs["timeout"], app.TIMEOUT_FATHER)
        self.assertEqual(kwargs["max_containers"], 1)
        self.assertEqual(kwargs["gpu"], app.GPU_FATHER)
        self.assertEqual(kwargs["volumes"], {app.HF_CACHE: app.hf_volume})

    def test_judge_uses_the_profile_model(self):
        # `_Judge` にはプロファイルごとのモデル定数が渡る（14.4）。
        # 32B は実機で OCR が崩れたため、今は両方 7B。
        self.assertEqual(app.MODEL_FATHER, "Qwen/Qwen2.5-VL-7B-Instruct")
        self.assertEqual(app.MODEL_MINE, "Qwen/Qwen2.5-VL-7B-Instruct")
        seen = []

        class SpyJudge:
            def __init__(self, model_id=""):
                seen.append(model_id)

        app._Judge = SpyJudge
        book = Book()
        drive = Drive(book, [])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run()
        self.assertEqual(seen, [app.MODEL_MINE])
        app.run_father()
        self.assertEqual(seen, [app.MODEL_MINE, app.MODEL_FATHER])

    def test_run_logs_mine_profile(self):
        # 既存の run は自分用なので profile=mine（14.5）。
        book, _drive, summary = self._run([])
        self.assertEqual(summary["profile"], "mine")
        started = [row for row in book.log if row[4] == core.LOG_RUN_STARTED][0]
        finished = [row for row in book.log if row[4] == core.LOG_RUN_FINISHED][0]
        self.assertIn("profile=mine", started[5])
        self.assertIn("profile=mine", finished[5])
        self.assertIn(f"model={app.MODEL_MINE}", started[5])

    def test_run_father_logs_father_profile(self):
        # 利用者用は profile=father・7B。処理は自分用と同じ `_run_body`。
        book = Book()
        drive = Drive(book, [])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run_father()
        self.assertEqual(summary["profile"], "father")
        started = [row for row in book.log if row[4] == core.LOG_RUN_STARTED][0]
        finished = [row for row in book.log if row[4] == core.LOG_RUN_FINISHED][0]
        self.assertIn("profile=father", started[5])
        self.assertIn("profile=father", finished[5])
        self.assertIn(f"model={app.MODEL_FATHER}", started[5])

    def test_load_secrets_warns_missing_line(self):
        # どちらのセットも LINE の扱いは従来どおり（未設定なら warn）。
        # setUp は `_load_secrets` を差し替えているので、元の関数を直接呼ぶ。
        real_load = self._orig[4]
        env = {"GOOGLE_SA_JSON": "{}", "SHEET_ID": "SHEET_ID_LEAK"}
        with mock.patch.dict(os.environ, env, clear=True):
            values = real_load()
        self.assertNotIn("LINE_TOKEN", values)
        self.assertNotIn("WEBHOOK_TOKEN", values)
        output = self._stdout.getvalue()
        self.assertIn("LINE_TOKEN", output)
        self.assertIn("WEBHOOK_TOKEN", output)
        self.assertIn("DRIVE_ROOT_ID", output)

    def test_main_has_father_flag(self):
        # `modal run modal\app.py --father` で利用者用を叩ける（bool の CLI フラグ）。
        parameters = inspect.signature(app.main).parameters
        self.assertIn("father", parameters)
        self.assertIs(parameters["father"].default, False)

    # --- 種別ごとの振り分け（回帰の見張り）---

    def test_pdf_text_route_does_not_render(self):
        # テキストが十分な PDF は、テキストだけで判定する（画像化しない）。
        self.pdfium.text = PDF_TEXT
        book, drive, summary = self._run(
            [_pdf("PDF1")], media={"PDF1": b"%PDF-fake"}
        )
        self.assertEqual(len(Judge.calls), 1)
        self.assertEqual(Judge.calls[0][0], "text")
        self.assertIn("コンビニＡＢＣ", Judge.calls[0][1])
        self.assertEqual(self.pdfium.renders, [])  # 1 回も画像化していない
        self.assertEqual(self.pdfium.opens, 1)  # 開いたのは抽出の 1 回だけ
        self.assertEqual(self.pdfium.opens, self.pdfium.closes)  # 閉じ忘れなし
        self.assertEqual(len(book.rows), 2)  # 画像と同じく 1 行追記
        self.assertEqual(book.rows[1][5], "経費")
        self.assertEqual(drive.moves[-1][1], "F02-2026")
        self.assertEqual(summary["counts"].get("pdf_text"), 1)

    def test_pdf_scan_route_renders_first_page(self):
        # テキストが取れない（スキャン PDF）は 1 ページ目を画像化して判定する。
        self.pdfium.text = ""
        book, drive, summary = self._run(
            [_pdf("PDF1")], media={"PDF1": b"%PDF-scan"}
        )
        self.assertEqual(self.pdfium.renders, [app.MAX_IMAGE_SIDE / 842.0])
        self.assertEqual(len(Judge.calls), 1)
        self.assertEqual(Judge.calls[0][0], "image")
        self.assertEqual(len(book.rows), 2)
        self.assertEqual(drive.moves[-1][1], "F02-2026")
        self.assertEqual(summary["counts"].get("pdf_image"), 1)
        # 抽出で 1 回・画像化で 1 回開く。どちらも閉じている（リークなし）。
        self.assertEqual(self.pdfium.opens, 2)
        self.assertEqual(self.pdfium.opens, self.pdfium.closes)

    def test_pdf_short_text_is_treated_as_scan(self):
        # 文字数が足りない（ロゴ・宛名だけ）PDF も画像化する。
        self.pdfium.text = "領収書"
        _book, _drive, summary = self._run(
            [_pdf("PDF1")], media={"PDF1": b"%PDF-scan"}
        )
        self.assertEqual(len(self.pdfium.renders), 1)
        self.assertEqual(summary["counts"].get("pdf_image"), 1)
        self.assertEqual(self.pdfium.opens, self.pdfium.closes)

    def test_pdf_text_extract_error_leaves_file_in_unsorted(self):
        # 壊れた PDF。01 に残して次回再挑戦する（05 へは移さない）。
        self.pdfium.fail_open = ValueError("broken pdf")
        book, drive, summary = self._run(
            [_pdf("PDF1")], media={"PDF1": b"%PDF-broken"}
        )
        self.assertEqual(self._codes(book), [core.LOG_PDF_ERROR])
        self.assertEqual(self._log_rows(book)[0][1], "error")
        self.assertIn("file_id=PDF1", self._log_rows(book)[0][5])
        self.assertIn("抽出に失敗", self._log_rows(book)[0][5])
        self.assertEqual(drive.moves, [])
        self.assertEqual(len(book.rows), 1)  # 行は増えない
        self.assertEqual(summary["counts"].get("pdf_error"), 1)

    def test_pdf_render_error_leaves_file_in_unsorted(self):
        # テキストが無く、画像化にも失敗する PDF。同じく 01 に残す。
        self.pdfium.text = ""
        self.pdfium.fail_render = RuntimeError("render failed")
        book, drive, summary = self._run(
            [_pdf("PDF1")], media={"PDF1": b"%PDF-scan"}
        )
        self.assertEqual(self._codes(book), [core.LOG_PDF_ERROR])
        self.assertIn("画像化に失敗", self._log_rows(book)[0][5])
        self.assertEqual(drive.moves, [])
        self.assertEqual(len(book.rows), 1)
        self.assertEqual(summary["counts"].get("pdf_error"), 1)
        # 抽出の 1 回は開いて閉じている。画像化の回は render で落ちるが、
        # どちらの経路でも開いた数と閉じた数は一致する（finally で閉じている）。
        self.assertEqual(self.pdfium.opens, self.pdfium.closes)

    def test_pdf_error_is_logged_once_per_file(self):
        # 壊れた PDF は 01 に残る＝毎回列挙される。_log は初回だけ（1 日 2 回の
        # 実行で同じ行が増えない）。件数（counts）は毎回数える。
        self.pdfium.fail_open = ValueError("broken pdf")
        book, drive, summary = self._run(
            [_pdf("PDF1")], media={"PDF1": b"%PDF-broken"}
        )
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary2 = app.run()
        rows = [row for row in book.log if row[4] == core.LOG_PDF_ERROR]
        self.assertEqual(len(rows), 1)
        self.assertEqual(summary["counts"].get("pdf_error"), 1)
        self.assertEqual(summary2["counts"].get("pdf_error"), 1)
        self.assertEqual(drive.moves, [])

    def test_dup_file_id_is_moved_by_existing_state(self):
        # D 列に既にあるファイルは行を作らず、既存行の E に合うフォルダへ移す。
        # 既存行の I は 2026-11-03 なので、02/03 は年フォルダ（2026）の直下（4章）。
        cases = {
            "完了": "F02-2026",
            "対象外": "F03-2026",
            "未返信": "F04",
            "手動確認": "F05",
            "返信あり": "F05",  # 表に無い状態は 05 に倒す
            "": "F05",  # E が空
        }
        for state, target in cases.items():
            with self.subTest(state=state or "(空)"):
                existing = [["7", "2026-11-04 08:00:00", "old.png", "IMG_DUP",
                             state, "経費", "", 500, "2026-11-03", "A店",
                             "", "", "", 0, "", "", ""]]
                book, drive, _summary = self._run(
                    [_image("IMG_DUP")], extra_rows=existing
                )
                self.assertEqual(len(book.rows), 2)  # 行は増えない
                self.assertEqual(drive.moves, [("IMG_DUP", target, "F01")])
                self.assertEqual(drive.renames, [])  # D 重複ではリネームしない
                codes = self._codes(book)
                self.assertIn(core.LOG_DUP_FILE_ID, codes)
                self.assertIn(core.LOG_DUP_FILE_MOVED, codes)
                moved = self._log_rows(book, core.LOG_DUP_FILE_MOVED)[0]
                self.assertEqual(moved[1], "info")
                self.assertIn("file_id=IMG_DUP", moved[5])
                self.assertIn("name=a.png", moved[5])
                expected = core.folder_for_state(state)
                if core.needs_year_folder(expected):
                    expected = f"{expected}/2026"  # 年フォルダまで含めて記録する
                self.assertIn(f"移動先={expected}", moved[5])
                self.assertIn("既存番号=7", moved[5])

    def test_dup_file_id_move_failure_is_warn_and_leaves_file(self):
        # 移動に失敗したら warn / move_error。ファイルは 01 に残る（次回再挑戦）。
        existing = [["7", "2026-11-04 08:00:00", "old.png", "IMG_DUP", "完了",
                     "経費", "", 500, "2026-11-03", "A店", "", "", "", 0,
                     "", "", ""]]
        book = Book(extra_rows=existing)
        drive = Drive(book, [_image("IMG_DUP")])
        drive.fail_move = {"IMG_DUP"}
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run()
        self.assertEqual(drive.moves, [])  # 動かせていない＝01 に残る
        codes = self._codes(book)
        self.assertIn(core.LOG_MOVE_ERROR, codes)
        self.assertNotIn(core.LOG_DUP_FILE_MOVED, codes)
        move_row = self._log_rows(book, core.LOG_MOVE_ERROR)[0]
        self.assertEqual(move_row[1], "warn")
        self.assertIn("file_id=IMG_DUP", move_row[5])
        self.assertIn("name=a.png", move_row[5])
        self.assertIn("to=02_経費", move_row[5])
        self.assertIn("HttpError", move_row[5])  # 理由（例外の 1 行）
        self.assertEqual(len(book.rows), 2)  # 行は増えない
        # move_error は error=… に数える（要約で見える）。
        finished = [row for row in book.log
                    if row[4] == core.LOG_RUN_FINISHED][0]
        self.assertIn("error=1", finished[5])

    def test_dup_file_id_is_logged_once_and_moved_again(self):
        # 2 回目の実行でも同じ file_id が 01 にあれば移すが、_log は増やさない。
        existing = [["7", "2026-11-04 08:00:00", "old.png", "IMG_DUP", "完了",
                     "経費", "", 500, "2026-11-03", "A店", "", "", "", 0,
                     "", "", ""]]
        book, drive, _summary = self._run([_image("IMG_DUP")], extra_rows=existing)
        self.assertEqual(len(self._log_rows(book, core.LOG_DUP_FILE_MOVED)), 1)
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run()
        self.assertEqual(len(self._log_rows(book, core.LOG_DUP_FILE_MOVED)), 1)
        self.assertEqual(len(self._log_rows(book, core.LOG_DUP_FILE_ID)), 1)
        self.assertEqual(len(drive.moves), 2)  # 移動自体は毎回行う
        self.assertEqual(len(book.rows), 2)  # 行は増えない

    def test_dup_file_without_row_goes_to_manual(self):
        # D は一致するが行が見つからない（壊れた状態）→ 05 に倒す。
        book = Book()
        drive = Drive(book, [_image("IMG_DUP")])
        ctx = app._Ctx(
            sheets=Sheets(book),
            drive=drive,
            sheet_id="SHEET_ID_LEAK",
            today_month=MONTH,
            seen_at="2026-11-04 09:00:00",
            folders=dict(drive.folder_ids),
        )
        ctx.sheet_rows = []
        app._relocate_duplicate(ctx, file_id="IMG_DUP", name="dup.png")
        self.assertEqual(drive.moves, [("IMG_DUP", "F05", "F01")])
        moved = [row for row in book.log if row[4] == core.LOG_DUP_FILE_MOVED]
        self.assertEqual(len(moved), 1)
        self.assertIn("既存番号=-", moved[0][5])

    # --- 重複検出（14.10）---

    def _rerun(self, book, drive, files, media=None):
        """同じシート・同じ Drive でもう一度 run() する（2 回目の実行）。"""
        drive.listing = list(files)
        for key, value in (media or {}).items():
            drive.media[key] = value
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        return app.run()

    def test_content_hash_is_written_on_every_row(self):
        # Modal が作る行は必ず R（内容ハッシュ）を持つ（次の実行の重複検出に使う）。
        book, _drive, _summary = self._run(
            [_image("IMG1")], media={"IMG1": b"raw-bytes"}
        )
        self.assertEqual(book.rows[1][17], core.content_hash(b"raw-bytes"))

    def test_content_duplicate_makes_one_excluded_row_and_no_judge(self):
        # 同じ中身を別 ID で上げ直す（D 列では拾えない）。R 列で拾う。
        book, drive, _summary = self._run(
            [_image("IMG1")], media={"IMG1": b"same-bytes"}
        )
        digest = core.content_hash(b"same-bytes")
        # 2 回目（別 ID・同じ中身）
        summary2 = self._rerun(
            book, drive, [_image("IMG2", "again.png")], {"IMG2": b"same-bytes"}
        )

        self.assertEqual(len(book.rows), 3)  # 1 行増える
        row = book.rows[2]
        self.assertEqual(row[4], "対象外")  # E
        self.assertEqual(row[5], "対象外")  # F
        self.assertEqual(row[6], "1番と同じ内容のため対象外")  # G
        self.assertEqual(row[17], digest)  # R
        self.assertEqual(row[7], "")  # 金額は推測で埋めない
        self.assertEqual(book.meta[1][1], 2)  # 番号は使う
        self.assertEqual(drive.moves[-1][1], "F03-2026")  # 03_対象外 へ

        logged = self._log_rows(book, core.LOG_DUP_CONTENT)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][1], "info")  # info / dup_content
        self.assertIn("file_id=IMG2", logged[0][5])
        self.assertIn("name=again.png", logged[0][5])
        self.assertIn(f"hash={digest[:12]}", logged[0][5])
        self.assertIn("既存番号=1", logged[0][5])
        # AI は見ていないので ai_judged は増えない（1 回目の 1 行だけ）。
        self.assertEqual(len(self._log_rows(book, core.LOG_AI_JUDGED)), 1)
        # 通知はしない（フェーズ1に通知の経路は無く、dup_content でも作らない）。
        self.assertEqual(summary2["counts"].get(core.LOG_DUP_CONTENT), 1)
        self.assertEqual(summary2["counts"].get("listed"), 1)

    def test_content_duplicate_in_the_same_run(self):
        # 1 回の列挙に同じ中身が 2 つある（別 ID）。実行頭の読み込みだけでは
        # 足りないので、実行中に足した R でも拾えること。
        book, drive, summary = self._run(
            [_image("IMG1"), _image("IMG2", "copy.png")],
            media={"IMG1": b"same-bytes", "IMG2": b"same-bytes"},
        )
        self.assertEqual(len(book.rows), 3)
        self.assertEqual(book.rows[1][4], "完了")  # 1 枚目は通常判定
        self.assertEqual(book.rows[2][4], "対象外")  # 2 枚目は重複
        self.assertEqual(book.rows[2][6], "1番と同じ内容のため対象外")
        self.assertEqual(summary["counts"].get(core.LOG_DUP_CONTENT), 1)
        self.assertEqual(
            [move[1] for move in drive.moves], ["F02-2026", "F03-2026"]
        )

    def test_near_duplicate_is_manual(self):
        # 1 件目は PDF のレシート（経費）。
        self.pdfium.text = PDF_TEXT
        book, drive, _summary = self._run(
            [_pdf("PDF1")], media={"PDF1": b"pdf-bytes"}
        )
        self.assertEqual(book.rows[1][4], "完了")

        # 2 件目は同じ取引のスクリーンショット。店名が部分一致する形で返る。
        Judge.result = dict(
            Judge._RESULT,
            vendor="コンビニＡＢＣ 〇〇店",
            payment="クレジットカード",
        )
        _summary2 = self._rerun(book, drive, [_image("IMG9", "ss.png")])

        self.assertEqual(len(book.rows), 3)
        row = book.rows[2]
        self.assertEqual(row[5], "不明")  # F は不明に上書き
        self.assertEqual(row[4], "手動確認")  # E
        self.assertIn("1番と金額・日付・店名が一致（重複の可能性）", row[6])  # G に追記
        self.assertIn("打ち合わせ用のお茶", row[6])  # 元の所見は消さない
        self.assertEqual(row[7], 548)  # H はそのまま
        self.assertEqual(row[8], "2026-11-03")
        self.assertEqual(row[16], "クレジットカード")  # Q などの判定値はそのまま
        self.assertEqual(drive.moves[-1][1], "F05")  # 05_手動確認 へ

        logged = self._log_rows(book, core.LOG_DUP_SUSPECT)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][1], "info")
        self.assertIn("file_id=IMG9", logged[0][5])
        self.assertIn("既存番号=1", logged[0][5])
        self.assertIn("金額=548", logged[0][5])
        self.assertIn("日付=2026-11-03", logged[0][5])
        self.assertNotIn("昇格なし", logged[0][5])  # 昇格したので付かない

    def test_excluded_verdict_is_not_promoted(self):
        # モデルが正しく 対象外 にしたものは手作業に戻さない（14.10）。
        # E・F は 対象外 のまま、G に 1 文、_log は dup_suspect + 昇格なし。
        Judge.result = dict(Judge._RESULT, is_receipt=False, verdict="対象外")
        book, drive, summary = self._run(
            [_image("IMG1")], meta_seq=1, extra_rows=[self._existing()]
        )
        self.assertEqual(len(book.rows), 3)
        row = book.rows[2]
        self.assertEqual(row[4], "対象外")  # 昇格しない
        self.assertEqual(row[5], "対象外")
        self.assertIn("1番と金額・日付・店名が一致", row[6])  # G には追記
        self.assertEqual(row[7], 548)  # H はそのまま
        self.assertEqual(drive.moves[-1][1], "F03-2026")  # 03_対象外 へ
        logged = self._log_rows(book, core.LOG_DUP_SUSPECT)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][1], "info")
        self.assertIn("既存番号=1", logged[0][5])
        self.assertIn("昇格なし", logged[0][5])
        self.assertEqual(summary["counts"].get(core.LOG_DUP_SUSPECT), 1)
        self.assertEqual(summary["counts"].get("excluded"), 1)

    def _existing(self, **overrides):
        row = ["1", "2026-11-04 08:00:00", "old.png", "OLD1", "完了", "経費", "",
               548, "2026-11-03", "コンビニＡＢＣ", "", "", "", 0, "", "", "", ""]
        for index, value in overrides.items():
            row[int(index[1:])] = value
        return row

    def test_different_amount_date_or_vendor_is_not_duplicate(self):
        cases = {
            "金額が違う": dict(Judge._RESULT, amount=549),
            "日付が違う": dict(Judge._RESULT, date="2026-11-04"),
            "店名が違う": dict(Judge._RESULT, vendor="コンビニＧＨＩ"),
        }
        for label, result in cases.items():
            with self.subTest(label):
                Judge.result = result
                # 既存行は番号 1。採番は 2 から（同じ番号の衝突を避ける）。
                book, drive, _summary = self._run(
                    [_image("IMG1")], meta_seq=1, extra_rows=[self._existing()]
                )
                self.assertEqual(len(book.rows), 3)  # ヘッダ＋既存1行＋新1行
                self.assertEqual(book.rows[2][4], "完了")  # 通常判定
                self.assertEqual(book.rows[2][5], "経費")
                self.assertEqual(drive.moves[-1][1], "F02-2026")
                self.assertEqual(self._log_rows(book, core.LOG_DUP_SUSPECT), [])

    def test_excluded_row_is_not_near_duplicate(self):
        # 対象外の行は近似重複の比較に数えない（対象外の重複を数えない）。
        book, drive, _summary = self._run(
            [_image("IMG1")], meta_seq=1, extra_rows=[self._existing(c4="対象外")]
        )
        self.assertEqual(len(book.rows), 3)
        self.assertEqual(book.rows[2][4], "完了")
        self.assertEqual(drive.moves[-1][1], "F02-2026")
        self.assertEqual(self._log_rows(book, core.LOG_DUP_SUSPECT), [])

    def test_legacy_rows_without_hash_do_not_crash(self):
        # 18 列にする前の行（R が空）が混ざっていても、通常どおり処理できる。
        legacy = ["1", "2026-11-04 08:00:00", "old.png", "OLD1", "完了",
                  "経費", "", 500, "2026-11-03", "A店", "", "", "", 0, "", "", ""]
        book, drive, _summary = self._run(
            [_image("IMG1")], meta_seq=1, extra_rows=[legacy]
        )
        self.assertEqual(len(book.rows), 3)
        self.assertEqual(book.rows[2][4], "完了")
        self.assertEqual(book.rows[2][17], core.content_hash(b"image-bytes:IMG1"))
        self.assertEqual(drive.moves[-1][1], "F02-2026")

    def test_dup_content_is_not_counted_as_judged_error(self):
        # dup_content は error=… に混ぜない（run_finished の要約）。
        book, drive, _summary = self._run(
            [_image("IMG1")], media={"IMG1": b"same-bytes"}
        )
        self._rerun(book, drive, [_image("IMG2")], {"IMG2": b"same-bytes"})
        finished = [
            row for row in book.log if row[4] == core.LOG_RUN_FINISHED
        ][-1]
        self.assertIn("dup=1", finished[5])  # 二重計上しなかった 1 件
        self.assertIn("error=0", finished[5])
        self.assertIn("judged=1", finished[5])  # 対象外の行は 1 行足せている

    # --- 年フォルダ（02_経費/YYYY・03_対象外/YYYY。4章）---

    def test_expense_moves_into_year_folder_of_receipt_date(self):
        # B（受信日時）は 2026 でも、I（取引日）の年の 2025 に入れる。
        Judge.result = dict(Judge._RESULT, date="2025-12-31")
        book, drive, _summary = self._run([_image("IMG1")])
        self.assertEqual(drive.moves, [("IMG1", "F02-2025", "F01")])
        body, supports = drive.year_creates[-1]
        self.assertEqual(body["name"], "2025")
        self.assertEqual(body["parents"], ["F02"])
        self.assertIs(supports, True)  # 共有ドライブでも作れるように
        self.assertEqual(book.rows[1][8], "2025-12-31")
        self.assertEqual(self._log_rows(book, core.LOG_YEAR_FOLDER_FAILED), [])

    def test_year_folder_uses_received_year_when_date_is_missing(self):
        # I が空（対象外）なら B（実行日 = 2026）の年。
        Judge.result = dict(
            Judge._RESULT, is_receipt=False, verdict="対象外", date=None
        )
        book, drive, _summary = self._run([_image("IMG1")])
        self.assertEqual(drive.moves, [("IMG1", "F03-2026", "F01")])
        self.assertEqual(drive.year_creates[-1][0]["name"], "2026")
        self.assertEqual(book.rows[1][5], "対象外")

    def test_existing_year_folder_is_used_without_creating(self):
        Judge.result = dict(Judge._RESULT, date="2025-12-31")
        book = Book()
        drive = Drive(book, [_image("IMG1")])
        drive.year_folders[("F02", "2025")] = "Y2025"
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run()
        self.assertEqual(drive.moves, [("IMG1", "Y2025", "F01")])
        self.assertEqual(drive.year_creates, [])  # 既にあるので作らない
        lookups = [
            q for q, _kwargs in drive.year_calls
            if "'F02' in parents" in q and "name = '2025'" in q
        ]
        self.assertEqual(len(lookups), 1)

    def test_year_folder_is_looked_up_once_per_year(self):
        # 同じ実行の 2 ファイル（同じ年）。検索も作成も 1 回だけ（キャッシュ）。
        Judge.queue = [
            dict(Judge._RESULT, date="2025-12-31", amount=548),
            dict(Judge._RESULT, date="2025-12-31", amount=999),
        ]
        book, drive, _summary = self._run(
            [_image("IMG1"), _image("IMG2", "b.png")]
        )
        lookups = [
            q for q, _kwargs in drive.year_calls
            if "'F02' in parents" in q and "name = '2025'" in q
        ]
        self.assertEqual(len(lookups), 1)
        self.assertEqual(len(drive.year_creates), 1)
        self.assertEqual(
            [move[1] for move in drive.moves], ["F02-2025", "F02-2025"]
        )
        self.assertEqual(len(book.rows), 3)

    def test_year_folder_create_failure_moves_to_parent(self):
        # 作れないときは親（02_経費）の直下へ。行は作る（移動は成功扱い）。
        Judge.result = dict(Judge._RESULT, date="2025-12-31")
        book = Book()
        drive = Drive(book, [_image("IMG1")])
        drive.fail_year_create = True
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run()
        self.assertEqual(drive.moves, [("IMG1", "F02", "F01")])
        self.assertEqual(len(book.rows), 2)
        logged = self._log_rows(book, core.LOG_YEAR_FOLDER_FAILED)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][1], "warn")
        self.assertIn("year=2025", logged[0][5])
        self.assertIn("parent=02_経費", logged[0][5])
        self.assertIn("FakeHttpError", logged[0][5])

    def test_append_failure_returns_file_from_year_folder(self):
        # 追記に失敗したら 01 へ戻す。年フォルダへ移したあとなら、その ID を外す
        # （02_経費 を外すだけだと年フォルダに残り、2 か所に見えてしまう）。
        Judge.result = dict(Judge._RESULT, date="2025-12-31")
        book = Book()
        book.fail_append = True
        drive = Drive(book, [_image("IMG1")])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run()
        self.assertEqual(len(book.rows), 1)  # 行は増えない
        self.assertEqual(
            drive.moves,
            [("IMG1", "F02-2025", "F01"), ("IMG1", "F01", "F02-2025")],
        )
        self.assertEqual(summary["counts"].get("write_error"), 1)

    def test_unknown_does_not_create_year_folder(self):
        # 04_不明 は年で分けない（フォルダ反映の走査は読むだけ）。
        Judge.result = dict(Judge._RESULT, amount=None, date=None)
        book, drive, _summary = self._run([_image("IMG1")])
        self.assertEqual(drive.moves[-1][1], "F04")
        self.assertEqual(drive.year_creates, [])

    def test_manual_does_not_create_year_folder(self):
        # 05_手動確認 は年で分けない。
        book, drive, _summary = self._run(
            [_image("IMG1")], meta_seq=1, extra_rows=[self._existing()]
        )
        self.assertEqual(drive.moves[-1][1], "F05")
        self.assertEqual(drive.year_creates, [])

    def test_dup_file_relocation_uses_year_folder(self):
        # D 列に既にあるファイルの戻しでも、02/03 は年フォルダに入れる。
        existing = [["7", "2026-11-04 08:00:00", "old.png", "IMG_DUP", "完了",
                     "経費", "", 500, "2025-12-31", "A店", "", "", "", 0,
                     "", "", ""]]
        book, drive, _summary = self._run([_image("IMG_DUP")], extra_rows=existing)
        self.assertEqual(drive.moves, [("IMG_DUP", "F02-2025", "F01")])
        self.assertEqual(drive.year_creates[-1][0]["name"], "2025")
        moved = self._log_rows(book, core.LOG_DUP_FILE_MOVED)[0]
        self.assertIn("移動先=02_経費/2025", moved[5])

    def test_dup_file_relocation_uses_received_year_when_date_missing(self):
        existing = [["7", "2026-11-04 08:00:00", "old.png", "IMG_DUP", "対象外",
                     "対象外", "", "", "", "", "", "", "", 0, "", "", ""]]
        book, drive, _summary = self._run([_image("IMG_DUP")], extra_rows=existing)
        self.assertEqual(drive.moves, [("IMG_DUP", "F03-2026", "F01")])

    # --- リネーム（判定後に `YYYY-MM-DD_店名_金額円.ext`。14.2）---

    def test_file_is_renamed_with_date_vendor_amount(self):
        book, drive, _summary = self._run([_image("IMG1")])
        new = "2026-11-03_コンビニＡＢＣ_548円.png"
        self.assertEqual(drive.renames, [("IMG1", new, True)])
        self.assertEqual(book.rows[1][2], new)  # C は新しい名前
        logged = self._log_rows(book, core.LOG_RENAMED)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][1], "info")
        self.assertIn("file_id=IMG1", logged[0][5])
        self.assertIn("old=a.png", logged[0][5])
        self.assertIn(f"new={new}", logged[0][5])

    def test_pdf_is_renamed(self):
        self.pdfium.text = PDF_TEXT
        self.pdfium.text += "\n合計 548 円"
        book, drive, _summary = self._run(
            [_pdf("PDF1")], media={"PDF1": b"%PDF-fake"}
        )
        new = "2026-11-03_コンビニＡＢＣ_548円.pdf"
        self.assertEqual(drive.renames, [("PDF1", new, True)])
        self.assertEqual(book.rows[1][2], new)

    def test_no_rename_when_amount_is_missing(self):
        # 3 つ（取引日・店名・金額）がそろわないときは元の名前のまま。
        Judge.result = dict(Judge._RESULT, amount=None)
        book, drive, _summary = self._run([_image("IMG1")])
        self.assertEqual(drive.renames, [])
        self.assertEqual(book.rows[1][2], "a.png")
        self.assertEqual(self._log_rows(book, core.LOG_RENAMED), [])

    def test_no_rename_when_vendor_is_missing(self):
        Judge.result = dict(Judge._RESULT, vendor="")
        book, drive, _summary = self._run([_image("IMG1")])
        self.assertEqual(drive.renames, [])
        self.assertEqual(book.rows[1][2], "a.png")

    def test_rename_replaces_unsafe_characters(self):
        Judge.result = dict(Judge._RESULT, vendor='A/B:C*D?E"F<G>H|I')
        book, drive, _summary = self._run([_image("IMG1")])
        self.assertEqual(
            drive.renames[0][1], "2026-11-03_A_B_C_D_E_F_G_H_I_548円.png"
        )
        self.assertEqual(book.rows[1][2], drive.renames[0][1])

    def test_rename_truncates_long_vendor(self):
        Judge.result = dict(Judge._RESULT, vendor="あ" * 30)
        book, drive, _summary = self._run([_image("IMG1")])
        self.assertEqual(
            drive.renames[0][1], f"2026-11-03_{'あ' * 20}_548円.png"
        )

    def test_rename_failure_warns_and_continues(self):
        # リネームに失敗しても移動・追記は続く。C は実際の名前（旧名）のまま。
        book = Book()
        drive = Drive(book, [_image("IMG1")])
        drive.fail_rename = True
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run()
        self.assertEqual(drive.renames, [])
        self.assertEqual(len(book.rows), 2)  # 行は作られる
        self.assertEqual(book.rows[1][2], "a.png")  # C は旧名
        self.assertEqual(drive.moves[-1][1], "F02-2026")  # 移動も続く
        logged = self._log_rows(book, core.LOG_RENAME_FAILED)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][1], "warn")
        self.assertIn("file_id=IMG1", logged[0][5])
        self.assertIn("old=a.png", logged[0][5])
        self.assertIn("FakeHttpError", logged[0][5])
        self.assertEqual(self._log_rows(book, core.LOG_RENAMED), [])

    def test_content_duplicate_is_not_renamed(self):
        # 内容重複の 2 枚目は判定していないのでリネームしない。
        book, drive, _summary = self._run(
            [_image("IMG1")], media={"IMG1": b"same-bytes"}
        )
        self._rerun(book, drive, [_image("IMG2", "again.png")], {"IMG2": b"same-bytes"})
        self.assertEqual(len(drive.renames), 1)  # 1 枚目だけ
        self.assertEqual(drive.renames[0][0], "IMG1")
        self.assertNotIn("IMG2", [item[0] for item in drive.renames])

    # --- フォルダ検索（親 ID の中だけ。14.5）---

    def test_folder_search_is_scoped_by_root(self):
        book, drive, _summary = self._run([_image("IMG1")])
        self.assertEqual(len(drive.folder_queries), 5)
        for query in drive.folder_queries:
            # 親の中だけを探す（同名フォルダが 2 セットあっても取り違えない）。
            self.assertIn("'ROOT1' in parents", query)
            self.assertIn("application/vnd.google-apps.folder", query)
            self.assertIn("trashed = false", query)
        for _query, kwargs in drive.folder_calls:
            self.assertIs(kwargs.get("supportsAllDrives"), True)
            self.assertIs(kwargs.get("includeItemsFromAllDrives"), True)
            # 共有ドライブの中の子を引くには corpora が要る（実機。14.5）。
            self.assertEqual(kwargs.get("corpora"), "allDrives")
        self.assertEqual(len(book.rows), 2)  # 判定は通常どおり

    def test_folder_search_uses_all_drives_corpora_without_root(self):
        # root が無くても corpora は付ける（共有ドライブのフォルダを掴むため）。
        app._load_secrets = lambda: {
            "GOOGLE_SA_JSON": "{}",
            "SHEET_ID": "SHEET_ID_LEAK",
        }
        _book, drive, _summary = self._run([_image("IMG1")])
        self.assertTrue(drive.folder_calls)
        for _query, kwargs in drive.folder_calls:
            self.assertEqual(kwargs.get("corpora"), "allDrives")

    def test_folder_search_without_root_warns_once_per_run(self):
        # 未設定なら従来どおり名前で全体検索し、_log に warn を 1 実行 1 回。
        app._load_secrets = lambda: {
            "GOOGLE_SA_JSON": "{}",
            "SHEET_ID": "SHEET_ID_LEAK",
        }
        book, drive, _summary = self._run([_image("IMG1")])
        warns = [
            row for row in book.log if row[4] == core.LOG_ROOT_FOLDER_UNSET
        ]
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0][1], "warn")
        self.assertIn("DRIVE_ROOT_ID", warns[0][5])
        self.assertIn("全体検索", warns[0][5])
        self.assertIn("同名フォルダ", warns[0][5])
        for query in drive.folder_queries:
            self.assertNotIn("in parents", query)
        self.assertEqual(len(book.rows), 2)  # 判定は続く
        # 2 回目の実行でも 1 回だけ（実行ごとに 1 回）。
        self._rerun(book, drive, [_image("IMG2", "b.png")])
        warns = [
            row for row in book.log if row[4] == core.LOG_ROOT_FOLDER_UNSET
        ]
        self.assertEqual(len(warns), 2)

    def test_folder_not_found_stops_the_run(self):
        book = Book()
        drive = Drive(book, [_image("IMG1")])
        drive.folder_results["03_対象外"] = 0
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run()
        self.assertEqual(len(book.rows), 1)  # 行は増えない
        self.assertEqual(drive.moves, [])
        codes = [row[4] for row in book.log]
        self.assertIn(core.LOG_FOLDER_NOT_FOUND, codes)
        self.assertIn(core.LOG_RUN_FINISHED, codes)  # 実行の記録は残る
        row = [item for item in book.log
               if item[4] == core.LOG_FOLDER_NOT_FOUND][0]
        self.assertEqual(row[1], "error")
        self.assertIn("name=03_対象外", row[5])
        self.assertIn("root=あり", row[5])
        # 診断情報（切り分け用）: 親 ID の先頭 12 桁・親の名前・親直下のフォルダ数。
        self.assertIn("root=ROOT1", row[5])
        self.assertIn("root_name=経費レシート", row[5])
        self.assertIn("children=5", row[5])
        self.assertEqual(summary["listed"], 0)
        self.assertEqual(summary["counts"].get(core.LOG_FOLDER_NOT_FOUND), 1)

    def test_folder_not_found_with_unreadable_root(self):
        # 親のメタデータが取れなくても落ちない（root_name=?）。
        book = Book()
        drive = Drive(book, [_image("IMG1")])
        drive.folder_results["01_未仕分け"] = 0
        drive.fail_root_get = True
        drive.root_child_count = 0
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run()
        row = [item for item in book.log
               if item[4] == core.LOG_FOLDER_NOT_FOUND][0]
        self.assertIn("root_name=?", row[5])
        self.assertIn("children=0", row[5])
        self.assertEqual(len(book.rows), 1)

    def test_folder_ambiguous_stops_the_run(self):
        # 同名が 2 件以上なら勝手に選ばない（テスト用と本番用の取り違え防止）。
        book = Book()
        drive = Drive(book, [_image("IMG1")])
        drive.folder_results["01_未仕分け"] = 2
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run()
        self.assertEqual(len(book.rows), 1)
        self.assertEqual(drive.moves, [])
        codes = [row[4] for row in book.log]
        self.assertIn(core.LOG_FOLDER_AMBIGUOUS, codes)
        self.assertIn(core.LOG_RUN_FINISHED, codes)
        row = [item for item in book.log
               if item[4] == core.LOG_FOLDER_AMBIGUOUS][0]
        self.assertEqual(row[1], "error")
        self.assertIn("name=01_未仕分け", row[5])
        self.assertIn("件数=2", row[5])
        self.assertEqual(summary["counts"].get(core.LOG_FOLDER_AMBIGUOUS), 1)

    # --- フェーズ2: 再判定（15.2）---

    def _replied_row(
        self,
        number="11",
        *,
        n=1,
        reply="11 打ち合わせのお茶",
        file_id="FILE_R",
        received="2026-11-04 08:00:00",
    ):
        row = [""] * 18
        row[0] = number
        row[1] = received
        row[2] = "IMG.jpg"
        row[3] = file_id
        row[4] = "返信あり"
        row[5] = "不明"
        row[6] = "前回の所見"
        row[9] = "コンビニＡＢＣ"
        row[11] = reply
        row[12] = "2026-11-04 08:30:00"  # M
        row[13] = n
        row[14] = "2026-11-04 09:00:00"  # O
        return row

    def _rejudge_run(self, rows, *, result=None):
        book = Book(extra_rows=rows)
        drive = Drive(book, [])
        for row in rows:
            file_id = row[3]
            if file_id:
                drive.media[file_id] = b"rejudge-bytes"
                drive.file_meta[file_id] = {
                    "name": row[2],
                    "mimeType": "image/png",
                    "parents": ["F04"],
                }
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        Judge.rejudge_result = result
        summary = app.run()
        return book, drive, summary

    def test_rejudge_expense_becomes_done_and_moves(self):
        book, drive, summary = self._rejudge_run([self._replied_row()])
        row = book.rows[1]
        self.assertEqual(row[4], "完了")
        self.assertEqual(row[5], "経費")
        self.assertEqual(row[7], 548)
        self.assertEqual(row[8], "2026-11-03")
        self.assertEqual(row[9], "コンビニＡＢＣ")
        self.assertEqual(drive.moves[-1], ("FILE_R", "F02-2026", "F04"))
        self.assertEqual(summary["counts"].get("rejudged"), 1)
        done = self._log_rows(book, core.LOG_REJUDGE_DONE)
        self.assertEqual(len(done), 1)
        self.assertIn("number=11 verdict=経費", done[0][5])
        # 材料に返信の説明が入り、先頭の番号は外れている（15.2）。
        self.assertIn("打ち合わせのお茶", Judge.rejudge_calls[0])
        self.assertNotIn("11 打ち合わせ", Judge.rejudge_calls[0])

    def test_rejudge_excluded_moves_to_excluded_year(self):
        result = dict(
            Judge._RESULT, is_receipt=False, verdict="対象外",
            amount=None, date=None,
        )
        book, drive, _summary = self._rejudge_run(
            [self._replied_row()], result=result
        )
        self.assertEqual(book.rows[1][4], "対象外")
        self.assertEqual(book.rows[1][5], "対象外")
        self.assertEqual(drive.moves[-1], ("FILE_R", "F03-2026", "F04"))

    def test_rejudge_foreign_without_jpy_keeps_existing_h(self):
        # 外貨の行（H=1480）を再判定し、円額を確定できなくても H を空で上書きしない
        # （必須3。返信しても金額が失われない）。
        row = self._replied_row()
        row[7] = 1480  # H（前回の円換算額）
        result = dict(
            Judge._RESULT, is_receipt=False, verdict="対象外",
            amount=1480, currency="USD", amount_jpy=None, date=None,
        )
        book, _drive, _summary = self._rejudge_run([row], result=result)
        target = book.rows[1]
        self.assertEqual(target[4], "対象外")
        self.assertEqual(target[7], 1480)  # H は前回の値のまま
        self.assertIn("外貨（USD）", target[6])

    def test_rejudge_unknown_increments_n_and_clears_o(self):
        result = dict(Judge._RESULT, verdict="不明", amount=None, date=None)
        book, drive, _summary = self._rejudge_run(
            [self._replied_row(n=1)], result=result
        )
        row = book.rows[1]
        self.assertEqual(row[4], "未返信")
        self.assertEqual(row[13], 2)  # N+1
        self.assertEqual(row[14], "")  # O を空（同じ実行で通知できる）
        self.assertEqual(drive.moves, [])  # 04_不明 のまま
        done = self._log_rows(book, core.LOG_REJUDGE_DONE)[0]
        self.assertIn("verdict=不明", done[5])

    def test_rejudge_third_unknown_becomes_manual(self):
        result = dict(Judge._RESULT, verdict="不明", amount=None, date=None)
        book, _drive, _summary = self._rejudge_run(
            [self._replied_row(n=2)], result=result
        )
        row = book.rows[1]
        self.assertEqual(row[4], "手動確認")
        self.assertEqual(row[13], 3)
        self.assertEqual(_summary["counts"].get("manual"), 1)

    def test_rejudge_image_gone_is_manual(self):
        # ファイルが消えている（404）→ E=手動確認・image_gone。
        book = Book(extra_rows=[self._replied_row(file_id="GONE")])
        drive = Drive(book, [])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run()
        self.assertEqual(book.rows[1][4], "手動確認")
        logged = self._log_rows(book, core.LOG_IMAGE_GONE)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][1], "error")
        self.assertIn("number=11", logged[0][5])
        self.assertIn("file_id=GONE", logged[0][5])

    def test_rejudge_skips_when_state_changed(self):
        book = Book(extra_rows=[self._replied_row()])
        drive = Drive(book, [])
        drive.media["FILE_R"] = b"rejudge-bytes"
        drive.file_meta["FILE_R"] = {
            "name": "IMG.jpg", "mimeType": "image/png", "parents": ["F04"]
        }
        app._google_clients = lambda sa_json: (Sheets(book), drive)

        def change_state():
            book.rows[1][4] = "完了"  # GAS 側で先に進んだ、を再現

        Judge.on_rejudge = change_state
        app.run()
        self.assertEqual(book.rows[1][4], "完了")  # 触らない
        self.assertEqual(drive.moves, [])
        self.assertEqual(self._log_rows(book, core.LOG_REJUDGE_DONE), [])

    # --- フェーズ2: 通知（15.1）---

    def _notify_row(
        self,
        number,
        *,
        received="2026-11-04 08:00:00",
        notified="",
        state="未返信",
        amount=548,
        date="2026-11-03",
        vendor="コンビニＡＢＣ",
        replied_at="",
    ):
        row = [""] * 18
        row[0] = number
        row[1] = received
        row[2] = "IMG.jpg"
        row[3] = f"FILE_{number}"
        row[4] = state
        row[5] = "不明"
        row[6] = "理由"
        row[7] = amount
        row[8] = date
        row[9] = vendor
        row[12] = replied_at
        row[13] = 1
        row[14] = notified
        return row

    def _father_run(self, rows=(), files=()):
        book = Book(extra_rows=rows)
        drive = Drive(book, list(files))
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run_father()
        return book, drive, summary

    def test_notify_sends_one_message_and_updates_o(self):
        book, _drive, _summary = self._father_run([self._notify_row("11")])
        self.assertEqual(len(self.pushes), 1)
        text = self.pushes[0]
        self.assertIn("【使い道を教えてください 1件】", text)
        self.assertIn("11番 コンビニＡＢＣ（11月3日）548円", text)
        self.assertIn("使い道を教えてください", text)  # AI 未ロード→固定文
        self.assertIn("「11番 お客さんとの打ち合わせ」のように返信してください。", text)
        self.assertEqual(book.rows[1][14], "2026-11-04 09:00:00")  # O 更新
        self.assertEqual(self.push_targets, [["U1234567890"]])
        sent = self._log_rows(book, core.LOG_NOTIFY_SENT)[0]
        self.assertEqual(sent[1], "info")
        self.assertIn("month=202611", sent[5])
        self.assertIn("numbers=202611:11", sent[5])
        self.assertIn("others=0", sent[5])
        self.assertIn("prefix=0", sent[5])
        self.assertIn("to=1", sent[5])
        self.assertEqual(book.last_notify_at, "2026-11-04 09:00:00")

    def test_notify_marks_previous_month_row(self):
        # B の月が当月の 1 か月前なら、番号の前に「先月」を付ける（8.2）。
        _book, _drive, _summary = self._father_run([
            self._notify_row(
                "11", received="2026-10-20 08:00:00", date="2026-10-19"
            ),
        ])
        text = self.pushes[0]
        self.assertIn("先月11番 コンビニＡＢＣ（10月19日）548円", text)

    def test_notify_keeps_current_month_row_without_mark(self):
        # 当月の行は今までどおり（8.2）。
        _book, _drive, _summary = self._father_run([self._notify_row("11")])
        text = self.pushes[0]
        self.assertIn("11番 コンビニＡＢＣ（11月3日）548円", text)
        self.assertNotIn("先月", text)

    def test_notify_old_row_goes_to_manual_without_listing(self):
        # 2 か月以上前の行は**列挙しない**（受け側が当月/前月しか探さない。9.2）。
        # 送れた回に手動確認へ落とし、通知には理由の行だけを出す（15.1）。
        book, _drive, summary = self._father_run([
            self._notify_row(
                "11", received="2026-08-10 08:00:00", date="2026-08-09"
            ),
        ])
        self.assertEqual(book.rows[1][4], "手動確認")
        text = self.pushes[0]
        self.assertNotIn("11番 コンビニＡＢＣ", text)  # 列挙しない
        self.assertNotIn("先月", text)
        self.assertIn(
            "11番は2か月以上前なので手動確認に回しました。シートを見てください。",
            text,
        )
        logged = self._log_rows(book, core.LOG_MANUAL_DROPPED)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][1], "info")
        self.assertEqual(
            logged[0][5], "reason=too_old month=202608 numbers=11 count=1"
        )
        self.assertEqual(summary["counts"].get("manual"), 1)

    def test_notify_old_row_on_push_failure_changes_nothing(self):
        # push が失敗した回は E も _log も変えない（次回もう一度試す。15.1・15.4）。
        self.fail_push = True
        book, _drive, _summary = self._father_run([
            self._notify_row(
                "11", received="2026-08-10 08:00:00", date="2026-08-09"
            ),
        ])
        self.assertEqual(book.rows[1][4], "未返信")
        self.assertEqual(self._log_rows(book, core.LOG_MANUAL_DROPPED), [])
        self.assertEqual(self._log_rows(book, core.LOG_NOTIFY_SENT), [])
        error = self._log_rows(book, core.LOG_NOTIFY_ERROR)[0]
        self.assertEqual(error[1], "error")
        self.assertIn("count=1", error[5])

    def test_notify_old_row_does_not_take_a_slot(self):
        # 列挙しないので 10 件の枠も占めない（8.2・15.1）。
        rows = [self._notify_row("1", received="2026-08-01 08:00:00")]
        rows += [
            self._notify_row(str(number), received=f"2026-11-04 08:{number:02d}:00")
            for number in range(2, 12)
        ]
        _book, _drive, _summary = self._father_run(rows)
        text = self.pushes[0]
        self.assertNotIn("\n1番 コンビニＡＢＣ", text)
        # 古い 1 件を除いた 10 件がすべて枠に入る（修正前は古い行が枠を取り、
        # 11 番が「ほか 1 件」に落ちていた）。
        self.assertNotIn("ほか", text)
        self.assertIn("11番", text)

    def test_notify_closing_uses_first_item_month(self):
        # 締めの例文は先頭の項目に合わせる。先頭が前月なら `先月11番 …`（8.2）。
        _book, _drive, _summary = self._father_run([
            self._notify_row(
                "11", received="2026-10-20 08:00:00", date="2026-10-19"
            ),
            self._notify_row(
                "12", received="2026-11-03 08:00:00", date="2026-11-02"
            ),
        ])
        text = self.pushes[0]
        self.assertIn(
            "「先月11番 お客さんとの打ち合わせ」のように返信してください。", text
        )
        self.assertNotIn("「11番 お客さんとの打ち合わせ」", text)

    def test_notify_skips_when_nothing_due(self):
        book, _drive, _summary = self._father_run([])
        self.assertEqual(self.pushes, [])
        logged = self._log_rows(book, core.LOG_NOTIFY_SKIPPED)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][5], "count=0")
        self.assertEqual(self._log_rows(book, core.LOG_NOTIFY_SENT), [])

    def test_notify_limits_to_ten_and_reports_others(self):
        rows = [
            self._notify_row(str(number), received=f"2026-11-04 08:{number:02d}:00")
            for number in range(1, 12)
        ]
        book, _drive, _summary = self._father_run(rows)
        text = self.pushes[0]
        self.assertIn("ほか 1 件あります。シートを見てください。", text)
        sent = self._log_rows(book, core.LOG_NOTIFY_SENT)[0]
        self.assertIn(
            "numbers=" + ",".join(f"202611:{n}" for n in range(1, 11)), sent[5]
        )
        self.assertIn("others=1", sent[5])

    def test_notify_sorts_by_received_then_number(self):
        rows = [
            self._notify_row("2", received="2026-11-04 09:00:00"),
            self._notify_row("3", received="2026-11-04 08:00:00"),
        ]
        _book, _drive, _summary = self._father_run(rows)
        self.assertLess(self.pushes[0].index("3番"), self.pushes[0].index("2番"))

    def test_notify_interval_boundary(self):
        rows = [
            self._notify_row("11", notified=""),  # 未通知 → 送る
            self._notify_row("12", notified="2026-11-03 22:00:00"),  # 11 時間 → まだ
            self._notify_row("13", notified="2026-11-03 21:00:00"),  # 12 時間 → 送る
        ]
        _book, _drive, _summary = self._father_run(rows)
        text = self.pushes[0]
        self.assertIn("11番", text)
        self.assertIn("13番", text)
        self.assertNotIn("12番", text)

    def test_notify_without_user_id_does_not_send(self):
        app._load_secrets = lambda: {
            "GOOGLE_SA_JSON": "{}",
            "SHEET_ID": "SHEET_ID_LEAK",
            "DRIVE_ROOT_ID": "ROOT1",
            "LINE_TOKEN": "TOKEN",
        }
        book, _drive, _summary = self._father_run([self._notify_row("11")])
        self.assertEqual(self.pushes, [])
        error = self._log_rows(book, core.LOG_NOTIFY_ERROR)[0]
        self.assertEqual(error[1], "error")
        self.assertEqual(error[5], "to_missing")
        self.assertEqual(book.rows[1][14], "")  # O は更新しない

    def test_notify_failure_does_not_update_o(self):
        self.fail_push = True
        book, _drive, _summary = self._father_run([self._notify_row("11")])
        self.assertEqual(book.rows[1][14], "")
        error = self._log_rows(book, core.LOG_NOTIFY_ERROR)[0]
        self.assertIn("status=429", error[5])
        self.assertIn("count=1", error[5])
        self.assertEqual(self._log_rows(book, core.LOG_NOTIFY_SENT), [])

    def test_notify_cuts_off_after_two_sends(self):
        book = Book(extra_rows=[self._notify_row("11")])
        book.log = [
            ["2026-11-03 07:00:00", "info", "", "", "notify_sent",
             "month=202611 numbers=11 others=0 prefix=0 manual="],
            ["2026-11-03 17:00:00", "info", "", "", "notify_sent",
             "month=202611 numbers=11 others=0 prefix=0 manual="],
        ]
        drive = Drive(book, [])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run_father()
        self.assertEqual(book.rows[1][4], "手動確認")
        self.assertEqual(len(self.pushes), 1)  # 落とした回は 1 通だけ
        self.assertIn(
            "11番は返事が無かったので手動確認に回しました。シートを見てください。",
            self.pushes[0],
        )
        # 列挙が 0 件で手動確認だけの回は、締めの「返信してください」を出さない（15.1）。
        self.assertNotIn("のように返信してください", self.pushes[0])
        sent = self._log_rows(book, core.LOG_NOTIFY_SENT)[-1]
        self.assertIn("month=202611", sent[5])
        self.assertIn("numbers= others=0", sent[5])  # 列挙は無し（手動確認だけ）
        self.assertIn("manual=11", sent[5])
        self.assertEqual(summary["counts"].get("manual"), 1)

    def test_notify_counts_sends_across_month_boundary(self):
        # 10 月の行を 11 月に 2 回通知したら、3 回目は列挙せず手動確認へ（15.1）。
        # `_log` の `month=` は**実行月**（11 月）だが、数えるのは `numbers=` の
        # `月:番号`（202610:11）。実行月で数えると月をまたいだ回に 0 に戻り、
        # 同じ行が毎回列挙され続ける（2026-11-06 に直した不具合）。
        book = Book(extra_rows=[
            self._notify_row(
                "11", received="2026-10-31 12:00:00", date="2026-10-31"
            ),
        ])
        book.log = [
            ["2026-10-31 17:00:00", "info", "", "", "notify_sent",
             "month=202610 numbers=202610:11 others=0 prefix=0 manual="],
            ["2026-11-01 05:00:00", "info", "", "", "notify_sent",
             "month=202611 numbers=202610:11 others=0 prefix=0 manual="],
        ]
        drive = Drive(book, [])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run_father()
        # 3 回目なので列挙しない（10 月の行でも手動確認へ落ちる）。
        self.assertEqual(book.rows[1][4], "手動確認")
        self.assertNotIn("11番 コンビニＡＢＣ", self.pushes[0])
        self.assertIn(
            "11番は返事が無かったので手動確認に回しました。シートを見てください。",
            self.pushes[0],
        )
        logged = self._log_rows(book, core.LOG_MANUAL_DROPPED)
        self.assertEqual(
            logged[0][5], "reason=no_reply month=202610 numbers=11 count=1"
        )

    def test_notify_logs_row_month_in_numbers(self):
        # 10 月の行を 11 月に通知したら、F の numbers= は行の月 `202610:11`
        # （month= は実行月の 202611。15.4）。
        book, _drive, _summary = self._father_run([
            self._notify_row(
                "11", received="2026-10-20 08:00:00", date="2026-10-19"
            ),
        ])
        sent = self._log_rows(book, core.LOG_NOTIFY_SENT)[0]
        self.assertIn("month=202611", sent[5])
        self.assertIn("numbers=202610:11", sent[5])

    # --- フェーズ2: 手動確認に落ちた理由（15.1・15.4）---

    def _father_rejudge_run(self, rows, log=()):
        """利用者用で 1 回通す（再判定 → 通知）。再判定に要るファイルのメタも用意する。"""
        book = Book(extra_rows=rows)
        book.log = list(log)
        drive = Drive(book, [])
        for row in rows:
            file_id = row[3]
            if file_id:
                drive.media[file_id] = b"rejudge-bytes"
                drive.file_meta[file_id] = {
                    "name": row[2],
                    "mimeType": "image/png",
                    "parents": ["F04"],
                }
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run_father()
        return book, drive, summary

    @staticmethod
    def _two_sends_log(number):
        """その番号を 2 回送った `_log`（次が 3 回目＝打ち切り。15.1）。"""
        return [
            ["2026-11-03 07:00:00", "info", "", "", "notify_sent",
             f"month=202611 numbers={number} others=0 prefix=0 manual="],
            ["2026-11-03 17:00:00", "info", "", "", "notify_sent",
             f"month=202611 numbers={number} others=0 prefix=0 manual="],
        ]

    def test_reask_limit_logs_manual_dropped_reason(self):
        # ① 再質問の上限（N>=3）で落ちた行は reason=reask_limit で残る（15.2・15.4）。
        Judge.rejudge_result = dict(
            Judge._RESULT, verdict="不明", amount=None, date=None
        )
        book, _drive, _summary = self._father_rejudge_run([self._replied_row(n=2)])
        self.assertEqual(book.rows[1][4], "手動確認")
        logged = self._log_rows(book, core.LOG_MANUAL_DROPPED)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][1], "info")
        self.assertEqual(
            logged[0][5], "reason=reask_limit month=202611 numbers=11 count=1"
        )
        # 通知文も「3 回聞いても分からなかった」の 1 行（15.1）。
        self.assertIn(
            "11番は3回聞いても分からなかったので手動確認に回しました。"
            "シートを見てください。",
            self.pushes[0],
        )

    def test_no_reply_cutoff_logs_manual_dropped_reason(self):
        # ② 通知の打ち切りで落ちた行は reason=no_reply で残る（15.1・15.4）。
        book = Book(extra_rows=[self._notify_row("11")])
        book.log = self._two_sends_log("11")
        drive = Drive(book, [])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run_father()
        self.assertEqual(book.rows[1][4], "手動確認")
        logged = self._log_rows(book, core.LOG_MANUAL_DROPPED)
        self.assertEqual(len(logged), 1)
        self.assertEqual(
            logged[0][5], "reason=no_reply month=202611 numbers=11 count=1"
        )
        self.assertIn(
            "11番は返事が無かったので手動確認に回しました。シートを見てください。",
            self.pushes[0],
        )

    def test_both_manual_reasons_in_one_run_are_two_lines(self):
        # ③ 同じ回に両方あるとき: 通知文も _log も理由ごとに 1 行ずつ（15.1・15.4）。
        Judge.rejudge_result = dict(
            Judge._RESULT, verdict="不明", amount=None, date=None
        )
        book = Book(
            extra_rows=[self._replied_row("11", n=2), self._notify_row("12")]
        )
        book.log = self._two_sends_log("12")
        drive = Drive(book, [])
        drive.media["FILE_R"] = b"rejudge-bytes"
        drive.file_meta["FILE_R"] = {
            "name": "IMG.jpg", "mimeType": "image/png", "parents": ["F04"],
        }
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run_father()
        self.assertEqual(book.rows[1][4], "手動確認")  # 11（再質問の上限）
        self.assertEqual(book.rows[2][4], "手動確認")  # 12（返事が無い）
        text = self.pushes[0]
        no_reply = (
            "12番は返事が無かったので手動確認に回しました。シートを見てください。"
        )
        reask = (
            "11番は3回聞いても分からなかったので手動確認に回しました。"
            "シートを見てください。"
        )
        self.assertIn(no_reply, text)
        self.assertIn(reask, text)
        # 行の順序は no_reply → reask_limit（返事が無いほうが重い）。
        self.assertLess(text.index(no_reply), text.index(reask))
        # 理由の行の間は空行（読みやすさ。design の例どおり）。
        self.assertIn(no_reply + "\n\n" + reask, text)
        logged = self._log_rows(book, core.LOG_MANUAL_DROPPED)
        self.assertEqual(len(logged), 2)
        self.assertEqual(
            logged[0][5], "reason=no_reply month=202611 numbers=12 count=1"
        )
        self.assertEqual(
            logged[1][5], "reason=reask_limit month=202611 numbers=11 count=1"
        )

    def test_same_number_in_two_months_keeps_both_reasons(self):
        # ⑤ 番号は月ごとに 1 に戻る。同じ回に「10 月の 11 番（再質問の上限）」と
        # 「11 月の 11 番（返事が無い）」があると、番号だけのキーでは上書きされて
        # 片方の理由が消えていた（15.4）。月をキーに入れて両方残す。
        Judge.rejudge_result = dict(
            Judge._RESULT, verdict="不明", amount=None, date=None
        )
        book, _drive, summary = self._father_rejudge_run(
            [
                self._replied_row(
                    "11", n=2, received="2026-10-04 08:00:00"
                ),  # 10 月の 11 番
                self._notify_row(
                    "11", received="2026-11-04 08:00:00"
                ),  # 11 月の 11 番
            ],
            log=self._two_sends_log("11"),
        )
        self.assertEqual(book.rows[1][4], "手動確認")  # 10 月（reask_limit）
        self.assertEqual(book.rows[2][4], "手動確認")  # 11 月（no_reply）
        # 通知文は利用者には番号しか見えないので、11 番は 1 つに畳む（no_reply を採る）。
        text = self.pushes[0]
        self.assertEqual(text.count("11番"), 1)
        self.assertIn(
            "11番は返事が無かったので手動確認に回しました。シートを見てください。",
            text,
        )
        self.assertNotIn("3回", text)
        # _log は理由×月ごとに 2 行（畳んだ分も月が違えば残す）。
        logged = self._log_rows(book, core.LOG_MANUAL_DROPPED)
        self.assertEqual(
            [row[5] for row in logged],
            [
                "reason=no_reply month=202611 numbers=11 count=1",
                "reason=reask_limit month=202610 numbers=11 count=1",
            ],
        )
        # run_finished の manual= は実際に落とした件数（2）と一致する。
        self.assertEqual(summary["counts"].get("manual"), 2)
        finished = [
            row for row in book.log if row[4] == core.LOG_RUN_FINISHED
        ][-1]
        self.assertIn("manual=2", finished[5])

    def test_push_failure_logs_no_manual_dropped(self):
        # ④ 送れなかった回は manual_dropped のログも E=手動確認 も出さない（既存挙動）。
        self.fail_push = True
        book = Book(extra_rows=[self._notify_row("11")])
        book.log = self._two_sends_log("11")
        drive = Drive(book, [])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run_father()
        self.assertEqual(book.rows[1][4], "未返信")  # E は動かさない（次回もう一度）
        self.assertEqual(self._log_rows(book, core.LOG_MANUAL_DROPPED), [])
        self.assertEqual(len(self._log_rows(book, core.LOG_NOTIFY_ERROR)), 1)

    def test_cutoff_e_write_failure_logs_no_manual_dropped(self):
        # ⑤ 通知は送れたが cutoff の E を書けなかった回（write_error）は、
        # manual_dropped に残さず manual= にも数えない（15.4）。次回また落とし直す。
        book = Book(extra_rows=[self._notify_row("11")])
        book.log = self._two_sends_log("11")
        book.fail_batch = FakeHttpError(400, "https://sheets.googleapis.com/v4/values")
        drive = Drive(book, [])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run_father()
        self.assertEqual(book.rows[1][4], "未返信")  # E は書けていない
        self.assertEqual(self._log_rows(book, core.LOG_MANUAL_DROPPED), [])
        self.assertEqual(len(self._log_rows(book, core.LOG_WRITE_ERROR)), 1)
        self.assertIsNone(summary["counts"].get("manual"))

    def test_rejudge_max_n_is_core_only(self):
        # 「3回」の値は core の 1 か所だけ（app は core.REJUDGE_MAX_N を参照する。
        # app 側に同じ値を置かない。15.1・15.2）。
        self.assertEqual(core.REJUDGE_MAX_N, 3)
        self.assertFalse(
            hasattr(app, "REJUDGE_MAX_N"),
            "app に上限を二重定義している（core.REJUDGE_MAX_N を参照する）",
        )

    def test_notify_prefix_line(self):
        book = Book(extra_rows=[self._notify_row("11")])
        book.last_notify_at = "2026-11-03 17:00:00"
        book.log = [
            ["2026-11-04 08:00:00", "info", "", "", "number_not_found",
             "number=7 原文"],
        ]
        drive = Drive(book, [])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run_father()
        self.assertTrue(self.pushes[0].startswith("前回 7 は見つかりませんでした"))
        sent = self._log_rows(book, core.LOG_NOTIFY_SENT)[0]
        self.assertIn("prefix=1", sent[5])

    def test_notify_comment_uses_ai_when_loaded(self):
        Judge.is_loaded = True
        Judge.comment_text = "このお茶は何のお使いですか？"
        _book, _drive, _summary = self._father_run([self._notify_row("11")])
        self.assertIn("このお茶は何のお使いですか？", self.pushes[0])
        self.assertEqual(Judge.comments, ["理由"])

    # --- フェーズ2: 宛先が複数（15.1）---

    @staticmethod
    def _secrets_with(user_id):
        return {
            "GOOGLE_SA_JSON": "{}",
            "SHEET_ID": "SHEET_ID_LEAK",
            "DRIVE_ROOT_ID": "ROOT1",
            "LINE_TOKEN": "TOKEN",
            "LINE_USER_ID": user_id,
        }

    def test_line_request_uses_push_for_one(self):
        url, payload = app._line_request(["U1"], "本文")
        self.assertEqual(url, app.LINE_PUSH_URL)
        self.assertEqual(payload["to"], "U1")  # 文字列（push）
        self.assertEqual(payload["messages"], [{"type": "text", "text": "本文"}])

    def test_line_request_uses_multicast_for_many(self):
        url, payload = app._line_request(["U1", "U2"], "本文")
        self.assertEqual(url, app.LINE_MULTICAST_URL)
        self.assertEqual(payload["to"], ["U1", "U2"])  # 配列（multicast）
        url3, payload3 = app._line_request(["U1", "U2", "U3"], "本文")
        self.assertEqual(url3, app.LINE_MULTICAST_URL)
        self.assertEqual(len(payload3["to"]), 3)

    def test_notify_sends_to_two_recipients(self):
        app._load_secrets = lambda: self._secrets_with("U1, U2")
        book, _drive, _summary = self._father_run([self._notify_row("11")])
        self.assertEqual(self.push_targets, [["U1", "U2"]])  # 空白は除去
        sent = self._log_rows(book, core.LOG_NOTIFY_SENT)[0]
        self.assertIn("to=2", sent[5])

    def test_notify_sends_to_three_recipients(self):
        app._load_secrets = lambda: self._secrets_with(" U1 ,, U2 ,U3 ")
        _book, _drive, _summary = self._father_run([self._notify_row("11")])
        self.assertEqual(self.push_targets, [["U1", "U2", "U3"]])

    def test_notify_drops_invalid_recipients(self):
        app._load_secrets = lambda: self._secrets_with("U1, X1, U2")
        book, _drive, _summary = self._father_run([self._notify_row("11")])
        self.assertEqual(self.push_targets, [["U1", "U2"]])  # 残りで送る
        warn = self._log_rows(book, core.LOG_NOTIFY_RECIPIENT)[0]
        self.assertEqual(warn[1], "warn")
        self.assertEqual(warn[5], "invalid=1")  # 値は書かない
        sent = self._log_rows(book, core.LOG_NOTIFY_SENT)[0]
        self.assertIn("to=2", sent[5])

    def test_notify_all_invalid_is_to_missing(self):
        app._load_secrets = lambda: self._secrets_with("X1, X2")
        book, _drive, _summary = self._father_run([self._notify_row("11")])
        self.assertEqual(self.pushes, [])
        self.assertEqual(
            self._log_rows(book, core.LOG_NOTIFY_RECIPIENT)[0][5], "invalid=2"
        )
        error = self._log_rows(book, core.LOG_NOTIFY_ERROR)[0]
        self.assertEqual(error[5], "to_missing")
        self.assertEqual(book.rows[1][14], "")

    def test_run_does_not_notify(self):
        book, _drive, _summary = self._run([], extra_rows=[self._notify_row("11")])
        self.assertEqual(self.pushes, [])
        self.assertEqual(self._log_rows(book, core.LOG_NOTIFY_SENT), [])
        self.assertEqual(self._log_rows(book, core.LOG_NOTIFY_SKIPPED), [])

    def test_order_is_rejudge_then_new_then_notify(self):
        rejudged = self._replied_row()  # 11（返信あり）
        pending = self._notify_row("12")  # 未返信
        book = Book(extra_rows=[rejudged, pending])
        drive = Drive(book, [_image("IMG1")])
        drive.media["FILE_R"] = b"rejudge-bytes"
        drive.file_meta["FILE_R"] = {
            "name": "IMG.jpg", "mimeType": "image/png", "parents": ["F04"]
        }
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        Judge.rejudge_result = dict(Judge._RESULT)  # 経費
        app.run_father()
        self.assertEqual(Judge.events, ["rejudge", "judge", "notify"])
        self.assertEqual(book.rows[1][4], "完了")  # 再判定で完了
        self.assertIn("12番", self.pushes[0])  # 未返信だけ通知

    # --- フェーズ3: 弥生 CSV（16章）---

    def _csv_row(
        self,
        number,
        *,
        date="2026-10-05",
        amount=548,
        vendor="コンビニＡＢＣ",
        category="消耗品費",
        payment="現金",
        state="完了",
        verdict="経費",
        received="2026-11-04 08:00:00",
        filename="a.jpg",
    ):
        row = [""] * 18
        row[0] = str(number)
        row[1] = received
        row[2] = filename
        row[3] = f"F{number}"
        row[4] = state
        row[5] = verdict
        row[7] = amount
        row[8] = date
        row[9] = vendor
        row[10] = category
        row[16] = payment
        return row

    def _csv_run(self, rows, *, year="2026"):
        book = Book(extra_rows=rows)
        drive = Drive(book, [])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run(csv=year)
        return book, drive, summary

    def test_csv_groups_by_payment(self):
        rows = [
            self._csv_row("1", date="2026-10-01", payment="現金"),
            self._csv_row("2", date="2026-10-02", payment="現金"),
            self._csv_row("3", date="2026-10-03", payment="普通口座"),
        ]
        book, _drive, summary = self._csv_run(rows)
        names = sorted(payload["name"] for payload in self.gas_posts)
        self.assertEqual(
            names, ["yayoi_2026_普通口座.csv", "yayoi_2026_現金.csv"]
        )
        self.assertEqual(summary["counts"].get("csv"), 2)
        details = [row[5] for row in self._log_rows(book, core.LOG_CSV_CREATED)]
        self.assertTrue(any("payment=現金 rows=2" in text for text in details))
        self.assertTrue(any("year=2026" in text for text in details))

        # 送信本文（文字列）に CRLF が保たれ、ヘッダと行が入っている。
        payload = dict(
            (item["name"], item) for item in self.gas_posts
        )["yayoi_2026_現金.csv"]
        self.assertEqual(payload["type"], "csv")
        content = payload["content"]
        self.assertIsInstance(content, str)
        self.assertTrue(
            content.startswith("日付,入金,出金,摘要,軽減税率,部門,請求書区分\r\n")
        )
        self.assertIn("2026/10/01,0,548,コンビニＡＢＣ　消耗品費,,,\r\n", content)
        self.assertTrue(content.endswith("\r\n"))

    def test_csv_payload_has_charset(self):
        # 弥生向けの文字コードは CP932。GAS（Java）名の MS932 で伝える（16.2）。
        self._csv_run([self._csv_row("1")])
        payload = self.gas_posts[0]
        self.assertEqual(payload["charset"], "MS932")
        self.assertEqual(payload["charset"], core.csv_charset_for_gas())
        # Python 側の名前（cp932）とは違う。変換は core.csv_charset_for_gas() の 1 か所。
        self.assertEqual(core.CSV_CHARSET, "cp932")
        # 既存のキーは変えない（本文は文字列のまま。JSON は UTF-8 で送る）。
        self.assertEqual(payload["type"], "csv")
        self.assertEqual(payload["name"], "yayoi_2026_現金.csv")
        self.assertIsInstance(payload["content"], str)

    def test_csv_created_log_has_charset(self):
        # 書いた文字コードを _log から人が確かめられる（16.3）。
        book, _drive, _summary = self._csv_run([self._csv_row("1")])
        details = self._log_rows(book, core.LOG_CSV_CREATED)[0][5]
        self.assertIn("charset=MS932", details)
        self.assertIn("charset_py=cp932", details)
        self.assertIn("payment=現金", details)

    def test_csv_replaced_chars_warn(self):
        # 摘要に CP932 で書けない文字（絵文字）があれば ? に置換して warn を残す（16.2）。
        book, _drive, _summary = self._csv_run(
            [self._csv_row("1", vendor="コンビニ😀")]
        )
        content = self.gas_posts[0]["content"]
        self.assertIn("コンビニ?", content)
        self.assertNotIn("😀", content)
        warned = self._log_rows(book, core.LOG_CSV_CHARS_REPLACED)
        self.assertEqual(len(warned), 1)
        self.assertEqual(warned[0][1], "warn")
        self.assertIn("replaced=1", warned[0][5])
        self.assertIn("payment=現金", warned[0][5])
        # 行は捨てない（金額・日付は正しいので摘要だけ置換し、CSV は出る）。
        self.assertEqual(len(self._log_rows(book, core.LOG_CSV_CREATED)), 1)

    def test_csv_does_not_touch_drive(self):
        # 06_CSV の作成・検索はしない（GAS が書く。16.1）。
        _book, drive, _summary = self._csv_run([self._csv_row("1")])
        self.assertEqual(drive.year_creates, [])
        self.assertEqual(drive.folder_queries, [])

    def test_csv_without_gas_url_is_error(self):
        app._load_secrets = lambda: {
            "GOOGLE_SA_JSON": "{}",
            "SHEET_ID": "SHEET_ID_LEAK",
            "DRIVE_ROOT_ID": "ROOT1",
            "LINE_TOKEN": "TOKEN",
            "LINE_USER_ID": "U1234567890",
        }
        book, _drive, summary = self._csv_run([self._csv_row("1")])
        self.assertEqual(self.gas_posts, [])  # 送らない
        error = self._log_rows(book, core.LOG_CSV_ERROR)[0]
        self.assertEqual(error[1], "error")
        self.assertIn("gas_url_missing", error[5])
        self.assertIsNone(summary["counts"].get("csv"))

    def test_csv_gas_not_ok_is_error(self):
        self.gas_body = "ng"
        book, _drive, _summary = self._csv_run([self._csv_row("1")])
        error = self._log_rows(book, core.LOG_CSV_ERROR)[0]
        self.assertIn("status=200", error[5])
        self.assertIn("not_ok", error[5])
        self.assertEqual(self._log_rows(book, core.LOG_CSV_CREATED), [])

    def test_csv_gas_500_is_error(self):
        self.gas_status = 500
        book, _drive, _summary = self._csv_run([self._csv_row("1")])
        error = self._log_rows(book, core.LOG_CSV_ERROR)[0]
        self.assertIn("status=500", error[5])
        self.assertEqual(self._log_rows(book, core.LOG_CSV_CREATED), [])

    def test_csv_no_rows_creates_nothing(self):
        book, _drive, summary = self._csv_run([])
        self.assertEqual(self.gas_posts, [])
        self.assertEqual(self._log_rows(book, core.LOG_CSV_CREATED), [])
        self.assertIsNone(summary["counts"].get("csv"))

    def test_csv_skips_invalid_rows(self):
        rows = [
            self._csv_row("1", amount=""),
            self._csv_row("2", amount=0),
            self._csv_row(
                "3", date="", received="2026-10-20 08:00:00"
            ),
            self._csv_row(
                "4", date="11/3", received="2026-10-20 08:00:00"
            ),
        ]
        book, _drive, _summary = self._csv_run(rows)
        self.assertEqual(self.gas_posts, [])
        warned = self._log_rows(book, core.LOG_CSV_SKIPPED_ROW)
        self.assertEqual(len(warned), 4)
        details = " ".join(row[5] for row in warned)
        for reason in (
            "reason=amount_empty",
            "reason=amount_zero",
            "reason=date_empty",
            "reason=date_unreadable",
        ):
            self.assertIn(reason, details)
        self.assertIn("number=1", details)

    def test_csv_skips_foreign_row_without_h(self):
        # 外貨で H が空の行（円換算額が無い）は、E/F が経費・完了でも CSV に出さない
        # （16.4。金額の無い行を弥生に渡さない安全側）。
        rows = [
            self._csv_row("1", date="2026-10-01", amount=548),
            self._csv_row(
                "2", date="2026-10-02", amount="", state="完了",
                verdict="経費",
            ),
        ]
        book, _drive, _summary = self._csv_run(rows)
        self.assertEqual(len(self.gas_posts), 1)
        content = self.gas_posts[0]["content"]
        self.assertIn("2026/10/01", content)
        self.assertNotIn("2026/10/02", content)
        warned = self._log_rows(book, core.LOG_CSV_SKIPPED_ROW)
        self.assertEqual(len(warned), 1)
        self.assertIn("number=2", warned[0][5])
        self.assertIn("reason=amount_empty", warned[0][5])

    def test_csv_does_not_judge(self):
        book = Book()
        drive = Drive(book, [_image("IMG1")])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run(csv="2026")
        self.assertEqual(Judge.calls, [])
        self.assertEqual(drive.moves, [])
        self.assertEqual(self._log_rows(book, core.LOG_AI_JUDGED), [])

    def test_csv_invalid_month_stops(self):
        book, _drive, _summary = self._csv_run([], year="2026-13")
        self.assertEqual(self.gas_posts, [])
        error = self._log_rows(book, core.LOG_CSV_ERROR)[0]
        self.assertIn("value=2026-13", error[5])

    def test_csv_uses_year_and_excludes_other_years(self):
        rows = [
            self._csv_row("1", date="2025-12-31", amount=100),
            self._csv_row("2", date="2026-01-01", amount=200),
            self._csv_row("3", date="2026-12-31", amount=300),
        ]
        book, _drive, _summary = self._csv_run(rows, year="2026")
        self.assertEqual(len(self.gas_posts), 1)
        payload = self.gas_posts[0]
        self.assertEqual(payload["name"], "yayoi_2026_現金.csv")
        self.assertIn("2026/01/01,0,200", payload["content"])
        self.assertIn("2026/12/31,0,300", payload["content"])
        self.assertNotIn("2025/12/31", payload["content"])
        details = self._log_rows(book, core.LOG_CSV_CREATED)[0][5]
        self.assertIn("year=2026", details)
        self.assertIn("rows=2", details)

    def test_csv_month_period_uses_month_filename(self):
        # `--csv 2026-11` は月単位（yayoi_202611_…）。11 月の行だけ。
        rows = [
            self._csv_row("1", date="2026-10-31", amount=100),
            self._csv_row("2", date="2026-11-01", amount=200),
            self._csv_row("3", date="2026-11-30", amount=300),
            self._csv_row("4", date="2026-12-01", amount=400),
        ]
        book, _drive, _summary = self._csv_run(rows, year="2026-11")
        self.assertEqual(len(self.gas_posts), 1)
        payload = self.gas_posts[0]
        self.assertEqual(payload["name"], "yayoi_202611_現金.csv")
        self.assertIn("2026/11/01,0,200", payload["content"])
        self.assertIn("2026/11/30,0,300", payload["content"])
        self.assertNotIn("2026/10/31", payload["content"])
        self.assertNotIn("2026/12/01", payload["content"])
        details = self._log_rows(book, core.LOG_CSV_CREATED)[0][5]
        self.assertIn("month=2026-11", details)
        self.assertIn("rows=2", details)

    def test_csv_six_digit_value_is_month(self):
        # 区切り無しの 6 桁は月として扱う（16.1）。
        _book, _drive, _summary = self._csv_run(
            [self._csv_row("1", date="2026-11-05")], year="202611"
        )
        self.assertEqual(self.gas_posts[0]["name"], "yayoi_202611_現金.csv")

    def test_csv_year_and_month_files_coexist(self):
        # 年と月のファイルは名前が違うので共存する（互いに影響しない）。
        rows = [
            self._csv_row("1", date="2026-11-01"),
            self._csv_row("2", date="2026-12-01"),
        ]
        app._now = lambda: datetime(2026, 11, 4, 5, 0, tzinfo=core.JST)
        book = Book(extra_rows=rows)
        drive = Drive(book, [])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run(csv="2026")
        app.run(csv="2026-11")
        names = [payload["name"] for payload in self.gas_posts]
        self.assertEqual(names, ["yayoi_2026_現金.csv", "yayoi_202611_現金.csv"])
        self.assertIn("2026/12/01", self.gas_posts[0]["content"])
        self.assertNotIn("2026/12/01", self.gas_posts[1]["content"])

    def test_csv_invalid_value_is_error(self):
        book, _drive, _summary = self._csv_run([], year="abc")
        self.assertEqual(self.gas_posts, [])
        error = self._log_rows(book, core.LOG_CSV_ERROR)[0]
        self.assertIn("value=abc", error[5])

    def test_csv_cron_exports_current_year(self):
        # **毎回**の実行で当年分を出す（上書きなので冪等。16.3）。
        # 1 日でも 4 日でも出す（月中の修正を次の実行で反映するため）。
        for day in (1, 4):
            with self.subTest(day=day):
                app._now = lambda day=day: datetime(
                    2026, 11, day, 6, 0, tzinfo=core.JST
                )
                self.gas_posts = []
                book = Book(extra_rows=[
                    self._csv_row("1", date="2025-12-31"),
                    self._csv_row("2", date="2026-10-05"),
                ])
                drive = Drive(book, [])
                app._google_clients = lambda sa_json: (Sheets(book), drive)
                app.run()
                names = [payload["name"] for payload in self.gas_posts]
                self.assertIn("yayoi_2026_現金.csv", names)
                content = self.gas_posts[0]["content"]
                self.assertIn("2026/10/05", content)
                self.assertNotIn("2025/12/31", content)

    def test_csv_cron_posts_same_name_twice(self):
        # 2 回目も同じ名前で POST する（差し替えは GAS の仕事。16.1）。
        app._now = lambda: datetime(2026, 11, 4, 17, 0, tzinfo=core.JST)
        book = Book(extra_rows=[self._csv_row("1", date="2026-10-05")])
        drive = Drive(book, [])
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run()
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        app.run()
        names = [payload["name"] for payload in self.gas_posts]
        self.assertEqual(names, ["yayoi_2026_現金.csv"] * 2)

    # --- フォルダ移動の反映（14.11）---

    def _sync_row(
        self,
        number,
        *,
        file_id,
        state,
        verdict,
        received="2026-11-04 08:00:00",
    ):
        row = [""] * 18
        row[0] = str(number)
        row[1] = received
        row[2] = "x.jpg"
        row[3] = file_id
        row[4] = state
        row[5] = verdict
        return row

    def _sync_run(
        self,
        rows,
        *,
        folder_files=None,
        year_folders=None,
        fail=None,
        year_duplicates=None,
    ):
        book = Book(extra_rows=rows)
        drive = Drive(book, [])
        drive.folder_files = folder_files or {}
        drive.year_folders = year_folders or {}
        drive.fail_list_folders = fail or set()
        drive.year_folder_duplicates = year_duplicates or set()
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run()
        return book, drive, summary

    def _sync_ctx(self, book, drive):
        """`_sync_folders` を単独で呼ぶための ctx（run を通さず競合を作る）。"""
        return app._Ctx(
            sheets=Sheets(book),
            drive=drive,
            sheet_id="SHEET_ID_LEAK",
            folders=drive.folder_ids,
            today_month="202611",
            seen_at="2026-11-04 09:00:00",
        )

    def test_folder_sync_updates_row_from_folder(self):
        # 03 のファイルを 02 に移した → 次の実行で 完了/経費 になる。
        rows = [
            self._sync_row("11", file_id="FILE1", state="対象外", verdict="対象外")
        ]
        book, drive, summary = self._sync_run(
            rows,
            year_folders={("F02", "2026"): "F02-2026"},
            folder_files={"F02-2026": [{"id": "FILE1", "name": "x.jpg"}]},
        )
        row = book.rows[1]
        self.assertEqual(row[4], "完了")
        self.assertEqual(row[5], "経費")
        self.assertEqual(row[14], "2026-11-04 09:00:00")  # O も更新
        self.assertEqual(summary["counts"].get("synced"), 1)
        logged = self._log_rows(book, core.LOG_FOLDER_SYNC)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][1], "info")
        detail = logged[0][5]
        self.assertIn("file_id=FILE1", detail)
        self.assertIn("from=対象外/対象外", detail)
        self.assertIn("to=完了/経費", detail)
        self.assertIn("folder=02_経費/2026", detail)
        # _log_rows は実行の記録（run_*）を除くので、生の _log から引く（15.3）。
        finished = [row for row in book.log if row[4] == core.LOG_RUN_FINISHED]
        self.assertEqual(len(finished), 1)
        self.assertIn("synced=1", finished[0][5])

    def test_folder_sync_does_nothing_when_unchanged(self):
        rows = [self._sync_row("11", file_id="FILE1", state="完了", verdict="経費")]
        book, _drive, summary = self._sync_run(
            rows,
            year_folders={("F02", "2026"): "F02-2026"},
            folder_files={"F02-2026": [{"id": "FILE1", "name": "x.jpg"}]},
        )
        self.assertEqual(book.rows[1][4], "完了")
        self.assertEqual(self._log_rows(book, core.LOG_FOLDER_SYNC), [])
        self.assertIsNone(summary["counts"].get("synced"))

    def test_folder_sync_skips_replied_rows(self):
        # 返信あり は再判定待ちなので、フォルダが 04 でも触らない。
        book = Book(
            extra_rows=[
                self._sync_row(
                    "11", file_id="FILE1", state="返信あり", verdict="不明"
                )
            ]
        )
        drive = Drive(book, [])
        drive.folder_files = {"F04": [{"id": "FILE1"}]}
        app._sync_folders(self._sync_ctx(book, drive))
        self.assertEqual(book.rows[1][4], "返信あり")
        self.assertEqual(self._log_rows(book, core.LOG_FOLDER_SYNC), [])

    def test_folder_sync_does_not_rewind_reply_written_after_snapshot(self):
        # スナップショット（実行頭の A2:R）の後に GAS が E を返信あり にしたら
        # 書き換えない（14.7・15.2 の再判定と同じ規約。返信を無かったことにしない）。
        book = Book(
            extra_rows=[
                self._sync_row(
                    "11", file_id="FILE1", state="未返信", verdict="不明"
                )
            ]
        )
        drive = Drive(book, [])
        drive.folder_files = {"F04": [{"id": "FILE1", "name": "x.jpg"}]}

        def on_list(_folder_id):
            book.rows[1][4] = "返信あり"  # 一覧を取っている間に返信が来た

        drive.on_list_folder = on_list
        ctx = self._sync_ctx(book, drive)
        app._sync_folders(ctx)
        self.assertEqual(book.rows[1][4], "返信あり")
        self.assertEqual(book.rows[1][5], "不明")  # F も書かない
        self.assertEqual(book.rows[1][14], "")  # O も書かない
        self.assertEqual(self._log_rows(book, core.LOG_FOLDER_SYNC), [])
        self.assertIsNone(ctx.counts.get("synced"))
        self.assertIsNone(ctx.counts.get("write_error"))

    def test_folder_sync_ignores_unknown_files(self):
        # シートに行が無いファイルは何もしない（勝手に行を作らない）。
        book, drive, summary = self._sync_run(
            [], folder_files={"F04": [{"id": "NO_ROW", "name": "x.jpg"}]}
        )
        self.assertEqual(len(book.rows), 1)
        self.assertEqual(self._log_rows(book, core.LOG_FOLDER_SYNC), [])
        self.assertIsNone(summary["counts"].get("synced"))

    def test_folder_sync_manual_keeps_verdict(self):
        # 05 は E=手動確認 だけ。F は変えない。
        rows = [
            self._sync_row("11", file_id="FILE1", state="未返信", verdict="不明")
        ]
        book, _drive, _summary = self._sync_run(
            rows, folder_files={"F05": [{"id": "FILE1", "name": "x.jpg"}]}
        )
        self.assertEqual(book.rows[1][4], "手動確認")
        self.assertEqual(book.rows[1][5], "不明")
        detail = self._log_rows(book, core.LOG_FOLDER_SYNC)[0][5]
        # F を書いていないことが読める形（14.11 の表）。
        self.assertIn("to=手動確認/F据置(不明)", detail)
        self.assertIn("folder=05_手動確認", detail)

    def test_folder_sync_unknown_clears_updated_at(self):
        # 04 に戻すときは O を空にする（未通知扱い。同じ実行の通知で送れる。6章・15.2）。
        rows = [
            self._sync_row("11", file_id="FILE1", state="完了", verdict="経費")
        ]
        rows[0][14] = "2026-11-03 17:00:00"  # 前回の通知時刻（O）
        book, _drive, summary = self._sync_run(
            rows, folder_files={"F04": [{"id": "FILE1", "name": "x.jpg"}]}
        )
        self.assertEqual(book.rows[1][4], "未返信")
        self.assertEqual(book.rows[1][5], "不明")
        self.assertEqual(book.rows[1][14], "")  # O は空（11.5 時間の抑制に掛からない）
        self.assertEqual(summary["counts"].get("synced"), 1)
        detail = self._log_rows(book, core.LOG_FOLDER_SYNC)[0][5]
        self.assertIn("from=完了/経費", detail)
        self.assertIn("to=未返信/不明", detail)

    def test_folder_sync_keeps_updated_at_for_done(self):
        # `完了` に戻すときは O に now を書く（04 のときだけ空）。
        rows = [
            self._sync_row("11", file_id="FILE1", state="未返信", verdict="不明")
        ]
        rows[0][14] = "2026-11-03 17:00:00"
        book, _drive, _summary = self._sync_run(
            rows,
            year_folders={("F02", "2026"): "F02-2026"},
            folder_files={"F02-2026": [{"id": "FILE1", "name": "x.jpg"}]},
        )
        self.assertEqual(book.rows[1][4], "完了")
        self.assertEqual(book.rows[1][14], "2026-11-04 09:00:00")

    def test_folder_sync_writes_three_rows_in_one_batch(self):
        # 1 行 1 回だと書き込みの上限（60/分。14.8）へ届く。20 行ずつまとめる。
        rows = [
            self._sync_row(str(number), file_id=f"FILE{number}",
                           state="対象外", verdict="対象外")
            for number in (11, 12, 13)
        ]
        book, _drive, summary = self._sync_run(
            rows,
            folder_files={
                "F04": [
                    {"id": "FILE11", "name": "a.jpg"},
                    {"id": "FILE12", "name": "b.jpg"},
                    {"id": "FILE13", "name": "c.jpg"},
                ]
            },
        )
        self.assertEqual(summary["counts"].get("synced"), 3)
        # 3 行が変わっても batchUpdate は 1 回（E・F・O の 3 セル × 3 行）。
        self.assertEqual(len(book.batch_calls), 1)
        self.assertEqual(len(book.batch_calls[0]), 9)
        self.assertEqual(len(self._log_rows(book, core.LOG_FOLDER_SYNC)), 3)

    def test_folder_sync_splits_writes_every_20_rows(self):
        numbers = list(range(1, 22))  # 21 行 → 20 行 + 1 行
        rows = [
            self._sync_row(str(number), file_id=f"FILE{number}",
                           state="対象外", verdict="対象外")
            for number in numbers
        ]
        book, _drive, summary = self._sync_run(
            rows,
            folder_files={
                "F04": [{"id": f"FILE{number}", "name": "x.jpg"} for number in numbers]
            },
        )
        self.assertEqual(summary["counts"].get("synced"), 21)
        self.assertEqual(len(book.batch_calls), 2)

    def test_folder_sync_write_error_logs_once_and_keeps_rows(self):
        # 書けなかった塊は write_error を 1 行だけ。行の控え・件数・ログは成功分だけ。
        rows = [
            self._sync_row(str(number), file_id=f"FILE{number}",
                           state="対象外", verdict="対象外")
            for number in (11, 12, 13)
        ]
        book = Book(extra_rows=rows)
        drive = Drive(book, [])
        drive.folder_files = {
            "F04": [
                {"id": "FILE11", "name": "a.jpg"},
                {"id": "FILE12", "name": "b.jpg"},
                {"id": "FILE13", "name": "c.jpg"},
            ]
        }
        book.fail_batch = FakeHttpError(400, "https://sheets.googleapis.com/v4/values")
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run()
        # シートは変わらない（成功していないので控えも更新しない）。
        self.assertEqual([row[4] for row in book.rows[1:]], ["対象外"] * 3)
        self.assertEqual([row[14] for row in book.rows[1:]], [""] * 3)
        self.assertEqual(self._log_rows(book, core.LOG_FOLDER_SYNC), [])
        errors = self._log_rows(book, core.LOG_WRITE_ERROR)
        self.assertEqual(len(errors), 1)  # 塊ごとに 1 行
        # 塊はフォルダをまたぐので行番号が連続しない。件数も出る（6(a)）。
        self.assertIn("行 2〜4（3 行） を更新できません", errors[0][5])
        self.assertIsNone(summary["counts"].get("synced"))
        self.assertEqual(summary["counts"].get("write_error"), 1)

    def test_folder_sync_uses_first_row_for_duplicate_file_id(self):
        # D が重複した壊れた状態でも先頭の行だけ（既存挙動と同じ。14.11）。
        rows = [
            self._sync_row("11", file_id="FILE1", state="対象外", verdict="対象外"),
            self._sync_row("12", file_id="FILE1", state="対象外", verdict="対象外"),
        ]
        book, _drive, summary = self._sync_run(
            rows, folder_files={"F04": [{"id": "FILE1", "name": "x.jpg"}]}
        )
        self.assertEqual(book.rows[1][4], "未返信")
        self.assertEqual(book.rows[2][4], "対象外")  # 2 行目は触らない
        self.assertEqual(summary["counts"].get("synced"), 1)

    def test_folder_sync_dedupes_row_listed_in_two_folders(self):
        # 1 ファイルが 04 と 02_経費/2026 の両方にある（多親）。E はどちらの期待とも
        # 違うので、畳まないと**同じ行の変更が 2 件**積まれ、1 つの batchUpdate に
        # 同じレンジ（E2 など）が重複して載る（synced の二重計上・成立しない遷移の
        # ログ・塊ごとの失敗）。行で畳み、**後の走査（02_経費）**を採る。
        rows = [
            self._sync_row("11", file_id="FILE1", state="対象外", verdict="対象外")
        ]
        book, _drive, summary = self._sync_run(
            rows,
            year_folders={("F02", "2026"): "F02-2026"},
            folder_files={
                "F04": [{"id": "FILE1", "name": "x.jpg"}],
                "F02-2026": [{"id": "FILE1", "name": "x.jpg"}],
            },
        )
        # 02_経費（後の走査）が勝つ。
        self.assertEqual(book.rows[1][4], "完了")
        self.assertEqual(book.rows[1][5], "経費")
        self.assertEqual(summary["counts"].get("synced"), 1)
        logged = self._log_rows(book, core.LOG_FOLDER_SYNC)
        self.assertEqual(len(logged), 1)
        self.assertIn("folder=02_経費/2026", logged[0][5])
        self.assertIn("from=対象外/対象外", logged[0][5])
        self.assertIn("to=完了/経費", logged[0][5])
        # 1 回の batchUpdate に同じレンジを 2 回載せない。
        self.assertEqual(len(book.batch_calls), 1)
        ranges = [item["range"] for item in book.batch_calls[0]]
        self.assertEqual(len(ranges), len(set(ranges)))
        self.assertEqual(sorted(ranges), ["receipts!E2", "receipts!F2", "receipts!O2"])

    def test_folder_sync_later_folder_without_change_wins(self):
        # 多親で「後の走査（02_経費）が変更不要」のときは、前の走査（04）で積んだ
        # 変更を取り消す（＝最後に見たフォルダが常に勝つ）。行は既に 完了/経費。
        # pop が無いと 04 の判断で 未返信 に書き換えてしまう。
        rows = [self._sync_row("11", file_id="FILE1", state="完了", verdict="経費")]
        book, _drive, summary = self._sync_run(
            rows,
            year_folders={("F02", "2026"): "F02-2026"},
            folder_files={
                "F04": [{"id": "FILE1", "name": "x.jpg"}],
                "F02-2026": [{"id": "FILE1", "name": "x.jpg"}],
            },
        )
        # 何も書かない（batchUpdate 0 回・ログ 0 行・synced=0）。
        self.assertEqual(book.rows[1][4], "完了")
        self.assertEqual(book.rows[1][5], "経費")
        self.assertEqual(book.rows[1][14], "")
        self.assertEqual(book.batch_calls, [])
        self.assertEqual(self._log_rows(book, core.LOG_FOLDER_SYNC), [])
        self.assertIsNone(summary["counts"].get("synced"))
        finished = [row for row in book.log if row[4] == core.LOG_RUN_FINISHED]
        self.assertEqual(len(finished), 1)
        self.assertIn("synced=0", finished[0][5])

    def test_folder_sync_warns_once_when_year_folder_is_ambiguous(self):
        # 同名の年フォルダが 2 件 → 走査しない。warn は実行で 1 回だけ（14.11）。
        book = Book(
            extra_rows=[
                self._sync_row(
                    "11", file_id="FILE1", state="対象外", verdict="対象外"
                )
            ]
        )
        drive = Drive(book, [])
        drive.year_folder_duplicates = {("F02", "2026")}
        ctx = self._sync_ctx(book, drive)
        app._sync_folders(ctx)
        self.assertEqual(book.rows[1][4], "対象外")  # 走査しない
        warnings = self._log_rows(book, core.LOG_FOLDER_SYNC_ERROR)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0][1], "warn")
        self.assertIn("reason=year_folder_ambiguous", warnings[0][5])
        self.assertIn("folder=02_経費/2026", warnings[0][5])
        self.assertIn("count=2", warnings[0][5])
        # 同じ実行でもう一度走らせても増えない（キャッシュして重複を防ぐ）。
        app._sync_folders(ctx)
        self.assertEqual(len(self._log_rows(book, core.LOG_FOLDER_SYNC_ERROR)), 1)

    def test_find_year_folder_skips_known_failures(self):
        # 判定側で作れなかった組は探し直さない（同じ失敗で warn を 2 行出さない）。
        book = Book()
        drive = Drive(book, [])
        ctx = self._sync_ctx(book, drive)
        ctx.year_folder_failures.add(("02_経費", "2026"))
        self.assertEqual(app._find_year_folder(ctx, "02_経費", "2026"), "")
        self.assertEqual(drive.year_calls, [])
        self.assertEqual(self._log_rows(book, core.LOG_FOLDER_SYNC_ERROR), [])

    def test_list_children_stops_at_page_cap(self):
        # `nextPageToken` が返り続ける異常でも無限ループしない（warn 1 行）。
        calls = []

        class EndlessDrive:
            def files(self):
                return self

            def list(self, **kwargs):
                calls.append(dict(kwargs))

                def run():
                    number = len(calls)
                    return {
                        "files": [{"id": f"FILE{number}", "name": "x.jpg"}],
                        "nextPageToken": "TOKEN",
                    }

                return Req(run)

        files = app._list_children(EndlessDrive(), "F04", corpora=True)
        self.assertEqual(len(calls), app.LIST_MAX_PAGES)
        self.assertEqual(len(files), app.LIST_MAX_PAGES)
        self.assertEqual(calls[0]["corpora"], "allDrives")
        self.assertEqual(calls[0]["q"], core.children_query("F04"))
        self.assertIn("上限", self._stdout.getvalue())
        # 01 の列挙は従来どおり corpora を付けない（quota・fields・pageSize を変えない）。
        calls.clear()
        app._list_children(EndlessDrive(), "F01")
        self.assertNotIn("corpora", calls[0])
        self.assertEqual(calls[0]["pageSize"], 1000)
        self.assertEqual(calls[0]["fields"], "nextPageToken, files(id,name,mimeType)")

    def test_folder_sync_scans_previous_year_folder(self):
        # 前年（2025）の年フォルダも見る。この正例が無いと「当年しか見ない」実装でも
        # テストが通ってしまう（負例＝2024 を見ない、だけでは足りない）。
        rows = [
            self._sync_row("11", file_id="FILE1", state="未返信", verdict="不明")
        ]
        book, drive, summary = self._sync_run(
            rows,
            year_folders={("F02", "2025"): "F02-2025"},
            folder_files={"F02-2025": [{"id": "FILE1", "name": "x.jpg"}]},
        )
        self.assertEqual(book.rows[1][4], "完了")
        self.assertEqual(book.rows[1][5], "経費")
        self.assertEqual(summary["counts"].get("synced"), 1)
        detail = self._log_rows(book, core.LOG_FOLDER_SYNC)[0][5]
        self.assertIn("folder=02_経費/2025", detail)

    def test_folder_sync_scans_only_current_and_previous_year(self):
        # 2024 のサブフォルダは見ない（当年 2026・前年 2025 だけ）。
        rows = [
            self._sync_row("11", file_id="FILE1", state="対象外", verdict="対象外")
        ]
        book, drive, _summary = self._sync_run(
            rows,
            year_folders={
                ("F02", "2024"): "F02-2024",
                ("F02", "2026"): "F02-2026",
            },
            folder_files={
                "F02-2024": [{"id": "FILE1", "name": "x.jpg"}],
                "F02-2026": [],
            },
        )
        self.assertEqual(book.rows[1][4], "対象外")  # 変わらない
        self.assertFalse(
            any("2024" in q for q, _kwargs in drive.year_calls)
        )

    def test_folder_sync_list_error_does_not_stop_run(self):
        rows = [
            self._sync_row("11", file_id="FILE1", state="未返信", verdict="不明")
        ]
        book, _drive, _summary = self._sync_run(rows, fail={"F04"})
        self.assertEqual(book.rows[1][4], "未返信")  # 触らない
        logged = self._log_rows(book, core.LOG_FOLDER_SYNC_ERROR)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][1], "warn")
        self.assertIn("folder=04_不明", logged[0][5])
        # 途中で止まらず最後まで行った（_log_rows は run_* を除くので生の _log）。
        finished = [row for row in book.log if row[4] == core.LOG_RUN_FINISHED]
        self.assertEqual(len(finished), 1)

    def test_move_error_writes_no_row(self):
        # 移動に失敗したらシートに書かない（行だけ残ると D の重複で詰む）。
        book = Book()
        drive = Drive(book, [_image("IMG1")])
        drive.fail_move = {"IMG1"}
        app._google_clients = lambda sa_json: (Sheets(book), drive)
        summary = app.run()
        self.assertEqual(len(book.rows), 1)
        # リネームは移動より前（14.2）。移動に失敗しても名前は変わっている。
        self.assertEqual(
            self._codes(book), [core.LOG_RENAMED, core.LOG_MOVE_ERROR]
        )
        self.assertEqual(self._log_rows(book, core.LOG_MOVE_ERROR)[0][1], "error")
        self.assertEqual(book.meta[1][1], 0)  # seq も進めない
        self.assertEqual(summary["counts"].get("move_error"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
