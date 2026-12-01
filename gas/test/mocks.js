'use strict';

/**
 * GAS のモック（Node 標準モジュールのみ）。
 *
 * Code.gs を vm で読み込み、GAS 固有のグローバルを差し込む。
 * 本物の GAS との差は「意図的に足りない API がある」こと。
 * 使っていない API はモックしない（存在しない API を使っていないことの確認になる）。
 */

const JST_OFFSET_MS = 9 * 60 * 60 * 1000;
const SHEET_WIDTH = 16; // A〜P

function pad2(n) {
  return n < 10 ? '0' + n : String(n);
}

/** Utilities.formatDate。Asia/Tokyo だけを実装する（それ以外は即エラー）。 */
function formatDate(date, tz, fmt) {
  if (tz !== 'Asia/Tokyo') {
    throw new Error('mock Utilities.formatDate: Asia/Tokyo 以外は未対応: ' + tz);
  }
  const d = new Date(date.getTime() + JST_OFFSET_MS);
  const parts = {
    yyyy: String(d.getUTCFullYear()),
    MM: pad2(d.getUTCMonth() + 1),
    dd: pad2(d.getUTCDate()),
    HH: pad2(d.getUTCHours()),
    mm: pad2(d.getUTCMinutes()),
    ss: pad2(d.getUTCSeconds())
  };
  return String(fmt).replace(/yyyy|MM|dd|HH|mm|ss/g, (t) => parts[t]);
}

/**
 * テスト用の時計。`now` を渡したときだけ、vm 内の `new Date()` と `Date.now()` を固定する
 * （引数付きの `new Date(v)` は本物と同じ）。「先月」の基準が今日の月であることを、
 * 実行した時刻に左右されずに確かめるために使う（design 9.2）。
 */
function createFixedDate(now) {
  const fixed = new Date(now).getTime();
  return class FixedDate extends Date {
    constructor(...args) {
      if (args.length === 0) {
        super(fixed);
      } else {
        super(...args);
      }
    }

    static now() {
      return fixed;
    }
  };
}

class MockRange {
  constructor(sheet, row, col, nRows, nCols) {
    this.sheet = sheet;
    this.row = row;
    this.col = col;
    this.nRows = nRows;
    this.nCols = nCols;
  }

  getValues() {
    const out = [];
    for (let r = 0; r < this.nRows; r++) {
      const line = [];
      for (let c = 0; c < this.nCols; c++) {
        line.push(this.sheet.cell(this.row + r, this.col + c));
      }
      out.push(line);
    }
    this.sheet.reads.push({ kind: 'getValues', row: this.row, col: this.col, nRows: this.nRows, nCols: this.nCols });
    return out;
  }

  getValue() {
    this.sheet.reads.push({ kind: 'getValue', row: this.row, col: this.col, nRows: 1, nCols: 1 });
    return this.sheet.cell(this.row, this.col);
  }

  setValues(values) {
    if (!Array.isArray(values) || values.length !== this.nRows) {
      throw new Error('setValues: 行数が合わない (' + values.length + ' != ' + this.nRows + ')');
    }
    values.forEach((line) => {
      if (!Array.isArray(line) || line.length !== this.nCols) {
        throw new Error('setValues: 列数が合わない');
      }
    });
    // 失敗を注入するときは「書く前」に投げる（中途半端に書かない）
    this.sheet._maybeFail({
      kind: 'setValues',
      sheet: this.sheet.name,
      row: this.row,
      col: this.col,
      nRows: this.nRows,
      nCols: this.nCols
    });
    for (let r = 0; r < this.nRows; r++) {
      for (let c = 0; c < this.nCols; c++) {
        this.sheet.setCell(this.row + r, this.col + c, values[r][c]);
      }
    }
    this.sheet.writes.push({
      kind: 'setValues',
      row: this.row,
      col: this.col,
      nRows: this.nRows,
      nCols: this.nCols,
      values: values.map((line) => line.slice())
    });
  }

  setValue(value) {
    this.setValues([[value]]);
  }

  getNumRows() {
    return this.nRows;
  }

  getNumColumns() {
    return this.nCols;
  }
}

class MockSheet {
  constructor(name, rows, failOn) {
    this.name = name;
    this.data = (rows || []).map((r) => r.slice());
    this.writes = [];
    this.reads = [];
    // failOn(write) が true を返したら、その書き込みは例外にする（部分失敗の再現用）
    this.failOn = typeof failOn === 'function' ? failOn : null;
  }

  _maybeFail(write) {
    if (this.failOn && this.failOn(write)) {
      throw new Error('mock: 書き込みを失敗させた (sheet=' + this.name + ', kind=' + write.kind + ', col=' + write.col + ')');
    }
  }

  getName() {
    return this.name;
  }

  getLastRow() {
    return this.data.length;
  }

  getLastColumn() {
    return this.data.reduce((m, r) => Math.max(m, r.length), 0);
  }

  cell(row, col) {
    const line = this.data[row - 1];
    if (!line || col > line.length) {
      return '';
    }
    const v = line[col - 1];
    return v === undefined || v === null ? '' : v;
  }

  setCell(row, col, value) {
    while (this.data.length < row) {
      this.data.push([]);
    }
    const line = this.data[row - 1];
    while (line.length < col) {
      line.push('');
    }
    line[col - 1] = value;
  }

  getRange(row, col, nRows, nCols) {
    if (!(row >= 1) || !(col >= 1)) {
      throw new Error('getRange: 行・列は 1 始まり');
    }
    return new MockRange(this, row, col, nRows === undefined ? 1 : nRows, nCols === undefined ? 1 : nCols);
  }

  getDataRange() {
    const lastRow = Math.max(1, this.getLastRow());
    const lastCol = Math.max(1, this.getLastColumn());
    return this.getRange(1, 1, lastRow, lastCol);
  }

  appendRow(values) {
    const arr = values.slice();
    while (arr.length < SHEET_WIDTH) {
      arr.push('');
    }
    this._maybeFail({ kind: 'appendRow', sheet: this.name, row: this.data.length + 1, col: 1, nRows: 1, nCols: arr.length });
    this.data.push(arr);
    this.writes.push({ kind: 'appendRow', values: arr.slice() });
  }

  /** テスト用: シートの中身をプレーンな配列で返す。 */
  toArray() {
    return this.data.map((r) => r.slice());
  }
}

function createProperties(initial) {
  const store = new Map();
  Object.keys(initial || {}).forEach((k) => store.set(k, String(initial[k])));
  const api = {
    getProperty(key) {
      return store.has(key) ? store.get(key) : null;
    },
    setProperty(key, value) {
      store.set(key, String(value));
      return api;
    },
    deleteProperty(key) {
      store.delete(key);
      return api;
    },
    getProperties() {
      const out = {};
      store.forEach((v, k) => {
        out[k] = v;
      });
      return out;
    },
    /** テスト用: 生のストア（PENDING の書き換えなどに使う）。 */
    _store: store
  };
  return api;
}

/**
 * LockService のモック。
 *
 * mode:
 *   'ok'         … 取得できる
 *   'false'      … waitLock が false（待って取れなかった＝競合）
 *   'throw-get'  … getScriptLock 自体が例外（匿名アクセスの Web アプリで起きた）
 *   'throw-wait' … waitLock が例外
 */
function createLockService(options) {
  let held = false;
  const opts = options || {};
  const mode = opts.mode || (opts.fail ? 'false' : 'ok');
  let releaseCount = 0;
  return {
    getScriptLock() {
      if (mode === 'throw-get') {
        throw new Error('mock: この環境では LockService を使えない（getScriptLock）');
      }
      return {
        waitLock() {
          if (mode === 'throw-wait') {
            throw new Error('mock: waitLock が例外');
          }
          if (mode === 'false' || held) {
            return false;
          }
          held = true;
          return true;
        },
        tryLock() {
          if (mode === 'throw-wait' || mode === 'false' || held) {
            return false;
          }
          held = true;
          return true;
        },
        releaseLock() {
          releaseCount += 1;
          held = false;
        },
        hasLock() {
          return held;
        }
      };
    },
    _isHeld() {
      return held;
    },
    _releaseCount() {
      return releaseCount;
    }
  };
}

function createFetchResponse(code, text, options) {
  const opts = options || {};
  const blob = {
    name: opts.name || 'blob',
    type: opts.contentType || 'application/octet-stream',
    setName(name) {
      this.name = name;
      return this;
    },
    getName() {
      return this.name;
    },
    getContentType() {
      return this.type;
    },
    getBytes() {
      return [];
    }
  };
  return {
    getResponseCode() {
      return code;
    },
    getContentText() {
      return text == null ? '' : String(text);
    },
    getBlob() {
      return blob;
    },
    getHeaders() {
      return {};
    }
  };
}

function createUrlFetchApp(options) {
  const opts = options || {};
  const calls = [];
  return {
    calls,
    fetch(url, params) {
      const call = { url: String(url), params: params || {} };
      calls.push(call);
      if (typeof opts.handler === 'function') {
        const res = opts.handler(call);
        if (res) {
          return res;
        }
      }
      return createFetchResponse(200, '{}');
    },
    /** テスト用: reply で送った本文を取り出す。 */
    replyTexts() {
      return calls
        .filter((c) => c.url === 'https://api.line.me/v2/bot/message/reply')
        .map((c) => {
          const payload = JSON.parse(c.params.payload);
          return payload.messages[0].text;
        });
    }
  };
}

/**
 * CP932（`MS932`）を模した文字列の置換。
 *
 * Node に CP932 の変換器は無いので、**BMP 外の文字（絵文字など）だけ** `?` に置換する。
 * テストで見たいのは「`?` 置換が起きた後もバイト比較なら同じと判定できる」ことなので、
 * これで足りる（`?` 置換の再現であって、CP932 の完全な実装ではない）。
 */
function mockEncodedText(text, charset) {
  const name = String(charset == null ? '' : charset).toLowerCase();
  if (!name || name === 'utf-8' || name === 'utf8') {
    return String(text);
  }
  let out = '';
  for (const ch of String(text)) {
    out += ch.codePointAt(0) > 0xffff ? '?' : ch;
  }
  return out;
}

/**
 * テスト用の Blob。
 *
 * `setDataFromString(string, charset)` で渡された文字コードを `charset` に控え、
 * 実際に書ける形（`encoded`。CP932 なら `?` 置換後）を覚える。
 * `getDataAsString(charset)` は**渡された charset を `decodeCharsets` に記録**して
 * 読み戻した文字列を返す（本物の `?` 置換の再現）。
 * `getBytes()` は書いた中身のバイト列を返す（CSV のバイト比較用。design 16.2）。
 * charset を指定せずに作った Blob は UTF-8 のまま（`byteLength_` 用）。
 */
function createBlob(text, contentType, name) {
  const blob = {
    name: name || 'blob',
    type: contentType || 'text/csv',
    text: text == null ? '' : String(text),
    charset: '',
    decodeCharsets: [],
    encoded: null,
    setDataFromString(string, charset) {
      blob.text = String(string);
      blob.charset = String(charset == null ? '' : charset);
      blob.encoded = mockEncodedText(blob.text, blob.charset);
      return blob;
    },
    getDataAsString(charset) {
      if (charset !== undefined && charset !== null) {
        blob.decodeCharsets.push(String(charset));
      }
      return blob.encoded === null ? blob.text : blob.encoded;
    },
    getBytes() {
      return Buffer.from(blob.encoded === null ? blob.text : blob.encoded, 'utf8');
    },
    getName() {
      return blob.name;
    },
    setName(value) {
      blob.name = String(value);
      return blob;
    },
    getContentType() {
      return blob.type;
    },
    setContentType(value) {
      blob.type = String(value);
      return blob;
    }
  };
  return blob;
}

/**
 * DriveApp のモック。
 *
 * - `getFolderById(id)` … 画像保存と、`CSV_FOLDER_ID` で指定されたフォルダ。
 * - `getFoldersByName(name)` / `createFolder(name)` … CSV 受け口の既定の置き場所（マイドライブ直下）。
 * - 状態は `folders`（name -> folder）と `folderById`（id -> folder）。テストから `_folder(name)` で覗ける。
 * - `failFolderIds` に入れた ID は `getFolderById` が例外を投げる（権限なし・削除済みの再現）。
 * - `trashFail` が true（または function(file) が true）なら `setTrashed(true)` が例外を投げる
 *   （ゴミ箱へ移せないときの再現。CSV の差し替えは成功のままにする。design 16.2）。
 */
function createDriveApp(options) {
  const opts = options || {};
  const created = []; // 画像: createFile(blob) で作られたファイル
  const folders = new Map();
  const folderById = new Map();
  let seq = 0;

  function newFile(name, content, owner) {
    seq += 1;
    const file = {
      id: 'file-' + seq + '-' + name,
      name: name,
      content: content == null ? '' : String(content),
      // createFile(blob) で作ったときの Blob（文字コードをテストで見る）
      blob: null,
      trashed: false,
      owner: owner || null,
      getId() {
        return this.id;
      },
      getName() {
        return this.name;
      },
      setContent(value) {
        this.content = String(value);
        return file;
      },
      // ゴミ箱へ移すとフォルダの一覧からも外れる（CSV の差し替えで使う。design 16.2）
      setTrashed(value) {
        if (value) {
          const fail = typeof opts.trashFail === 'function'
            ? opts.trashFail(file)
            : !!opts.trashFail;
          if (fail) {
            // 実際の Drive でも例外になる（権限なし等）。ここで状態は変えない。
            throw new Error('mock: ゴミ箱へ移せない: ' + file.name);
          }
        }
        file.trashed = !!value;
        if (file.trashed && file.owner) {
          const at = file.owner.files.indexOf(file);
          if (at !== -1) {
            file.owner.files.splice(at, 1);
          }
        }
        return file;
      },
      isTrashed() {
        return file.trashed;
      },
      getBlob() {
        if (file.blob) {
          return file.blob;
        }
        return { getDataAsString: () => file.content };
      }
    };
    return file;
  }

  function folderObject(name, id) {
    const folder = {
      name: name,
      id: id,
      files: [],
      getId() {
        return folder.id;
      },
      getName() {
        return folder.name;
      },
      createFile(a, b) {
        // createFile(blob)（画像・CSV）と createFile(name, content, mime) の両方を受ける
        if (typeof a === 'string') {
          const f = newFile(a, b, folder);
          folder.files.push(f);
          return f;
        }
        // blob 経路: 中身と文字コードを控えてフォルダに入れる（CSV はこれで書く。design 16.2）
        const text = a && typeof a.getDataAsString === 'function' ? a.getDataAsString() : '';
        const f = newFile(a && a.name ? a.name : 'blob', text, folder);
        f.blob = a || null;
        folder.files.push(f);
        created.push(f);
        return f;
      },
      getFilesByName(target) {
        const hits = folder.files.filter((f) => f.name === target);
        let i = 0;
        return {
          hasNext: () => i < hits.length,
          next: () => hits[i++]
        };
      }
    };
    folderById.set(folder.id, folder);
    return folder;
  }

  function makeFolder(name, id) {
    const folder = folderObject(name, id || 'folder-' + name);
    folders.set(name, folder);
    return folder;
  }

  (opts.folders || []).forEach((entry) => {
    if (typeof entry === 'string') {
      makeFolder(entry);
    } else {
      makeFolder(entry.name, entry.id);
    }
  });

  return {
    created,
    getFolderById(id) {
      if (!id) {
        throw new Error('DriveApp.getFolderById: 空の ID');
      }
      if ((opts.failFolderIds || []).indexOf(id) !== -1) {
        throw new Error('DriveApp.getFolderById: 見つからないか権限が無い: ' + id);
      }
      if (folderById.has(id)) {
        return folderById.get(id);
      }
      // 画像テスト互換: 未登録の ID でも「その ID のフォルダ」として振る舞う（名前の一覧には足さない）
      return folderObject('id:' + id, id);
    },
    getFoldersByName(name) {
      const hit = folders.get(name) || null;
      let used = false;
      return {
        hasNext: () => !!hit && !used,
        next: () => {
          used = true;
          return hit;
        }
      };
    },
    createFolder(name) {
      if (folders.has(name)) {
        return folders.get(name);
      }
      return makeFolder(name);
    },
    /** テスト用: フォルダ名の一覧。 */
    _folders() {
      return Array.from(folders.keys());
    },
    /** テスト用: フォルダの中身。 */
    _folder(name) {
      return folders.get(name) || null;
    }
  };
}

function createContentService() {
  return {
    MimeType: { TEXT: 'text/plain', JSON: 'application/json' },
    createTextOutput(text) {
      const out = {
        text: String(text),
        mimeType: 'text/plain',
        getContent() {
          return out.text;
        },
        setMimeType(mime) {
          out.mimeType = mime;
          return out;
        }
      };
      return out;
    }
  };
}

/**
 * 環境を作る。
 *
 * @param {object} options
 *   sheets: { receipts: [row...], _log: [...], _meta: [...] }  （省略したシートは存在しない）
 *   properties: スクリプトプロパティの初期値
 *   lockFail: true なら waitLock が false を返す
 *   lockMode: 'ok' / 'false' / 'throw-get' / 'throw-wait'（ロック取得の再現）
 *   fetch: UrlFetchApp のハンドラ（返した response がそのまま使われる）
 *   failOn: function(write) — true を返した書き込みを例外にする（write = {sheet, kind, row, col, nRows, nCols}）
 *   folders: 最初から存在する Drive のフォルダ。文字列（名前）または {name, id}
 *   failFolderIds: getFolderById が例外を投げる ID（権限なし・削除済みの再現）
 *   trashFail: true なら setTrashed(true) が例外を投げる（CSV の差し替え失敗の再現）
 *   now: 渡すと vm 内の「今」を固定する（`new Date()` / `Date.now()`。テスト用の時計）
 */
function createEnv(options) {
  const opts = options || {};
  const sheets = {};
  const spec = opts.sheets || {};
  Object.keys(spec).forEach((name) => {
    sheets[name] = new MockSheet(name, spec[name], opts.failOn);
  });

  const props = createProperties(opts.properties);
  const lock = createLockService({ fail: opts.lockFail, mode: opts.lockMode });
  const urlFetch = createUrlFetchApp({ handler: opts.fetch });
  const drive = createDriveApp({
    folders: opts.folders,
    failFolderIds: opts.failFolderIds,
    trashFail: opts.trashFail
  });

  const spreadsheet = {
    getSheetByName(name) {
      return Object.prototype.hasOwnProperty.call(sheets, name) ? sheets[name] : null;
    },
    getSheets() {
      return Object.keys(sheets).map((k) => sheets[k]);
    },
    getId() {
      return 'mock-spreadsheet-id';
    }
  };

  const spreadsheetApp = {
    getActive() {
      return spreadsheet;
    },
    openById() {
      return spreadsheet;
    }
  };

  const propertiesService = {
    getScriptProperties() {
      return props;
    },
    getDocumentProperties() {
      return props;
    },
    getUserProperties() {
      return props;
    }
  };

  const globals = {
    SpreadsheetApp: spreadsheetApp,
    PropertiesService: propertiesService,
    LockService: lock,
    UrlFetchApp: urlFetch,
    DriveApp: drive,
    // GAS の組み込み enum（DriveApp の createFile の 3 番目の引数）
    MimeType: { CSV: 'text/csv', TEXT: 'text/plain', PLAIN_TEXT: 'text/plain' },
    Utilities: {
      formatDate,
      // CSV のバイト数（byteLength_）と、CSV の書き込み（Shift-JIS）に使う。
      // 本物と同じく newBlob(data, contentType, name) と Blob.setDataFromString(string, charset)。
      newBlob(data, contentType, name) {
        const blob = createBlob(data == null ? '' : String(data), contentType, name);
        // 実機で「ある charset に変換すると 0 バイトになる」不具合が出たため、
        // その再現用に `blobEmptyCharsets` を渡せるようにする（2026-11-11）。
        if (opts.blobEmptyCharsets && opts.blobEmptyCharsets.length) {
          const original = blob.setDataFromString;
          blob.setDataFromString = function (string, charset) {
            const result = original.call(blob, string, charset);
            if (opts.blobEmptyCharsets.indexOf(String(charset)) !== -1) {
              blob.encoded = '';
            }
            return result;
          };
        }
        return blob;
      }
    },
    ContentService: createContentService(),
    console: {
      log: (...args) => console.log(...args),
      warn: (...args) => console.warn(...args),
      error: (...args) => console.error(...args)
    },
    Logger: { log: (...args) => console.log(...args) }
  };

  // 時計を固定するときだけ差し込む（指定が無ければ vm 本来の Date のまま＝既存テストの振る舞いを変えない）
  if (opts.now) {
    globals.Date = createFixedDate(opts.now);
  }

  return { globals, sheets, props, lock, urlFetch, drive, spreadsheet };
}

module.exports = {
  createEnv,
  formatDate,
  MockSheet,
  createFetchResponse
};
