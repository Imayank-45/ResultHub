const TAB_ID_KEY = 'resultai_auth_tab_id';
const SESSION_AUTH_KEY = 'resultai_auth_session';
const REMEMBERED_AUTH_PREFIX = 'resultai_auth_remembered:';
const LEGACY_AUTH_KEYS = ['access_token', 'refresh_token', 'user_data'];

function getTabId(browser) {
  let tabId = browser.sessionStorage.getItem(TAB_ID_KEY);
  if (!tabId) {
    tabId = browser.crypto.randomUUID();
    browser.sessionStorage.setItem(TAB_ID_KEY, tabId);
  }
  return tabId;
}

function readAuth(storage, key, rememberMe) {
  const value = storage.getItem(key);
  if (!value) return null;
  try {
    const data = JSON.parse(value);
    if (!data.accessToken || !data.refreshToken || !data.user) return null;
    return { ...data, rememberMe };
  } catch {
    return null;
  }
}

function readLegacyAuth(storage) {
  const accessToken = storage.getItem('access_token');
  const refreshToken = storage.getItem('refresh_token');
  const userValue = storage.getItem('user_data');
  if (!accessToken || !refreshToken || !userValue) return null;
  try {
    const user = JSON.parse(userValue);
    return user ? { accessToken, refreshToken, user } : null;
  } catch {
    return null;
  }
}

export function loadTabAuthData(browser = window) {
  const tabId = getTabId(browser);
  const sessionAuth = readAuth(browser.sessionStorage, SESSION_AUTH_KEY, false);
  if (sessionAuth) return sessionAuth;

  const rememberedKey = `${REMEMBERED_AUTH_PREFIX}${tabId}`;
  const rememberedAuth = readAuth(browser.localStorage, rememberedKey, true);
  if (rememberedAuth) return rememberedAuth;

  const legacyRememberedAuth = readLegacyAuth(browser.localStorage);
  if (legacyRememberedAuth) {
    saveTabAuthData({ ...legacyRememberedAuth, rememberMe: true }, browser);
    LEGACY_AUTH_KEYS.forEach((key) => browser.localStorage.removeItem(key));
    return { ...legacyRememberedAuth, rememberMe: true };
  }

  const legacySessionAuth = readLegacyAuth(browser.sessionStorage);
  if (legacySessionAuth) {
    saveTabAuthData({ ...legacySessionAuth, rememberMe: false }, browser);
    LEGACY_AUTH_KEYS.forEach((key) => browser.sessionStorage.removeItem(key));
    return { ...legacySessionAuth, rememberMe: false };
  }

  return null;
}

export function saveTabAuthData({ accessToken, refreshToken, user, rememberMe }, browser = window) {
  const tabId = getTabId(browser);
  const authData = JSON.stringify({ accessToken, refreshToken, user });
  const rememberedKey = `${REMEMBERED_AUTH_PREFIX}${tabId}`;
  browser.sessionStorage.removeItem(SESSION_AUTH_KEY);
  browser.localStorage.removeItem(rememberedKey);

  if (rememberMe) {
    browser.localStorage.setItem(rememberedKey, authData);
  } else {
    browser.sessionStorage.setItem(SESSION_AUTH_KEY, authData);
  }
}

export function clearTabAuthData(browser = window) {
  const tabId = getTabId(browser);
  browser.sessionStorage.removeItem(SESSION_AUTH_KEY);
  browser.localStorage.removeItem(`${REMEMBERED_AUTH_PREFIX}${tabId}`);
  LEGACY_AUTH_KEYS.forEach((key) => {
    browser.localStorage.removeItem(key);
    browser.sessionStorage.removeItem(key);
  });
}

export function updateTabAuthUser(user, browser = window) {
  const authData = loadTabAuthData(browser);
  if (authData) saveTabAuthData({ ...authData, user }, browser);
}
