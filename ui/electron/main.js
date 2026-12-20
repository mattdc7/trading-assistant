// Desktop shell (SPEC §7): owns the keyboard so Ctrl/Alt combinations reach the app, supports
// multiple monitors (drag the window or open more with Ctrl+N).
const { app, BrowserWindow, globalShortcut, shell } = require("electron");
const path = require("path");

function createWindow() {
  const win = new BrowserWindow({
    width: 1600, height: 900, backgroundColor: "#0b0e11", title: "Trading Assistant",
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true },
  });
  win.setMenuBarVisibility(false);
  win.loadFile(path.join(__dirname, "..", "index.html"));
  // The Journal button opens the journal in its own window; https links (SEC filings) open in the browser.
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith("file:") && url.includes("journal.html")) {
      return { action: "allow", overrideBrowserWindowOptions: { width: 1500, height: 860, backgroundColor: "#0b0e11",
        title: "Journal", autoHideMenuBar: true, webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true } } };
    }
    if (url.startsWith("https://")) shell.openExternal(url);
    return { action: "deny" };
  });
  // Keep browser shortcuts from stealing trading keys (Ctrl+R reload, Ctrl+W close, F5, etc).
  win.webContents.on("before-input-event", (event, input) => {
    const k = (input.key || "").toLowerCase();
    if (input.type === "keyDown" && (input.control || input.meta) && k === "r") event.preventDefault();
    if (input.type === "keyDown" && k === "f5") event.preventDefault();
  });
  return win;
}

app.whenReady().then(() => {
  createWindow();
  app.on("activate", () => { if (BrowserWindow.getAllWindows().length === 0) createWindow(); });
});
app.on("window-all-closed", () => { globalShortcut.unregisterAll(); if (process.platform !== "darwin") app.quit(); });
