const {
  Notification,
  app,
  BrowserWindow,
  session,
  Tray,
  Menu,
  globalShortcut,
  ipcMain,
  shell,
  screen,
  dialog,
  nativeImage,
} = require("electron");
const fs = require("node:fs"),
  path = require("node:path"),
  crypto = require("node:crypto"),
  { spawn } = require("node:child_process");
const base = app.isPackaged ? path.dirname(process.execPath) : __dirname;
const backend = app.isPackaged
  ? path.join(base, "resources", "pilot")
  : path.join(base, "build", "pilot");
let root = app.isPackaged ? base : path.join(base, envName());
function envName() {
  return process.env.COLDPILOT_SMOKE ? ".cache/ui-test" : ".runtime";
}
const pointer = path.join(backend, "coldpilot-root.json");
const links = path.join(base, "windows-links.txt");
const installedLinks =
  app.isPackaged && fs.existsSync(links)
    ? fs.readFileSync(links, "utf16le").split(/\r?\n/).filter(Boolean)
    : [];
if (fs.existsSync(pointer))
  root = JSON.parse(fs.readFileSync(pointer, "utf8")).root;
const dir = (s) => {
  const p = path.join(root, s);
  fs.mkdirSync(p, { recursive: true });
  return p;
};
const env = process.env;
env.COLDPILOT_HOST_ENV = JSON.stringify(
  Object.fromEntries(
    ["APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "USERPROFILE", "HOME"].map(
      (k) => [k, env[k] || ""],
    ),
  ),
);
for (const [k, s] of Object.entries({
  TEMP: "tmp",
  TMP: "tmp",
  TMPDIR: "tmp",
  HOME: "cache/profile",
  USERPROFILE: "cache/profile",
  APPDATA: "cache/roaming",
  LOCALAPPDATA: "cache/local",
  XDG_CACHE_HOME: "cache",
  HF_HOME: "models/huggingface",
  TRANSFORMERS_CACHE: "models/transformers",
  PLAYWRIGHT_BROWSERS_PATH: "browser",
  WEBVIEW2_USER_DATA_FOLDER: "webview2",
  CUDA_CACHE_PATH: "cache/cuda",
}))
  env[k] = dir(s);
for (const [k, s] of Object.entries({
  appData: "cache",
  userData: "cache/desktop",
  sessionData: "cache/session",
  temp: "tmp",
  crashDumps: "logs/crashes",
  logs: "logs",
  downloads: "downloads",
}))
  app.setPath(k, dir(s));
app.disableHardwareAcceleration();
app.commandLine.appendSwitch("disable-background-networking");
// All HTML, CSS and JS come from the bundled loopback server. An upgrade
// keeps the same URLs, so Chromium's disk cache can otherwise mask a new UI.
app.commandLine.appendSwitch("disable-http-cache");
const smoke =
    !app.isPackaged &&
    env.COLDPILOT_SMOKE === "1" &&
    env.COLDPILOT_DEMO === "1",
  port = smoke ? 17857 : 17850,
  origin = "http://127.0.0.1:" + port,
  token = crypto.randomBytes(32).toString("hex");
let main,
  widget,
  tray,
  child,
  closing = false,
  tries = 0,
  ready = false;
function openWindow(small = false) {
  const w = new BrowserWindow({
    width: small ? 392 : 1280,
    height: small ? 600 : 830,
    minWidth: small ? 64 : 930,
    minHeight: small ? 64 : 620,
    frame: !small,
    alwaysOnTop: small,
    skipTaskbar: small,
    show: false,
    backgroundColor: small ? "#100f10" : "#0d1017",
    webPreferences: {
      backgroundThrottling: false,
      autoplayPolicy: small
        ? "no-user-gesture-required"
        : "document-user-activation-required",
      preload: path.join(__dirname, "preload.cjs"),
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  w.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  w.webContents.on("will-navigate", (e) => e.preventDefault());
  w.on("close", (e) => {
    if (!closing) {
      e.preventDefault();
      w.hide();
    }
  });
  w.loadURL(origin + (small ? "/?widget" : "/"));
  return w;
}
function show(page) {
  main?.show();
  main?.focus();
  if (page) main?.webContents.send("navigate", page);
}
function launch() {
  ready = false;
  const log = fs.openSync(path.join(dir("logs"), "sidecar.log"), "a");
  child = spawn(path.join(backend, "pilot.exe"), [], {
    windowsHide: true,
    cwd: root,
    stdio: ["pipe", "pipe", log],
    env: {
      ...env,
      OPENBLAS_NUM_THREADS: "1",
      COLD_PILOT_ROOT: root,
      COLDPILOT_WINDOWS_LINKS: JSON.stringify(installedLinks),
      COLD_PILOT_FRONTEND_DIR: path.join(__dirname, "frontend", "dist"),
      COLDPILOT_SESSION: token,
      BACKEND_PORT: String(port),
      COLDPILOT_SMOKE: smoke ? "1" : "",
    },
  });
  fs.closeSync(log);
  child.on("error", (e) => {
    dialog.showErrorBox("ColdPilot", e.message);
    child = null;
    app.quit();
  });
  child.stdout.on("data", (data) => {
    if (!data.toString().includes("COLDPILOT_READY")) return;
    ready = true;
    tries = 0;
    if (main) {
      main.reload();
      widget.reload();
      return;
    }
    main = openWindow();
    widget = openWindow(true);
    main.once("ready-to-show", () => main.show());
    tray = new Tray(
      nativeImage.createFromPath(path.join(__dirname, "tray.png")),
    );
    tray.setToolTip("ColdPilot");
    tray.setContextMenu(
      Menu.buildFromTemplate([
        { label: "Open ColdPilot", click: () => show() },
        {
          label: "Toggle widget",
          click: () => (widget.isVisible() ? widget.hide() : widget.show()),
        },
        { label: "Quit", click: () => app.quit() },
      ]),
    );
    tray.on("double-click", () => show());
    let pressedAt = 0;
    widget.webContents.on("before-input-event", (_, input) => {
      if (pressedAt && input.type === "keyUp" && input.code === "Space") {
        if (Date.now() - pressedAt > 350)
          widget.webContents.send("mic", "release");
        pressedAt = 0;
      }
    });
    globalShortcut.register("Control+Alt+Space", () => {
      if (pressedAt && Date.now() - pressedAt < 500) return;
      pressedAt = Date.now();
      widget.show();
      widget.focus();
      widget.webContents.send("mic", "press");
    });
  });
  child.on("exit", () => {
    ready = false;
    child = null;
    if (closing) return app.quit();
    if (++tries <= 3)
      setTimeout(() => {
        if (!closing) launch();
      }, 1500);
    else {
      dialog.showErrorBox(
        "ColdPilot",
        "Backend failed to start. Check logs/sidecar.log and port " +
          port +
          ".",
      );
      app.quit();
    }
  });
}
if (!app.requestSingleInstanceLock()) app.quit();
else {
  app.on("second-instance", () => show());
  app.on("before-quit", (e) => {
    closing = true;
    globalShortcut.unregisterAll();
    if (child) {
      e.preventDefault();
      child.stdin.end("quit\n");
      setTimeout(() => child?.kill(), 15000).unref();
    }
  });
  app.whenReady().then(() => {
    Menu.setApplicationMenu(null);
    const s = session.defaultSession;
    s.webRequest.onBeforeRequest((d, cb) =>
      cb({ cancel: !ready || !d.url.startsWith(origin + "/") }),
    );
    s.webRequest.onBeforeSendHeaders((d, cb) => {
      if (ready && d.url.startsWith(origin + "/"))
        d.requestHeaders["X-ColdPilot"] = token;
      cb({ requestHeaders: d.requestHeaders });
    });
    s.setPermissionRequestHandler((w, p, cb, d) =>
      cb(
        p === "media" &&
          d.mediaTypes?.every((t) => t === "audio") &&
          w.getURL().startsWith(origin + "/"),
      ),
    );
    ipcMain.handle("import-file", async (e, resume) => {
      if (!e.sender.getURL().startsWith(origin + "/")) return;
      const choice = await dialog.showOpenDialog({
        properties: ["openFile"],
        filters: [
          {
            name: "Documents",
            extensions: ["pdf", "docx", "txt", "md", "png", "jpg"],
          },
        ],
      });
      if (choice.canceled) return;
      const src = choice.filePaths[0];
      const folder = resume ? "resumes" : "attachments";
      const rel = path.join(folder, crypto.randomUUID(), path.basename(src));
      dir(path.dirname(rel));
      await fs.promises.copyFile(
        src,
        path.join(root, rel),
        fs.constants.COPYFILE_EXCL,
      );
      return rel;
    });
    ipcMain.on("control", (e, action, arg) => {
      if (!e.sender.getURL().startsWith(origin + "/")) return;
      if (action === "widget")
        widget.isVisible() ? widget.hide() : widget.show();
      if (action === "main") show(arg);
      if (action === "restart") {
        const target = path.join(arg, "ColdPilot.exe");
        if (app.isPackaged && fs.existsSync(target))
          app.relaunch({ execPath: target });
        else app.relaunch();
        app.quit();
      }
      if (action === "notify" && Notification.isSupported()) {
        const n = new Notification({
          title: arg.title,
          body: arg.summary || arg.body,
          silent: true,
        });
        n.on("click", () => show(["Inbox", arg.thread_id]));
        n.show();
      }
      if (action === "dock") {
        let a = screen.getDisplayMatching(widget.getBounds()).workArea;
        widget.setPosition(a.x + a.width - widget.getSize()[0], a.y + 32);
      }
      if (action === "collapse")
        widget.setSize(...(arg ? [70, 70] : [392, 600]));
      if (
        action === "mail-link" &&
        typeof arg === "string" &&
        arg.length <= 8192
      ) {
        let url;
        try {
          url = new URL(arg);
        } catch {
          return;
        }
        if (
          !["http:", "https:"].includes(url.protocol) ||
          url.username ||
          url.password
        )
          return;
        const response = dialog.showMessageBoxSync(
          BrowserWindow.fromWebContents(e.sender),
          {
            type: "question",
            title: "Open email link",
            message: "Open " + url.host + " in your browser?",
            detail: url.href,
            buttons: ["Cancel", "Open in browser"],
            defaultId: 0,
            cancelId: 0,
          },
        );
        if (response === 1) shell.openExternal(url.href);
      }
      if (action === "google-settings") {
        const pages = new Map([
          ["passwords", "https://myaccount.google.com/apppasswords"],
          ["audience", "https://console.cloud.google.com/auth/audience"],
          ["clients", "https://console.cloud.google.com/auth/clients"],
        ]);
        if (pages.has(arg)) shell.openExternal(pages.get(arg));
      }
      if (
        action === "oauth" &&
        new URL(arg).origin === "https://accounts.google.com"
      )
        shell.openExternal(arg);
    });
    launch();
  });
}
