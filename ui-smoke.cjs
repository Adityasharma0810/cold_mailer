const { app, BrowserWindow } = require("electron"),
  fs = require("fs");
process.env.COLDPILOT_SMOKE = "1";
process.env.COLD_PILOT_DISABLE_AUDIT_BASELINE = "1";
process.env.COLD_PILOT_NO_BACKGROUND = "1";
process.env.COLDPILOT_DEMO = "1";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
fs.writeFileSync(".cache/ui.log", "");
const report = (...args) =>
  fs.appendFileSync(".cache/ui.log", args.join(" ") + "\n");
app.on("browser-window-created", (_, w) => {
  const wc = w.webContents;
  wc.on("console-message", (event, v, message) =>
    report(event.message || message || v),
  );
  wc.once("did-finish-load", async () => {
    if (w.getMinimumSize()[0] < 100) return;
    try {
      const js = (s) => wc.executeJavaScript(s);
      await sleep(1100);
      report(await js("document.body.innerText.slice(0,150)"));
      await js(
        'if(document.querySelector("[name=passphrase]")){document.querySelector("[name=passphrase]").value="isolated-pilot-tests";document.querySelector("form").requestSubmit()}',
      );
      await sleep(2100);
      for (let i = 0; i < 14; i++) {
        await js(
          'document.querySelectorAll("aside button")[' + i + "].click()",
        );
        await sleep(750);
        const out = await js(
          'document.querySelector("main")?.innerText.slice(0,165)',
        );
        report(
          i,
          out || "FAIL",
          await js('document.querySelector(".toast")?.innerText||""'),
        );
        if (!i)
          fs.writeFileSync(
            ".cache/home.png",
            (await wc.capturePage()).resize({ width: 860 }).toPNG(),
          );
      }
      await js('document.querySelectorAll("aside button")[7].click()');
      await sleep(700);
      await js('document.querySelector(".history button")?.click()');
      await sleep(1600);
      report(
        "Chat:",
        await js('document.querySelector(".history")?.innerText.slice(-170)'),
      );
      report(
        "Widget:",
        await BrowserWindow.getAllWindows()
          .find((win) => win !== w)
          .webContents.executeJavaScript(
            "document.body.innerText.slice(0,180)",
          ),
      );
      report("DONE");
    } catch (e) {
      report("ERROR", e.stack);
    }
    app.quit();
  });
});
setTimeout(() => {
  report("TIMEOUT");
  app.quit();
}, 65000).unref();
require("./desktop.cjs");
