const API_URL = "http://127.0.0.1:8000/api/settings/linkedin-cookie";
const ALARM_NAME = "li_at_periodic_sync";

async function getLinkedInSessionPayload() {
  try {
    const all = await chrome.cookies.getAll({ domain: "linkedin.com" });
    const liAtObj = all.find(c => c.name === "li_at" && c.value);
    if (!liAtObj) return null;
    const allowNames = new Set(["JSESSIONID", "bcookie", "bscookie", "lidc", "liap", "lang"]);
    const extraCookies = all
      .filter(c => allowNames.has(c.name) && c.value)
      .map(c => ({ name: c.name, value: c.value, domain: c.domain || ".linkedin.com", path: c.path || "/" }));
    return {
      li_at: liAtObj.value,
      extra_cookies: extraCookies,
      user_agent: navigator.userAgent || ""
    };
  } catch (e) {
    console.warn("Cookie read error:", e);
  }
  return null;
}

async function syncLiAt(force = false) {
  const payload = await getLinkedInSessionPayload();
  const val = payload ? payload.li_at : null;
  const state = await chrome.storage.local.get(["lastSyncedValue", "lastSyncOk"]);

  if (!val) {
    await chrome.storage.local.set({
      lastState: "no_cookie",
      lastSyncOk: false,
      lastMessage: "Brak ciasteczka li_at w Brave (zaloguj się na linkedin.com).",
      lastCheckedAt: new Date().toISOString()
    });
    return { ok: false, reason: "no_cookie" };
  }

  if (!force && state.lastSyncOk && state.lastSyncedValue === val) {
    await chrome.storage.local.set({ lastCheckedAt: new Date().toISOString() });
    return { ok: true, skipped: true };
  }

  try {
    const res = await fetch(API_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const data = await res.json();
    const valid = Boolean(data?.linkedin_status?.valid);
    await chrome.storage.local.set({
      lastState: valid ? "valid" : "expired",
      lastSyncOk: res.ok,
      lastSyncedValue: val,
      lastSyncedAt: new Date().toISOString(),
      lastCheckedAt: new Date().toISOString(),
      lastMessage: valid
        ? (data.updated ? "Zaktualizowano nowe ciasteczko (Aktywne)." : "Zsynchronizowano (Aktywne).")
        : "Wysłano do aplikacji, ale ciasteczko jest wygasłe — zaloguj się ponownie na LinkedIn."
    });
    return { ok: res.ok, valid, updated: Boolean(data.updated) };
  } catch (err) {
    await chrome.storage.local.set({
      lastState: "server_offline",
      lastSyncOk: false,
      lastCheckedAt: new Date().toISOString(),
      lastMessage: "Nie udało się połączyć z 127.0.0.1:8000 (czy aplikacja działa?)."
    });
    return { ok: false, reason: "network_error" };
  }
}

function ensureAlarm() {
  chrome.alarms.create(ALARM_NAME, { periodInMinutes: 15 });
}

chrome.runtime.onInstalled.addListener(() => {
  ensureAlarm();
  syncLiAt(true);
});

chrome.runtime.onStartup.addListener(() => {
  ensureAlarm();
  syncLiAt(false);
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_NAME) {
    syncLiAt(false);
  }
});

chrome.cookies.onChanged.addListener((changeInfo) => {
  const c = changeInfo.cookie;
  if (!changeInfo.removed && c && c.name === "li_at" && c.domain && c.domain.includes("linkedin.com")) {
    syncLiAt(true);
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.action === "syncNow") {
    syncLiAt(true).then((res) => sendResponse(res));
    return true;
  }
});
