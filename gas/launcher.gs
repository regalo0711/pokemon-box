/**
 * POKEMON BOX 起動用GAS（単独プロジェクト。正式シートの既存GAS・メモ反映とは別）
 *
 * 5分ごとの時刻トリガー1本（setupTrigger）で tick を実行し、
 *  1. 更新枠（10:30／13:00／13:30／15:30／19:30）を過ぎて未起動なら、
 *     GitHub Actions の sheets-test.yml を workflow_dispatch（launch=normal）で起動する
 *  2. 設定・ログの「再販モード設定」が 再販 で期間内なら、更新間隔ごとに
 *     launch=resale（BOXのみ）で起動する。通常枠の前後は通常更新を優先して起動しない
 *  3. 終了日時を過ぎたら 再販 → 通常 に戻す（自動解除）
 *  4. 13:35以降、当日の13:00枠が13:30までに反映されていなければメールで通知する
 *
 * 二重起動：LockService と、枠ごとの起動済み記録（スクリプトプロパティ）。
 * Actions 側でも、同じ枠の反映済み・10分以内の更新は取得せずに省略する。
 *
 * スクリプトプロパティ（値はセル・ログ・リポジトリに書かない）：
 *   GITHUB_TOKEN       Fine-grained token（pokemon-box のみ、Actions: Read and write）
 *   SPREADSHEET_ID     設定・ログを読むシート（正式または一時コピー）
 *   TEST_SPREADSHEET_ID 任意。指定すると Actions は一時コピーに対して実行（価格履歴は書かない）
 *   ENABLED            'true' のときだけ dispatch する（それ以外は記録のみ＝試運転）
 */

var REPO = 'regalo0711/pokemon-box';
var WORKFLOW = 'sheets-test.yml';
var SLOTS = [[10, 30], [13, 0], [13, 30], [15, 30], [19, 30]];
var SLOT_WINDOW_MIN = 40;      // 枠の時刻からこの分数までに起動できなければ、その枠は予備cronに任せる
var NORMAL_GUARD_MIN = 15;     // 通常枠の前後この分数は再販の起動をしない（通常更新を優先）
var INTERVALS = [15, 30, 60];  // 再販の更新間隔（分）。これ以外は30分として扱う
var DEFAULT_INTERVAL = 30;
var RESALE_DAILY_CAP = 60;     // 再販の起動は1日この回数まで（店舗への過剰アクセス防止）
var RESALE_MAX_HOURS = 24;     // 開始〜終了がこれを超える設定は、開始から24時間で打ち切る
var SETTINGS_SHEET = '設定・ログ';
var BLOCK_TITLE = '再販モード設定';
var DEADLINE_CHECK = [13, 35];
var JST_MS = 9 * 3600 * 1000;

/* ---------- 純粋な関数（osascript のJavaScriptで単体試験する） ---------- */

function jstParts(date) {
  var d = new Date(date.getTime() + JST_MS);
  return {y: d.getUTCFullYear(), m: d.getUTCMonth() + 1, d: d.getUTCDate(),
          hh: d.getUTCHours(), mm: d.getUTCMinutes(), ss: d.getUTCSeconds()};
}

function jstDate(p, hh, mm) {
  return new Date(Date.UTC(p.y, p.m - 1, p.d, hh, mm) - JST_MS);
}

function pad(n) { return (n < 10 ? '0' : '') + n; }

function isoJst(date) {
  var p = jstParts(date);
  return p.y + '-' + pad(p.m) + '-' + pad(p.d) + 'T' + pad(p.hh) + ':' + pad(p.mm) + ':' +
      pad(p.ss) + '+09:00';
}

function slotKey(slot) { return isoJst(slot).slice(0, 16); }

/** 起動すべき通常枠（無ければ null）。done は起動済みの枠キーの集合（オブジェクト）。
 *  新しい枠の時刻になったら、それより前の未起動の枠は再試行しない（新しい枠の更新が
 *  同じ内容を反映し、13:30の更新は13:00の未実行を設定・ログに記録する）。 */
function dueSlot(now, done) {
  var p = jstParts(now);
  for (var i = SLOTS.length - 1; i >= 0; i--) {
    var slot = jstDate(p, SLOTS[i][0], SLOTS[i][1]);
    var late = (now.getTime() - slot.getTime()) / 60000;
    if (late < 0) continue;
    if (late > SLOT_WINDOW_MIN || done[slotKey(slot)]) return null;
    return slot;
  }
  return null;
}

/** 通常枠の前後 NORMAL_GUARD_MIN 分以内か。 */
function nearNormalSlot(now) {
  var p = jstParts(now);
  for (var i = 0; i < SLOTS.length; i++) {
    var slot = jstDate(p, SLOTS[i][0], SLOTS[i][1]);
    if (Math.abs(now.getTime() - slot.getTime()) <= NORMAL_GUARD_MIN * 60000) return true;
  }
  return false;
}

function normInterval(value) {
  var n = Number(value);
  return INTERVALS.indexOf(n) >= 0 ? n : DEFAULT_INTERVAL;
}

/**
 * 再販の判定。cfg = {mode, interval, start, end, targets}、state = {last, count, day}。
 * 戻り値 {action: 'none'|'dispatch'|'release', reason}
 */
function resaleDecision(now, cfg, state) {
  if (cfg.mode !== '再販') return {action: 'none', reason: '通常モード'};
  if (!(cfg.start instanceof Date) || !(cfg.end instanceof Date) || isNaN(cfg.start) || isNaN(cfg.end)) {
    return {action: 'none', reason: '開始日時・終了日時が未設定'};
  }
  var end = new Date(Math.min(cfg.end.getTime(), cfg.start.getTime() + RESALE_MAX_HOURS * 3600000));
  if (now >= end) return {action: 'release', reason: '終了日時を過ぎたため通常モードへ自動解除'};
  if (now < cfg.start) return {action: 'none', reason: '開始前'};
  if (nearNormalSlot(now)) return {action: 'none', reason: '通常更新を優先'};
  var today = slotKey(now).slice(0, 10);
  var count = state.day === today ? state.count : 0;
  if (count >= RESALE_DAILY_CAP) return {action: 'none', reason: '1日の上限' + RESALE_DAILY_CAP + '回'};
  var interval = normInterval(cfg.interval);
  // 5分ごとの照合のずれ（最大約1分）で1回飛ばないよう、1分の余裕をみる
  if (state.last && now.getTime() - state.last.getTime() < (interval - 1) * 60000) {
    return {action: 'none', reason: '間隔' + interval + '分未満'};
  }
  return {action: 'dispatch', reason: '再販更新（' + interval + '分間隔）'};
}

/** 204＝受付、0＝試運転（起動しない設定）。それ以外（401・403・5xx・通信失敗）は再試行する。 */
function dispatchAccepted(code) { return code === 204 || code === 0; }

function launchText(kind, slot, requested, targets) {
  var text = kind + ';' + isoJst(slot) + ';' + isoJst(requested);
  return targets && targets.length ? text + ';' + targets.join(',') : text;
}

/** 当日13:00枠が13:30までに反映済みか（設定・ログの記録行の詳細列から判定）。 */
function mainSlotDone(details, now) {
  var p = jstParts(now);
  var key = '予定 ' + p.y + '-' + pad(p.m) + '-' + pad(p.d) + ' 13:00';
  for (var i = 0; i < details.length; i++) {
    var text = String(details[i]);
    if (text.indexOf(key) >= 0 && text.indexOf('13:30目標 達成') >= 0) return true;
  }
  return false;
}

/* ---------- GAS 固有の処理 ---------- */

function tick() {
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(1000)) return;  // 前回の tick が実行中
  try {
    var props = PropertiesService.getScriptProperties();
    var now = new Date();
    var done = JSON.parse(props.getProperty('DONE_SLOTS') || '{}');
    var slot = dueSlot(now, done);
    if (slot) {
      // 受付（204）または試運転（0）のときだけ起動済みにする。失敗した枠は次の tick
      // （5分後）に再試行し、枠の時刻から SLOT_WINDOW_MIN 分を過ぎたら予備cronに任せる。
      // 同時に2つの tick は動かない（LockService）ので、二重起動にはならない。
      var code = dispatch_('normal', slot, now, []);
      if (dispatchAccepted(code)) {
        done[slotKey(slot)] = isoJst(now);
        pruneDone(done, now);
        props.setProperty('DONE_SLOTS', JSON.stringify(done));
      }
    }
    var sheet = settingsSheet_();
    if (sheet) {
      handleResale_(sheet, props, now);
      checkDeadline_(sheet, props, now);
    }
  } finally {
    lock.releaseLock();
  }
}

function pruneDone(done, now) {
  var limit = now.getTime() - 3 * 86400000;
  Object.keys(done).forEach(function (k) {
    if (new Date(k + ':00+09:00').getTime() < limit) delete done[k];
  });
}

function settingsSheet_() {
  var id = PropertiesService.getScriptProperties().getProperty('SPREADSHEET_ID');
  if (!id) return null;
  return SpreadsheetApp.openById(id).getSheetByName(SETTINGS_SHEET);
}

/** 1行目から「再販モード設定」を探し、その下の 項目｜値 を読む。 */
function readResaleBlock_(sheet) {
  var header = sheet.getRange(1, 1, 1, sheet.getLastColumn()).getValues()[0];
  var col = header.indexOf(BLOCK_TITLE) + 1;
  if (col < 1) return null;
  var rows = sheet.getRange(2, col, 6, 2).getValues();
  var cfg = {col: col};
  rows.forEach(function (r, i) {
    var label = String(r[0]).trim();
    if (label === 'モード') { cfg.mode = String(r[1]).trim(); cfg.modeRow = i + 2; }
    else if (label === '対象商品') cfg.targets = String(r[1]).split(/[,、\s]+/).filter(String);
    else if (label === '更新間隔（分）') cfg.interval = r[1];
    else if (label === '開始日時') cfg.start = r[1];
    else if (label === '終了日時') cfg.end = r[1];
    else if (label === '状態') cfg.stateRow = i + 2;
  });
  return cfg;
}

function handleResale_(sheet, props, now) {
  var cfg = readResaleBlock_(sheet);
  if (!cfg) return;
  var state = JSON.parse(props.getProperty('RESALE_STATE') || '{}');
  if (state.last) state.last = new Date(state.last);
  var decision = resaleDecision(now, cfg, state);
  var status = decision.reason;
  if (decision.action === 'release' && cfg.modeRow) {
    sheet.getRange(cfg.modeRow, cfg.col + 1).setValue('通常');
    status = '自動解除 ' + isoJst(now).slice(0, 16).replace('T', ' ');
  } else if (decision.action === 'dispatch') {
    var today = slotKey(now).slice(0, 10);
    var code = dispatch_('resale', now, now, cfg.targets || []);
    if (dispatchAccepted(code)) {  // 失敗時は状態を変えず、次の tick で再試行
      state.count = (state.day === today ? state.count : 0) + 1;
      state.day = today;
      state.last = now;
      props.setProperty('RESALE_STATE', JSON.stringify(state));
      status = '再販起動 ' + isoJst(now).slice(11, 16) + '（本日' + state.count + '回）';
    } else {
      status = '再販起動に失敗 ' + isoJst(now).slice(11, 16) + '（応答' + code + '、次回再試行）';
    }
  }
  if (cfg.stateRow && decision.action !== 'none') {
    sheet.getRange(cfg.stateRow, cfg.col + 1).setValue(status);
  }
}

function checkDeadline_(sheet, props, now) {
  var p = jstParts(now);
  var today = slotKey(now).slice(0, 10);
  if (p.hh * 60 + p.mm < DEADLINE_CHECK[0] * 60 + DEADLINE_CHECK[1]) return;
  if (props.getProperty('DEADLINE_CHECKED') === today) return;
  props.setProperty('DEADLINE_CHECKED', today);
  var finder = sheet.getRange('A:A').createTextFinder('実行日時').matchEntireCell(true).findNext();
  if (!finder) return;
  var start = finder.getRow() + 1;
  if (sheet.getLastRow() < start) return;
  // ログ全体（最大約1,000行）を読む。並び順に依存しない
  var details = sheet.getRange(start, 6, sheet.getLastRow() - start + 1, 1)
      .getDisplayValues().map(function (r) { return r[0]; });
  if (mainSlotDone(details, now)) return;
  MailApp.sendEmail(Session.getEffectiveUser().getEmail(),
      '【POKEMON BOX】13:00更新が13:30までに反映されていません（' + today + '）',
      '設定・ログの「定期実行」「重複省略」の行で状況を確認してください。予備cronと13:30の補完更新は自動で続きます。');
}

/** workflow_dispatch。戻り値はHTTP状態番号（204=受付）。トークンはログに出さない。 */
function dispatch_(kind, slot, requested, targets) {
  var props = PropertiesService.getScriptProperties();
  var inputs = {launch: launchText(kind, slot, requested, targets)};
  var testId = props.getProperty('TEST_SPREADSHEET_ID');
  if (testId) inputs.test_spreadsheet_id = testId;
  if (props.getProperty('ENABLED') !== 'true') {
    console.log('試運転（ENABLED≠true）：起動せず記録のみ ' + inputs.launch);
    return 0;
  }
  var token = props.getProperty('GITHUB_TOKEN');
  if (!token) { console.log('GITHUB_TOKEN 未設定（起動できません）'); return -2; }
  var response;
  try {
    response = UrlFetchApp.fetch(
      'https://api.github.com/repos/' + REPO + '/actions/workflows/' + WORKFLOW + '/dispatches', {
        method: 'post', contentType: 'application/json', muteHttpExceptions: true,
        headers: {Authorization: 'Bearer ' + token, Accept: 'application/vnd.github+json',
                  'X-GitHub-Api-Version': '2022-11-28'},
        payload: JSON.stringify({ref: 'main', inputs: inputs})});
  } catch (e) {
    console.log('dispatch ' + kind + ' 通信失敗（次の tick で再試行）');
    return -1;
  }
  var code = response.getResponseCode();
  console.log('dispatch ' + kind + ' ' + inputs.launch + ' → ' + code);
  if (code === 401 || code === 403) console.log('トークンの更新が必要です（有効期限・権限を確認）');
  return code;
}

/**
 * 設定・ログの右端（当店側の領域の外、GitHubは読まない）に「再販モード設定」を1回だけ作る。
 * 既にあれば何もしない。正式シートでは承認後に手動で1回実行する。
 */
function setupResaleBlock() {
  var sheet = settingsSheet_();
  if (!sheet) throw new Error('SPREADSHEET_ID が未設定です');
  if (readResaleBlock_(sheet)) return '既にあります';
  var col = sheet.getMaxColumns() + 2;  // 1列あけて右端に置く
  sheet.insertColumnsAfter(sheet.getMaxColumns(), 3);
  var values = [[BLOCK_TITLE, '（起動用GASが読む。GitHubは読まない）'],
                ['モード', '通常'], ['対象商品', ''], ['更新間隔（分）', DEFAULT_INTERVAL],
                ['開始日時', ''], ['終了日時', ''], ['状態', '']];
  sheet.getRange(1, col, values.length, 2).setValues(values);
  var rule = function (list) {
    return SpreadsheetApp.newDataValidation().requireValueInList(list, true).setAllowInvalid(false).build();
  };
  sheet.getRange(2, col + 1).setDataValidation(rule(['通常', '再販']));
  sheet.getRange(4, col + 1).setDataValidation(rule(['15', '30', '60']));
  var date = SpreadsheetApp.newDataValidation().requireDate().setAllowInvalid(false).build();
  sheet.getRange(5, col + 1, 2, 1).setDataValidation(date).setNumberFormat('yyyy-mm-dd hh:mm');
  sheet.getRange(3, col + 1).setNote('商品IDをカンマ区切りで入力（今回はBOX全件を更新し、対象は記録のみ）');
  sheet.getRange(1, col, 1, 2).setFontWeight('bold');
  return '作成しました（' + col + '列目）';
}

/** トリガーを1本だけ作る（既存の tick トリガーは作り直す。他の関数のトリガーには触れない）。 */
function setupTrigger() {
  removeTrigger();
  ScriptApp.newTrigger('tick').timeBased().everyMinutes(5).create();
}

function removeTrigger() {
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (t.getHandlerFunction() === 'tick') ScriptApp.deleteTrigger(t);
  });
}
