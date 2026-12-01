import test from 'node:test';
import assert from 'node:assert/strict';

import { getReportHistoryStorageKey, isCurrentReportOwner } from '../src/utils/reportSession.js';

test('report history keys are unique per authenticated account', () => {
  assert.equal(getReportHistoryStorageKey(11), 'resultai_recent_reports:11');
  assert.equal(getReportHistoryStorageKey(22), 'resultai_recent_reports:22');
  assert.notEqual(getReportHistoryStorageKey(11), getReportHistoryStorageKey(22));
  assert.equal(getReportHistoryStorageKey(null), null);
});

test('stale report responses are rejected after account switching', () => {
  assert.equal(isCurrentReportOwner(11, 11), true);
  assert.equal(isCurrentReportOwner('11', 11), true);
  assert.equal(isCurrentReportOwner(11, 22), false);
  assert.equal(isCurrentReportOwner(11, null), false);
});
