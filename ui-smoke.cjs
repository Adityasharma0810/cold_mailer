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
      const capture = async (name) =>
        fs.writeFileSync(
          ".cache/" + name + ".png",
          (await wc.capturePage())
            .resize({ width: Math.min(1250, w.getSize()[0]) })
            .toPNG(),
        );
      await sleep(1100);
      await capture("gate");
      report(await js("document.body.innerText.slice(0,150)"));
      await js(
        'if(document.querySelector("[name=passphrase]")){document.querySelector("[name=passphrase]").value="isolated-pilot-tests";document.querySelector("form").requestSubmit()}',
      );
      await sleep(2100);
      const widgetWindow = BrowserWindow.getAllWindows().find(
        (win) => win !== w,
      );
      const widget = widgetWindow.webContents;
      widget.setAudioMuted(true);
      // A never-shown native window can suspend animation frames between paints.
      widgetWindow.showInactive();
      const runWidget = (code) => widget.executeJavaScript(code);
      async function checkOrb(mode) {
        await sleep(220);
        report(
          mode,
          await runWidget(
            "JSON.stringify([document.visibilityState,innerWidth,document.querySelector('canvas.orb').width])",
          ),
        );
        const frame = () =>
          runWidget("document.querySelector('canvas.orb').toDataURL()");
        const before = await frame();
        await sleep(430);
        const after = await frame();
        if (Math.min(before.length, after.length) < 1000 || before === after)
          throw Error(
            "No 3D motion in " +
              mode +
              " (" +
              before.length +
              ", " +
              after.length +
              ")",
          );
        report("Orb motion passed", mode);
      }
      const motion =
        "document.querySelector('[aria-label=\"Animations\"]').click()";
      if (await js('document.documentElement.dataset.motion==="off"'))
        await js(motion);
      if (await js('document.documentElement.dataset.theme==="light"'))
        await js('document.querySelector(".preferences button").click()');
      await checkOrb("expanded widget");
      await js(motion);
      await sleep(400);
      const snapshot = "document.querySelector('canvas.orb').toDataURL()";
      const still = await runWidget(snapshot);
      await sleep(400);
      if (
        still !== (await runWidget(snapshot)) ||
        (await js(
          'getComputedStyle(document.querySelector(".fly")).animationName!=="none"',
        ))
      )
        throw Error("Reduced motion");
      await js(motion);
      report("Reduced motion passed");
      await runWidget(
        "document.querySelector('[aria-label=\"Minimize orb\"]').click()",
      );
      await checkOrb("compact widget");
      await runWidget(
        "document.querySelector('[aria-label=\"Enlarge orb\"]').click()",
      );
      // A prior interrupted run may still have a demo notice playing.
      for (let retry = 0; retry < 24; retry++) {
        if (
          await runWidget(
            "!!document.querySelector('[aria-label=\"Preview reply voice\"]')",
          )
        )
          break;
        await sleep(200);
      }
      await runWidget(`
        window.clipEvents = [];
        const playClip = HTMLMediaElement.prototype.play;
        HTMLMediaElement.prototype.play = function () {
          this.addEventListener("ended", () => window.clipEvents.push(this.src), {once:true});
          return playClip.call(this);
        };
        document.querySelector('[aria-label="Preview reply voice"]').click();
      `);
      await sleep(3400);
      if (!(await runWidget("window.clipEvents[0]?.includes('reply-')")))
        throw Error("Preview failed");
      const toggle =
        "document.querySelector('[aria-label=\"Spoken reply alerts\"]')";

      async function checkVoice(on) {
        const label = on ? "Reply alerts on" : "Voice muted";
        for (let attempt = 0; attempt < 30; attempt++) {
          if (
            await runWidget(
              'document.body.innerText.includes("' +
                label +
                '") && !' +
                toggle +
                ".disabled",
            )
          )
            return;
          await sleep(200);
        }
        throw Error("Widget failed to show " + label);
      }
      if (await runWidget(toggle + '.getAttribute("aria-pressed")==="false"')) {
        await runWidget(toggle + ".click()");
      }
      await checkVoice(true);
      await sleep(300);
      fs.writeFileSync(
        ".cache/jarvis.png",
        (await widget.capturePage()).toPNG(),
      );
      await runWidget(toggle + ".click()");
      await checkVoice(false);
      await runWidget(toggle + ".click()");
      await checkVoice(true);
      // Insert two test notices into the isolated demo profile, with no SMTP or IMAP activity.
      require("child_process").execFileSync(
        ".venv/Scripts/python.exe",
        [
          "-c",
          `
import sqlite3, uuid
with sqlite3.connect(".cache/ui-test/data/coldpilot.db") as c:
    c.execute("DELETE FROM daily_stats WHERE account_id='chart-demo'")
    for i,(sent,replies) in enumerate([(42,11),(32,8),(37,12),(21,3),(29,9),(18,4),(11,2)]):
        c.execute("INSERT INTO daily_stats(day, account_id,sent,replies) VALUES(date('now',?), 'chart-demo', ?,?)", ("-%d day"%i,sent,replies))
    c.execute("UPDATE messages SET body_html=? WHERE id=(SELECT id FROM messages WHERE direction='in' AND thread_id IS NOT NULL ORDER BY date DESC LIMIT 1)", ("""<html><body><style>.x{color:red}</style><div style="display:none">Hidden preview</div><p>Hi Alex,</p><p>Thanks for sharing your work. Could we talk for <b>20 minutes on Thursday</b>?</p><ul><li>What time works for you?</li><li>When would you be able to start?</li></ul><p><a href="https://example.org/calendar">View available times</a></p><p>Best,<br>Maya</p><img src="https://example.org/pixel"><script>window.invalidMail=true</script></body></html>""",))
    for _ in range(2):
        mid = uuid.uuid4().hex
        c.execute("INSERT INTO messages(id,message_id,direction,created_at,reply_notice,is_read) VALUES (?,?,'in',datetime('now'),1,0)", (mid,mid))
      `,
        ],
        { windowsHide: true },
      );
      await runWidget(
        "document.querySelector('[aria-label=\"Collapse widget\"]').click()",
      );
      await sleep(900);
      await checkOrb("collapsed widget");
      fs.writeFileSync(
        ".cache/bubble.png",
        (await widget.capturePage()).toPNG(),
      );
      await sleep(7700);
      report(
        "Widget state before expanding",
        await runWidget(
          'JSON.stringify([innerWidth, document.querySelector(".bubble-orb")?.ariaLabel,window.clipEvents?.length])',
        ),
      );
      await runWidget(
        "document.querySelector('[aria-label=\"Expand JARVIS\"]').click()",
      );
      if (
        !(await runWidget(
          "window.clipEvents.length===2 && window.clipEvents[1]?.includes('replies-')",
        ))
      )
        throw Error("Grouped announcement failed");
      report("JARVIS preview, mute and collapsed reply playback passed");
      widgetWindow.hide();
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
        if (!i) {
          await js("document.querySelector('[title=Refresh]').click()");
          await sleep(1700);
          await capture("home");
          await js('document.querySelector(".plot-point").focus()');
          if (!(await js('!!document.querySelector(".readout")')))
            throw Error("Chart tooltip");
          await js(
            'document.querySelector(".segments button:last-child").click()',
          );
          await sleep(350);
          if (await js('document.querySelectorAll(".plot-point").length!==14'))
            throw Error("Chart range");
          await js('document.querySelector(".preferences button").click()');
          await sleep(850);
          await capture("light");
          await js('document.querySelector(".preferences button").click()');
          await js(
            'window.dispatchEvent(new KeyboardEvent("keydown",{key:"k",ctrlKey:true}))',
          );
          await sleep(320);
          if (
            !(await js(
              'document.querySelector("dialog[open] input")===document.activeElement',
            ))
          )
            throw Error("Quick navigation");
          await capture("jump");
          await js('document.querySelector(".jump-bar button").click()');
          const size = w.getSize();
          w.setSize(945, 665);
          await sleep(500);
          if (await js("document.documentElement.scrollWidth > innerWidth"))
            throw Error("Compact dashboard overflow");
          await capture("compact");
          w.setSize(...size);
          report("Dashboard controls passed");
        }
        if (i === 1) {
          await capture("mail");
          await js('document.querySelector(".conversation").click()');
          await sleep(950);
          if (
            !(await js(
              'document.querySelector(".mail-body strong")?.innerText.includes("20 minutes") && !!document.querySelector(".mail-link") && !window.invalidMail && !document.querySelector(".mail-body img,.mail-body script") && !document.body.innerText.includes("Hidden preview")',
            ))
          )
            throw Error("Mail rendering");
          await capture("reader");
          await js(
            'document.querySelector(".reader-options button:last-child").click()',
          );
          await sleep(150);
          if (
            !(await js(
              'document.querySelector(".mail-body.plain")?.innerText.length>10',
            ))
          )
            throw Error("Plain text");
          await js('document.querySelector(".back-mail").click()');
          await sleep(250);
          report("Mail reader and plain text passed");
        }
        if (i === 7) await capture("assistant");
        if (i === 9) await capture("accounts");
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
