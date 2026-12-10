async function renderState() {
  const data = await chrome.storage.local.get(["lastState", "lastMessage", "lastSyncedAt", "lastCheckedAt"]);
  const box = document.getElementById("statusBox");
  const meta = document.getElementById("metaBox");

  box.className = "status";
  if (data.lastState === "valid") {
    box.classList.add("valid");
  } else if (data.lastState === "expired" || data.lastState === "no_cookie" || data.lastState === "server_offline") {
    box.classList.add("error");
  }

  box.textContent = data.lastMessage || "Gotowe do synchronizacji.";
  if (data.lastSyncedAt) {
    const dt = new Date(data.lastSyncedAt);
    meta.textContent = `Ostatni sync: ${dt.toLocaleString("pl-PL")}`;
  } else {
    meta.textContent = "Jeszcze nie synchronizowano.";
  }
}

document.getElementById("syncBtn").addEventListener("click", async () => {
  const btn = document.getElementById("syncBtn");
  btn.disabled = true;
  btn.textContent = "Synchronizuję...";
  try {
    await chrome.runtime.sendMessage({ action: "syncNow" });
  } finally {
    await renderState();
    btn.disabled = false;
    btn.textContent = "Synchronizuj teraz";
  }
});

renderState();
