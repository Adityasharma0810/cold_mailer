const { contextBridge, ipcRenderer } = require("electron");
contextBridge.exposeInMainWorld("desktop", {
  importFile: (resume) => ipcRenderer.invoke("import-file", resume),
  control: (a, b) => ipcRenderer.send("control", a, b),
  listen: (a, fn) => {
    if (!["navigate", "mic"].includes(a)) return;
    const f = (_, v) => fn(v);
    ipcRenderer.on(a, f);
    return () => ipcRenderer.removeListener(a, f);
  },
});
