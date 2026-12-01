import test from 'node:test';
import assert from 'node:assert/strict';

import { clearTabAuthData, loadTabAuthData, saveTabAuthData } from '../src/utils/authStorage.js';

class MemoryStorage {
  values = new Map();

  getItem(key) {
    return this.values.get(key) ?? null;
  }

  setItem(key, value) {
    this.values.set(key, String(value));
  }

  removeItem(key) {
    this.values.delete(key);
  }
}

function createBrowser(tabId, localStorage = new MemoryStorage()) {
  const sessionStorage = new MemoryStorage();
  sessionStorage.setItem('resultai_auth_tab_id', tabId);
  return { localStorage, sessionStorage, crypto: { randomUUID: () => tabId } };
}

test('remembered credentials stay isolated between browser tabs', () => {
  const sharedLocalStorage = new MemoryStorage();
  const tabA = createBrowser('tab-a', sharedLocalStorage);
  const tabB = createBrowser('tab-b', sharedLocalStorage);
  const authA = { accessToken: 'access-a', refreshToken: 'refresh-a', user: { id: 11 }, rememberMe: true };
  const authB = { accessToken: 'access-b', refreshToken: 'refresh-b', user: { id: 22 }, rememberMe: true };

  saveTabAuthData(authA, tabA);
  saveTabAuthData(authB, tabB);

  assert.deepEqual(loadTabAuthData(tabA), authA);
  assert.deepEqual(loadTabAuthData(tabB), authB);

  clearTabAuthData(tabA);
  assert.equal(loadTabAuthData(tabA), null);
  assert.deepEqual(loadTabAuthData(tabB), authB);
});

test('non-remembered credentials remain in their tab session storage', () => {
  const sharedLocalStorage = new MemoryStorage();
  const tabA = createBrowser('tab-a', sharedLocalStorage);
  const tabB = createBrowser('tab-b', sharedLocalStorage);
  const authA = { accessToken: 'access-a', refreshToken: 'refresh-a', user: { id: 11 }, rememberMe: false };

  saveTabAuthData(authA, tabA);

  assert.deepEqual(loadTabAuthData(tabA), authA);
  assert.equal(loadTabAuthData(tabB), null);
  assert.equal(sharedLocalStorage.getItem('resultai_auth_remembered:tab-a'), null);
});

test('logging into another account replaces only the current tab session', () => {
  const sharedLocalStorage = new MemoryStorage();
  const tabA = createBrowser('tab-a', sharedLocalStorage);
  const tabB = createBrowser('tab-b', sharedLocalStorage);
  const accountA = { accessToken: 'access-a', refreshToken: 'refresh-a', user: { id: 11 }, rememberMe: true };
  const accountB = { accessToken: 'access-b', refreshToken: 'refresh-b', user: { id: 22 }, rememberMe: true };
  const accountC = { accessToken: 'access-c', refreshToken: 'refresh-c', user: { id: 33 }, rememberMe: true };

  saveTabAuthData(accountA, tabA);
  saveTabAuthData(accountB, tabB);
  saveTabAuthData(accountC, tabA);

  assert.deepEqual(loadTabAuthData(tabA), accountC);
  assert.deepEqual(loadTabAuthData(tabB), accountB);
});
