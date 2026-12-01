'use strict';

/**
 * gas/Code.gs の模擬テスト（Node 標準モジュールのみ。npm install しない）。
 *
 * 実行: node gas/test/run-tests.js
 *
 * Code.gs を fs + vm で読み込み、GAS のグローバルをモックで差し込んで
 * doGet / doPost を直接呼ぶ。外部サービスには一切つながない。
 *
 * 注意: GAS の ContentService にはステータスコードを指定する API が無い。
 * ここでの「200 相当」は「ContentService.createTextOutput が返る」ことを指す。
 * 403 を返す実装にはできないので、その確認（getResponseCode が無いこと）もしている。
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const { createEnv, createFetchResponse } = require('./mocks');

const CODE_PATH = path.join(__dirname, '..', 'Code.gs');
const CODE = fs.readFileSync(CODE_PATH, 'utf8');

const TOKEN = 'dummy-webhook-token';
const LINE_TOKEN = 'dummy-line-token';
const USER = 'dummy-user-id';

const HEADER16 = [
  'ID', '受信日時', 'ファイル名', 'DriveファイルID', '状態', '判定', 'AI所見', '金額',
  '取引日', '取引先', '勘定科目', '返信本文', '返信日時', '再質問回数', '更新日時', 'メモ'
];
const LOG_HEADER = ['日時', '種別', 'message.id', 'userId', '結果', '詳細'];

// ==== テスト用の道具 ====

let pass = 0;
let fail = 0;
const failures = [];

function test(name, fn) {
  try {
    fn();
    pass += 1;
    console.log('PASS  ' + name);
  } catch (err) {
    fail += 1;
    failures.push(name + ': ' + err.message);
    console.log('FAIL  ' + name);
    console.log('      ' + err.message);
  }
}

function assert(cond, message) {
  if (!cond) {
    throw new Error(message || 'assert 失敗');
  }
}

function assertEq(actual, expected, label) {
  if (actual !== expected) {
    throw new Error(label + ' が違う: 実際=' + JSON.stringify(actual) + ' 期待=' + JSON.stringify(expected));
  }
}

function assertHas(text, needle, label) {
  if (String(text).indexOf(needle) === -1) {
    throw new Error(label + ' に「' + needle + '」が無い: ' + JSON.stringify(text));
  }
}

function isDate(v) {
  return Object.prototype.toString.call(v) === '[object Date]';
}

/** A〜P の 16 列を名前付きで作る。 */
function makeRow(v) {
  const row = new Array(16).fill('');
  const map = {
    id: 1, receivedAt: 2, fileName: 3, driveId: 4, state: 5, judge: 6, note: 7, amount: 8,
    date: 9, vendor: 10, account: 11, reply: 12, repliedAt: 13, askCount: 14, updatedAt: 15, memo: 16
  };
  Object.keys(v || {}).forEach((k) => {
    if (!map[k]) {
      throw new Error('makeRow: 未知のキー ' + k);
    }
    row[map[k] - 1] = v[k];
  });
  return row;
}

/** 環境を作り、Code.gs を vm で読み込む。 */
function makeEnv(options) {
  const opts = options || {};
  // _meta は「GAS が読むシート」ではない（「先月」の基準は今日の月。design 9.2）。
  // 実シートには存在するので、既定では作っておき、withoutMeta で「無い」状態を再現する。
  const sheets = {
    receipts: [HEADER16.slice()].concat(opts.rows || []),
    _log: [LOG_HEADER.slice()],
    _meta: [
      ['month', currentMonthKey()],
      ['seq', 0],
      ['prev_month', '202601'],
      ['prev_seq', 0],
      ['last_notify_at', '']
    ]
  };
  const props = Object.assign({ WEBHOOK_TOKEN: TOKEN, LINE_TOKEN: LINE_TOKEN }, opts.properties || {});
  if (opts.withoutLog) {
    delete sheets._log; // _log シートが無い状態（setup 0-2 未実施）を再現する
  }
  if (opts.withoutMeta) {
    delete sheets._meta; // _meta シートが無い状態（「先月」は今日の月で動くはず）
  }
  const env = createEnv({
    sheets: sheets,
    properties: props,
    lockFail: opts.lockFail,
    lockMode: opts.lockMode,
    fetch: opts.fetch,
    failOn: opts.failOn,
    folders: opts.folders,
    failFolderIds: opts.failFolderIds,
    trashFail: opts.trashFail,
    blobEmptyCharsets: opts.blobEmptyCharsets,
    now: opts.now
  });
  const ctx = vm.createContext(env.globals);
  vm.runInContext(CODE, ctx, { filename: 'gas/Code.gs' });
  env.ctx = ctx;
  return env;
}

function pad2(n) {
  return n < 10 ? '0' + n : String(n);
}

/** 実行時の JST の YYYYMM（Code.gs の当月判定と揃える）。 */
function currentMonthKey() {
  const d = new Date(Date.now() + 9 * 60 * 60 * 1000);
  return String(d.getUTCFullYear()) + pad2(d.getUTCMonth() + 1);
}

/** YYYYMM の 1 か月前（年またぎを含む）。 */
function prevMonthKeyOf(key) {
  const y = parseInt(key.slice(0, 4), 10);
  const m = parseInt(key.slice(4, 6), 10) - 1;
  const y2 = m === 0 ? y - 1 : y;
  const m2 = m === 0 ? 12 : m;
  return String(y2) + pad2(m2);
}

/** JST の YYYY-MM-DD を offset ヶ月ずらして返す（B 列の文字列テスト用）。 */
function jstDateString(offsetMonths, day) {
  const d = new Date(Date.now() + 9 * 60 * 60 * 1000);
  const y = d.getUTCFullYear();
  const m = d.getUTCMonth() + 1 + (offsetMonths || 0);
  const y2 = y + Math.floor((m - 1) / 12);
  const m2 = ((m - 1) % 12 + 12) % 12 + 1;
  return y2 + '-' + pad2(m2) + '-' + pad2(day || 15) + ' 09:00:00';
}

/** offset ヶ月の 15 日 09:00 JST を表す Date（B 列用）。 */
function dateInMonth(offsetMonths) {
  const d = new Date(Date.now() + 9 * 60 * 60 * 1000);
  const y = d.getUTCFullYear();
  const m = d.getUTCMonth() + (offsetMonths || 0);
  return new Date(Date.UTC(y, m, 15, 0, 0, 0));
}

function textBody(text, options) {
  const o = options || {};
  return {
    events: [
      {
        type: 'message',
        replyToken: o.replyToken || 'dummy-reply-token',
        message: { type: 'text', id: o.id || 'msg-1', text: text },
        source: { userId: o.userId || USER }
      }
    ]
  };
}

function mediaBody(type, options) {
  const o = options || {};
  return {
    events: [
      {
        type: 'message',
        replyToken: o.replyToken || 'dummy-reply-token',
        message: { type: type, id: o.id || 'media-1' },
        source: { userId: o.userId || USER }
      }
    ]
  };
}

/** doPost を呼ぶ。GAS と同じ形（postData.contents / parameter.t）で渡す。 */
function post(env, body, options) {
  const o = options || {};
  const contents = typeof body === 'string' ? body : JSON.stringify(body);
  return env.ctx.doPost({
    parameter: { t: o.t === undefined ? TOKEN : o.t },
    postData: { contents: contents }
  });
}

function bodyText(out) {
  assert(out && typeof out.getContent === 'function', 'ContentService の戻り値ではない');
  return out.getContent();
}

function sheetRows(env) {
  return env.sheets.receipts.toArray();
}

function rowAt(env, rowNumber) {
  return env.sheets.receipts.toArray()[rowNumber - 1];
}

function logResults(env) {
  return env.sheets._log
    .toArray()
    .slice(1)
    .map((r) => r[4]);
}

function logHas(env, result) {
  return logResults(env).indexOf(result) !== -1;
}

function logRow(env, result) {
  const rows = logRows(env, result);
  return rows.length ? rows[0] : null;
}

/** `_log` の result が一致する行を全部返す（同じコードが複数あるとき用）。 */
function logRows(env, result) {
  return env.sheets._log
    .toArray()
    .slice(1)
    .filter((r) => r[4] === result);
}

function acks(env) {
  return env.urlFetch.replyTexts();
}

function lastAck(env) {
  const list = acks(env);
  assert(list.length > 0, '受領確認が送られていない');
  return list[list.length - 1];
}

/** F〜K（判定〜勘定科目）と N（再質問回数）が書かれていないことを、書き込み履歴で確かめる。 */
function assertNoFtoKPoke(sheet) {
  sheet.writes
    .filter((w) => w.kind === 'setValues')
    .forEach((w) => {
      const last = w.col + w.nCols - 1;
      assert(!(w.col <= 5 && last >= 6), 'E と F〜P をまとめて書いている（col=' + w.col + ', nCols=' + w.nCols + '）');
      assert(!(w.col <= 11 && last >= 6), 'F〜K を含む範囲に書いている（col=' + w.col + ', nCols=' + w.nCols + '）');
      assert(!(w.col >= 6 && w.col <= 11), 'F〜K に直接書いている（col=' + w.col + '）');
    });
}

function valuesOf(row, fromCol, toCol) {
  return row.slice(fromCol - 1, toCol);
}

// ==== 1. doGet ====

test('1. doGet: ?t= 一致で ok / 不一致で forbidden（どちらも 200 相当）', () => {
  const env = makeEnv();

  const ok = env.ctx.doGet({ parameter: { t: TOKEN } });
  assertEq(bodyText(ok), 'ok', '一致時の本文');
  // GAS の ContentService はステータスコードを指定できない。403 を返す実装にしていないこと。
  assertEq(typeof ok.getResponseCode, 'undefined', 'ContentService の戻り値にステータスコードは無い');
  assertEq(typeof ok.setStatus, 'undefined', 'setStatus は存在しない API');

  const ng = env.ctx.doGet({ parameter: { t: 'wrong-token' } });
  assertEq(bodyText(ng), 'forbidden', '不一致時の本文');
  assert(logHas(env, 'ignored'), '_log に ignored が残る');
  assertEq(logRow(env, 'ignored')[1], 'warn', '種別は warn');

  const none = env.ctx.doGet({ parameter: {} });
  assertEq(bodyText(none), 'forbidden', 't 無しの本文');
});

// ==== 2. 実在行への返信 ====

test('2. 実在行（A=1, B=当月, E=未返信）に「1番 打ち合わせで使うお茶」→ L/M/E/O 更新・F〜K,N 不変', () => {
  const now = new Date();
  const env = makeEnv({
    rows: [
      makeRow({
        id: 1, receivedAt: now, fileName: 'テスト.jpg', driveId: 'drive-1', state: '未返信',
        judge: '不明', note: '金額は読めたが科目が不明', amount: 548, date: new Date('2026-11-03T00:00:00+09:00'),
        vendor: 'コンビニＡＢＣ', account: '消耗品費', askCount: 0, memo: '既存メモ'
      })
    ]
  });
  const before = rowAt(env, 2);

  const out = post(env, textBody('1番 打ち合わせで使うお茶', { id: 'msg-1' }));
  assertEq(bodyText(out), 'ok', '応答本文');

  const after = rowAt(env, 2);
  assertEq(after[1 - 1], before[1 - 1], 'A は変わらない');
  assertEq(after[11], '1 打ち合わせで使うお茶', 'L');
  assert(isDate(after[12]), 'M が日時になっている');
  assertEq(after[4], '返信あり', 'E');
  assert(isDate(after[14]), 'O が日時になっている');
  assertEq(after[15], before[15], 'P は変わらない');

  for (let col = 6; col <= 11; col += 1) {
    assertEq(after[col - 1], before[col - 1], col + ' 列目が変わっている');
  }
  assertEq(after[13], before[13], 'N が変わっている');
  assertEq(sheetRows(env).length, 2, '行が増えていない');

  assertEq(lastAck(env), '1 コンビニＡＢＣ 548円 の分、受け取りました。違う番号でしたら、送り直してください', '受領確認');

  // 12. E:P の一括書きが無いこと（F〜K・N に触っていないことの確認）
  assertNoFtoKPoke(env.sheets.receipts);
});

// ==== 3. 存在しない番号 ====

test('3. 存在しない番号「7番 テスト」→ 行が増えない・_log に number_not_found', () => {
  const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });

  const out = post(env, textBody('7番 テスト', { id: 'msg-7' }));
  assertEq(bodyText(out), 'ok', '応答本文');
  assertEq(sheetRows(env).length, 2, '行が増えていない');
  assert(logHas(env, 'number_not_found'), '_log に number_not_found が無い');

  const log = logRow(env, 'number_not_found');
  assertEq(log[1], 'warn', '種別は warn');
  assertHas(log[5], '7番 テスト', 'F に原文');
  assertHas(log[5], USER, 'F に userId');
  // '7' だけだと原文の '7 テスト' でも通ってしまうので、項目名ごと検証する
  assertHas(log[5], '番号: 7', 'F に解釈した番号');
  assertEq(lastAck(env), '7 は見つかりませんでした。通知の番号を見て、もう一度送ってください', '受領確認');
});

// ==== 4. 二重処理 ====

test('4. 同じ message.id を 2 回 → 2 回目は dup_message_id で行が変わらない', () => {
  const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信', vendor: 'コンビニＡＢＣ' })] });

  post(env, textBody('1番 打ち合わせで使うお茶', { id: 'dup-1' }));
  const afterFirst = rowAt(env, 2);
  const ackCount = acks(env).length;

  const out2 = post(env, textBody('1番 打ち合わせで使うお茶', { id: 'dup-1' }));
  assertEq(bodyText(out2), 'ok', '2 回目の応答本文');
  assertEq(sheetRows(env).length, 2, '行が増えていない');

  const afterSecond = rowAt(env, 2);
  assertEq(afterSecond[11], afterFirst[11], '2 回目で L が変わっている');
  assertEq(isDate(afterSecond[14]) ? 'date' : 'none', 'date', 'O は日時のまま');
  assert(logHas(env, 'dup_message_id'), '_log に dup_message_id が無い');
  assertEq(acks(env).length, ackCount, '重複時は受領確認を送らない');
});

// ==== 5. 番号なし文（行を作らない） ====

test('5. 番号なし文 → 行を作らず、番を付けるよう案内する', () => {
  const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
  const out = post(env, textBody('打ち合わせで使うお茶', { id: 'msg-nonum' }));
  assertEq(bodyText(out), 'ok', '応答本文');
  assertEq(sheetRows(env).length, 2, '行が増えている（番号なし文で起票している）');
  assertEq(rowAt(env, 2)[4], '未返信', '既存行が変わっている');

  assert(logHas(env, 'no_number'), '_log に no_number が無い');
  const log = logRow(env, 'no_number');
  assertEq(log[1], 'warn', '種別は warn');
  assertHas(log[5], '打ち合わせで使うお茶', 'F に原文が無い');
  assertEq(lastAck(env), '番号が見つかりません。「1番 お茶」のように、番号に番を付けて送ってください', '受領確認');
});

test('5b. 画像は番号が特定できないときだけ新規行（C=LINE画像）を作る', () => {
  const env = makeEnv({
    properties: { IMAGE_FOLDER_ID: 'folder-x' },
    fetch: (call) => {
      if (call.url.indexOf('https://api-data.line.me') === 0) {
        return createFetchResponse(200, 'binary', { name: 'line.jpg', contentType: 'image/jpeg' });
      }
      return null;
    }
  });
  post(env, mediaBody('image', { id: 'img-nonum' }));
  assertEq(sheetRows(env).length, 2, '画像で行が増えていない');
  assertEq(rowAt(env, 2)[2], 'LINE画像', 'C');
  assertEq(rowAt(env, 2)[4], '手動確認', 'E');
  assertEq(rowAt(env, 2)[11], '', 'L は空（番号なし文の起票は廃止）');
});

// ==== 6. 完了行への返信 ====

test('6. 完了行への返信 → E 不変・P 追記・O 更新', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '完了', judge: '経費', vendor: 'コンビニＡＢＣ', amount: 548 })]
  });
  const before = rowAt(env, 2);

  const out = post(env, textBody('1番 打ち合わせで使うお茶', { id: 'msg-done' }));
  assertEq(bodyText(out), 'ok', '応答本文');

  const after = rowAt(env, 2);
  assertEq(after[4], '完了', 'E が巻き戻っている');
  assertEq(after[11], '', 'L は書かない');
  assertEq(after[12], '', 'M は書かない');
  assert(isDate(after[14]), 'O が更新されていない');
  assertHas(after[15], '返信(完了): 1番 打ち合わせで使うお茶', 'P の追記');
  assertHas(after[15], '[', 'P に日時の角括弧');

  for (let col = 6; col <= 11; col += 1) {
    assertEq(after[col - 1], before[col - 1], col + ' 列目が変わっている');
  }
  assertEq(sheetRows(env).length, 2, '行が増えていない');
  assert(lastAck(env).indexOf('受け取りました') !== -1, '受領確認は返す');
});

// ==== 7. 番号のみ → PENDING → 番号なし文 ====

test('7. 番号のみ → E/M/O 不変・P 追記・PENDING 保存 → 番号なし文で L 再構成', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信', vendor: 'コンビニＡＢＣ', amount: 548 })]
  });

  post(env, textBody('1', { id: 'msg-only-1' }));
  const afterOnly = rowAt(env, 2);
  assertEq(afterOnly[4], '未返信', 'E は変えない');
  assertEq(afterOnly[12], '', 'M は書かない');
  assertEq(afterOnly[14], '', 'O は書かない');
  assertEq(afterOnly[11], '', 'L は書かない');
  assertHas(afterOnly[15], '番号のみの返信（使い道待ち）', 'P の追記');

  const pendingRaw = env.props.getProperty('PENDING');
  assert(pendingRaw, 'PENDING が保存されていない');
  const pending = JSON.parse(pendingRaw);
  assertEq(pending.number, 1, 'PENDING.number');
  assertEq(pending.month, currentMonthKey(), 'PENDING.month');
  assert(typeof pending.at === 'number' && pending.at > 0, 'PENDING.at が数値でない');

  assertEq(
    lastAck(env),
    '1 コンビニＡＢＣ 548円 の分、受け取りました。使い道を話してください',
    '番号だけの受領確認'
  );

  post(env, textBody('打ち合わせで使うお茶', { id: 'msg-only-2' }));
  const afterDesc = rowAt(env, 2);
  assertEq(afterDesc[11], '1 打ち合わせで使うお茶', 'L は「番号 説明」に再構成する');
  assertEq(afterDesc[4], '返信あり', 'E');
  assert(isDate(afterDesc[12]), 'M');
  assert(isDate(afterDesc[14]), 'O');
  assertEq(env.props.getProperty('PENDING'), null, 'PENDING が消えていない');
  assertEq(sheetRows(env).length, 2, '行が増えていない');
});

// ==== 8. 月日の数字は番号にしない ====

test('8. 「11月3日に家電量販店で」→ 番号と解釈しない（no_number・行を作らない）', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 11, receivedAt: new Date(), state: '未返信', vendor: '家電量販店' })]
  });

  post(env, textBody('11月3日に家電量販店で', { id: 'msg-month' }));
  assertEq(sheetRows(env).length, 2, '行が増えている');
  assertEq(rowAt(env, 2)[4], '未返信', 'A=11 の行の E が変わっている');
  assertEq(rowAt(env, 2)[11], '', 'A=11 の行の L が変わっている');
  assert(logHas(env, 'no_number'), '_log に no_number が無い');
  assert(!logHas(env, 'number_not_found'), 'number_not_found にはならない');
});

// ==== 9. 桁区切りは番号にしない ====

test('9. 「1,980円のボールペン」→ 番号と解釈しない（no_number・行を作らない）', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信', vendor: 'コンビニＡＢＣ' })]
  });

  post(env, textBody('1,980円のボールペン', { id: 'msg-comma' }));
  assertEq(sheetRows(env).length, 2, '行が増えている');
  assertEq(rowAt(env, 2)[4], '未返信', 'A=1 の行の E が変わっている');
  assertEq(rowAt(env, 2)[11], '', 'A=1 の行の L が変わっている');
  assert(logHas(env, 'no_number'), '_log に no_number が無い');
  assert(!logHas(env, 'number_not_found'), 'number_not_found にはならない');
});

// ==== 10. フィラー付きの「11番」 ====

test('10. 「えーと11番の、会社のお茶です」→ 番号 11 として解決', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 11, receivedAt: new Date(), state: '未返信', vendor: '家電量販店', amount: 3980 })]
  });

  post(env, textBody('えーと11番の、会社のお茶です', { id: 'msg-filler' }));
  const row = rowAt(env, 2);
  assertEq(row[11], '11 会社のお茶です', 'L');
  assertEq(row[4], '返信あり', 'E');
  assertEq(sheetRows(env).length, 2, '行が増えていない');
  assertEq(
    lastAck(env),
    '11 家電量販店 3980円 の分、受け取りました。違う番号でしたら、送り直してください',
    '受領確認'
  );
});

// ==== 11. 弾かれるリクエスト ====

test('11a. ?t= 不一致 → 200 相当で ignored・シート無変化', () => {
  const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
  const before = JSON.stringify(sheetRows(env));

  const out = post(env, textBody('1番 打ち合わせで使うお茶', { id: 'msg-token' }), { t: 'wrong-token' });
  assertEq(bodyText(out), 'ignored', '応答本文');
  assertEq(JSON.stringify(sheetRows(env)), before, 'シートが変わっている');
  assertEq(acks(env).length, 0, '受領確認を送っている');
  assert(logHas(env, 'ignored'), '_log に ignored が無い');
});

test('11b. JSON 破損 → 200 相当で ignored・parse_error・シート無変化', () => {
  const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
  const before = JSON.stringify(sheetRows(env));

  const out = post(env, '{"events":[{"type":"message",', { id: 'broken' });
  assertEq(bodyText(out), 'ignored', '応答本文');
  assertEq(JSON.stringify(sheetRows(env)), before, 'シートが変わっている');
  assert(logHas(env, 'parse_error'), '_log に parse_error が無い');
});

test('11c. userId 不一致 → 200 相当で ignored・シート無変化', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    properties: { LINE_USER_ID: 'allowed-user' }
  });
  const before = JSON.stringify(sheetRows(env));

  const out = post(env, textBody('1番 打ち合わせで使うお茶', { id: 'msg-user', userId: 'other-user' }));
  assertEq(bodyText(out), 'ignored', '応答本文');
  assertEq(JSON.stringify(sheetRows(env)), before, 'シートが変わっている');
  assertEq(acks(env).length, 0, '受領確認を送っている');
  assert(logHas(env, 'ignored'), '_log に ignored が無い');
});

// ==== 追加の確認 ====

test('12. 書き込みは E / L:M / O:P に分かれている（E:P の一括 setValues が無い）', () => {
  const env = makeEnv({
    rows: [
      makeRow({
        id: 1, receivedAt: new Date(), state: '未返信', judge: '不明', note: '所見', amount: 548,
        date: new Date('2026-11-03T00:00:00+09:00'), vendor: 'コンビニＡＢＣ', account: '消耗品費', askCount: 0
      })
    ]
  });

  post(env, textBody('1番 打ち合わせで使うお茶', { id: 'msg-write-audit' }));

  const ranges = env.sheets.receipts.writes
    .filter((w) => w.kind === 'setValues')
    .map((w) => [w.col, w.col + w.nCols - 1]);
  assertEq(JSON.stringify(ranges), JSON.stringify([[12, 13], [15, 16], [5, 5]]), '書き込み範囲（L:M → O:P → E の順）');
  assertNoFtoKPoke(env.sheets.receipts);
});

test('13. PENDING の TTL 超過 → 前の保留を使わず、番号なしとして案内する（行は作らない）', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    properties: { PENDING_TTL_MIN: '1' }
  });

  post(env, textBody('1', { id: 'msg-ttl-1' }));
  const pending = JSON.parse(env.props.getProperty('PENDING'));
  // 61 分前に保存されたことにする（実時間を待たない）
  pending.at = Date.now() - 61 * 60 * 1000;
  env.props.setProperty('PENDING', JSON.stringify(pending));

  post(env, textBody('打ち合わせで使うお茶', { id: 'msg-ttl-2' }));
  assertEq(sheetRows(env).length, 2, '行が増えている（番号なし文で起票している）');
  assertEq(rowAt(env, 2)[4], '未返信', 'A=1 の行の E が変わっている');
  assertEq(env.props.getProperty('PENDING'), null, '期限切れの PENDING が残っている');
  assertEq(lastAck(env), '番号が見つかりません。「1番 お茶」のように、番号に番を付けて送ってください', '受領確認');
});

test('14. 画像（IMAGE_FOLDER_ID 未設定）→ image_skipped・シート無変化', () => {
  const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
  const before = JSON.stringify(sheetRows(env));

  const out = post(env, mediaBody('image', { id: 'img-1' }), {});
  assertEq(bodyText(out), 'ok', '応答本文');
  assertEq(JSON.stringify(sheetRows(env)), before, 'シートが変わっている');
  assert(logHas(env, 'image_skipped'), '_log に image_skipped が無い');
  assertEq(lastAck(env), '写真は保存できませんでした。番号と使い道を文字で送ってください', '受領確認');
});

test('15. 画像（保存成功・保留なし）→ 新規 1 行（C=LINE画像 / D / E=手動確認）', () => {
  const env = makeEnv({
    properties: { IMAGE_FOLDER_ID: 'folder-x' },
    fetch: (call) => {
      if (call.url.indexOf('https://api-data.line.me/v2/bot/message/') === 0) {
        return createFetchResponse(200, 'binary', { name: 'line.jpg', contentType: 'image/jpeg' });
      }
      return null;
    }
  });

  const out = post(env, mediaBody('image', { id: 'img-2' }));
  assertEq(bodyText(out), 'ok', '応答本文');
  assertEq(sheetRows(env).length, 2, '1 行だけ増える');
  // B5: 保留が無いときは receipts を全読みしない
  assertEq(env.sheets.receipts.reads.length, 0, '保留が無いのに receipts を読んでいる');

  const row = rowAt(env, 2);
  assertEq(row[2], 'LINE画像', 'C');
  assertEq(row[4], '手動確認', 'E');
  assert(row[3], 'D にファイル ID が入っていない');
  assertEq(row[15], '画像: ' + row[3], 'P');
  assert(logHas(env, 'image_saved'), '_log に image_saved が無い');
  assertEq(lastAck(env), '写真を受け取りました', '受領確認');
});

test('16. スタンプ → シート無変化・sticker_ignored・PENDING は消さない', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    properties: {
      PENDING: JSON.stringify({ number: 1, month: currentMonthKey(), at: Date.now() })
    }
  });
  const before = JSON.stringify(sheetRows(env));

  const out = post(env, mediaBody('sticker', { id: 'st-1' }));
  assertEq(bodyText(out), 'ok', '応答本文');
  assertEq(JSON.stringify(sheetRows(env)), before, 'シートが変わっている');
  assert(logHas(env, 'sticker_ignored'), '_log に sticker_ignored が無い');
  assertEq(lastAck(env), 'スタンプは読めません。番号を送ってください', '受領確認');
  assert(env.props.getProperty('PENDING'), 'PENDING が消えている');
});

test('17. waitLock が false（競合）→ 止めずに処理し、lock_timeout を warn で残す', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信', vendor: 'コンビニＡＢＣ' })],
    lockFail: true
  });

  const out = post(env, textBody('1番 打ち合わせで使うお茶', { id: 'msg-lock' }));
  assertEq(bodyText(out), 'ok', '応答本文');
  const row = rowAt(env, 2);
  assertEq(row[4], '返信あり', 'ロックが取れないだけで処理を止めている');
  assertEq(row[11], '1 打ち合わせで使うお茶', 'L');
  assert(logHas(env, 'lock_timeout'), '_log に lock_timeout が無い');
  assertEq(logRow(env, 'lock_timeout')[1], 'warn', '種別は warn');
  // 待ち時間を断定しない文言（実機は待たずに false を返す）で、待機は 1 秒
  assertHas(logRow(env, 'lock_timeout')[5], '最大 1000ms', 'F の文言（待ち時間が 1000ms になっていない）');
  assertHas(lastAck(env), '受け取りました', '受領確認が通常文面でない');
  assert(lastAck(env).indexOf('混み合っています') === -1, '混み合っています を返している');
  assertEq(env.lock._releaseCount(), 0, '取れていないのに releaseLock を呼んでいる');
});

test('18. 2 件の返信 → 名前を並べる。番号付きで PENDING は破棄', () => {
  const env = makeEnv({
    rows: [
      makeRow({ id: 1, receivedAt: new Date(), state: '未返信', vendor: 'コンビニＡＢＣ', amount: 548 }),
      makeRow({ id: 2, receivedAt: new Date(), state: '未返信', vendor: '家電量販店', amount: 3980 })
    ],
    properties: { PENDING: JSON.stringify({ number: 2, month: currentMonthKey(), at: Date.now() }) }
  });

  post(env, textBody('1番 打ち合わせのお茶\n2番 会社の文具', { id: 'msg-two' }));
  assertEq(lastAck(env), '1 コンビニＡＢＣ、2 家電量販店 の分、受け取りました。違う番号でしたら、送り直してください', '受領確認');
  assertEq(rowAt(env, 2)[4], '返信あり', '1 件目の E');
  assertEq(rowAt(env, 3)[4], '返信あり', '2 件目の E');
  assertEq(rowAt(env, 2)[11], '1 打ち合わせのお茶', '1 件目の L');
  assertEq(rowAt(env, 3)[11], '2 会社の文具', '2 件目の L');
  assertEq(env.props.getProperty('PENDING'), null, '番号付きの返信で PENDING が破棄されていない');
});

test('19. 3 件の返信 → 「3件 受け取りました」＋ 違う番号でしたらの一文', () => {
  const env = makeEnv({
    rows: [
      makeRow({ id: 1, receivedAt: new Date(), state: '未返信' }),
      makeRow({ id: 2, receivedAt: new Date(), state: '未返信' }),
      makeRow({ id: 3, receivedAt: new Date(), state: '未返信' })
    ]
  });

  post(env, textBody('1番 お茶\n2番 文具\n3番 タクシー', { id: 'msg-three' }));
  // design 9.6 / setup.md 0-6⑤: 件数に関係なく「違う番号でしたら、送り直してください」を付ける
  assertEq(lastAck(env), '3件 受け取りました。違う番号でしたら、送り直してください', '受領確認');
  assertEq(sheetRows(env).length, 4, '行が増えていない');
});

test('20. 番号で始まらない行は直前の番号の説明の続きになる', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信', vendor: 'コンビニＡＢＣ' })]
  });

  post(env, textBody('1番 打ち合わせで\n使うお茶です', { id: 'msg-cont' }));
  assertEq(rowAt(env, 2)[11], '1 打ち合わせで\n使うお茶です', 'L に 2 行目が連結されていない');
});

test('21. RECENT_MSG_IDS は 50 件まで（古いものから捨てる）', () => {
  const env = makeEnv();
  for (let i = 0; i < 55; i += 1) {
    post(env, mediaBody('sticker', { id: 'st-' + i }));
  }
  const ids = JSON.parse(env.props.getProperty('RECENT_MSG_IDS'));
  assertEq(ids.length, 50, 'RECENT_MSG_IDS の件数');
  assertEq(ids[0], 'st-5', '古い 5 件が捨てられている');
  assertEq(ids[49], 'st-54', '最後の id が残っている');
});

test('22. 画像（保存成功・PENDING あり）→ 該当行の D と P に追記・行は増えない', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信', vendor: 'コンビニＡＢＣ', memo: '既存メモ' })],
    properties: {
      IMAGE_FOLDER_ID: 'folder-x',
      PENDING: JSON.stringify({ number: 1, month: currentMonthKey(), at: Date.now() })
    },
    fetch: (call) => {
      if (call.url.indexOf('https://api-data.line.me') === 0) {
        return createFetchResponse(200, 'binary', { name: 'line.jpg', contentType: 'image/jpeg' });
      }
      return null;
    }
  });

  post(env, mediaBody('image', { id: 'img-3' }));
  assertEq(sheetRows(env).length, 2, '行が増えていない');

  const row = rowAt(env, 2);
  assert(row[3], 'D にファイル ID が入っていない');
  assertHas(row[15], '画像: ' + row[3], 'P に画像の追記が無い');
  assertHas(row[15], '既存メモ', 'P の既存分が消えている');
  assertEq(row[4], '未返信', 'E は変えない');
  assertEq(lastAck(env), '写真を受け取りました', '受領確認');
});

test('23. 画像（既存 D あり）→ D を上書きしない（行の一意キーを壊さない）', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信', driveId: 'drive-existing' })],
    properties: {
      IMAGE_FOLDER_ID: 'folder-x',
      PENDING: JSON.stringify({ number: 1, month: currentMonthKey(), at: Date.now() })
    },
    fetch: (call) => {
      if (call.url.indexOf('https://api-data.line.me') === 0) {
        return createFetchResponse(200, 'binary', { name: 'line.jpg', contentType: 'image/jpeg' });
      }
      return null;
    }
  });

  post(env, mediaBody('image', { id: 'img-4' }));
  const row = rowAt(env, 2);
  assertEq(row[3], 'drive-existing', 'D を上書きしている');
  assertHas(row[15], '画像: file-', 'P には保存したファイル ID が残る');
});

test('24. L:M は書けたが O:P が失敗 → E を書かない（返信ありに巻き戻さない）', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信', vendor: 'コンビニＡＢＣ' })],
    // O は 15 列目。O:P の setValues だけ失敗させる
    failOn: (w) => w.sheet === 'receipts' && w.kind === 'setValues' && w.col === 15
  });

  const out = post(env, textBody('1番 打ち合わせで使うお茶', { id: 'msg-fail-o' }));
  assertEq(bodyText(out), 'ok', '応答本文');

  const row = rowAt(env, 2);
  assertEq(row[11], '1 打ち合わせで使うお茶', 'L は書けている');
  assert(isDate(row[12]), 'M は書けている');
  assertEq(row[14], '', 'O は書けていない');
  assertEq(row[4], '未返信', 'E が返信ありに変わっている（途中失敗で状態が進んだ）');
  assert(logHas(env, 'write_error'), '_log に write_error が無い');
  assertEq(lastAck(env), 'うまく書けませんでした。あとでもう一度送ってください', '受領確認');
});

test('25. 番号は当月優先。当月に無ければ前月で引く', () => {
  // 前月の行を先（2 行目）、当月の行を後（3 行目）に置いて、行順で選ばないことを見る
  const env = makeEnv({
    rows: [
      makeRow({ id: 1, receivedAt: dateInMonth(-1), state: '未返信', vendor: '前月店' }),
      makeRow({ id: 1, receivedAt: dateInMonth(0), state: '未返信', vendor: '当月店' })
    ]
  });
  post(env, textBody('1番 お茶', { id: 'msg-month-1' }));
  assertEq(rowAt(env, 2)[4], '未返信', '前月の行が更新されている（当月優先になっていない）');
  assertEq(rowAt(env, 3)[4], '返信あり', '当月の行が更新されていない');
  assertEq(rowAt(env, 3)[11], '1 お茶', '当月の行の L');

  // 当月に無ければ前月で引く（全期間は探さない）
  const env2 = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: dateInMonth(-1), state: '未返信', vendor: '前月店' })]
  });
  post(env2, textBody('1番 お茶', { id: 'msg-month-2' }));
  assertEq(rowAt(env2, 2)[4], '返信あり', '前月にフォールバックしていない');
});

test('26. E が空（想定外）→ E 不変・L 不変・P 追記・_log に warn', () => {
  const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '' })] });

  post(env, textBody('1番 お茶', { id: 'msg-empty-state' }));
  const row = rowAt(env, 2);
  assertEq(row[4], '', 'E が変わっている');
  assertEq(row[11], '', 'L に書いている');
  assertHas(row[15], '返信(状態不明): 1番 お茶', 'P に追記されていない');
  assert(isDate(row[14]), 'O が更新されていない');
  assert(logHas(env, 'ignored'), '_log に warn が無い');
  assertEq(logRow(env, 'ignored')[1], 'warn', '種別');
});

test('27. 1 リクエストに複数 events → 全部処理する', () => {
  const env = makeEnv({
    rows: [
      makeRow({ id: 1, receivedAt: new Date(), state: '未返信' }),
      makeRow({ id: 2, receivedAt: new Date(), state: '未返信' })
    ]
  });
  const body = {
    events: [
      { type: 'message', replyToken: 'rt-1', message: { type: 'text', id: 'ev-1', text: '1番 お茶' }, source: { userId: USER } },
      { type: 'message', replyToken: 'rt-2', message: { type: 'text', id: 'ev-2', text: '2番 文具' }, source: { userId: USER } }
    ]
  };
  const out = post(env, body);
  assertEq(bodyText(out), 'ok', '応答本文');
  assertEq(rowAt(env, 2)[4], '返信あり', '1 件目の E');
  assertEq(rowAt(env, 3)[4], '返信あり', '2 件目の E');
  assertEq(rowAt(env, 2)[11], '1 お茶', '1 件目の L');
  assertEq(rowAt(env, 3)[11], '2 文具', '2 件目の L');
  assertEq(acks(env).length, 2, '受領確認が 2 通になっていない');
});

test('28. B が文字列（2026-11-04 09:00:00）でも当月判定できる', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: jstDateString(0, 4), state: '未返信', vendor: 'コンビニＡＢＣ' })]
  });
  post(env, textBody('1番 お茶', { id: 'msg-string-b' }));
  assertEq(rowAt(env, 2)[4], '返信あり', 'B が文字列だと当月判定できていない');
  assert(!logHas(env, 'number_not_found'), 'number_not_found になっている');
});

test('29. 20 行超 / 1000 字超は切り詰めて P に原文を残す', () => {
  // 21 行目以降は捨てる → P に「原文:」が入る
  const lines = ['1番 お茶'];
  for (let i = 0; i < 20; i += 1) {
    lines.push('補足' + i);
  }
  const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
  post(env, textBody(lines.join('\n'), { id: 'msg-long-lines' }));
  assertEq(rowAt(env, 2)[4], '返信あり', 'E');
  assertHas(rowAt(env, 2)[15], '原文: ', '21 行目の原文が P に無い');

  // 説明文 1000 字超 → 1000 字に切り詰め、原文を P に残す
  const longText = '1番 ' + 'あ'.repeat(1200);
  const env2 = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
  post(env2, textBody(longText, { id: 'msg-long-desc' }));
  const l = rowAt(env2, 2)[11];
  assertEq(l.length, 1002, 'L の長さ（"1 " + 1000 字）');
  assertHas(rowAt(env2, 2)[15], '原文: ', '1000 字超の原文が P に無い');
});

test('30. PENDING の JSON 破損 → 壊れた値を消し、番号なしとして案内する（行は作らない）', () => {
  const env = makeEnv({ properties: { PENDING: '{"number":1,' } });

  post(env, textBody('打ち合わせで使うお茶', { id: 'msg-bad-pending' }));
  assertEq(sheetRows(env).length, 1, '行が増えている（番号なし文で起票している）');
  assertEq(env.props.getProperty('PENDING'), null, '壊れた PENDING が残っている');
  assert(logHas(env, 'no_number'), '_log に no_number が無い');
});

test('31. 受領確認が 500 → 本処理は成功のまま・_log に ack_error', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    fetch: (call) =>
      call.url === 'https://api.line.me/v2/bot/message/reply' ? createFetchResponse(500, 'error') : null
  });

  const out = post(env, textBody('1番 お茶', { id: 'msg-ack-500' }));
  assertEq(bodyText(out), 'ok', '応答本文');
  assertEq(rowAt(env, 2)[4], '返信あり', 'ack の失敗で本処理が巻き戻っている');
  assertEq(rowAt(env, 2)[11], '1 お茶', 'L');
  assert(logHas(env, 'ack_error'), '_log に ack_error が無い');
});

test('32. LINE_USER_ID 一致で処理・不一致で ignored（usercheck_skipped は未設定時だけ）', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    properties: { LINE_USER_ID: USER }
  });
  const out = post(env, textBody('1番 お茶', { id: 'msg-uid-ok', userId: USER }));
  assertEq(bodyText(out), 'ok', '一致時の応答');
  assertEq(rowAt(env, 2)[4], '返信あり', '一致時に処理されていない');
  assert(!logHas(env, 'usercheck_skipped'), '一致時に usercheck_skipped を書いている');

  const env2 = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    properties: { LINE_USER_ID: USER }
  });
  const out2 = post(env2, textBody('1番 お茶', { id: 'msg-uid-ng', userId: 'other-user' }));
  assertEq(bodyText(out2), 'ignored', '不一致時の応答');
  assertEq(rowAt(env2, 2)[4], '未返信', '不一致なのにシートを更新している');

  // 未設定なら通し、usercheck_skipped を残す（ignored には混ぜない）
  const env3 = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
  post(env3, textBody('1番 お茶', { id: 'msg-uid-none' }));
  assertEq(rowAt(env3, 2)[4], '返信あり', '未設定時に処理されていない');
  assert(logHas(env3, 'usercheck_skipped'), '_log に usercheck_skipped が無い');
  assert(!logHas(env3, 'ignored'), '未設定時に ignored を書いている');
});

test('33. 手動確認 → 返信あり（人間の上書き）', () => {
  const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '手動確認' })] });
  post(env, textBody('1番 お茶', { id: 'msg-manual' }));
  assertEq(rowAt(env, 2)[4], '返信あり', 'E');
  assertEq(rowAt(env, 2)[11], '1 お茶', 'L');
});

test('34. 対象外 → E 不変・P 追記・O 更新', () => {
  const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '対象外' })] });
  post(env, textBody('1番 お茶', { id: 'msg-excluded' }));
  const row = rowAt(env, 2);
  assertEq(row[4], '対象外', 'E が巻き戻っている');
  assertEq(row[11], '', 'L に書いている');
  assertHas(row[15], '返信(対象外): 1番 お茶', 'P の追記');
  assert(isDate(row[14]), 'O が更新されていない');
});

test('35. events が空 → ok・シート無変化・受領確認なし', () => {
  const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
  const before = JSON.stringify(sheetRows(env));

  const out = post(env, { events: [] });
  assertEq(bodyText(out), 'ok', '応答本文');
  assertEq(JSON.stringify(sheetRows(env)), before, 'シートが変わっている');
  assertEq(acks(env).length, 0, '受領確認を送っている');
});

test('36. 同じ番号が複数回 → 最初を採用し、2 件目は改行で連結', () => {
  const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
  post(env, textBody('1番 お茶\n1番 クッキー', { id: 'msg-same-number' }));
  assertEq(rowAt(env, 2)[11], '1 お茶\nクッキー', 'L（上書きされている）');
  assertEq(lastAck(env), '1 の分、受け取りました。違う番号でしたら、送り直してください', '受領確認は 1 件扱い');
});

test('37. 番号より前の番号なし文は P に「未対応:」で残す', () => {
  const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
  post(env, textBody('メモです\n1番 お茶', { id: 'msg-orphan' }));
  const row = rowAt(env, 2);
  assertEq(row[11], '1 お茶', 'L');
  assertHas(row[15], '未対応: メモです', 'P に番号なし文が残っていない');
  assertEq(sheetRows(env).length, 2, '行が増えている');
});

test('38. 時刻・小数は番号とみなさない（11:30 / 11.30 / 1.5）', () => {
  ['11:30に会議', '11.30', '1.5'].forEach((text, i) => {
    const env = makeEnv({ rows: [makeRow({ id: 11, receivedAt: new Date(), state: '未返信' })] });
    post(env, textBody(text, { id: 'msg-time-' + i }));
    assertEq(sheetRows(env).length, 2, text + ' で行が増えている');
    assertEq(rowAt(env, 2)[4], '未返信', text + ' で A=11 の行を更新している');
    assert(logHas(env, 'no_number'), text + ' が no_number になっていない');
    assert(!logHas(env, 'number_not_found'), text + ' が number_not_found になっている');
  });
});

test('39. カ月・ヶ月 は番号とみなさない', () => {
  ['1 カ月', '1ヶ月'].forEach((text, i) => {
    const env = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
    post(env, textBody(text, { id: 'msg-month-unit-' + i }));
    assertEq(sheetRows(env).length, 2, text + ' で行が増えている');
    assertEq(rowAt(env, 2)[4], '未返信', text + ' で A=1 の行を更新している');
    assert(logHas(env, 'no_number'), text + ' が no_number になっていない');
  });
});

test('40. D3: フィラー＋「11番」を番号として解決／「あの店」は語なので残す', () => {
  const env = makeEnv({ rows: [makeRow({ id: 11, receivedAt: new Date(), state: '未返信' })] });
  post(env, textBody('あの11番 お茶', { id: 'msg-ano-digit' }));
  assertEq(rowAt(env, 2)[11], '11 お茶', 'L');
  assertEq(rowAt(env, 2)[4], '返信あり', 'E');
  assertEq(sheetRows(env).length, 2, '行が増えている');

  // 「あの店」は語なので落とさない → 番号なし（行は作らない）
  const env2 = makeEnv();
  post(env2, textBody('あの店で買った', { id: 'msg-ano-word' }));
  assertEq(sheetRows(env2).length, 1, '行が増えている');
  assert(logHas(env2, 'no_number'), '_log に no_number が無い');
});

test('41. D4: 「11 番 の お茶」→ 説明お茶 / 「11の」は番号なし（行を作らない）', () => {
  const env = makeEnv({ rows: [makeRow({ id: 11, receivedAt: new Date(), state: '未返信' })] });
  post(env, textBody('11 番 の お茶', { id: 'msg-desc-noise' }));
  assertEq(rowAt(env, 2)[11], '11 お茶', 'L');

  const env2 = makeEnv({ rows: [makeRow({ id: 11, receivedAt: new Date(), state: '未返信' })] });
  post(env2, textBody('11の', { id: 'msg-desc-empty' }));
  assertEq(rowAt(env2, 2)[4], '未返信', 'A=11 の行を更新している');
  assertEq(sheetRows(env2).length, 2, '行が増えている');
  assert(logHas(env2, 'no_number'), '_log に no_number が無い');
  assertEq(env2.props.getProperty('PENDING'), null, 'PENDING を作っている');
});

test('42. _log に書けない → number_not_found / no_number でも「うまく書けませんでした」', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    failOn: (w) => w.sheet === '_log'
  });
  post(env, textBody('7番 テスト', { id: 'msg-log-fail' }));
  assertEq(lastAck(env), 'うまく書けませんでした。あとでもう一度送ってください', 'number_not_found の受領確認');
  assertEq(sheetRows(env).length, 2, '行が増えている');

  const env2 = makeEnv({ failOn: (w) => w.sheet === '_log' });
  post(env2, textBody('テスト', { id: 'msg-log-fail-2' }));
  assertEq(lastAck(env2), 'うまく書けませんでした。あとでもう一度送ってください', 'no_number の受領確認');
  assertEq(sheetRows(env2).length, 1, '番号なし文で行を作っている');
});

test('43. A3: 「11/3に買った」は番号にしない / B6: 壊れた RECENT_MSG_IDS は消して作り直す', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 11, receivedAt: new Date(), state: '未返信' })],
    properties: { RECENT_MSG_IDS: 'これは JSON ではない' }
  });

  post(env, textBody('11/3に買った', { id: 'msg-slash' }));
  assertEq(sheetRows(env).length, 2, '行が増えている');
  assertEq(rowAt(env, 2)[4], '未返信', 'A=11 の行を更新している（11/3 を番号 11 と読んだ）');
  assert(logHas(env, 'no_number'), 'no_number になっていない');

  const raw = env.props.getProperty('RECENT_MSG_IDS');
  assert(raw !== null, 'RECENT_MSG_IDS が空のまま');
  const ids = JSON.parse(raw);
  assert(Array.isArray(ids) && ids.length === 1 && ids[0] === 'msg-slash', 'RECENT_MSG_IDS が作り直されていない');
});

test('44. B7: 完了行の P には再構成文ではなく原文を残す', () => {
  const env = makeEnv({ rows: [makeRow({ id: 11, receivedAt: new Date(), state: '完了' })] });
  post(env, textBody('えーと11番の、お茶', { id: 'msg-raw-p' }));
  const p = rowAt(env, 2)[15];
  assertHas(p, 'えーと11番の、お茶', 'P に原文が無い');
  assert(p.indexOf('返信(完了): 11 お茶') === -1, 'P に再構成した文が入っている');
});

test('45. B1: B 列に読めない値があっても、他の行は処理できる', () => {
  const badDate = new Date();
  badDate.getTime = () => {
    throw new Error('壊れた日付');
  };
  const env = makeEnv({
    rows: [
      makeRow({ id: 9, receivedAt: badDate, state: '未返信' }),
      makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })
    ]
  });

  post(env, textBody('1番 お茶', { id: 'msg-bad-b' }));
  assertEq(rowAt(env, 3)[4], '返信あり', 'B が壊れた行のせいで全体が失敗している（write_error）');
  assertEq(rowAt(env, 3)[11], '1 お茶', 'L');
  assertEq(rowAt(env, 2)[4], '未返信', 'B が読めない行が更新されている');
  assert(!logHas(env, 'write_error'), '_log に write_error が残っている');
});

test('46. B3: 画像の取得失敗は warn（error ではない）・シート無変化', () => {
  const env = makeEnv({
    properties: { IMAGE_FOLDER_ID: 'folder-x' },
    fetch: (call) =>
      call.url.indexOf('https://api-data.line.me') === 0 ? createFetchResponse(500, 'error') : null
  });

  post(env, mediaBody('image', { id: 'img-500' }));
  const log = logRow(env, 'image_skipped');
  assert(log, '_log に image_skipped が無い');
  assertEq(log[1], 'warn', '種別（design 9.7 は warn）');
  assertEq(sheetRows(env).length, 1, '行が増えている');
  assertEq(lastAck(env), '写真は保存できませんでした。番号と使い道を文字で送ってください', '受領確認');
});

test('47. T49: No.11 / #11 / 番号11 の前置き形（行頭と行中）', () => {
  ['No.11 お茶', '#11 お茶', '番号11 お茶'].forEach((text, i) => {
    const env = makeEnv({ rows: [makeRow({ id: 11, receivedAt: new Date(), state: '未返信' })] });
    post(env, textBody(text, { id: 'msg-prefix-' + i }));
    assertEq(rowAt(env, 2)[11], '11 お茶', text + ' の L');
    assertEq(rowAt(env, 2)[4], '返信あり', text + ' の E');
    assertEq(sheetRows(env).length, 2, text + ' で行が増えている');
  });

  // 行中（お茶 #11）: 数字より前の文字は捨てる（design 9.2）ので説明は空 → 番号だけ扱い
  const env = makeEnv({ rows: [makeRow({ id: 11, receivedAt: new Date(), state: '未返信' })] });
  post(env, textBody('お茶 #11', { id: 'msg-prefix-mid' }));
  const row = rowAt(env, 2);
  assertEq(row[4], '未返信', '行中の #11 が番号として解決されていない（E が動いている）');
  assertHas(row[15], '番号のみの返信（使い道待ち）', 'P（説明なしの扱いになっていない）');
  assert(env.props.getProperty('PENDING'), 'PENDING が保存されていない');
});

test('48. T50: _log シートが無い → 例外にせず 200 相当・ack は書き込み失敗', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    withoutLog: true
  });
  const out = post(env, textBody('7番 テスト', { id: 'msg-nolog-1' }));
  assertEq(bodyText(out), 'ok', '応答本文（例外で落ちていない）');
  assertEq(lastAck(env), 'うまく書けませんでした。あとでもう一度送ってください', 'number_not_found の受領確認');
  assertEq(sheetRows(env).length, 2, '行が増えている');

  const env2 = makeEnv({ withoutLog: true });
  const out2 = post(env2, textBody('テスト', { id: 'msg-nolog-2' }));
  assertEq(bodyText(out2), 'ok', '応答本文');
  assertEq(lastAck(env2), 'うまく書けませんでした。あとでもう一度送ってください', 'no_number の受領確認');
  assertEq(sheetRows(env2).length, 1, '番号なし文で行を作っている');
});

test('49. T51: 完了行への「番号のみ」→ E 不変・P に 返信(完了): 11・PENDING を作らない', () => {
  const env = makeEnv({ rows: [makeRow({ id: 11, receivedAt: new Date(), state: '完了' })] });

  post(env, textBody('11', { id: 'msg-done-only' }));
  const row = rowAt(env, 2);
  assertEq(row[4], '完了', 'E が巻き戻っている');
  assertEq(row[11], '', 'L に書いている');
  assertHas(row[15], '返信(完了): 11', 'P の追記');
  assertEq(env.props.getProperty('PENDING'), null, '完了行なのに PENDING を作っている');
  assert(isDate(row[14]), 'O は更新する（design 6章）');
});

test('50. T52: A 列が数値セルでも文字列セルでも一致する', () => {
  const envNum = makeEnv({ rows: [makeRow({ id: 11, receivedAt: new Date(), state: '未返信' })] });
  post(envNum, textBody('11番 お茶', { id: 'msg-a-num' }));
  assertEq(rowAt(envNum, 2)[4], '返信あり', '数値セル A=11 が一致していない');
  assertEq(rowAt(envNum, 2)[11], '11 お茶', '数値セルの L');

  const envStr = makeEnv({ rows: [makeRow({ id: '11', receivedAt: new Date(), state: '未返信' })] });
  post(envStr, textBody('11番 お茶', { id: 'msg-a-str' }));
  assertEq(rowAt(envStr, 2)[4], '返信あり', '文字列セル A="11" が一致していない');
});

test('51. LockService が使えない（getScriptLock が例外）→ ロック無しで処理・lock_unavailable', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信', vendor: 'コンビニＡＢＣ' })],
    lockMode: 'throw-get' // 匿名アクセスの Web アプリで起きた状態
  });

  const out = post(env, textBody('1番 打ち合わせで使うお茶', { id: 'msg-nolock-1' }));
  assertEq(bodyText(out), 'ok', '応答本文');
  const row = rowAt(env, 2);
  assertEq(row[4], '返信あり', 'ロックが使えないだけで処理を止めている（実機の不具合）');
  assertEq(row[11], '1 打ち合わせで使うお茶', 'L');
  assert(isDate(row[14]), 'O');

  const log = logRow(env, 'lock_unavailable');
  assert(log, '_log に lock_unavailable が無い');
  assertEq(log[1], 'warn', '種別は warn');
  assertHas(log[5], 'getScriptLock', 'F に例外の内容が無い');
  assertHas(lastAck(env), '受け取りました', '受領確認が通常文面でない');
  assert(lastAck(env).indexOf('混み合っています') === -1, '混み合っています を返している');

  // ロックが無くても二重処理は RECENT_MSG_IDS で弾ける
  const ackCount = acks(env).length;
  post(env, textBody('1番 打ち合わせで使うお茶', { id: 'msg-nolock-1' }));
  assert(logHas(env, 'dup_message_id'), 'ロック無しで同じ message.id を弾けていない');
  assertEq(acks(env).length, ackCount, '重複時に受領確認を送っている');
});

test('52. waitLock が例外 → ロック無しで処理・lock_unavailable', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    lockMode: 'throw-wait'
  });

  post(env, textBody('1番 お茶', { id: 'msg-nolock-2' }));
  assertEq(rowAt(env, 2)[4], '返信あり', 'E');
  const log = logRow(env, 'lock_unavailable');
  assert(log, '_log に lock_unavailable が無い');
  assertHas(log[5], 'waitLock', 'F に例外の内容が無い');
  assertHas(lastAck(env), '受け取りました', '受領確認');
});

test('53. ロックが取れたら releaseLock する／取れないときは呼ばない', () => {
  const ok = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
  post(ok, textBody('1番 お茶', { id: 'msg-rel-ok' }));
  assertEq(ok.lock._isHeld(), false, 'releaseLock が呼ばれていない（ロックを持ったまま）');
  assertEq(ok.lock._releaseCount(), 1, 'releaseLock の回数');

  const ng = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    lockMode: 'throw-get'
  });
  post(ng, textBody('1番 お茶', { id: 'msg-rel-ng' }));
  assertEq(ng.lock._releaseCount(), 0, '取れていないのに releaseLock を呼んでいる');
});

test('54. 裸の数字（1 お茶・1お茶・1打ち合わせ…）は番号と認めない（番が必要）', () => {
  // 2026-11-04 の方針変更: 番号は「N番」または数字だけ。推測はしない。
  ['1 お茶', '1お茶', '1打ち合わせで使うお湯', '１お茶'].forEach((text, i) => {
    const e = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
    post(e, textBody(text, { id: 'msg-bare-' + i }));
    assertEq(sheetRows(e).length, 2, text + ' で行が増えている');
    assertEq(rowAt(e, 2)[4], '未返信', text + ' で A=1 の行を更新している');
    assertEq(rowAt(e, 2)[11], '', text + ' で L に書いている');
    assert(logHas(e, 'no_number'), text + ' が no_number になっていない');
    assertEq(
      lastAck(e),
      '番号が見つかりません。「1番 お茶」のように、番号に番を付けて送ってください',
      text + ' の受領確認'
    );
  });

  // 番を付ければ通る（同じ説明文）
  ['1番 お茶', '1番お茶', 'No.1 お茶', '#1 お茶', '番号1 お茶'].forEach((text, i) => {
    const e = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
    post(e, textBody(text, { id: 'msg-has-ban-' + i }));
    assertEq(rowAt(e, 2)[11], '1 お茶', text + ' の L');
    assertEq(rowAt(e, 2)[4], '返信あり', text + ' の E');
    assertEq(sheetRows(e).length, 2, text + ' で行が増えている');
  });

  // 数字だけ（説明なし）は番号だけの返信として受ける
  ['1', '１', '1番'].forEach((text, i) => {
    const e = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
    post(e, textBody(text, { id: 'msg-only-' + i }));
    assertEq(rowAt(e, 2)[4], '未返信', text + ' で E を進めている');
    assertHas(rowAt(e, 2)[15], '番号のみの返信（使い道待ち）', text + ' が PENDING になっていない');
    assert(e.props.getProperty('PENDING'), text + ' で PENDING が保存されていない');
  });
});

test('55. 単位・日付・金額・4 桁は番号と認めない', () => {
  ['2名で打ち合わせ', '1杯だけ', '1点だけ', '1ヶ所', 'No.1234', '3人で行った', '11月3日'].forEach(
    (text, i) => {
      const e = makeEnv({
        rows: [
          makeRow({ id: 2, receivedAt: new Date(), state: '未返信' }),
          makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })
        ]
      });
      post(e, textBody(text, { id: 'msg-unit-' + i }));
      assertEq(sheetRows(e).length, 3, text + ' で行が増えている');
      assertEq(rowAt(e, 2)[4], '未返信', text + ' で A=2 の行を上書きしている');
      assertEq(rowAt(e, 3)[4], '未返信', text + ' で A=1 の行を上書きしている');
      assert(logHas(e, 'no_number'), text + ' が no_number になっていない');
    }
  );
});

test('56. 上書き時に旧 L を P に退避する（旧 L が空なら退避しない）', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '返信あり', reply: '1 前の使い道', memo: '既存メモ' })]
  });
  post(env, textBody('1番 新しい使い道', { id: 'msg-backup' }));
  const row = rowAt(env, 2);
  assertEq(row[11], '1 新しい使い道', 'L が上書きされていない');
  assertHas(row[15], '前回: 1 前の使い道', 'P に旧 L の退避が無い');
  assertHas(row[15], '既存メモ', 'P の既存分が消えている');
  assert(isDate(row[14]), 'O');

  const env2 = makeEnv({ rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })] });
  post(env2, textBody('1番 新しい使い道', { id: 'msg-backup-2' }));
  const p2 = rowAt(env2, 2)[15];
  assert(p2.indexOf('前回:') === -1, '旧 L が空なのに退避している');
});

test('57. LINE_USER_ID のカンマ区切り許可リスト（自分・家族・利用者の3人）', () => {
  const ME = 'Ume000000000000000000000000000001';
  const BRO = 'Ubro00000000000000000000000000002';
  const DAD = 'Udad00000000000000000000000000003';
  const list = ME + ',' + BRO + ',' + DAD;

  // 3 人とも通る
  [ME, BRO, DAD].forEach((uid, i) => {
    const env = makeEnv({
      rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
      properties: { LINE_USER_ID: list }
    });
    const out = post(env, textBody('1番 お茶', { id: 'msg-list-' + i, userId: uid }));
    assertEq(bodyText(out), 'ok', uid + ' の応答');
    assertEq(rowAt(env, 2)[4], '返信あり', uid + ' が通っていない');
    assert(!logHas(env, 'ignored'), uid + ' で ignored を書いている');
  });

  // リストに無い人は ignored・シート無変化・F に送信者の userId
  const envNg = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    properties: { LINE_USER_ID: list }
  });
  const outNg = post(envNg, textBody('1番 お茶', { id: 'msg-list-ng', userId: 'Ustranger0000000000000000000009' }));
  assertEq(bodyText(outNg), 'ignored', 'リスト外の応答');
  assertEq(rowAt(envNg, 2)[4], '未返信', 'リスト外なのにシートを更新している');
  const log = logRow(envNg, 'ignored');
  assert(log, '_log に ignored が無い');
  assertEq(log[3], 'Ustranger0000000000000000000009', 'D に送信者の userId が無い');
  assertHas(log[5], 'Ustranger0000000000000000000009', 'F に送信者の userId が無い');

  // 空白入りのリスト（`U1, U2`）でも通る
  const envSpace = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    properties: { LINE_USER_ID: 'U1, U2 ,  U3' }
  });
  post(envSpace, textBody('1番 お茶', { id: 'msg-list-space', userId: 'U2' }));
  assertEq(rowAt(envSpace, 2)[4], '返信あり', '空白入りのリストで通らない');

  // 1 件だけなら従来どおり（一致で通り、違えば ignored）
  const envOne = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    properties: { LINE_USER_ID: ME }
  });
  post(envOne, textBody('1番 お茶', { id: 'msg-list-one-ok', userId: ME }));
  assertEq(rowAt(envOne, 2)[4], '返信あり', '1 件のリストで通らない');

  const envOneNg = makeEnv({
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })],
    properties: { LINE_USER_ID: ME }
  });
  const outOneNg = post(envOneNg, textBody('1番 お茶', { id: 'msg-list-one-ng', userId: BRO }));
  assertEq(bodyText(outOneNg), 'ignored', '1 件のリストで他人が通っている');
});

test('58. CSV の受け口: 06_CSV に作成／同名は差し替え／フォルダが無ければ作る', () => {
  // フォルダがある場合
  const env = makeEnv({ folders: ['06_CSV'] });
  const csv = '日付,入金,支出\r\n2026/11/02,0,429\r\n';

  assertEq(bodyText(post(env, { type: 'csv', name: 'yayoi_202611_クレジットカード.csv', content: csv })), 'ok', '応答');
  const folder = env.drive._folder('06_CSV');
  assert(folder, '06_CSV フォルダが無い');
  assertEq(folder.files.length, 1, 'ファイルが 1 つ作られていない');
  assertEq(folder.files[0].name, 'yayoi_202611_クレジットカード.csv', 'ファイル名');
  assertEq(folder.files[0].content, csv, '中身');
  const log = logRow(env, 'csv_written');
  assert(log, '_log に csv_written が無い');
  assertEq(log[1], 'info', '種別');
  assertHas(log[5], 'name=yayoi_202611_クレジットカード.csv', 'F に name');
  assertHas(log[5], 'bytes=' + Buffer.byteLength(csv, 'utf8'), 'F に bytes');

  // 同名は差し替え（新規に作らない。旧はゴミ箱へ）
  assertEq(bodyText(post(env, { type: 'csv', name: 'yayoi_202611_クレジットカード.csv', content: 'a,b\r\n' })), 'ok', '2 回目');
  assertEq(folder.files.length, 1, '同名で新規ファイルが増えている');
  assertEq(folder.files[0].content, 'a,b\r\n', '差し替えられていない');

  // フォルダが無ければマイドライブ直下に作る
  const env2 = makeEnv();
  assertEq(env2.drive._folders().length, 0, '最初からフォルダがある');
  assertEq(bodyText(post(env2, { type: 'csv', name: 'x.csv', content: 'a' })), 'ok', '応答');
  assertEq(JSON.stringify(env2.drive._folders()), JSON.stringify(['06_CSV']), '06_CSV が作られていない');
  assertEq(env2.drive._folder('06_CSV').files.length, 1, 'ファイルが作られていない');
});

test('59. CSV の受け口: name に / や .. を含む／1MB 超は拒否して csv_write_failed', () => {
  ['../secret.csv', 'sub/dir.csv', 'a/../b.csv'].forEach((name, i) => {
    const env = makeEnv({ folders: ['06_CSV'] });
    assertEq(bodyText(post(env, { type: 'csv', name: name, content: 'a' })), 'error', name + ' の応答');
    assert(logHas(env, 'csv_write_failed'), name + ' で csv_write_failed が無い');
    assert(!logHas(env, 'csv_written'), name + ' で csv_written を書いている');
    assertEq(env.drive._folder('06_CSV').files.length, 0, name + ' でファイルが作られている');
  });

  // 1MB 超
  const env = makeEnv({ folders: ['06_CSV'] });
  const big = 'a'.repeat(1024 * 1024 + 1);
  assertEq(bodyText(post(env, { type: 'csv', name: 'big.csv', content: big })), 'error', '1MB 超の応答');
  assert(logHas(env, 'csv_write_failed'), '1MB 超で csv_write_failed が無い');
  assertEq(env.drive._folder('06_CSV').files.length, 0, '1MB 超でファイルが作られている');

  // ちょうど 1MB は通る（境界）
  const env2 = makeEnv({ folders: ['06_CSV'] });
  const edge = 'a'.repeat(1024 * 1024);
  assertEq(bodyText(post(env2, { type: 'csv', name: 'edge.csv', content: edge })), 'ok', '1MB ちょうどの応答');
  assertEq(env2.drive._folder('06_CSV').files.length, 1, '1MB ちょうどで作られていない');
});

test('60. CSV の受け口: トークン不一致は ignored／events があれば従来どおり LINE 処理', () => {
  const env = makeEnv({ folders: ['06_CSV'] });
  assertEq(bodyText(post(env, { type: 'csv', name: 'x.csv', content: 'a' }, { t: 'wrong' })), 'ignored', 'トークン不一致');
  assertEq(env.drive._folder('06_CSV').files.length, 0, 'トークン不一致なのに書き込んでいる');

  // events があれば CSV ではなく LINE として処理する
  const env2 = makeEnv({
    folders: ['06_CSV'],
    rows: [makeRow({ id: 1, receivedAt: new Date(), state: '未返信' })]
  });
  const body = {
    type: 'csv',
    name: 'x.csv',
    content: 'a',
    events: [
      { type: 'message', replyToken: 'rt', message: { type: 'text', id: 'ev-csv', text: '1番 お茶' }, source: { userId: USER } }
    ]
  };
  assertEq(bodyText(post(env2, body)), 'ok', '応答');
  assertEq(rowAt(env2, 2)[4], '返信あり', 'events が LINE として処理されていない');
  assertEq(env2.drive._folder('06_CSV').files.length, 0, 'events があるのに CSV を書いている');
});

test('61. CSV_FOLDER_ID あり: そのフォルダに書く／未設定は従来どおり 06_CSV', () => {
  const ID = 'csv-folder-id-1234567890';
  const env = makeEnv({
    folders: [{ name: '利用者用CSV', id: ID }],
    properties: { CSV_FOLDER_ID: ID }
  });
  const csv = 'a,b\r\n';
  assertEq(bodyText(post(env, { type: 'csv', name: 'y.csv', content: csv })), 'ok', '応答');

  // 指定フォルダに書かれ、06_CSV は作られない
  assertEq(env.drive._folder('利用者用CSV').files.length, 1, '指定フォルダに書かれていない');
  assertEq(env.drive._folder('利用者用CSV').files[0].content, csv, '中身');
  assertEq(JSON.stringify(env.drive._folders()), JSON.stringify(['利用者用CSV']), '06_CSV を勝手に作っている');

  const log = logRow(env, 'csv_written');
  assert(log, '_log に csv_written が無い');
  assertHas(log[5], 'folder=' + ID.slice(0, 12), 'F に folder（先頭 12 桁）が無い');

  // 未設定なら従来どおり名前で探す
  const env2 = makeEnv({ folders: ['06_CSV'] });
  assertEq(bodyText(post(env2, { type: 'csv', name: 'y.csv', content: 'a' })), 'ok', '未設定時の応答');
  assertEq(env2.drive._folder('06_CSV').files.length, 1, '未設定時に 06_CSV へ書かれていない');
  assertHas(logRow(env2, 'csv_written')[5], 'folder=folder-06_CS', 'F の folder（06_CSV の先頭 12 桁）');
});

test('62. CSV_FOLDER_ID が取れない: 書かずに csv_write_failed（bad_csv_folder_id）・フォルダも作らない', () => {
  const env = makeEnv({
    properties: { CSV_FOLDER_ID: 'deleted-or-no-permission' },
    failFolderIds: ['deleted-or-no-permission']
  });

  assertEq(bodyText(post(env, { type: 'csv', name: 'y.csv', content: 'a' })), 'error', '応答');
  const log = logRow(env, 'csv_write_failed');
  assert(log, '_log に csv_write_failed が無い');
  assertEq(log[1], 'error', '種別');
  assertHas(log[5], 'bad_csv_folder_id', 'F に bad_csv_folder_id が無い');
  assert(!logHas(env, 'csv_written'), 'csv_written を書いている');
  assertEq(JSON.stringify(env.drive._folders()), JSON.stringify([]), 'フォルダを勝手に作っている');
});

// ==== 63〜: 「先月」「前月」の返信（前月の行を引く。design 9.2） ====

/**
 * 前月と当月に同じ番号（7）の行がある環境。並びは 前月（2 行目）→ 当月（3 行目）。
 * 行順ではなく月で選ぶことを見るため、前月を先に置く。
 */
function makePrevMonthEnv(options) {
  const o = options || {};
  return makeEnv({
    now: o.now,
    rows: [
      makeRow({ id: 7, receivedAt: dateInMonth(-1), state: '未返信', vendor: '先月店', amount: 300 }),
      makeRow({ id: 7, receivedAt: dateInMonth(0), state: '未返信', vendor: '当月店', amount: 500 })
    ]
  });
}

test('63. 「先月7番 お茶」→ 前月の 7 番だけ更新（当月の 7 番は不変）', () => {
  const env = makePrevMonthEnv();

  const out = post(env, textBody('先月7番 お茶', { id: 'msg-prev-1' }));
  assertEq(bodyText(out), 'ok', '応答本文');
  assertEq(sheetRows(env).length, 3, '行が増えている');

  const prevRow = rowAt(env, 2);
  const thisRow = rowAt(env, 3);
  assertEq(prevRow[4], '返信あり', '前月の行の E');
  assertEq(prevRow[11], '7 お茶', '前月の行の L');
  assert(isDate(prevRow[12]), '前月の行の M');
  assertEq(thisRow[4], '未返信', '当月の行の E が変わっている');
  assertEq(thisRow[11], '', '当月の行の L が変わっている');
  assertEq(thisRow[12], '', '当月の行の M が変わっている');
  assertEq(
    lastAck(env),
    '7 先月店 300円 の分、受け取りました。違う番号でしたら、送り直してください',
    '受領確認（前月の行の店名・金額）'
  );
  assert(!logHas(env, 'number_not_found'), 'number_not_found になっている');
  assertNoFtoKPoke(env.sheets.receipts);
});

test('64. 「前月の7番 お茶」「先月7番 お茶」「前月7番 お茶」「先月 7番 お茶」→ 前月の 7 番だけ更新（当月は不変）', () => {
  ['前月の7番 お茶', '先月7番 お茶', '前月7番 お茶', '先月 7番 お茶'].forEach((text, i) => {
    const env = makePrevMonthEnv();
    post(env, textBody(text, { id: 'msg-prev-2-' + i }));
    assertEq(rowAt(env, 2)[4], '返信あり', text + ' の前月の行の E');
    assertEq(rowAt(env, 2)[11], '7 お茶', text + ' の前月の行の L');
    assertEq(rowAt(env, 3)[4], '未返信', text + ' の当月の行の E が変わっている');
    assertEq(rowAt(env, 3)[11], '', text + ' の当月の行の L が変わっている');
    assertEq(sheetRows(env).length, 3, text + ' で行が増えている');
  });

  // 桁区切り（数字の直後が空白でない）は接頭辞付きでも番号と認めない（1,980円 を番号にしない）
  const env2 = makePrevMonthEnv();
  post(env2, textBody('先月 1,980円のボールペン', { id: 'msg-prev-comma' }));
  assertEq(rowAt(env2, 2)[4], '未返信', '1,980円 で前月の行を更新している');
  assertEq(rowAt(env2, 3)[4], '未返信', '1,980円 で当月の行を更新している');
  assert(logHas(env2, 'no_number'), '1,980円 が no_number になっていない');
});

test('65. 「先月の7」→ 前月の 7 番を保留（PENDING.month=前月）→ 説明がその行に書かれる', () => {
  const env = makePrevMonthEnv();
  const prev = prevMonthKeyOf(currentMonthKey());

  post(env, textBody('先月の7', { id: 'msg-prev-only-1' }));
  assertEq(rowAt(env, 2)[4], '未返信', '前月の行の E（番号だけでは進めない）');
  assertEq(rowAt(env, 3)[4], '未返信', '当月の行の E');
  assertHas(rowAt(env, 2)[15], '番号のみの返信（使い道待ち）', '前月の行の P');
  assertEq(rowAt(env, 3)[15], '', '当月の行の P が変わっている');

  const pending = JSON.parse(env.props.getProperty('PENDING'));
  assert(pending, 'PENDING が保存されていない');
  assertEq(pending.number, 7, 'PENDING.number');
  assertEq(pending.month, prev, 'PENDING.month（前月でない）');
  assertHas(lastAck(env), '使い道を話してください', '保留の受領確認');

  post(env, textBody('お茶', { id: 'msg-prev-only-2' }));
  assertEq(rowAt(env, 2)[11], '7 お茶', '前月の行の L（説明が前月に書かれていない）');
  assertEq(rowAt(env, 2)[4], '返信あり', '前月の行の E');
  assertEq(rowAt(env, 3)[11], '', '当月の行の L が変わっている');
  assertEq(rowAt(env, 3)[4], '未返信', '当月の行の E が変わっている');
  assertEq(env.props.getProperty('PENDING'), null, 'PENDING が消えていない');
});

test('66. 「先月 7」「先月　7」「前月 7」「前月の 7」（区切りの空白）→ 前月の 7 番を保留', () => {
  const prev = prevMonthKeyOf(currentMonthKey());
  ['先月 7', '先月　7', '前月 7', '前月の 7'].forEach((text, i) => {
    const env = makePrevMonthEnv();
    post(env, textBody(text, { id: 'msg-prev-space-' + i }));
    assertEq(rowAt(env, 2)[4], '未返信', text + ' で前月の行の E が動いている');
    assertHas(rowAt(env, 2)[15], '番号のみの返信（使い道待ち）', text + ' の前月の行の P');
    assertEq(rowAt(env, 3)[15], '', text + ' の当月の行の P が変わっている');
    const pending = JSON.parse(env.props.getProperty('PENDING'));
    assert(pending, text + ' で PENDING が保存されていない');
    assertEq(pending.number, 7, text + ' の PENDING.number');
    assertEq(pending.month, prev, text + ' の PENDING.month');
  });
});

test('67. 前月に 7 番が無い → 行が増えず「先月の7番は…」・_log に number=7 と month=前月', () => {
  const env = makeEnv({
    rows: [makeRow({ id: 7, receivedAt: dateInMonth(0), state: '未返信', vendor: '当月店' })]
  });
  const prev = prevMonthKeyOf(currentMonthKey());

  post(env, textBody('先月7番 お茶', { id: 'msg-prev-miss' }));
  assertEq(sheetRows(env).length, 2, '行が増えている');
  assertEq(rowAt(env, 2)[4], '未返信', '当月の行を更新している（前月だけを探すはず）');
  assertEq(rowAt(env, 2)[11], '', '当月の行の L が変わっている');

  const log = logRow(env, 'number_not_found');
  assert(log, '_log に number_not_found が無い');
  assertEq(log[1], 'warn', '種別は warn');
  assertHas(log[5], '原文: 先月7番 お茶', 'F に原文が無い');
  assertHas(log[5], '番号: 7', 'F に解釈した番号が無い（既存の形を壊している）');
  // Modal の前置き（notify_prefix_number）は number=(\d+) を探す。番号: だけだと前置きが出ない
  assertHas(log[5], 'number=7', 'F に number=7 が無い（Modal の前置きが読めない）');
  assertHas(log[5], 'month=' + prev, 'F に対象月が無い');
  assert(
    log[5].indexOf('number=7') < log[5].indexOf('month=' + prev),
    'F の month= が末尾でない'
  );
  assertEq(
    lastAck(env),
    '先月の7番は見つかりませんでした。通知の番号を見て、もう一度送ってください',
    '受領確認（先月を見たことが分かる文）'
  );
});

test('68. 「先月」だけ（番号なし）→ 専用の案内。直前の保留（PENDING）は破棄する', () => {
  const env = makePrevMonthEnv();
  const before = JSON.stringify(sheetRows(env));

  post(env, textBody('先月', { id: 'msg-prev-nonum' }));
  assertEq(JSON.stringify(sheetRows(env)), before, 'シートが変わっている');
  assert(logHas(env, 'no_number'), '_log に no_number が無い');
  assert(!logHas(env, 'number_not_found'), 'number_not_found になっている');
  assertEq(
    lastAck(env),
    '先月の何番ですか。「先月7番 お茶」のように送ってください',
    '受領確認（専用文）'
  );

  // 直前 30 分に保留（当月の番号だけの返信）があっても、その説明にはせず**破棄する**
  const env2 = makePrevMonthEnv();
  env2.props.setProperty(
    'PENDING',
    JSON.stringify({ number: 7, month: currentMonthKey(), at: Date.now() })
  );
  const before2 = JSON.stringify(sheetRows(env2));
  post(env2, textBody('先月', { id: 'msg-prev-nonum-2' }));
  assertEq(JSON.stringify(sheetRows(env2)), before2, '保留の番号の行に書いている');
  assertEq(env2.props.getProperty('PENDING'), null, '保留が残っている（破棄していない）');
  assert(logHas(env2, 'no_number'), '_log に no_number が無い');

  // 直後に説明だけ送っても、古い保留の行（当月）には書かれない
  post(env2, textBody('お茶', { id: 'msg-prev-nonum-3' }));
  assertEq(JSON.stringify(sheetRows(env2)), before2, '古い保留の行に説明が書かれている');
  assert(logHas(env2, 'no_number'), '説明だけの返信が no_number になっていない');
});

test('69. 年またぎ: now=2026-01-01 なら「先月7番」は 202512 を探す（_meta B1 は見ない）', () => {
  const env = makeEnv({
    now: '2026-01-01T02:00:00+09:00',
    rows: [
      makeRow({ id: 7, receivedAt: new Date('2025-12-15T00:00:00+09:00'), state: '未返信', vendor: '12月店', amount: 1200 }),
      makeRow({ id: 7, receivedAt: new Date('2026-01-15T00:00:00+09:00'), state: '未返信', vendor: '1月店', amount: 800 })
    ]
  });

  post(env, textBody('先月7番 お茶', { id: 'msg-prev-year' }));
  assertEq(rowAt(env, 2)[4], '返信あり', '2025-12 の行が更新されていない');
  assertEq(rowAt(env, 2)[11], '7 お茶', '2025-12 の行の L');
  assertEq(rowAt(env, 3)[4], '未返信', '2026-01 の行が更新されている');
  assertEq(
    lastAck(env),
    '7 12月店 1200円 の分、受け取りました。違う番号でしたら、送り直してください',
    '受領確認'
  );

  // 前月に無ければ month=202512 が _log に残る
  const env2 = makeEnv({
    now: '2026-01-01T02:00:00+09:00',
    rows: [makeRow({ id: 7, receivedAt: new Date('2026-01-15T00:00:00+09:00'), state: '未返信' })]
  });
  post(env2, textBody('先月7番 お茶', { id: 'msg-prev-year-miss' }));
  assertHas(logRow(env2, 'number_not_found')[5], 'month=202512', '年またぎの対象月');
});

test('70. 回帰: 「11番 お茶」は当月優先のまま／裸の「11」も当月を保留', () => {
  const env = makeEnv({
    rows: [
      makeRow({ id: 11, receivedAt: dateInMonth(-1), state: '未返信', vendor: '前月店' }),
      makeRow({ id: 11, receivedAt: dateInMonth(0), state: '未返信', vendor: '当月店' })
    ]
  });
  post(env, textBody('11番 お茶', { id: 'msg-reg-1' }));
  assertEq(rowAt(env, 2)[4], '未返信', '前月の行が更新されている（当月優先になっていない）');
  assertEq(rowAt(env, 3)[4], '返信あり', '当月の行が更新されていない');
  assertEq(rowAt(env, 3)[11], '11 お茶', '当月の行の L');

  // 裸の数字（説明なし）は当月を保留（既存の裸数字ルール）
  const env2 = makeEnv({
    rows: [
      makeRow({ id: 11, receivedAt: dateInMonth(-1), state: '未返信' }),
      makeRow({ id: 11, receivedAt: dateInMonth(0), state: '未返信' })
    ]
  });
  post(env2, textBody('11', { id: 'msg-reg-2' }));
  const pending = JSON.parse(env2.props.getProperty('PENDING'));
  assert(pending, 'PENDING が保存されていない');
  assertEq(pending.month, currentMonthKey(), 'PENDING.month が当月でない');
  assertEq(rowAt(env2, 2)[15], '', '前月の行の P が変わっている');
  assertHas(rowAt(env2, 3)[15], '番号のみの返信（使い道待ち）', '当月の行の P に保留の追記が無い');

  // 「11 お茶」（裸の数字＋説明）は今までどおり番号と認めない（design 9.2・既存テスト 54）
  const env3 = makeEnv({ rows: [makeRow({ id: 11, receivedAt: new Date(), state: '未返信' })] });
  post(env3, textBody('11 お茶', { id: 'msg-reg-3' }));
  assertEq(rowAt(env3, 2)[4], '未返信', '「11 お茶」で当月の行を更新している');
  assert(logHas(env3, 'no_number'), '「11 お茶」が no_number になっていない');
});

test('71. 「先月」の基準は今日の月。_meta が無い・値が壊れていても同じ（_meta を読まない）', () => {
  const mayRow = () =>
    makeRow({ id: 7, receivedAt: new Date('2026-05-15T00:00:00+09:00'), state: '未返信', vendor: '先月店', amount: 300 });

  // _meta シートが無い
  const env = makeEnv({
    now: '2026-06-15T10:00:00+09:00',
    withoutMeta: true,
    rows: [mayRow()]
  });
  post(env, textBody('先月7番 お茶', { id: 'msg-prev-nometa' }));
  assertEq(rowAt(env, 2)[4], '返信あり', '_meta が無いとき前月の行が更新されていない');
  assertEq(rowAt(env, 2)[11], '7 お茶', '_meta が無いときの L');
  assert(!logHas(env, 'write_error'), '_meta が無いとき write_error が残っている');

  // _meta B1 が壊れている（202613）
  const env2 = makeEnv({ now: '2026-06-15T10:00:00+09:00', rows: [mayRow()] });
  env2.sheets._meta.data[0][1] = '202613';
  post(env2, textBody('先月7番 お茶', { id: 'msg-prev-badmeta' }));
  assertEq(rowAt(env2, 2)[4], '返信あり', '_meta が壊れているとき前月の行が更新されていない');
  assertEq(rowAt(env2, 2)[11], '7 お茶', '_meta が壊れているときの L');
  assert(!logHas(env2, 'write_error'), '_meta が壊れているとき write_error が残っている');
  // 「今日」基準になった証拠: シートはあるのに _meta を 1 回も読まない
  assertEq(env2.sheets._meta.reads.length, 0, '_meta を読んでいる（今日の月基準になっていない）');
});

test('72. 月初 00:00〜05:00: _meta B1 が前月でも「先月7番」は今日の月の前月を探す（2 か月前を探さない）', () => {
  // 2026-11-01 02:00 JST。Modal は 5:00 まで実行しないので _meta B1 は 202610（前月）のまま。
  // 旧実装は B1 基準で 202609（2 か月前）を探し、そこの 7 番を書き換えていた。
  const env = makeEnv({
    now: '2026-11-01T02:00:00+09:00',
    rows: [
      makeRow({ id: 7, receivedAt: new Date('2026-09-15T00:00:00+09:00'), state: '未返信', vendor: '2か月前店', amount: 900 }),
      makeRow({ id: 7, receivedAt: new Date('2026-10-15T00:00:00+09:00'), state: '未返信', vendor: '先月店', amount: 300 })
    ]
  });
  env.sheets._meta.data[0][1] = '202610';

  post(env, textBody('先月7番 お茶', { id: 'msg-month-start' }));
  assertEq(rowAt(env, 2)[4], '未返信', '2 か月前の行が更新されている（_meta B1 を基準にしている）');
  assertEq(rowAt(env, 2)[11], '', '2 か月前の行の L が変わっている');
  assertEq(rowAt(env, 3)[4], '返信あり', '先月の行が更新されていない');
  assertEq(rowAt(env, 3)[11], '7 お茶', '先月の行の L');
  assertEq(
    lastAck(env),
    '7 先月店 300円 の分、受け取りました。違う番号でしたら、送り直してください',
    '受領確認（先月の行）'
  );
  assertEq(env.sheets._meta.reads.length, 0, '_meta を読んでいる（今日の月基準になっていない）');
});

test('73. 接頭辞付きでも裸の数字＋説明は番号にしない（先月 3 人 / 2 回 / 5 日 / 500 円 で誤爆しない）', () => {
  ['先月 3 人で行った', '先月 2 回行った', '先月 5 日に行った', '先月 500 円'].forEach((text, i) => {
    const env = makePrevMonthEnv();
    const before = JSON.stringify(sheetRows(env));
    post(env, textBody(text, { id: 'msg-prev-guard-' + i }));
    assertEq(JSON.stringify(sheetRows(env)), before, text + ' でシートが変わっている');
    assertEq(sheetRows(env).length, 3, text + ' で行が増えている');
    assert(!logHas(env, 'number_not_found'), text + ' が number_not_found になっている');
    assert(logHas(env, 'no_number'), text + ' が no_number になっていない');
    assertEq(
      lastAck(env),
      '番号が見つかりません。「1番 お茶」のように、番号に番を付けて送ってください',
      text + ' の受領確認（番号なしの案内）'
    );
  });
});

test('74. 複数行: 「先月7番 お茶」＋改行＋「2 回行った」→ 前月の 7 番だけ更新（行数は不変）', () => {
  const env = makePrevMonthEnv();
  const before = JSON.stringify(sheetRows(env));

  post(env, textBody('先月7番 お茶\n2 回行った', { id: 'msg-prev-multi' }));
  assertEq(sheetRows(env).length, 3, '行が増えている');
  assertEq(rowAt(env, 2)[4], '返信あり', '前月の行の E');
  assertEq(rowAt(env, 2)[11], '7 お茶\n2 回行った', '前月の行の L（2 行目は説明の続き）');
  assertEq(rowAt(env, 3)[4], '未返信', '当月の行の E が変わっている');
  assertEq(rowAt(env, 3)[11], '', '当月の行の L が変わっている');
  assertEq(rowAt(env, 3)[15], '', '当月の行の P が変わっている');
  assert(!logHas(env, 'number_not_found'), 'number_not_found になっている');
  assert(JSON.stringify(sheetRows(env)) !== before, 'シートが変わっていない');
});

test('75. 当月の保留がある状態で「先月 7 お茶」→ 当月の 7 番は不変・保留は破棄・専用文', () => {
  const env = makePrevMonthEnv();

  // ① 7（当月の 7 番を保留。PENDING.month=当月）
  post(env, textBody('7', { id: 'msg-prev-guard-1' }));
  const pending = JSON.parse(env.props.getProperty('PENDING'));
  assert(pending, 'PENDING が保存されていない');
  assertEq(pending.number, 7, 'PENDING.number');
  assertEq(pending.month, currentMonthKey(), 'PENDING.month（当月でない）');
  const afterFirst = JSON.stringify(sheetRows(env));

  // ② 30 分以内に「先月 7 お茶」（番号なし）。保留は当月なので説明に使わず破棄する
  post(env, textBody('先月 7 お茶', { id: 'msg-prev-guard-2' }));
  assertEq(JSON.stringify(sheetRows(env)), afterFirst, '当月の行が変わっている（当月の保留を説明に使っている）');
  assertEq(rowAt(env, 3)[4], '未返信', '当月の行の E が変わっている');
  assertEq(rowAt(env, 3)[11], '', '当月の行の L が変わっている');
  assertEq(rowAt(env, 2)[4], '未返信', '前月の行の E が変わっている');
  assertEq(rowAt(env, 2)[11], '', '前月の行の L が変わっている');
  assertEq(env.props.getProperty('PENDING'), null, '保留が破棄されていない');
  assertEq(
    lastAck(env),
    '先月の何番ですか。「先月7番 お茶」のように送ってください',
    '受領確認（専用文）'
  );
  assert(logHas(env, 'no_number'), '_log に no_number が無い');
  assert(!logHas(env, 'number_not_found'), 'number_not_found になっている');
});

test('76. 「先月7番」→「先月 3 人で行った」→ 同じ前月の保留を説明に使う（前月の 7 番に書く）', () => {
  const env = makePrevMonthEnv();
  const prev = prevMonthKeyOf(currentMonthKey());

  post(env, textBody('先月7番', { id: 'msg-prev-same-1' }));
  const pending = JSON.parse(env.props.getProperty('PENDING'));
  assert(pending, 'PENDING が保存されていない');
  assertEq(pending.number, 7, 'PENDING.number');
  assertEq(pending.month, prev, 'PENDING.month（前月でない）');
  assertEq(rowAt(env, 2)[4], '未返信', '前月の行の E（番号だけでは進めない）');
  assertEq(rowAt(env, 3)[4], '未返信', '当月の行の E');

  post(env, textBody('先月 3 人で行った', { id: 'msg-prev-same-2' }));
  assertEq(rowAt(env, 2)[11], '7 3 人で行った', '前月の行の L（同じ前月の保留が説明に使われていない）');
  assertEq(rowAt(env, 2)[4], '返信あり', '前月の行の E');
  assertEq(rowAt(env, 3)[4], '未返信', '当月の行の E が変わっている');
  assertEq(rowAt(env, 3)[11], '', '当月の行の L が変わっている');
  assertEq(env.props.getProperty('PENDING'), null, 'PENDING が消えていない');
});

// ==== 77〜: CSV の文字コード（CP932 / MS932）と差し替え（design 16.2） ====

test('77. CSV は Blob 経由で書き、charset 未指定なら MS932（CP932。_log にも charset=）', () => {
  const env = makeEnv({ folders: ['06_CSV'] });
  const csv = '日付,入金,出金,摘要,軽減税率,部門,請求書区分\r\n2026/11/03,0,548,コンビニＡＢＣ　消耗品費,,,\r\n';

  assertEq(bodyText(post(env, { type: 'csv', name: 'y.csv', content: csv })), 'ok', '応答');

  const file = env.drive._folder('06_CSV').files[0];
  assert(file, 'ファイルが無い');
  assert(file.blob, 'createFile(name, content, MimeType.CSV) で書いている（Blob 経由でない）');
  assertEq(file.blob.charset, 'MS932', 'setDataFromString に渡った charset');
  assertEq(file.blob.getName(), 'y.csv', 'Blob の名前');
  assertEq(file.blob.getContentType(), 'text/csv', 'Blob の種類');
  assertEq(file.content, csv, '書いた中身');

  const log = logRow(env, 'csv_written');
  assert(log, '_log に csv_written が無い');
  assertEq(log[1], 'info', '種別');
  assertHas(log[5], 'charset=MS932', 'F に charset');

  // 同じ中身をもう一度 POST しても作り直さない（毎日の実行でファイルを増やさない）
  assertEq(bodyText(post(env, { type: 'csv', name: 'y.csv', content: csv })), 'ok', '2 回目の応答');
  assertEq(env.drive._folder('06_CSV').files.length, 1, '同じ中身なのにファイルが増えている');
});

test('78. charset を渡したらその文字コードを使う（UTF-8）', () => {
  const env = makeEnv({ folders: ['06_CSV'] });
  const csv = 'a,b\r\n';

  const out = post(env, { type: 'csv', name: 'u.csv', content: csv, charset: 'UTF-8' });
  assertEq(bodyText(out), 'ok', '応答');
  const file = env.drive._folder('06_CSV').files[0];
  assert(file && file.blob, 'Blob 経由で書いていない');
  assertEq(file.blob.charset, 'UTF-8', '指定した charset を使っていない');
  assertHas(logRow(env, 'csv_written')[5], 'charset=UTF-8', 'F の charset');
});

test('79. 同名で中身が違うときは作り直し、古いファイルをゴミ箱へ移す（同名は 1 つ）', () => {
  const env = makeEnv({ folders: ['06_CSV'] });
  assertEq(bodyText(post(env, { type: 'csv', name: 'y.csv', content: 'a,b\r\n' })), 'ok', '1 回目');
  const first = env.drive._folder('06_CSV').files[0];

  assertEq(bodyText(post(env, { type: 'csv', name: 'y.csv', content: 'c,d\r\n' })), 'ok', '2 回目');
  const files = env.drive._folder('06_CSV').files;
  assertEq(files.length, 1, '同名のファイルが 2 つある');
  assertEq(files[0].content, 'c,d\r\n', '中身が差し替わっていない');
  assert(first.isTrashed(), '古いファイルがゴミ箱に移っていない');
  assertHas(logRow(env, 'csv_written')[5], 'charset=MS932', 'F の charset');
});

test('80. バイト一致なら作り直さない（getBytes で比較する）', () => {
  const env = makeEnv({ folders: ['06_CSV'] });
  const csv = '日付,入金,出金,摘要,軽減税率,部門,請求書区分\r\n2026/11/03,0,548,コンビニＡＢＣ　消耗品費,,,\r\n';

  assertEq(bodyText(post(env, { type: 'csv', name: 'b.csv', content: csv })), 'ok', '1 回目');
  const first = env.drive._folder('06_CSV').files[0];
  assert(first && first.blob, 'Blob 経由で書いていない');
  assert(first.blob.getBytes().length > 0, 'モックの Blob が getBytes を返していない');

  assertEq(bodyText(post(env, { type: 'csv', name: 'b.csv', content: csv })), 'ok', '2 回目');
  assertEq(env.drive._folder('06_CSV').files.length, 1, 'バイト一致なのに作り直している');
  assert(!first.isTrashed(), 'バイト一致なのに古いファイルをゴミ箱へ移している');
  assertHas(logRows(env, 'csv_written')[1][5], 'changed=0', '2 回目の changed');
});

test('81. 文字列は違うがバイトは同じ（? 置換後）でも作り直さない', () => {
  // CP932 に無い文字（絵文字）は GAS の setDataFromString が ? に置換する。
  // 文字列比較だと「読み戻した ? 入り」と「送った絵文字入り」が永久に不一致になる。
  const env = makeEnv({ folders: ['06_CSV'] });
  const csv = '日付,入金,出金,摘要,軽減税率,部門,請求書区分\r\n2026/11/03,0,548,コンビニ😀,,,\r\n';

  assertEq(bodyText(post(env, { type: 'csv', name: 'e.csv', content: csv })), 'ok', '1 回目');
  const first = env.drive._folder('06_CSV').files[0];
  assert(first.content.indexOf('?') !== -1, 'CP932 で書けない文字が ? になっていない');
  assert(first.content !== csv, 'モックの ? 置換が起きていない（テストの前提が崩れている）');

  assertEq(bodyText(post(env, { type: 'csv', name: 'e.csv', content: csv })), 'ok', '2 回目');
  assertEq(env.drive._folder('06_CSV').files.length, 1, '? 置換のたびに作り直している');
  assert(!first.isTrashed(), '? 置換のたびに古いファイルをゴミ箱へ移している');
});

test('82. 旧ファイルをゴミ箱へ移せなくても csv_written は成功・csv_trash_error を warn で残す', () => {
  const env = makeEnv({ folders: ['06_CSV'], trashFail: true });

  assertEq(bodyText(post(env, { type: 'csv', name: 't.csv', content: 'a,b\r\n' })), 'ok', '1 回目');
  assertEq(bodyText(post(env, { type: 'csv', name: 't.csv', content: 'c,d\r\n' })), 'ok', '2 回目（ゴミ箱へ移せない）');

  const warns = logRows(env, 'csv_trash_error');
  assertEq(warns.length, 1, 'csv_trash_error の行数');
  assertEq(warns[0][1], 'warn', '種別');
  assertHas(warns[0][5], 'name=t.csv', 'F に name');
  assertHas(warns[0][5], 'index=1/1', 'F に位置');

  // 新ファイルは正しく置けているので、全体は成功のまま（csv_written が 2 行）
  const written = logRows(env, 'csv_written');
  assertEq(written.length, 2, 'csv_written の行数');
  assertHas(written[1][5], 'changed=1', '2 回目の F');

  // 旧は残る（ゴミ箱へ移せていない）＝同名が 2 つ。次回の実行でまた差し替えを試みる。
  assertEq(env.drive._folder('06_CSV').files.length, 2, '差し替え失敗の状態');
});

test('83. csv_written の F に changed=1（差し替え）/ changed=0（同じ）を出す', () => {
  const env = makeEnv({ folders: ['06_CSV'] });
  assertEq(bodyText(post(env, { type: 'csv', name: 'c.csv', content: 'a,b\r\n' })), 'ok', '1 回目');
  assertEq(bodyText(post(env, { type: 'csv', name: 'c.csv', content: 'a,b\r\n' })), 'ok', '2 回目');

  const written = logRows(env, 'csv_written');
  assertEq(written.length, 2, 'csv_written の行数');
  assertHas(written[0][5], 'changed=1', '1 回目（新規作成）');
  assertHas(written[1][5], 'changed=0', '2 回目（同じなので書かない）');
});

test('84. getBytes が使えないときだけ文字列比較にフォールバックする（charset は MS932）', () => {
  const env = makeEnv({ folders: ['06_CSV'] });
  const csv = 'a,b\r\n';
  assertEq(bodyText(post(env, { type: 'csv', name: 'f.csv', content: csv })), 'ok', '1 回目');

  const file = env.drive._folder('06_CSV').files[0];
  file.blob.getBytes = undefined; // 古い環境（getBytes が無い）の再現
  assertEq(bodyText(post(env, { type: 'csv', name: 'f.csv', content: csv })), 'ok', '2 回目');
  assertEq(env.drive._folder('06_CSV').files.length, 1, '文字列一致なのに作り直している');
  assert(file.blob.decodeCharsets.indexOf('MS932') !== -1, 'getDataAsString に MS932 が渡っていない');
});

// ==== 85〜: 0 バイトの CSV を作らない（2026-11-11 の実機不具合） ====

test('85. MS932 の変換結果が 0 バイトなら Shift_JIS で書き、0 バイトのファイルを作らない', () => {
  // 実機で「空の Blob に setDataFromString(content, 'MS932')」した結果が 0 バイトになり、
  // 中身が空の CSV が作られた。候補を順に試して、0 バイトなら次へ落ちることを固定する。
  const env = makeEnv({ folders: ['06_CSV'], blobEmptyCharsets: ['MS932'] });
  const csv = '日付,入金,出金,摘要,軽減税率,部門,請求書区分\r\n2026/11/03,0,548,店,,,\r\n';

  assertEq(bodyText(post(env, { type: 'csv', name: 'z.csv', content: csv })), 'ok', '応答');

  const file = env.drive._folder('06_CSV').files[0];
  assert(file && file.blob, 'ファイル／Blob が無い');
  assertEq(file.blob.charset, 'Shift_JIS', 'MS932 が 0 バイトなので Shift_JIS に落ちていない');
  assert(file.blob.getBytes().length > 0, '0 バイトのファイルを作っている');

  const log = logRow(env, 'csv_written');
  assert(log, '_log に csv_written が無い');
  assertHas(log[5], 'charset=Shift_JIS', 'F に実際に書いた charset を残していない');
});

test('86. どの文字コードでも 0 バイトになるなら UTF-8 で書く（0 バイトにしない）', () => {
  const env = makeEnv({ folders: ['06_CSV'], blobEmptyCharsets: ['MS932', 'Shift_JIS'] });
  const csv = 'a,b\r\n1,2\r\n';

  assertEq(bodyText(post(env, { type: 'csv', name: 'w.csv', content: csv })), 'ok', '応答');

  const file = env.drive._folder('06_CSV').files[0];
  assert(file && file.blob, 'ファイル／Blob が無い');
  assertEq(file.blob.charset, 'UTF-8', 'UTF-8 に落ちていない');
  assert(file.blob.getBytes().length > 0, '0 バイトのファイルを作っている');

  const log = logRow(env, 'csv_written');
  assertHas(log[5], 'charset=UTF-8', 'F に UTF-8 で書いたことを残していない');
});

// ==== 結果 ====

const total = pass + fail;
console.log('');
console.log('---- 結果 ----');
console.log('ケース数: ' + total + ' / PASS: ' + pass + ' / FAIL: ' + fail);
if (fail > 0) {
  console.log('失敗:');
  failures.forEach((f) => console.log('  - ' + f));
  process.exitCode = 1;
} else {
  console.log('すべて通りました。');
}
