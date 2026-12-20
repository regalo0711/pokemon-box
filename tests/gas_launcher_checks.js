// Pure-function checks of gas/launcher.gs (run by tests/test_gas_launcher.py).
var failures = [];
function eq(got, want, name) {
  if (JSON.stringify(got) !== JSON.stringify(want)) failures.push(name + ': ' + JSON.stringify(got) + ' != ' + JSON.stringify(want));
}
function at(s) { return new Date(s + '+09:00'); }
function key(d) { return d ? slotKey(d) : null; }

eq(key(dueSlot(at('2026-12-20T13:00:30'), {})), '2026-12-20T13:00', 'slot on time');
eq(key(dueSlot(at('2026-12-20T13:04:00'), {'2026-12-20T13:00': 'x'})), null, 'slot done');
eq(key(dueSlot(at('2026-12-20T13:31:00'), {'2026-12-20T13:00': 'x'})), '2026-12-20T13:30', 'next slot');
eq(key(dueSlot(at('2026-12-20T12:59:00'), {})), null, 'before 13:00 (10:30 is past its window)');
eq(key(dueSlot(at('2026-12-20T11:05:00'), {})), '2026-12-20T10:30', 'late within window');
eq(key(dueSlot(at('2026-12-20T11:15:00'), {})), null, 'past the window: left to cron');
eq(key(dueSlot(at('2026-12-21T00:10:00'), {})), null, 'no night slot');
eq(key(dueSlot(at('2026-12-20T19:30:00'), {})), '2026-12-20T19:30', 'evening');

var cfg = {mode: '再販', interval: 30, start: at('2026-12-20T10:00:00'), end: at('2026-12-20T20:00:00')};
eq(resaleDecision(at('2026-12-20T11:00:00'), cfg, {}).action, 'dispatch', 'first resale');
eq(resaleDecision(at('2026-12-20T11:20:00'), cfg, {last: at('2026-12-20T11:00:00'), count: 1, day: '2026-12-20'}).action, 'none', 'interval');
eq(resaleDecision(at('2026-12-20T11:29:30'), cfg, {last: at('2026-12-20T11:00:00'), count: 1, day: '2026-12-20'}).action, 'dispatch', 'interval with 1 min slack');
eq(resaleDecision(at('2026-12-20T12:50:00'), cfg, {}).reason, '通常更新を優先', 'normal first');
eq(resaleDecision(at('2026-12-20T09:00:00'), cfg, {}).action, 'none', 'before start');
eq(resaleDecision(at('2026-12-20T20:00:00'), cfg, {}).action, 'release', 'auto release');
eq(resaleDecision(at('2026-12-20T11:00:00'), {mode: '通常', start: cfg.start, end: cfg.end}, {}).action, 'none', 'normal mode');
eq(resaleDecision(at('2026-12-20T11:00:00'), {mode: '再販', start: '', end: ''}, {}).action, 'none', 'no dates');
eq(resaleDecision(at('2026-12-20T11:00:00'), cfg, {count: 60, day: '2026-12-20'}).action, 'none', 'daily cap');
eq(resaleDecision(at('2026-12-20T11:00:00'), cfg, {count: 60, day: '2026-12-19'}).action, 'dispatch', 'cap resets daily');
var long = {mode: '再販', interval: 60, start: at('2026-12-20T10:00:00'), end: at('2026-12-25T10:00:00')};
eq(resaleDecision(at('2026-12-21T10:05:00'), long, {}).action, 'release', '24h cap');
eq(normInterval('15'), 15, 'interval 15'); eq(normInterval(45), 30, 'interval default');
eq(launchText('resale', at('2026-12-20T11:00:00'), at('2026-12-20T11:00:05'), ['a', 'b']),
   'resale;2026-12-20T11:00:00+09:00;2026-12-20T11:00:05+09:00;a,b', 'launch text');
eq(mainSlotDone(['予定 2026-12-20 13:00｜起動 GAS｜13:30目標 達成'], at('2026-12-20T13:40:00')), true, 'deadline met');
eq(mainSlotDone(['予定 2026-12-20 13:00｜13:30目標 未達（反映 13:42:00）'], at('2026-12-20T13:45:00')), false, 'deadline missed');
eq(mainSlotDone([], at('2026-12-20T13:45:00')), false, 'never ran');
eq([204, 0, 401, 403, 500, -1, -2].map(dispatchAccepted), [true, true, false, false, false, false, false], 'retry unless accepted');

// ---- 1日分の模擬試験：5分ごとの tick を、起動済みの記録を引き継ぎながら回す ----
// tick() と同じ順序（通常枠 → 再販 → 期限確認）を純粋な関数だけで再現する。
// accept(kind, now) が false の起動は失敗扱い（記録を変えず次の tick で再試行）。
function simulateDay(opts) {
  var from = opts.from || '09:00', to = opts.to || '21:00';
  var t = at('2026-12-20T' + from + ':00').getTime() + (opts.offsetSec || 0) * 1000;
  var stop = at('2026-12-20T' + to + ':00').getTime() + (opts.toNextDay ? 86400000 : 0);
  var done = {}, state = {}, cfg = opts.cfg || {mode: '通常'};
  var log = {normal: [], resale: [], release: [], deadline: []}, deadlineDay = null;
  var accept = opts.accept || function () { return true; };
  for (; t < stop; t += 5 * 60000) {
    var now = new Date(t);
    var slot = dueSlot(now, done);
    if (slot && accept('normal', now)) {
      done[slotKey(slot)] = isoJst(now);
      log.normal.push({slot: slotKey(slot), at: now});
    }
    var d = resaleDecision(now, cfg, state);
    if (d.action === 'release') {
      cfg = {mode: '通常', interval: cfg.interval, start: cfg.start, end: cfg.end};
      log.release.push(now);
    } else if (d.action === 'dispatch' && accept('resale', now)) {
      var today = slotKey(now).slice(0, 10);
      state = {count: (state.day === today ? state.count : 0) + 1, day: today, last: now};
      log.resale.push(now);
    }
    var p = jstParts(now);  // checkDeadline_ と同じ時刻判定・1日1回
    if (p.hh * 60 + p.mm >= DEADLINE_CHECK[0] * 60 + DEADLINE_CHECK[1] && deadlineDay !== slotKey(now).slice(0, 10)) {
      deadlineDay = slotKey(now).slice(0, 10);
      if (!mainSlotDone(opts.details ? opts.details(now) : [], now)) log.deadline.push(now);
    }
  }
  return log;
}
function hm(d) { return isoJst(d).slice(11, 16); }
function minutesFrom(d, s) { return (d.getTime() - at('2026-12-20T' + s + ':00').getTime()) / 60000; }
function slotsOf(log) { return log.normal.map(function (e) { return e.slot; }); }
var ALL_SLOTS = ['10:30', '13:00', '13:30', '15:30', '19:30'].map(function (s) { return '2026-12-20T' + s; });
var OFFSETS = [0, 1, 59, 150, 299];  // tick の開始のずれ（秒）

// (a) 通常モード：各枠ちょうど1回、枠の時刻から5分未満で起動（13:00枠は13:00〜13:05）
OFFSETS.forEach(function (off) {
  var log = simulateDay({offsetSec: off});
  eq(slotsOf(log), ALL_SLOTS, 'sim(a) each slot once, offset ' + off);
  log.normal.forEach(function (e) {
    var late = minutesFrom(e.at, e.slot.slice(11));
    if (!(late >= 0 && late < 5)) failures.push('sim(a) ' + e.slot + ' launched at ' + hm(e.at) + ', offset ' + off);
  });
  eq(log.resale.length + log.release.length, 0, 'sim(a) no resale in normal mode, offset ' + off);
});

// (b) 13:00枠を取りこぼした（13:00〜13:29 の起動がすべて失敗）：13:30以降は13:00枠を再起動しない
OFFSETS.forEach(function (off) {
  var log = simulateDay({offsetSec: off, accept: function (kind, now) {
    return !(kind === 'normal' && hm(now) >= '13:00' && hm(now) < '13:30');
  }});
  eq(slotsOf(log), ['2026-12-20T10:30', '2026-12-20T13:30', '2026-12-20T15:30', '2026-12-20T19:30'],
     'sim(b) 13:00 not retried after 13:30, offset ' + off);
  var s1330 = log.normal.filter(function (e) { return e.slot === '2026-12-20T13:30'; })[0];
  if (!s1330 || minutesFrom(s1330.at, '13:30') >= 5) failures.push('sim(b) 13:30 slot late or missing, offset ' + off);
});
// 1回だけ失敗した場合は、次の tick（枠の窓の中）で1回だけ再試行される
(function () {
  var failed = false;
  var log = simulateDay({accept: function (kind, now) {
    if (kind === 'normal' && hm(now) === '13:00' && !failed) { failed = true; return false; }
    return true;
  }});
  eq(log.normal.filter(function (e) { return e.slot.indexOf('T13:') > 0; })
        .map(function (e) { return e.slot.slice(11) + '@' + hm(e.at); }),
     ['13:00@13:05', '13:30@13:30'], 'sim(b) one failure retried once in window');
})();

// (c) 再販モード（30分間隔、12:00〜18:00）
OFFSETS.forEach(function (off) {
  var rcfg = {mode: '再販', interval: 30, start: at('2026-12-20T12:00:00'), end: at('2026-12-20T18:00:00')};
  var log = simulateDay({offsetSec: off, cfg: rcfg});
  eq(slotsOf(log), ALL_SLOTS, 'sim(c) normal slots unchanged, offset ' + off);
  log.resale.forEach(function (r) {
    ['13:00', '13:30', '15:30'].forEach(function (s) {
      if (Math.abs(minutesFrom(r, s)) <= NORMAL_GUARD_MIN) failures.push('sim(c) resale ' + hm(r) + ' within 15 min of ' + s + ', offset ' + off);
    });
    if (hm(r) < '12:00' || hm(r) >= '18:00') failures.push('sim(c) resale outside period ' + hm(r) + ', offset ' + off);
  });
  for (var i = 1; i < log.resale.length; i++) {
    if (log.resale[i] - log.resale[i - 1] < 29 * 60000) failures.push('sim(c) interval < 29 min at ' + hm(log.resale[i]) + ', offset ' + off);
  }
  if (log.resale.length < 5 || log.resale.length > RESALE_DAILY_CAP) failures.push('sim(c) resale count ' + log.resale.length + ', offset ' + off);
  eq(log.release.map(hm).map(function (s) { return s >= '18:00' && s < '18:05'; }), [true], 'sim(c) released once at 18:00-18:05, offset ' + off);
});
// 自動解除の書き込みが失敗してモードが「再販」のまま残っても、終了後は起動しない
(function () {
  var stuck = {mode: '再販', interval: 30, start: at('2026-12-20T12:00:00'), end: at('2026-12-20T18:00:00')};
  var after = [];
  for (var t = at('2026-12-20T18:00:00').getTime(); t < at('2026-12-20T21:00:00').getTime(); t += 5 * 60000) {
    var d = resaleDecision(new Date(t), stuck, {last: at('2026-12-20T17:40:00'), count: 8, day: '2026-12-20'});
    if (d.action !== 'release') after.push(hm(new Date(t)) + ' ' + d.action);
  }
  eq(after, [], 'sim(c) only release after end even if mode stays 再販');
})();
// 1日の上限：15分間隔で丸1日（0:00〜24:00）でも上限回数で止まり、通常枠は影響を受けない
(function () {
  var full = {mode: '再販', interval: 15, start: at('2026-12-20T00:00:00'), end: at('2026-12-21T00:00:00')};
  var log = simulateDay({from: '00:00', to: '00:00', toNextDay: true, cfg: full});
  eq(log.resale.length, RESALE_DAILY_CAP, 'sim(c) daily cap reached exactly');
  eq(slotsOf(log), ALL_SLOTS, 'sim(c) normal slots still run under cap');
})();

// (d) 13:35の期限確認：未反映のときだけ通知対象（1日1回、13:35〜13:40の tick で判定）
(function () {
  var met = function (now) { return hm(now) >= '13:31' ? ['予定 2026-12-20 13:00｜起動 GAS｜13:30目標 達成'] : []; };
  var missed = function () { return ['予定 2026-12-20 13:00｜13:30目標 未達（反映 13:42:00）', '予定 2026-12-19 13:00｜13:30目標 達成']; };
  OFFSETS.forEach(function (off) {
    eq(simulateDay({offsetSec: off, details: met}).deadline.length, 0, 'sim(d) no notice when reflected, offset ' + off);
    var ng = simulateDay({offsetSec: off, details: missed});
    eq(ng.deadline.map(hm).map(function (s) { return s >= '13:35' && s < '13:40'; }), [true], 'sim(d) one notice when not reflected, offset ' + off);
  });
  eq(simulateDay({details: function () { return ['予定 2026-12-19 13:00｜13:30目標 達成']; }}).deadline.length, 1,
     'sim(d) yesterday does not count');
})();
failures.length ? 'FAIL\n' + failures.join('\n') : 'OK';
