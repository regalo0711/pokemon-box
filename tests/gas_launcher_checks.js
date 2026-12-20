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
failures.length ? 'FAIL\n' + failures.join('\n') : 'OK';
