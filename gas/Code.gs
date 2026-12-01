/**
 * ReceiptFlow — LINE の返信を受けてスプレッドシートを更新する（Google Apps Script / V8）。
 *
 * 仕様の正: docs/design.md（9章 返信の解析 / 10章 GAS の挙動 / 5章 シート / 11章 採番）
 * 前提: スプレッドシートにバインドして使う。シートは `receipts` と `_log`。
 *
 * 設計方針（なぜこう書くか）:
 * - doPost は必ず 200 を返す。LINE に再送させると同じ返信が二重に書かれるため。
 *   GAS の ContentService にはステータスコード指定が無いので、403 は返せない。
 * - シート書き込みは列ごとに分ける。E:P を一括で setValues すると F〜K・N を空で上書きする。
 * - message.id は「処理の前」に保存する。途中で落ちても再送で二重書きしないため。
 * - 受領確認は書き込みが成功した後にだけ送る。書けていないのに「受け取りました」と言わない。
 */

// ==== 定数 ====

var SHEET_RECEIPTS = 'receipts';
var SHEET_LOG = '_log';
var TZ = 'Asia/Tokyo';

// 列番号（1 始まり）。A〜P の 16 列から増やさない。
var COL = {
  A: 1,  // 月内番号
  B: 2,  // 受信日時
  C: 3,  // ファイル名
  D: 4,  // Drive ファイル ID（行の一意キー）
  E: 5,  // 状態
  F: 6,  // 判定
  G: 7,  // AI 所見
  H: 8,  // 金額
  I: 9,  // 取引日
  J: 10, // 取引先
  K: 11, // 勘定科目
  L: 12, // 返信本文
  M: 13, // 返信日時
  N: 14, // 再質問回数
  O: 15, // 更新日時
  P: 16  // メモ
};

var RECENT_MAX = 50;              // RECENT_MSG_IDS に持つ件数
var PENDING_TTL_DEFAULT_MIN = 30; // PENDING の既定 TTL（分）
// 匿名アクセスの Web アプリ（ANYONE_ANONYMOUS）ではロックが取れず、毎回 10 秒待つと
// LINE の Webhook 応答が遅れて再送・停止の原因になる。単一利用者なので 1 秒で十分。
var LOCK_WAIT_MS = 1000;          // waitLock の待ち時間（ミリ秒）
var MAX_REPLY_LINES = 20;         // 1 メッセージで見る行数
var MAX_DESC_LEN = 1000;          // 説明文の上限

// CSV の受け口（Modal から Drive にファイルを作らせるため）。design 10.1
var CSV_FOLDER_NAME = '06_CSV';       // 書き込み先。無ければマイドライブ直下に作る
var CSV_MAX_BYTES = 1024 * 1024;      // 1MB を超える content は拒否する
// 弥生は Windows の CSV を読むので CP932（Shift_JIS の上位互換。㈱ ① 髙 ～ − が通る）。
// Modal が charset を送らなかったときの既定。GAS（Java）の名前は `MS932`。
// Modal 側の Python 名は `cp932` で、`core.csv_charset_for_gas()` が `MS932` に直して送る。
var CSV_CHARSET = 'MS932';

var STATE_UNREPLIED = '未返信';
var STATE_REPLIED = '返信あり';
var STATE_MANUAL = '手動確認';
var STATE_DONE = '完了';
var STATE_EXCLUDED = '対象外';

// 番号として認めるのは「N番」形式と「数字だけ」の 2 つだけ（design 9.2）。
// 単位・桁区切り・時刻・スラッシュで番号かどうかを推測する以前の判定は廃止した。
// なぜか: 推測すると `3人` `2名` `11月3日` が実在行を上書きする。番を必須にすれば曖昧さが消える。
// 数字の直後に来てよい助詞（説明文の先頭から落とすのに使う）
var REPLY_PARTICLES = 'のはがをにでと';

// 返信の先頭に付ける「先月」「前月」の接頭辞（design 9.2）。
// 表記ゆれは 先月 / 前月 / 先月の / 前月の。NFKC（9.1）で全角スペースは半角になるので、
// 区切りの空白は半角だけ見ればよい。
var PREV_MONTH_PREFIX = /^(先月|前月) *(の)? */;

var MSG = {
  // ロックは保険なので「混み合っています」は返さない（取れなくても処理を続ける。design 10.2）
  WRITE_FAIL: 'うまく書けませんでした。あとでもう一度送ってください',
  NO_NUMBER: '番号が見つかりません。「1番 お茶」のように、番号に番を付けて送ってください',
  // 「先月」だけ（番号なし）の専用文面。汎用の NO_NUMBER だと「今月の番号」と誤解されるため。
  PREV_MONTH_NO_NUMBER: '先月の何番ですか。「先月7番 お茶」のように送ってください',
  IMAGE_OK: '写真を受け取りました',
  IMAGE_FAIL: '写真は保存できませんでした。番号と使い道を文字で送ってください',
  STICKER: 'スタンプは読めません。番号を送ってください',
  AUDIO: '音声は読めません。番号と使い道を文字で送ってください',
  VIDEO: '動画は読めません。番号と使い道を文字で送ってください',
  FILE: 'ファイルは読めません。番号と使い道を文字で送ってください',
  OTHER_MEDIA: 'その返信は読めません。番号と使い道を文字で送ってください',
  WRONG_NUMBER: '違う番号でしたら、送り直してください',
  PURPOSE: '使い道を話してください'
};

var LINE_REPLY_URL = 'https://api.line.me/v2/bot/message/reply';
var LINE_CONTENT_URL = 'https://api-data.line.me/v2/bot/message/';

// ==== Web アプリの入口 ====

/**
 * 疎通確認用。0-3 の「ブラウザで URL を開くと ok が返る」の受け口。
 * GAS は ContentService でステータスコードを指定できないので、
 * 不一致でも HTTP は 200 のまま本文だけ forbidden にする（403 は返せない）。
 */
function doGet(e) {
  if (isTokenOk_(e)) {
    return textOut_('ok');
  }
  log_('warn', '', '', 'ignored', 'doGet: トークン不一致');
  return textOut_('forbidden');
}

/**
 * LINE の Webhook と、CSV 書き込みの受け口。何があっても 200 を返す（再送させない）。
 */
function doPost(e) {
  try {
    var payload = readPayload_(e);
    if (!payload.ok) {
      log_('warn', '', '', 'parse_error', payload.error);
      return textOut_('ignored');
    }
    var body = payload.body;
    if (!isTokenOk_(e)) {
      log_('warn', firstEventMessageId_(body), firstEventUserId_(body), 'ignored', 'doPost: トークン不一致');
      return textOut_('ignored');
    }
    // CSV の受け口（LINE のイベントではない）。events があるときは従来どおり LINE として処理する。
    if (body.type === 'csv' && !(body.events && body.events.length)) {
      return textOut_(handleCsv_(body));
    }
    var events = body.events;
    if (!events || !events.length) {
      return textOut_('ok');
    }
    var now = new Date();
    var handled = 0;
    for (var i = 0; i < events.length; i++) {
      try {
        if (handleEvent_(events[i], now) !== 'ignored') {
          handled += 1;
        }
      } catch (err) {
        // 1 イベントの失敗で他のイベントを巻き込まない（LINE に再送させない）
        log_('error', messageIdOf_(events[i]), userIdOf_(events[i]), 'ignored', 'handleEvent: ' + errText_(err));
      }
    }
    // 全部はじいた（userId 不一致など）なら本文も ignored にする。setup.md 0-5 ④ の期待に合わせる。
    return textOut_(handled > 0 ? 'ok' : 'ignored');
  } catch (err) {
    // ここに来ても 200 を返す。本文だけ error にする。
    try {
      log_('error', '', '', 'ignored', 'doPost: ' + errText_(err));
    } catch (err2) {
      console.error('doPost のログ書き込みにも失敗: ' + errText_(err2));
    }
    return textOut_('error');
  }
}

/**
 * 1 イベントを処理する。ロック → 二重処理チェック → id 保存 → 本処理 → 解放。
 *
 * ロックは「競合の確率を下げる保険」。取れなくても止めない。
 * 匿名アクセス（ANYONE_ANONYMOUS）のウェブアプリでは LockService が使えないことがある（実機で確認）。
 * 二重処理の主防御は RECENT_MSG_IDS の message.id チェック。
 *
 * @return {string} 'processed' / 'ignored' / 'duplicate'
 */
function handleEvent_(event, now) {
  if (!event || event.type !== 'message') {
    return 'ignored'; // follow / unfollow / postback などは対象外
  }
  var message = event.message || {};
  var messageId = messageIdOf_(event);
  var userId = userIdOf_(event);
  var replyToken = event.replyToken || '';

  // 送信者チェック（10章）。LINE_USER_ID はカンマ区切りの許可リスト（自分・家族・利用者）。
  // 未設定の間はスキップして warn を残す（フェーズ0を通すため）
  var allowedIds = getAllowedUserIds_();
  if (allowedIds.length) {
    if (allowedIds.indexOf(userId) === -1) {
      // F にも送信者の userId を残す（あとで家族・利用者の ID を拾えるように）
      log_('warn', messageId, userId, 'ignored', '許可リストに無い userId: ' + userId);
      return 'ignored';
    }
  } else {
    // 未設定は「処理したうえではじいていない」ので ignored とは別のコードにする
    log_('warn', messageId, userId, 'usercheck_skipped', 'LINE_USER_ID 未設定のため送信者チェックをスキップ');
  }

  var lock = null;
  var locked = false;
  var lockUnavailable = false;
  var lockNote = '';
  try {
    lock = LockService.getScriptLock();
  } catch (err) {
    // 匿名アクセスのウェブアプリではここで例外になる環境がある
    lock = null;
    lockUnavailable = true;
    lockNote = 'getScriptLock の例外: ' + errText_(err);
  }
  if (lock) {
    try {
      // waitLock は例外ではなく boolean を返す（GAS の仕様）。環境によっては例外も投げる
      locked = lock.waitLock(LOCK_WAIT_MS);
      if (!locked) {
        // 実機では待たずに false が返る可能性があるので、待った量を断定しない
        lockNote = 'waitLock が false（最大 ' + LOCK_WAIT_MS + 'ms 待機）';
      }
    } catch (err) {
      locked = false;
      lockUnavailable = true;
      lockNote = 'waitLock の例外: ' + errText_(err);
    }
  }
  if (!locked) {
    // 取れなくても処理は続ける（止めると本番で 1 通も書けなくなる）。取れなかったことは必ず残す。
    log_('warn', messageId, userId, lockUnavailable ? 'lock_unavailable' : 'lock_timeout', lockNote);
  }

  try {
    var ids = loadRecentIds_();
    if (messageId && ids.indexOf(messageId) !== -1) {
      log_('info', messageId, userId, 'dup_message_id', '処理済みのためスキップ');
      return 'duplicate';
    }
    if (messageId) {
      // 本処理の前に保存する。途中で落ちても再送で二重書きしないため。
      ids.push(messageId);
      saveRecentIds_(ids);
    }
    dispatchByType_(event, message, messageId, userId, now);
    return 'processed';
  } finally {
    // 取得できたときだけ解放する（取れていないのに release を呼ばない）
    if (locked && lock) {
      try {
        lock.releaseLock();
      } catch (err) {
        console.error('releaseLock に失敗: ' + errText_(err));
      }
    }
  }
}

/** type ごとの分岐。シートに書くのは text と image だけ。 */
function dispatchByType_(event, message, messageId, userId, now) {
  var type = message.type;
  if (type === 'text') {
    handleText_(event, message, messageId, userId, now);
    return;
  }
  if (type === 'image') {
    handleImage_(event, message, messageId, userId, now);
    return;
  }
  if (type === 'sticker' || type === 'audio' || type === 'video' || type === 'file') {
    handleNonText_(event, message, messageId, userId);
    return;
  }
  log_('info', messageId, userId, 'ignored', '未対応の type: ' + type);
}

// ==== テキストの返信 ====

/**
 * 番号付きの返信を処理する。
 * 受領確認は書き込みが成功した後にだけ 1 通送る。
 */
function handleText_(event, message, messageId, userId, now) {
  var replyToken = event.replyToken || '';
  var raw = message.text == null ? '' : String(message.text);
  var nowStr = formatNow_(now);
  var sheet;
  var rows;
  try {
    sheet = getReceiptsSheet_();
    rows = readReceiptRows_(sheet);
  } catch (err) {
    log_('error', messageId, userId, 'write_error', 'シートを読めない: ' + errText_(err));
    sendAck_(replyToken, MSG.WRITE_FAIL, messageId, userId);
    return;
  }

  var parsed = parseReply_(raw);
  if (parsed.normalized === '') {
    // 空白だけの本文。行を作らない（ゴミ行を増やさない）
    log_('warn', messageId, userId, 'ignored', '本文が空');
    return;
  }
  if (!parsed.numbers.length) {
    handleNoNumberReply_(sheet, rows, replyToken, messageId, userId, now, nowStr, raw, parsed);
    return;
  }

  // 番号付きの返信が来たら、保留中の「番号だけ」は捨てる（design 9.3）
  clearPending_();

  // 「先月」「前月」が付いた返信は、その月（前月）だけを探す。
  // 当月に同じ番号があっても触らない（利用者が「先月の 7 番」のつもりで送るため。design 9.2）。
  var targetMonth = '';
  var months;
  if (parsed.prevMonth) {
    targetMonth = prevMonthKeyForReply_(now);
    months = [targetMonth];
  } else {
    // 従来どおり 当月 → 前月（design 9.4）。ここは変えない。
    var thisMonth = monthKeyOf_(now);
    months = [thisMonth, prevMonthKey_(thisMonth)];
  }
  var done = [];       // 書き込みに成功した行
  var missing = [];    // 見つからなかった番号
  var failed = false;
  var pendingSaved = false;

  for (var i = 0; i < parsed.numbers.length; i++) {
    var entry = parsed.numbers[i];
    var hit = findRow_(rows, entry.number, months);
    if (!hit) {
      missing.push(entry.number);
      continue;
    }
    try {
      if (entry.desc) {
        writeReply_(sheet, hit, entry.number + ' ' + entry.desc, raw, now, nowStr, messageId, userId, false);
      } else {
        var result = writeNumberOnly_(sheet, hit, now, nowStr, messageId, userId);
        if (result.pending) {
          // 行の存在確認が済んでから保存する（存在しない番号を保留しない）
          savePending_(entry.number, hit.b, now.getTime());
          pendingSaved = true;
        }
      }
      done.push(hit);
    } catch (err) {
      failed = true;
      log_('error', messageId, userId, 'write_error', '書き込み失敗: ' + errText_(err));
    }
  }

  // 番号より前に出た「番号なし文」は捨てない（番号付きのメッセージでも原文を残す）
  if (done.length) {
    try {
      if (parsed.orphanText) {
        appendMemoPOnly_(sheet, done[0], '未対応: ' + parsed.orphanText);
      }
      if (parsed.truncated) {
        appendMemoPOnly_(sheet, done[0], '原文: ' + raw);
      }
    } catch (err) {
      failed = true;
      log_('error', messageId, userId, 'write_error', 'P への追記に失敗: ' + errText_(err));
    }
  }

  var logFailed = false;
  for (var m = 0; m < missing.length; m++) {
    // F に原文・userId・番号を残す（design 11.4）。ここが失敗すると原文の記録が消えるので、
    // 受領確認も「書き込み失敗」に切り替える（design 9.6）。
    if (!log_('warn', messageId, userId, 'number_not_found',
      notFoundDetail_(raw, userId, missing[m], targetMonth))) {
      logFailed = true;
    }
  }

  var ack;
  if (failed || logFailed) {
    ack = MSG.WRITE_FAIL;
  } else if (done.length) {
    ack = buildFoundAck_(done, pendingSaved);
  } else {
    ack = buildNotFoundAck_(missing[0], parsed.prevMonth);
  }
  sendAck_(replyToken, ack, messageId, userId);
}

/**
 * 番号として解釈できる行が 1 つも無い返信。
 * PENDING があればその番号の「説明」として扱い、無ければ**行を作らず**エラーで案内する（design 9.5）。
 * ただし「先月」付きで保留の月が前月でないときは、保留を破棄して専用文を返す（design 9.2）。
 * 行を増やすと本人が「何の行か」分からなくなるため、原文は `_log` の F にだけ残す。
 */
function handleNoNumberReply_(sheet, rows, replyToken, messageId, userId, now, nowStr, raw, parsed) {
  // 「先月」だけ（番号なし）は保留の説明にしない。しかも**古い保留は破棄する**。
  // 残すと、直後に来た説明が「当月の保留行」に書かれ、避けたかった別の月の行が変わる（design 9.2）。
  var pending;
  var prevMonthMismatch = false;
  if (parsed.prevMonthOnly) {
    clearPending_();
    pending = null;
  } else {
    pending = loadPending_();
  }
  // 「先月 7 お茶」は番号なし（9.2）なのでここへ来る。接頭辞があっても保留の月が
  // **前月でない**なら、その保留は説明に使わない。使うと当月の保留行に「先月」の
  // 説明が書かれ、利用者の意図と違う月の行が変わる（design 9.2）。
  // 同じ前月の保留（`先月7番` → `先月 3 人で行った`）は今までどおり説明に使う。
  if (pending && parsed.prevMonth && pending.month !== prevMonthKeyForReply_(now)) {
    clearPending_();
    pending = null;
    prevMonthMismatch = true;
  }
  if (pending && isPendingExpired_(pending, now)) {
    clearPending_();
    pending = null;
  }

  if (pending) {
    var hit = findRowByMonth_(rows, pending.number, pending.month);
    if (hit) {
      var desc = parsed.orphanText;
      try {
        // L は「番号 説明」に再構成する（design 9.3）
        writeReply_(sheet, hit, pending.number + ' ' + desc, raw, now, nowStr, messageId, userId, false);
        clearPending_();
        sendAck_(replyToken, buildFoundAck_([hit], false), messageId, userId);
        return;
      } catch (err) {
        log_('error', messageId, userId, 'write_error', '保留番号への書き込み失敗: ' + errText_(err));
        sendAck_(replyToken, MSG.WRITE_FAIL, messageId, userId);
        return;
      }
    }
    // 行が消えている（人間が消した等）。保留は捨てて、番号なしの案内に落とす。
    clearPending_();
  }

  // 行は作らない。原文は _log の F に残す（本人が送り直せるように受領確認で案内する）。
  if (!log_('warn', messageId, userId, 'no_number', '原文: ' + flat_(raw) + ' / userId: ' + userId)) {
    sendAck_(replyToken, MSG.WRITE_FAIL, messageId, userId);
    return;
  }
  sendAck_(
    replyToken,
    (parsed.prevMonthOnly || prevMonthMismatch) ? MSG.PREV_MONTH_NO_NUMBER : MSG.NO_NUMBER,
    messageId,
    userId
  );
}

// ==== シートへの書き込み ====

/**
 * 返信本文を既存行に書く。書き込み順は L:M → O:P → E。
 * E を先に書くと、途中で失敗したときに「返信あり・L 空」が残る。
 * 既存の L が空でないときは、上書き前に旧 L を P に `[日時] 前回: <旧L>` として退避する（design 9.6）。
 *
 * @param {string} replyText 行に書く文（番号＋使い道に再構成したもの）
 * @param {string} rawText 受信した原文（終端行の P は再構成せず原文を残す。design 6章）
 * @param {boolean} numberOnly 番号だけの返信（M・O を書かない）
 * @return {{state: string, pending: boolean}}
 */
function writeReply_(sheet, rowObj, replyText, rawText, now, nowStr, messageId, userId, numberOnly) {
  // 書き込み直前に E を読み直す。Modal が先に終端にした行を巻き戻さないため。
  var state = readState_(sheet, rowObj);
  var original = rawText == null || rawText === '' ? replyText : String(rawText);
  if (state === STATE_DONE || state === STATE_EXCLUDED) {
    appendMemo_(sheet, rowObj, now, nowStr, '返信(' + state + '): ' + original);
    return { state: 'terminal', pending: false };
  }
  if (state !== STATE_UNREPLIED && state !== STATE_REPLIED && state !== STATE_MANUAL) {
    // 空・想定外は E を変えず P にだけ残す（design 6章）
    appendMemo_(sheet, rowObj, now, nowStr, '返信(状態不明): ' + original);
    log_('warn', messageId, userId, 'ignored', 'E が想定外(' + state + ')のため P に追記');
    return { state: 'unknown', pending: false };
  }
  if (numberOnly) {
    // M も O も更新しない（O を書くと 12 時間の通知抑制で再通知が遅れる）
    appendMemoPOnly_(sheet, rowObj, '[' + nowStr + '] 番号のみの返信（使い道待ち）');
    return { state: 'pending', pending: true };
  }
  // 誤って別の行を上書きしたときに元の文が消えないよう、旧 L を先に P へ退避する。
  // 先に書くのは、L を書いた後に P が失敗すると旧 L がどこにも残らないため。
  // 退避に失敗しても本処理は止めない（_log に warn）。
  var oldReply = readOldReply_(sheet, rowObj, messageId, userId);
  if (oldReply && oldReply !== replyText) {
    try {
      appendMemoPOnly_(sheet, rowObj, '[' + nowStr + '] 前回: ' + oldReply);
    } catch (err) {
      log_('warn', messageId, userId, 'write_error', '旧 L の退避に失敗: ' + errText_(err));
    }
  }
  sheet.getRange(rowObj.row, COL.L, 1, 2).setValues([[replyText, now]]);
  var memo = getMemo_(sheet, rowObj);
  sheet.getRange(rowObj.row, COL.O, 1, 2).setValues([[now, memo]]);
  sheet.getRange(rowObj.row, COL.E).setValue(STATE_REPLIED);
  return { state: 'updated', pending: false };
}

/**
 * 上書き前の L を読む。読めなくても上書きは続ける（退避は保険なので止めない）。
 */
function readOldReply_(sheet, rowObj, messageId, userId) {
  try {
    return cellText_(sheet.getRange(rowObj.row, COL.L).getValue());
  } catch (err) {
    log_('warn', messageId, userId, 'write_error', '旧 L を読めない: ' + errText_(err));
    return '';
  }
}

/** 番号だけの返信。E は変えず P にだけ追記する。 */
function writeNumberOnly_(sheet, rowObj, now, nowStr, messageId, userId) {
  var number = String(rowObj.a || '');
  return writeReply_(sheet, rowObj, number, number, now, nowStr, messageId, userId, true);
}

/** P を読み直してから 1 行追記し、O も同時に更新する（read-modify-write）。 */
function appendMemo_(sheet, rowObj, now, nowStr, text) {
  var memo = joinMemo_(getMemo_(sheet, rowObj), '[' + nowStr + '] ' + text);
  sheet.getRange(rowObj.row, COL.O, 1, 2).setValues([[now, memo]]);
}

/** P にだけ 1 行追記する（O を動かさない）。 */
function appendMemoPOnly_(sheet, rowObj, text) {
  var memo = joinMemo_(getMemo_(sheet, rowObj), text);
  sheet.getRange(rowObj.row, COL.P).setValue(memo);
}

function joinMemo_(current, line) {
  var base = current == null ? '' : String(current);
  return base === '' ? line : base + '\n' + line;
}

function getMemo_(sheet, rowObj) {
  return cellText_(sheet.getRange(rowObj.row, COL.P).getValue());
}

function readState_(sheet, rowObj) {
  return cellText_(sheet.getRange(rowObj.row, COL.E).getValue());
}

/** 表全体（2 行目以降）を 1 回だけ読み、番号・月・状態を配列にしておく。 */
function readReceiptRows_(sheet) {
  var last = sheet.getLastRow();
  var rows = [];
  if (last < 2) {
    return rows;
  }
  var values = sheet.getRange(2, 1, last - 1, COL.P).getValues();
  for (var i = 0; i < values.length; i++) {
    var v = values[i];
    rows.push({
      row: i + 2,
      a: cellText_(v[COL.A - 1]),
      b: monthKeyOfCell_(v[COL.B - 1]),
      d: cellText_(v[COL.D - 1]),
      e: cellText_(v[COL.E - 1]),
      h: v[COL.H - 1],
      j: v[COL.J - 1]
    });
  }
  return rows;
}

/** 当月 → 前月の順で探し、最初に見つかった行を返す（design 9.4）。 */
function findRow_(rows, number, months) {
  var key = String(number);
  for (var m = 0; m < months.length; m++) {
    for (var i = 0; i < rows.length; i++) {
      if (rows[i].a === key && rows[i].b === months[m]) {
        return rows[i];
      }
    }
  }
  return null;
}

/** PENDING 用。月を指定して 1 行だけ引く。 */
function findRowByMonth_(rows, number, month) {
  var key = String(number);
  for (var i = 0; i < rows.length; i++) {
    if (rows[i].a === key && rows[i].b === month) {
      return rows[i];
    }
  }
  return null;
}

function getReceiptsSheet_() {
  var ss = SpreadsheetApp.getActive();
  var sheet = ss ? ss.getSheetByName(SHEET_RECEIPTS) : null;
  if (!sheet) {
    throw new Error('シート ' + SHEET_RECEIPTS + ' が見つかりません');
  }
  return sheet;
}

// ==== 返信の解析（design 9.1〜9.5） ====

/**
 * 返信テキストを正規化し、番号と説明に分解する。
 *
 * @return {{numbers: Array, orphanText: string, truncated: boolean, normalized: string, prevMonth: boolean, prevMonthOnly: boolean}}
 */
function parseReply_(text) {
  var normalized = stripFillers_(normalizeReply_(text));
  // 文頭の「先月」「前月」（表記ゆれ: 先月 / 前月 / 先月の / 前月の）。design 9.2。
  // 「先月」だけで番号が無いときは接頭辞として扱わない（本文をそのまま残し、
  // 専用の「先月の何番ですか」の案内にする。行は作らず、保留（PENDING）も破棄する）。
  // 接頭辞が付いていても、番号に「番」を付ける規則は変えない（`先月 7 お茶` は番号なし）。
  var prevMonth = false;
  var prevMonthOnly = false;
  var prefix = splitPrevMonthPrefix_(normalized);
  if (prefix.hit) {
    if (trimSpaces_(prefix.rest) === '') {
      prevMonthOnly = true; // 「先月」だけ。保留（PENDING）の説明には使わず、保留を破棄する
    } else {
      normalized = trimSpaces_(prefix.rest);
      prevMonth = true;
    }
  }
  var lines = normalized.split('\n');
  var entries = [];      // 出現順の {number, descParts}
  var byNumber = {};
  var orphan = [];
  var current = null;
  var lineCount = 0;
  var truncated = false;

  for (var i = 0; i < lines.length; i++) {
    var line = trimSpaces_(lines[i]);
    if (line === '') {
      continue;
    }
    lineCount++;
    if (lineCount > MAX_REPLY_LINES) {
      truncated = true; // 上限超えは P に原文を残す
      continue;
    }
    var hit = parseNumberLine_(line);
    if (hit) {
      var entry = byNumber[hit.number];
      if (!entry) {
        entry = { number: hit.number, descParts: [] };
        byNumber[hit.number] = entry;
        entries.push(entry);
      }
      // 同じ番号は最初の 1 件を採用し、2 件目以降は改行で連結する（上書きしない）
      if (hit.desc) {
        entry.descParts.push(hit.desc);
      }
      current = entry;
    } else if (current) {
      // 番号で始まらない行は直前の番号の説明の続き（音声入力の折り返し）
      current.descParts.push(line);
    } else {
      orphan.push(line);
    }
  }

  for (var j = 0; j < entries.length; j++) {
    var joined = entries[j].descParts.join('\n');
    if (joined.length > MAX_DESC_LEN) {
      joined = joined.slice(0, MAX_DESC_LEN);
      truncated = true;
    }
    entries[j].desc = joined;
  }

  return {
    numbers: entries,
    orphanText: orphan.join('\n'),
    truncated: truncated,
    normalized: normalized,
    prevMonth: prevMonth,
    prevMonthOnly: prevMonthOnly
  };
}

/**
 * 文頭の「先月」「前月」を切り離す（design 9.2）。
 * 表記ゆれは 先月 / 前月 / 先月の / 前月の（全角・半角スペースは無視）。
 *
 * @return {{hit: boolean, rest: string}}
 */
function splitPrevMonthPrefix_(text) {
  var s = String(text == null ? '' : text);
  var m = PREV_MONTH_PREFIX.exec(s);
  if (!m) {
    return { hit: false, rest: s };
  }
  return { hit: true, rest: s.slice(m[0].length) };
}

/** 正規化: NFKC → 改行統一 → trim → 英字大文字化 → 連続空白を 1 つに（design 9.1）。 */
function normalizeReply_(text) {
  var s = text == null ? '' : String(text);
  s = s.normalize('NFKC');
  s = s.replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  s = s.replace(/\t/g, ' ');
  s = s.replace(/ +/g, ' ');
  s = s.replace(/ *\n */g, '\n');
  s = s.trim();
  s = s.toUpperCase();
  return s;
}

/**
 * 文頭のフィラーと読点を落とす。
 * 「あの」「その」は語の一部でもある（その他・あの店）ので、
 * 直後が区切り（読点・カンマ・空白）か文末のときだけフィラーとして扱う。
 * 行ごとには剥がさない（説明文の途中の「その」を壊さないため）。
 */
function stripFillers_(text) {
  var always = ['えーと', 'えっと', 'あー'];
  var needsSep = ['あの', 'その'];
  var s = text;
  for (var guard = 0; guard < 10; guard++) {
    var before = s;
    s = s.replace(/^[\s,、]+/, '');
    var i;
    for (i = 0; i < always.length; i++) {
      if (s.indexOf(always[i]) === 0) {
        s = s.slice(always[i].length);
        break;
      }
    }
    for (i = 0; i < needsSep.length; i++) {
      if (s.indexOf(needsSep[i]) === 0 && isFillerBoundary_(s.charAt(needsSep[i].length))) {
        s = s.slice(needsSep[i].length);
        break;
      }
    }
    if (s === before) {
      break;
    }
  }
  return s.replace(/^[\s,、]+/, '');
}

/**
 * 「あの」「その」をフィラーとして落としてよい境目か。
 * 数字が続く（あの11）ならフィラー。文字が続く（あの店・その他）なら語の一部。
 */
function isFillerBoundary_(c) {
  return c === '' || c === ' ' || c === ',' || c === '、' || /\d/.test(c);
}

/**
 * 1 行から番号と説明を取り出す。取れなければ null。
 *
 * 番号として認めるのは次の 2 つだけ（2026-11-04 ユーザー決定。推測はしない）:
 *   1. `N番` / `N番号` / `番号N` / `No.N` / `#N`（N は 1〜3 桁）
 *   2. 数字だけの行（`1` `１` `1番`）。説明が無いので「番号だけの返信」として扱う。
 * `1 お茶` `1お茶` のような裸の数字は番号と認めない。
 * なぜか: 推測すると `3人` `2名` `11月3日` が実在行を上書きする。番を必須にすれば曖昧さが消える。
 * 付け忘れは行を作らず、受領確認で「番を付けて」と案内する（design 9.5）。
 */
function parseNumberLine_(line) {
  var hit = findExplicitNumber_(line);
  if (hit) {
    return hit;
  }
  // 数字だけの行（説明なし）
  if (/^\d{1,3}$/.test(line)) {
    var number = parseInt(line, 10);
    if (isValidNumber_(number)) {
      return { number: number, desc: '' };
    }
  }
  return null;
}

/** 行の「11番」「番号11」「No.11」「#11」を拾う。 */
function findExplicitNumber_(line) {
  var suffix = /(\d{1,3})\s*番(?:号)?/.exec(line);
  // (?!\d) は 4 桁以上を弾くため（No.1234 を番号 123・説明 4 と読ませない）
  var prefix = /(?:^|[\s、,])(?:NO\.?|#|番号)\s*(\d{1,3})(?!\d)/.exec(line);
  var useSuffix = suffix && (!prefix || suffix.index <= prefix.index);
  var usePrefix = prefix && (!suffix || prefix.index < suffix.index);
  if (useSuffix) {
    // 4 桁以上の数字の一部（1234番 の 234 など）を拾わない
    var before = suffix.index > 0 ? line.charAt(suffix.index - 1) : '';
    if (!/\d/.test(before)) {
      var n1 = parseInt(suffix[1], 10);
      if (isValidNumber_(n1)) {
        return { number: n1, desc: descFrom_(line, suffix.index + suffix[1].length) };
      }
    }
  }
  if (usePrefix) {
    var n2 = parseInt(prefix[1], 10);
    if (isValidNumber_(n2)) {
      return { number: n2, desc: descFrom_(line, prefix.index + prefix[0].length) };
    }
  }
  return null;
}

/**
 * 数字列の直後から説明文を作る。
 * 「番」「番号」は説明に残さない。数字に直接続く助詞と、
 * 先頭に残った区切り（`の`・読点・記号・空白）は落とす（design 9.2）。
 */
function descFrom_(line, endIdx) {
  var rest = line.slice(endIdx);
  var adjacent = true;
  if (rest.charAt(0) === ' ') {
    rest = rest.slice(1);
    adjacent = false;
  }
  if (rest.indexOf('番号') === 0) {
    rest = rest.slice(2);
    adjacent = true;
  } else if (rest.charAt(0) === '番') {
    rest = rest.slice(1);
    adjacent = true;
  }
  // 「11番目」の「目」は番号の一部ではないので落とす
  if (rest.charAt(0) === '目') {
    rest = rest.slice(1);
  }
  return trimDesc_(rest, adjacent);
}

/**
 * 説明の先頭のノイズ（空白・読点・記号・助詞の「の」）を落とす。
 * 「の」は語頭の「のり」などを壊さないよう、数字に直接続くか、
 * 直後が区切り・文末のときだけ落とす。
 */
function trimDesc_(text, adjacent) {
  var rest = String(text);
  var adj = !!adjacent;
  for (var guard = 0; guard < 20; guard++) {
    var before = rest;
    if (rest.charAt(0) === ' ') {
      rest = rest.replace(/^[ \t]+/, '');
      adj = false;
    }
    rest = rest.replace(/^[、,。.：:]+/, '');
    var c = rest.charAt(0);
    if (c === 'の' && (adj || rest.length === 1 || isEndOrSeparator_(rest.charAt(1)))) {
      rest = rest.slice(1);
      adj = true;
      continue;
    }
    if (adj && rest.length > 1 && REPLY_PARTICLES.indexOf(c) >= 0 && c !== 'の') {
      rest = rest.slice(1);
      adj = true;
      continue;
    }
    if (rest === before) {
      break;
    }
  }
  return trimSpaces_(rest);
}

function isEndOrSeparator_(c) {
  return c === '' || c === ' ' || ',、。.：:'.indexOf(c) >= 0;
}

function isValidNumber_(number) {
  return number >= 1 && number <= 999;
}

// ==== 画像（design 9.7） ====

/**
 * 画像は保存まで。判定の主材料は説明文（design 7章）。
 * 保存できたときだけ「写真を受け取りました」を返す。
 */
function handleImage_(event, message, messageId, userId, now) {
  var replyToken = event.replyToken || '';
  var folderId = getProp_('IMAGE_FOLDER_ID');
  if (!folderId) {
    log_('warn', messageId, userId, 'image_skipped', 'IMAGE_FOLDER_ID 未設定のため保存しない');
    sendAck_(replyToken, MSG.IMAGE_FAIL, messageId, userId);
    return;
  }

  // 保留番号は保存の前に読む。保留が無ければ行の全読みをしない（無駄な読み取りを避ける）
  var pending = loadPending_();
  if (pending && isPendingExpired_(pending, now)) {
    clearPending_();
    pending = null;
  }

  var fileId;
  try {
    fileId = saveLineImage_(messageId, folderId);
  } catch (err) {
    // 画像は補足。取れなくても本処理は止めない（design 9.7）
    log_('warn', messageId, userId, 'image_skipped', '画像の取得・保存に失敗: ' + errText_(err));
    sendAck_(replyToken, MSG.IMAGE_FAIL, messageId, userId);
    return;
  }
  log_('info', messageId, userId, 'image_saved', 'fileId: ' + fileId);

  var sheet = null;
  var attached = false;
  if (pending) {
    try {
      sheet = getReceiptsSheet_();
      var rows = readReceiptRows_(sheet);
      var hit = findRowByMonth_(rows, pending.number, pending.month);
      if (hit) {
        // D は行の一意キー。空のときだけ書く（既存の D を上書きしない）
        if (!hit.d) {
          sheet.getRange(hit.row, COL.D).setValue(fileId);
        }
        appendMemoPOnly_(sheet, hit, '画像: ' + fileId);
        attached = true;
      } else {
        // 行が消えている。保留は捨てて新規行にする
        clearPending_();
        pending = null;
      }
    } catch (err) {
      log_('error', messageId, userId, 'write_error', '画像の追記に失敗: ' + errText_(err));
      sendAck_(replyToken, MSG.WRITE_FAIL, messageId, userId);
      return;
    }
  }

  if (!attached) {
    try {
      if (!sheet) {
        sheet = getReceiptsSheet_();
      }
      sheet.appendRow([
        '', now, 'LINE画像', fileId, STATE_MANUAL, '', '', '', '', '', '',
        '', '', '', now, '画像: ' + fileId
      ]);
    } catch (err) {
      log_('error', messageId, userId, 'write_error', '画像の起票に失敗: ' + errText_(err));
      sendAck_(replyToken, MSG.WRITE_FAIL, messageId, userId);
      return;
    }
  }
  sendAck_(replyToken, MSG.IMAGE_OK, messageId, userId);
}

/** LINE の message content を取得して Drive に保存し、ファイル ID を返す。 */
function saveLineImage_(messageId, folderId) {
  var token = getProp_('LINE_TOKEN');
  if (!token) {
    throw new Error('LINE_TOKEN 未設定');
  }
  var res = UrlFetchApp.fetch(LINE_CONTENT_URL + encodeURIComponent(messageId) + '/content', {
    method: 'get',
    headers: { Authorization: 'Bearer ' + token },
    muteHttpExceptions: true
  });
  var code = res.getResponseCode();
  if (code < 200 || code >= 300) {
    throw new Error('content が ' + code);
  }
  var blob = res.getBlob();
  var folder = DriveApp.getFolderById(folderId);
  var file = folder.createFile(blob.setName('LINE_' + messageId));
  return file.getId();
}

// ==== 画像以外のメディア（design 9.9） ====

/**
 * スタンプ・音声・動画・ファイルはシートに書かない（新規行も作らない）。
 * ただし黙って捨てない。type ごとの受領確認を返し、_log に残す。
 * PENDING は消さない（チップで番号だけ送った直後のスタンプで保留を失わないため）。
 */
function handleNonText_(event, message, messageId, userId) {
  var type = String(message.type || '');
  var text = MSG.OTHER_MEDIA;
  if (type === 'sticker') {
    text = MSG.STICKER;
  } else if (type === 'audio') {
    text = MSG.AUDIO;
  } else if (type === 'video') {
    text = MSG.VIDEO;
  } else if (type === 'file') {
    text = MSG.FILE;
  }
  log_('info', messageId, userId, 'sticker_ignored', 'type=' + type + ' messageId=' + messageId);
  sendAck_(event.replyToken || '', text, messageId, userId);
}

// ==== CSV の受け口（design 10.1） ====

/**
 * CSV を Drive の `06_CSV` に書く。
 *
 * なぜ GAS がやるか: サービスアカウントは容量を持たず、Drive にファイルを新規作成できない
 * （403: Service Accounts do not have storage quota）。移動・リネームはできるので、
 * ファイルの作成だけをユーザーのアカウントで動く GAS に任せる。
 * 認証は `?t=` だけ（LINE のイベントではないので送信者 userId は見ない）。
 *
 * 本文は文字列で受け取り、`charset`（既定 `MS932`＝CP932。design 16.2）でバイト列にして書く。
 * 弥生は Windows の CSV（CP932）を読むので、書く側で変換する。
 *
 * @return {string} 'ok' / 'error'（どちらも HTTP 200 で返す）
 */
function handleCsv_(body) {
  var name = cellText_(body.name);
  var content = body.content == null ? '' : String(body.content);
  var charset = cellText_(body.charset) || CSV_CHARSET;
  var bytes = byteLength_(content);

  if (!name) {
    return csvFail_('name が空');
  }
  // パスをまたぐ名前を拒否する（別フォルダへの書き込み・差し替えを防ぐ）
  if (name.indexOf('/') !== -1 || name.indexOf('..') !== -1) {
    return csvFail_('name が不正: ' + name);
  }
  if (bytes > CSV_MAX_BYTES) {
    return csvFail_('content が大きすぎる: ' + bytes + ' bytes');
  }

  // 2 アカウント運用（シート側とレシート側）では、GAS のマイドライブ直下ではなく
  // 指定のフォルダへ書きたい。CSV_FOLDER_ID があればそれを使い、取れなければ**作らずに失敗**する。
  var folderId = cellText_(getProp_('CSV_FOLDER_ID'));
  var folder;
  try {
    folder = findCsvFolder_(folderId);
  } catch (err) {
    return csvFail_(
      folderId ? 'bad_csv_folder_id: ' + errText_(err) : 'フォルダの取得・作成に失敗: ' + errText_(err)
    );
  }

  var result;
  try {
    result = writeCsv_(folder, name, content, charset);
  } catch (err) {
    return csvFail_('書き込みに失敗: ' + errText_(err));
  }
  log_(
    'info', '', '', 'csv_written',
    'name=' + name + ' bytes=' + result.bytes + ' charset=' + result.charset +
      ' changed=' + result.changed + ' folder=' + folderIdHead_(folder.getId())
  );
  return 'ok';
}

/**
 * CSV を指定の文字コードで書く（同名は 1 つに保つ。design 16.2）。
 *
 * なぜ `createFile(name, content, MimeType.CSV)` を使わないか: 文字列を渡す経路は
 * 中身を UTF-8 で書いてしまい、弥生の取込（CP932）で文字化けする。文字コードを
 * 指定できるのは Blob を作る経路だけ（`Blob.setDataFromString(content, charset)`）。
 *
 * なぜ同名の既存を `setContent` で差し替えないか: DriveApp の `File.setContent` は
 * 文字列だけを受け取り（＝UTF-8 で書く）、Blob を渡せない。そのため**新しく作ってから**
 * 古いほうをゴミ箱へ移す（同名のファイルは 1 つのまま。作るのに失敗したら古いほうは残る）。
 * 中身が既に同じなら書かない（毎日の実行でファイルを作り直さない）。
 *
 * 中身の比較は**バイト**で行う（`sameCsvContent_`）。文字列で比べると、CP932 に無い
 * 文字が `?` に置換されたときに永久に不一致になり、実行のたびにファイルが増える。
 *
 * @return {{changed: number}} changed=1 は差し替えた、0 は中身が同じで書かなかった
 */
function writeCsv_(folder, name, content, charset) {
  var olds = [];
  var files = folder.getFilesByName(name);
  while (files.hasNext()) {
    olds.push(files.next());
  }
  var built = buildCsvBlob_(content, charset, name);
  if (built.bytes <= 0) {
    // 0 バイトのファイルは作らない（作ると弥生に空の CSV を渡すことになる）。
    throw new Error('中身が 0 バイトになる（charset=' + charset + '）');
  }
  if (olds.length === 1 && sameCsvContent_(olds[0], built.blob, content, built.charset)) {
    return { changed: 0, charset: built.charset, bytes: built.bytes };
  }
  folder.createFile(built.blob);
  for (var i = 0; i < olds.length; i++) {
    // 新ファイルは正しく置けているので、旧ファイルをゴミ箱へ移せなくても全体は失敗にしない。
    // 失敗は console.error と _log warn（csv_trash_error）に残す。
    trashOldCsv_(olds[i], name, i, olds.length);
  }
  return { changed: 1, charset: built.charset, bytes: built.bytes };
}

/**
 * CSV の中身を持つ Blob を作る（16.2）。
 *
 * **0 バイトのファイルを作らない**ための保険。実機で、空の Blob に
 * `setDataFromString(content, 'MS932')` した結果が 0 バイトになり、
 * 中身が空の CSV が作られた（2026-11-11）。
 *   1. まず**中身のある** Blob を作ってから文字コードを指定し直す
 *   2. `getBytes()` が 0 なら、次の候補（`Shift_JIS` → `UTF-8`）で試す
 *   3. どれも 0 なら、UTF-8 の Blob（中身あり）を返す
 * どの文字コードで書いたかは戻り値と `_log` に残す（黙って変えない）。
 *
 * @return {{blob: Object, charset: string, bytes: number}}
 */
function buildCsvBlob_(content, charset, name) {
  var candidates = [charset, 'Shift_JIS', 'UTF-8'];
  for (var i = 0; i < candidates.length; i++) {
    var cs = String(candidates[i] || '');
    if (!cs) continue;
    var blob = Utilities.newBlob(content, MimeType.CSV, name);
    try {
      var replaced = blob.setDataFromString(content, cs);
      // 新しい Blob を返す実装にも備える（同じ Blob を返す実装もある）。
      if (replaced && typeof replaced.getBytes === 'function') {
        blob = replaced;
      }
    } catch (err) {
      console.error('CSV の文字コード変換に失敗: charset=' + cs + ' / ' + errText_(err));
      continue;
    }
    var bytes = 0;
    try {
      bytes = blob.getBytes().length;
    } catch (err2) {
      bytes = 0;
    }
    if (bytes > 0) {
      console.log('csv blob: charset=' + cs + ' bytes=' + bytes);
      return { blob: blob, charset: cs, bytes: bytes };
    }
    console.error('CSV の変換結果が 0 バイト: charset=' + cs + '（次の候補を試す）');
  }
  // ここまで来たら文字コード変換は諦め、中身のある UTF-8 の Blob を返す（0 バイトにしない）。
  var utf8 = Utilities.newBlob(content, MimeType.CSV, name);
  var utf8Bytes = 0;
  try {
    utf8Bytes = utf8.getBytes().length;
  } catch (err3) {
    utf8Bytes = 0;
  }
  console.error('CSV を UTF-8 で書く（要求 ' + charset + '）: bytes=' + utf8Bytes);
  return { blob: utf8, charset: 'UTF-8', bytes: utf8Bytes };
}

/**
 * 旧ファイルをゴミ箱へ移す。失敗しても例外を投げない（呼び元は成功として返す）。
 * 内容は書かない（名前と位置だけ残す）。
 */
function trashOldCsv_(file, name, index, total) {
  try {
    file.setTrashed(true);
  } catch (err) {
    var detail = 'name=' + name + ' index=' + (index + 1) + '/' + total +
      ' error=' + errText_(err);
    console.error('CSV の旧ファイルをゴミ箱へ移せない: ' + detail);
    log_('warn', '', '', 'csv_trash_error', detail);
  }
}

/**
 * これから書く Blob と既存ファイルの中身が同じか（16.2）。
 *
 * **バイトで比べる**。文字列（`getDataAsString`）で比べると、CP932 に無い文字が
 * `?` に置換された後は「読み戻した文字列 !== 送った文字列」になり、永久に不一致＝
 * 実行のたびに新規作成＋旧をゴミ箱、という増え方をしてしまう。
 * `getBytes()` が使えない環境だけ文字列比較にフォールバックする（読めなければ false＝書き直す）。
 */
function sameCsvContent_(file, blob, content, charset) {
  try {
    var existing = file.getBlob();
    if (existing && typeof existing.getBytes === 'function' &&
        blob && typeof blob.getBytes === 'function') {
      return sameBytes_(blob.getBytes(), existing.getBytes());
    }
    return existing.getDataAsString(charset) === content;
  } catch (err) {
    return false;
  }
}

/** 2 つのバイト列（GAS の Byte[]）が同じか。 */
function sameBytes_(left, right) {
  if (!left || !right || left.length !== right.length) {
    return false;
  }
  for (var i = 0; i < left.length; i++) {
    if (left[i] !== right[i]) {
      return false;
    }
  }
  return true;
}

/** CSV の失敗。内容そのものは `_log` に書かない（シートに取引データを残さない）。 */
function csvFail_(reason) {
  log_('error', '', '', 'csv_write_failed', reason);
  return 'error';
}

/**
 * CSV の書き込み先を返す。
 * `CSV_FOLDER_ID` があればそのフォルダ（取れなければ例外 → 呼び元が `bad_csv_folder_id` にする）。
 * 無ければ `06_CSV` を名前で探し、無ければマイドライブ直下に作る（最初の 1 つを使う）。
 */
function findCsvFolder_(configuredId) {
  if (configuredId) {
    return DriveApp.getFolderById(configuredId);
  }
  var folders = DriveApp.getFoldersByName(CSV_FOLDER_NAME);
  if (folders.hasNext()) {
    return folders.next();
  }
  return DriveApp.createFolder(CSV_FOLDER_NAME);
}

/** `_log` に残すフォルダ ID の先頭 12 桁（どこに書いたか分かるように）。 */
function folderIdHead_(id) {
  return String(id == null ? '' : id).slice(0, 12);
}

/** UTF-8 のバイト数。量れない環境では文字数で代用する。 */
function byteLength_(text) {
  try {
    return Utilities.newBlob(String(text)).getBytes().length;
  } catch (err) {
    return String(text).length;
  }
}

// ==== 受領確認（design 9.6） ====

/**
 * reply token で短い確認を返す。失敗しても本処理は落とさない（_log に ack_error）。
 */
function sendAck_(replyToken, text, messageId, userId) {
  if (!text) {
    return false;
  }
  if (!replyToken) {
    log_('warn', messageId, userId, 'ack_error', 'replyToken が無い');
    return false;
  }
  var token = getProp_('LINE_TOKEN');
  if (!token) {
    log_('warn', messageId, userId, 'ack_error', 'LINE_TOKEN 未設定のため返信できない');
    return false;
  }
  try {
    var res = UrlFetchApp.fetch(LINE_REPLY_URL, {
      method: 'post',
      contentType: 'application/json',
      headers: { Authorization: 'Bearer ' + token },
      payload: JSON.stringify({ replyToken: replyToken, messages: [{ type: 'text', text: text }] }),
      muteHttpExceptions: true
    });
    var code = res.getResponseCode();
    if (code < 200 || code >= 300) {
      log_('warn', messageId, userId, 'ack_error', 'reply が ' + code);
      return false;
    }
    return true;
  } catch (err) {
    log_('warn', messageId, userId, 'ack_error', errText_(err));
    return false;
  }
}

/** 1〜2 件は名前を並べ、3 件以上は件数だけ。末尾の「違う番号でしたら」は件数に関係なく付ける。 */
function buildFoundAck_(rows, wantPurpose) {
  if (!rows.length) {
    return MSG.NO_NUMBER;
  }
  var base;
  if (rows.length >= 3) {
    base = rows.length + '件 受け取りました';
  } else if (rows.length === 2) {
    base = ackLabel_(rows[0], false) + '、' + ackLabel_(rows[1], false) + ' の分、受け取りました';
  } else {
    base = ackLabel_(rows[0], true) + ' の分、受け取りました';
  }
  if (wantPurpose) {
    return base + '。' + MSG.PURPOSE;
  }
  // 違う行を触ったら本人が気づけるように番号を復唱する（design 9.2・9.6）
  return base + '。' + MSG.WRONG_NUMBER;
}

function ackLabel_(rowObj, withAmount) {
  var parts = [];
  var number = cellText_(rowObj.a);
  if (number) {
    parts.push(number);
  }
  var name = cellText_(rowObj.j);
  if (name) {
    parts.push(name);
  }
  var amount = cellText_(rowObj.h);
  if (withAmount && amount) {
    parts.push(amount + '円');
  }
  return parts.join(' ');
}

/**
 * 該当行が無かったときの受領確認（design 9.4・9.6）。
 * 「先月」「前月」の返信で探したときは、探した月が分かるよう「先月の」を前置する
 * （`先月の7番は見つかりませんでした。…`）。
 */
function buildNotFoundAck_(number, prevMonth) {
  if (prevMonth) {
    return '先月の' + String(number) + '番は見つかりませんでした。通知の番号を見て、もう一度送ってください';
  }
  return String(number) + ' は見つかりませんでした。通知の番号を見て、もう一度送ってください';
}

/**
 * `number_not_found` の詳細（design 9.4・11.4）。既存の形（原文 / userId / 番号）は変えず、
 * **`number=7` を併記する**（Modal の前置き `notify_prefix_number` が `number=(\d+)` を探すため。
 * `番号: 7` だけだと実シートで前置きが永久に出ない）。
 * 「先月」「前月」の返信で探したときだけ、対象月を後ろに足す（例 `... / 番号: 7 / number=7 / month=202610`）。
 * 当月の返信は 2 か月（当月→前月）を探すので、月を 1 つに決められない＝足さない。
 *
 * @param {string} monthKey 対象月（YYYYMM）。'' なら足さない
 */
function notFoundDetail_(raw, userId, number, monthKey) {
  var detail = '原文: ' + flat_(raw) + ' / userId: ' + userId + ' / 番号: ' + number + ' / number=' + number;
  if (monthKey) {
    detail += ' / month=' + monthKey;
  }
  return detail;
}

// ==== スクリプトプロパティ ====

function getProp_(name) {
  var value = PropertiesService.getScriptProperties().getProperty(name);
  return value == null ? '' : String(value);
}

/**
 * `LINE_USER_ID` はカンマ区切りの許可リスト（例 `Uxxx,Uyyy,Uzzz`）。
 * 前後の空白を除き、空要素は無視する。1 件だけなら従来どおり 1 人。
 */
function getAllowedUserIds_() {
  var raw = getProp_('LINE_USER_ID');
  if (!raw) {
    return [];
  }
  var parts = String(raw).split(',');
  var out = [];
  for (var i = 0; i < parts.length; i++) {
    var id = String(parts[i]).replace(/^[\s]+|[\s]+$/g, '');
    if (id) {
      out.push(id);
    }
  }
  return out;
}

function deleteProp_(name) {
  try {
    PropertiesService.getScriptProperties().deleteProperty(name);
    return true;
  } catch (err) {
    console.error(name + ' を消せない: ' + errText_(err));
    return false;
  }
}

function loadRecentIds_() {
  var raw = getProp_('RECENT_MSG_IDS');
  if (!raw) {
    return [];
  }
  try {
    var arr = JSON.parse(raw);
    if (!arr || typeof arr.length !== 'number') {
      deleteProp_('RECENT_MSG_IDS'); // 壊れた値を残すと毎回同じところで落ちる
      return [];
    }
    var out = [];
    for (var i = 0; i < arr.length; i++) {
      out.push(String(arr[i]));
    }
    return out;
  } catch (err) {
    // 壊れていたら捨てる。二重処理より「処理が止まる」方がまし
    deleteProp_('RECENT_MSG_IDS');
    return [];
  }
}

function saveRecentIds_(ids) {
  var arr = ids.length > RECENT_MAX ? ids.slice(ids.length - RECENT_MAX) : ids;
  PropertiesService.getScriptProperties().setProperty('RECENT_MSG_IDS', JSON.stringify(arr));
}

function loadPending_() {
  var raw = getProp_('PENDING');
  if (!raw) {
    return null;
  }
  try {
    var obj = JSON.parse(raw);
    if (!obj || typeof obj !== 'object') {
      deleteProp_('PENDING');
      return null;
    }
    var number = parseInt(obj.number, 10);
    if (!isValidNumber_(number)) {
      deleteProp_('PENDING');
      return null;
    }
    return { number: number, month: String(obj.month || ''), at: Number(obj.at) || 0 };
  } catch (err) {
    // 壊れた JSON を残すと 30 分たっても直らないので、消してからやり直す
    deleteProp_('PENDING');
    return null;
  }
}

function savePending_(number, month, atMs) {
  PropertiesService.getScriptProperties().setProperty(
    'PENDING',
    JSON.stringify({ number: number, month: month, at: atMs })
  );
}

function clearPending_() {
  try {
    PropertiesService.getScriptProperties().deleteProperty('PENDING');
  } catch (err) {
    console.error('PENDING を消せない: ' + errText_(err));
  }
}

function isPendingExpired_(pending, now) {
  var ttl = parseInt(getProp_('PENDING_TTL_MIN'), 10);
  if (!(ttl > 0)) {
    ttl = PENDING_TTL_DEFAULT_MIN;
  }
  return (now.getTime() - pending.at) > ttl * 60 * 1000;
}

// ==== _log（design 5.2 / 11.4） ====

/** 結果は固定コード。_log へ書けなくても本処理は落とさない。 */
function log_(type, messageId, userId, result, detail) {
  var line = [
    formatNow_(new Date()),
    type || 'info',
    messageId || '',
    userId || '',
    result || '',
    detail || ''
  ];
  try {
    var ss = SpreadsheetApp.getActive();
    var sheet = ss ? ss.getSheetByName(SHEET_LOG) : null;
    if (!sheet) {
      // シートに紐づいていない（スタンドアロンのスクリプト）と `getActive()` は null。
      // その場合は `_log` に書けないので、**実行数のログに残す**（無言で消さない）。
      console.log('_log(シート無し) ' + line.join(' | '));
      return false;
    }
    sheet.appendRow(line);
    return true;
  } catch (err) {
    console.error('_log に書けない: ' + errText_(err) + ' / ' + line.join(' | '));
    return false;
  }
}

// ==== 小物 ====

function textOut_(body) {
  return ContentService.createTextOutput(body);
}

function readPayload_(e) {
  var contents = e && e.postData ? e.postData.contents : '';
  if (contents == null || String(contents).trim() === '') {
    return { ok: false, error: '本文が空' };
  }
  var obj;
  try {
    obj = JSON.parse(String(contents));
  } catch (err) {
    return { ok: false, error: 'JSON 不正: ' + errText_(err) };
  }
  if (!obj || typeof obj !== 'object') {
    return { ok: false, error: 'JSON がオブジェクトでない' };
  }
  return { ok: true, body: obj };
}

/** ?t= と WEBHOOK_TOKEN を照合する。トークン未設定なら常に不一致。 */
function isTokenOk_(e) {
  var expected = getProp_('WEBHOOK_TOKEN');
  if (!expected) {
    return false;
  }
  var given = e && e.parameter && e.parameter.t != null ? String(e.parameter.t) : '';
  return given === expected;
}

function firstEventMessageId_(body) {
  var events = body && body.events;
  return events && events.length ? messageIdOf_(events[0]) : '';
}

function firstEventUserId_(body) {
  var events = body && body.events;
  return events && events.length ? userIdOf_(events[0]) : '';
}

function messageIdOf_(event) {
  var message = event && event.message ? event.message : null;
  return message && message.id != null ? String(message.id) : '';
}

function userIdOf_(event) {
  return event && event.source && event.source.userId != null ? String(event.source.userId) : '';
}

function formatNow_(date) {
  return Utilities.formatDate(date, TZ, 'yyyy-MM-dd HH:mm');
}

function monthKeyOf_(date) {
  return Utilities.formatDate(date, TZ, 'yyyyMM');
}

/** B 列は Date でも文字列でもよい。JST の YYYYMM に落とす。読めない値は空（1 行のせいで全体を落とさない）。 */
function monthKeyOfCell_(value) {
  if (value == null || value === '') {
    return '';
  }
  try {
    if (isDateLike_(value)) {
      return monthKeyOf_(value);
    }
    var digits = String(value).replace(/[^0-9]/g, '');
    return digits.length >= 6 ? digits.slice(0, 6) : '';
  } catch (err) {
    return '';
  }
}

function prevMonthKey_(key) {
  var y = parseInt(key.slice(0, 4), 10);
  var m = parseInt(key.slice(4, 6), 10) - 1;
  if (m === 0) {
    m = 12;
    y -= 1;
  }
  return String(y) + (m < 10 ? '0' + m : String(m));
}

/**
 * 「先月」「前月」の返信で探す月（YYYYMM。design 9.2）。
 *
 * **基準は今日（now）の月**。`_meta` は見ない。年またぎ（1 月 → 前年 12 月）は prevMonthKey_ が扱う。
 *
 * なぜ `_meta` B1 を基準にしないか: B1 は Modal が実行頭（5:00 / 17:00）にしか当月へ同期しない。
 * 毎月 1 日 00:00〜05:00 は B1 がまだ前月なので、B1 の 1 か月前＝**2 か月前**を探してしまい、
 * `先月7番` が 2 か月前の行を書き換える。今日の月ならこのずれは起きない。
 *
 * @param {Date} now
 * @return {string} YYYYMM
 */
function prevMonthKeyForReply_(now) {
  return prevMonthKey_(monthKeyOf_(now));
}

/** vm の外で作った Date も拾えるように instanceof を使わない。 */
function isDateLike_(value) {
  return Object.prototype.toString.call(value) === '[object Date]';
}

function cellText_(value) {
  if (value == null) {
    return '';
  }
  return String(value).trim();
}

function trimSpaces_(s) {
  return String(s).replace(/^ +| +$/g, '');
}

function flat_(s) {
  return String(s).replace(/\n/g, ' / ');
}

function errText_(err) {
  if (err == null) {
    return 'unknown';
  }
  return err.message ? String(err.message) : String(err);
}
