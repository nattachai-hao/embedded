// DOM-level check of the viewer's contract: telemetry render, caps feature
// detection, offline state, AI badge, the exact cmds each control sends, and
// the two auth modes the page picks from GET /health (the viewer carries no
// token box or token field in either mode — cmds ride the login session).
// Uses a fake WebSocket and a fake fetch, so no browser is needed.
//
//   npm i jsdom@25   (in any scratch dir with this script on NODE_PATH)
//   node tools/viewer_dom_test.js
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");

const HTML = fs.readFileSync(path.join(__dirname, "..", "app", "viewer.html"), "utf8");
const SETTINGS_HTML = fs.readFileSync(path.join(__dirname, "..", "app", "settings.html"), "utf8");

// location.href = "/login" is intentionally unimplemented in jsdom; keep that
// expected "not implemented: navigation" out of the report.
const vc = new VirtualConsole();
vc.on("jsdomError", (e) => {
  if (!String(e.message).includes("Not implemented: navigation")) console.error(e);
});

let checks = 0;
let fails = 0;
function ok(label, cond, detail) {
  checks++;
  if (cond) console.log("PASS  " + label + (detail ? "  [" + detail + "]" : ""));
  else { fails++; console.log("FAIL  " + label + "  [" + detail + "]"); }
}

function build(html, authOn, opts = {}) {
  const dom = new JSDOM(html, {
    url: "https://env-gw.example/",
    runScripts: "dangerously",
    pretendToBeVisual: true,
    virtualConsole: vc,
    beforeParse(window) {
      // jsdom has no confirm(); the Clear button must proceed.
      window.confirm = () => true;
      window.__gets = [];
      window.__posts = [];
      // Mutable state object shared by GET and POST, like the real gateway's
      // notifier: a POST flips configured for later GETs in the same build.
      const state = Object.assign({ configured: false, hint: "" }, opts.status);
      window.fetch = (input, init) => {
        const url = String(input);
        if (url === "/health") {
          return Promise.resolve({ status: 200, json: () => Promise.resolve({ auth: authOn }) });
        }
        if (url === "/settings/notify") {
          const method = (init && init.method) || "GET";
          if (method === "GET") {
            window.__gets.push(url);
            return Promise.resolve({ status: 200, json: () => Promise.resolve(state) });
          }
          const body = JSON.parse(init.body);
          window.__posts.push({ target: url, url: body.url });
          state.configured = !!body.url;
          state.hint = body.url ? "…abcd" : "";
          return Promise.resolve({
            status: 200,
            json: () => Promise.resolve(Object.assign({ ok: true }, state)),
          });
        }
        if (url === "/settings/notify/test") {
          window.__posts.push({ target: url });
          return Promise.resolve({
            status: 200,
            json: () => Promise.resolve({ ok: true, detail: "delivered" }),
          });
        }
        return Promise.resolve({ status: 404, json: () => Promise.resolve({}) });
      };
      class FakeWS {
        constructor(url) {
          this.url = url;
          this.readyState = 1;
          this.onopen = this.onclose = this.onerror = this.onmessage = null;
          window.__sockets = window.__sockets || [];
          window.__sockets.push(this);
          setTimeout(() => this.onopen && this.onopen(), 0);
        }
        send(data) { window.__sent = window.__sent || []; window.__sent.push(JSON.parse(data)); }
        close() { this.readyState = 3; }
      }
      FakeWS.OPEN = 1;
      window.WebSocket = FakeWS;
      window.__emit = (obj) => {
        const ws = (window.__sockets || [])[0];
        if (ws && ws.onmessage) ws.onmessage({ data: JSON.stringify(obj) });
      };
      window.__close = (code) => {
        const ws = (window.__sockets || [])[0];
        if (ws && ws.onclose) ws.onclose({ code });
      };
    },
  });
  return dom.window;
}

const w = build(HTML, false);            // legacy gateway: auth:false from /health
const $ = (id) => w.document.getElementById(id);
const baseTelemetry = {
  type: "telemetry", mq135: 2450, mqScore: 82, mqLevel: "Good", soundDb: 41.2,
  soundDetected: true,
  fanMode: "auto", fanPercent: 0, board1Online: true,
  temperature: 31.5, humidity: 62, pir: 1, lux: 1,
};

setTimeout(() => {
  ok("viewer opens /ws/viewer", w.__sockets[0].url.endsWith("/ws/viewer"), w.__sockets[0].url);
  ok("no token box in the viewer (legacy gateway either)",
     $("tokenRow") === null && $("tokenState") === null && $("token") === null, "");
  ok("legacy gateway warns browser commands have no session",
     $("log").textContent.includes("gateway login disabled"), $("log").textContent.split("\n").slice(0, 2).join(" / "));
  ok("legacy mode hides Log out", $("logoutBtn").style.display === "none", $("logoutBtn").style.display);

  // ---- webhook settings live on the dedicated /settings page now ----------
  ok("the dashboard has no inline webhook card",
     $("whSave") === null && $("whUrl") === null && $("whState") === null, "");
  const settingsLink = [...w.document.querySelectorAll(".nav a")]
    .find((a) => a.getAttribute("href") === "/settings");
  ok("sidebar links to the /settings page", !!settingsLink
     && settingsLink.textContent.includes("Discord webhook"),
     settingsLink && settingsLink.textContent.trim());

  // 2.0.0: fw shown, no TURBO
  w.__emit({ ...baseTelemetry, fw: "2.0.0" });
  ok("firmware row shows 2.0.0", $("fw2Row").textContent === "2.0.0", $("fw2Row").textContent);
  ok("no caps -> TURBO hidden", $("turboBtn").style.display === "none", $("turboBtn").style.display);
  ok("temperature tile renders", $("temperature").textContent.startsWith("31.5"), $("temperature").textContent);
  // Light headline: Board 1's digital-DO state (lux wire field 1.0/0.0).
  ok("light tile headline ON (1.0)", $("lux").textContent === "ON", $("lux").textContent);
  ok("ON headline is warm", $("lux").classList.contains("loud") && !$("lux").classList.contains("noloud"),
     $("lux").className);
  ok("no light sparkline (ON/OFF tile)", w.document.querySelector(".spark.lux") === null, "");
  w.__emit({ ...baseTelemetry, fw: "2.0.0", lux: 0.0 });
  ok("light tile headline OFF (0.0)", $("lux").textContent === "OFF", $("lux").textContent);
  ok("OFF headline is dim", $("lux").classList.contains("noloud") && !$("lux").classList.contains("loud"),
     $("lux").className);
  // Old numeric firmware/history frames (real lux values) still render.
  w.__emit({ ...baseTelemetry, fw: "2.0.0", lux: 180 });
  ok("old numeric lux renders as the raw value", $("lux").textContent === "180 lx", $("lux").textContent);
  // lux null (Board 1 offline) must stay a dash, never "OFF" (Number(null) === 0).
  w.__emit({ ...baseTelemetry, fw: "2.0.0", lux: null });
  ok("lux null -> dash, not OFF", $("lux").textContent === "—" && !$("lux").classList.contains("noloud"),
     $("lux").textContent + " / " + $("lux").className);
  // Boolean producers map too.
  w.__emit({ ...baseTelemetry, fw: "2.0.0", lux: true });
  ok("light tile reads boolean true as ON", $("lux").textContent === "ON", $("lux").textContent);
  w.__emit({ ...baseTelemetry, fw: "2.0.0", lux: false });
  ok("light tile reads boolean false as OFF", $("lux").textContent === "OFF", $("lux").textContent);
  w.__emit({ ...baseTelemetry, fw: "2.0.0", lux: 1 });
  // Sound headline: binary loud state from the KY-037 DO field.
  ok("sound tile headline LOUD (true)", $("soundDb").textContent === "LOUD", $("soundDb").textContent);
  ok("LOUD headline is warm", $("soundDb").classList.contains("loud") && !$("soundDb").classList.contains("noloud"),
     $("soundDb").className);
  ok("sub-line shows the dB estimate", $("soundDo").textContent === "41.2 dB est", $("soundDo").textContent);
  w.__emit({ ...baseTelemetry, fw: "2.0.0", soundDetected: false });
  ok("sound tile headline NOT LOUD", $("soundDb").textContent === "NOT LOUD", $("soundDb").textContent);
  ok("NOT LOUD headline is dim", $("soundDb").classList.contains("noloud") && !$("soundDb").classList.contains("loud"),
     $("soundDb").className);
  // Field absent (old firmware / history frames): dB stays the headline, sub describes it.
  const { soundDetected: _drop, ...noSoundDo } = baseTelemetry;
  w.__emit({ ...noSoundDo, fw: "2.0.0" });
  ok("sound tile falls back to dB headline without the field",
     $("soundDb").textContent === "41.2 dB", $("soundDb").textContent);
  ok("fallback headline has no loud styling",
     !$("soundDb").classList.contains("loud") && !$("soundDb").classList.contains("noloud"),
     $("soundDb").className);
  ok("fallback sub-line reads dB est", $("soundDo").textContent === "dB est", $("soundDo").textContent);
  // Producers may ship 0/1 instead of booleans; the headline reads them too.
  w.__emit({ ...baseTelemetry, fw: "2.0.0", soundDetected: 1 });
  ok("sound tile reads numeric 1 as LOUD", $("soundDb").textContent === "LOUD", $("soundDb").textContent);
  w.__emit({ ...baseTelemetry, fw: "2.0.0", soundDetected: 0 });
  ok("sound tile reads numeric 0 as NOT LOUD", $("soundDb").textContent === "NOT LOUD", $("soundDb").textContent);
  // No DO field and no dB either: dash placeholders in both slots.
  w.__emit({ ...noSoundDo, fw: "2.0.0", soundDb: undefined });
  ok("no field and no dB -> dash headline + sub",
     $("soundDb").textContent === "—" && $("soundDo").textContent === "—",
     $("soundDb").textContent + " / " + $("soundDo").textContent);
  // NOT LOUD with no dB: headline still binary, sub takes the dash.
  w.__emit({ ...baseTelemetry, fw: "2.0.0", soundDetected: false, soundDb: undefined });
  ok("NOT LOUD with no dB -> dash sub-line", $("soundDo").textContent === "—", $("soundDo").textContent);
  w.__emit({ ...baseTelemetry, fw: "2.0.0", soundDetected: true });
  ok("board1 dot online", $("b1Text").textContent === "Board 1 online", $("b1Text").textContent);

  // Each board's firmware is its own badge, sourced from that board's hello.
  w.__emit({ type: "status", board2: true, board1: true, fw: "2.0.0", fw1: "1.0.0" });
  ok("fw2 badge from board2 status", $("fw2Row").textContent === "2.0.0", $("fw2Row").textContent);
  ok("fw1 badge from board1 status", $("fw1Row").textContent === "1.0.0", $("fw1Row").textContent);

  // Older board1 build: online but its hello has no fw -> degrade to "—".
  w.__emit({ type: "status", board2: true, board1: true, fw: "2.0.0" });
  ok("board1 without fw shows —", $("fw1Row").textContent === "—", $("fw1Row").textContent);

  // Board 1 dropping clears only its own badge; Board 2's stays live.
  w.__emit({ type: "status", board2: true, board1: false, fw: "2.1.0", fw1: "1.0.0" });
  ok("board1 offline -> fw1 —", $("fw1Row").textContent === "—", $("fw1Row").textContent);
  ok("board2 online -> fw2 stays", $("fw2Row").textContent === "2.1.0", $("fw2Row").textContent);

  // 2.1.0: caps turbo -> button appears without reload
  w.__emit({ ...baseTelemetry, fw: "2.1.0", caps: "turbo" });
  ok("caps:turbo -> TURBO shown", $("turboBtn").style.display === "", $("turboBtn").style.display || '""');
  ok("firmware row shows 2.1.0", $("fw2Row").textContent === "2.1.0", $("fw2Row").textContent);

  $("turboBtn").dispatchEvent(new w.MouseEvent("click", { bubbles: true }));
  const sentTurbo = (w.__sent || []).find((m) => m.mode === "turbo");
  ok("TURBO click sends mode:turbo", !!sentTurbo, JSON.stringify(sentTurbo));

  $("autoBtn").dispatchEvent(new w.MouseEvent("click", { bubbles: true }));
  const sentAuto = (w.__sent || []).slice(-1)[0];
  ok("AUTO click sends mode:auto", sentAuto && sentAuto.mode === "auto", JSON.stringify(sentAuto));

  $("speed").value = "75";
  $("sendSpeed").dispatchEvent(new w.MouseEvent("click", { bubbles: true }));
  const sentSpeed = (w.__sent || []).slice(-1)[0];
  ok("slider sends speed:75", sentSpeed && sentSpeed.speed === 75, JSON.stringify(sentSpeed));

  // instant OTA check: rides the same socket, bare in both auth modes
  ok("check-for-update button renders", !!$("otaBtn"), $("otaBtn") && $("otaBtn").textContent);
  ok("ota button enabled while board2 online", $("otaBtn").disabled === false, String($("otaBtn").disabled));
  $("otaBtn").dispatchEvent(new w.MouseEvent("click", { bubbles: true }));
  const sentOta = (w.__sent || []).slice(-1)[0];
  ok("legacy ota click sends bare type:cmd op:ota (no token field)",
     sentOta && sentOta.type === "cmd" && sentOta.op === "ota" && !("token" in sentOta),
     JSON.stringify(sentOta));
  ok("ota click carries no fan fields",
     sentOta && sentOta.mode === undefined && sentOta.speed === undefined, JSON.stringify(sentOta));
  w.__emit({ type: "ack", op: "ota", ok: true });
  ok("ota ack logged", $("log").textContent.includes("update check ok"), $("log").textContent.split("\n")[0]);

  // rollback: caps gone, button gone
  w.__emit({ ...baseTelemetry, fw: "2.0.0" });
  ok("rollback -> TURBO hidden again", $("turboBtn").style.display === "none", $("turboBtn").style.display);

  w.__emit({ type: "ack", ok: false, error: "bad fan cmd" });
  ok("ack error logged", $("log").textContent.includes("bad fan cmd"), $("log").textContent.split("\n")[0]);

  w.__emit({ ...baseTelemetry, aiDecision: "on", aiConfidence: 0.9959, fw: "2.1.0" });
  ok("AI badge shows verdict", $("aiText").textContent.includes("FAN_ON"), $("aiText").textContent);
  w.__emit({ ...baseTelemetry, aiDecision: "fallback", fw: "2.1.0" });
  ok("AI fallback badge", $("aiText").textContent.includes("threshold mode"), $("aiText").textContent);

  w.__emit({ type: "status", board2: false, board1: false });
  ok("status board2:false -> offline banner", $("offline").classList.contains("show"), $("offline").className);
  ok("offline clears TURBO", $("turboBtn").style.display === "none", $("turboBtn").style.display);
  ok("offline disables ota button", $("otaBtn").disabled === true, String($("otaBtn").disabled));
  ok("offline clears fw2 badge", $("fw2Row").textContent === "—", $("fw2Row").textContent);
  ok("offline clears fw1 badge", $("fw1Row").textContent === "—", $("fw1Row").textContent);

  w.__emit({ type: "status", board2: true, board1: true, fw: "2.0.0", fw1: "1.0.0" });
  w.__emit({ ...baseTelemetry, fw: "2.0.0" });
  ok("telemetry clears offline banner", !$("offline").classList.contains("show"), $("offline").className);
  ok("reconnect restores both badges", $("fw2Row").textContent === "2.0.0" && $("fw1Row").textContent === "1.0.0",
     $("fw2Row").textContent + " / " + $("fw1Row").textContent);
  ok("reconnect enables ota button", $("otaBtn").disabled === false, String($("otaBtn").disabled));

  // ---- login mode: no token UI, and cmds are sent bare --------------------
  const wa = build(HTML, true, { status: { configured: true, hint: "…abcd" } });
  const $a = (id) => wa.document.getElementById(id);
  const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));
  setTimeout(async () => {
    ok("auth mode has no token box either", $a("tokenRow") === null && $a("tokenState") === null, "");
    ok("auth mode shows Log out", $a("logoutBtn").style.display === "", $a("logoutBtn").style.display);
    ok("auth mode note describes the login", $a("authNote").textContent.includes("login"),
       $a("authNote").textContent.trim().slice(0, 40));

    // Retained-history charts: seed 1200 samples (40 min at 2 s spacing,
    // temperature == index) the way the gateway's history frame arrives.
    const tEnd = Date.now();
    const samples = [];
    for (let i = 0; i < 1200; i++) {
      samples.push([tEnd - (1199 - i) * 2000, {
        ...baseTelemetry, temperature: i, board1Online: (i % 100) < 50,
      }]);
    }
    wa.__emit({ type: "history", samples });
    const sparkTemp = wa.document.querySelector(".spark.temp");
    const sparkLine = wa.document.querySelector(".spark.temp path.line");
    ok("seeded history draws the temperature sparkline",
       (sparkLine.getAttribute("d") || "").length > 1000, (sparkLine.getAttribute("d") || "").length);
    const tipVal = () => {
      const m = $a("sparkTip").textContent.match(/([\d.]+) °C/);
      return m ? Number(m[1]) : null;
    };
    sparkTemp.getBoundingClientRect = () =>
      ({ left: 0, top: 0, right: 100, bottom: 34, width: 100, height: 34 });
    const hoverAt = (x) => sparkTemp.dispatchEvent(
      new wa.MouseEvent("pointermove", { clientX: x, clientY: 10, bubbles: true }));
    hoverAt(0);   // 5m default window: left edge is 300 s before the newest sample
    ok("hover reads the value 5m back", tipVal() === 1049, $a("sparkTip").textContent);
    ok("hover shows the tooltip", $a("sparkTip").classList.contains("show"), $a("sparkTip").textContent);
    ok("hover marks the crosshair line",
       wa.document.querySelector(".spark.temp line.hover").getAttribute("class") === "hover on",
       wa.document.querySelector(".spark.temp line.hover").getAttribute("x1"));
    hoverAt(50);  // middle of the 5m window: 150 s before the newest sample
    ok("hover midpoint value", tipVal() === 1124, $a("sparkTip").textContent);
    sparkTemp.dispatchEvent(new wa.KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true }));
    ok("ArrowLeft walks one sample back", tipVal() === 1123, $a("sparkTip").textContent);
    sparkTemp.dispatchEvent(new wa.MouseEvent("pointerleave", { bubbles: true }));
    ok("pointerleave hides the tooltip", !$a("sparkTip").classList.contains("show"), "");

    const win30 = wa.document.querySelector('button[data-window="1800000"]');
    win30.dispatchEvent(new wa.MouseEvent("click", { bubbles: true }));
    ok("30m window button pressed", win30.getAttribute("aria-pressed") === "true"
       && wa.document.querySelector('button[data-window="300000"]').getAttribute("aria-pressed") === "false", "");
    hoverAt(0);   // 30m back: retention boundary, the 40-min-old samples are gone
    const oldest = tipVal();
    ok("oldest retained value is ~30m back, not the first ever sent",
       oldest !== null && oldest > 200 && oldest < 400, $a("sparkTip").textContent);
    hoverAt(50);
    ok("30m midpoint value", tipVal() === 749, $a("sparkTip").textContent);

    const b1Bars = wa.document.querySelectorAll("#barsB1 i");
    ok("health row renders 60 buckets over the window", b1Bars.length === 60, String(b1Bars.length));
    ok("health buckets keep a past board1 dropout visible",
       wa.document.querySelectorAll("#barsB1 i.bad").length > 0, "");
    // The bars are rebuilt every second, so the read-out must be the shared
    // custom tooltip (a native title would be destroyed before appearing).
    const barsB1 = wa.document.querySelector("#barsB1");
    barsB1.getBoundingClientRect = () =>
      ({ left: 0, top: 0, right: 100, bottom: 24, width: 100, height: 24 });
    barsB1.dispatchEvent(new wa.MouseEvent("pointermove", { clientX: 5, clientY: 10, bubbles: true }));
    ok("health hover shows the custom tooltip with span + counts",
       $a("sparkTip").classList.contains("show")
       && $a("sparkTip").textContent.startsWith("Board 1 · sensors · ")
       && /–/.test($a("sparkTip").textContent)
       && /ok \d+s/.test($a("sparkTip").textContent)
       && /bad \d+s/.test($a("sparkTip").textContent),
       $a("sparkTip").textContent);
    barsB1.dispatchEvent(new wa.MouseEvent("pointerleave", { bubbles: true }));
    ok("health pointerleave hides the tooltip", !$a("sparkTip").classList.contains("show"), "");

    wa.__emit({ ...baseTelemetry, fw: "2.1.0", caps: "turbo" });
    $a("autoBtn").dispatchEvent(new wa.MouseEvent("click", { bubbles: true }));
    const bare = (wa.__sent || []).slice(-1)[0];
    ok("auth-mode cmd has no token field", bare && bare.type === "cmd" && !("token" in bare),
       JSON.stringify(bare));
    ok("auth-mode cmd keeps its payload", bare && bare.mode === "auto", JSON.stringify(bare));

    $a("otaBtn").dispatchEvent(new wa.MouseEvent("click", { bubbles: true }));
    const bareOta = (wa.__sent || []).slice(-1)[0];
    ok("auth-mode ota click needs no saved token",
       bareOta && bareOta.op === "ota" && !("token" in bareOta), JSON.stringify(bareOta));

    wa.__close(4001);
    ok("close 4001 logs session expiry", $a("log").textContent.includes("session expired"),
       $a("log").textContent.split("\n")[0]);

    // ---- dedicated /settings page (login gateway): status, save, test, clear
    const ws1 = build(SETTINGS_HTML, true, { status: { configured: true, hint: "…abcd" } });
    const $s = (id) => ws1.document.getElementById(id);
    const navLabels = (doc) => [...doc.querySelectorAll(".nav a")].map((a) => a.textContent.trim());
    ok("settings sidebar matches the dashboard sidebar",
       JSON.stringify(navLabels(ws1.document)) === JSON.stringify(navLabels(w.document)),
       JSON.stringify(navLabels(ws1.document)));
    setTimeout(async () => {
      ok("settings page fetches webhook status",
         (ws1.__gets || []).includes("/settings/notify"), JSON.stringify(ws1.__gets || []));
      ok("settings state shows configured",
         $s("whState").textContent.includes("configured"), $s("whState").textContent);
      ok("test + clear enabled when configured",
         !$s("whTest").disabled && !$s("whClear").disabled, "");
      ok("save starts disabled with an empty input", $s("whSave").disabled, "");
      ok("logout shown on the settings page", $s("logoutBtn").style.display === "", "");

      $s("whUrl").value = "https://discord.com/api/webhooks/123/abcd";
      $s("whUrl").dispatchEvent(new ws1.Event("input", { bubbles: true }));
      ok("typing enables Save", !$s("whSave").disabled, "");
      $s("whSave").dispatchEvent(new ws1.MouseEvent("click", { bubbles: true }));
      await tick();
      const saved = (ws1.__posts || []).find((p) => p.target === "/settings/notify" && p.url);
      ok("Save posts the typed URL",
         saved && saved.url === "https://discord.com/api/webhooks/123/abcd", JSON.stringify(saved));
      ok("input cleared after save", $s("whUrl").value === "", "");
      ok("save disabled again after save", $s("whSave").disabled, "");
      ok("state shows the masked hint",
         $s("whState").textContent.includes("ends …abcd"), $s("whState").textContent);

      $s("whTest").dispatchEvent(new ws1.MouseEvent("click", { bubbles: true }));
      await tick();
      ok("test click posts to the test endpoint",
         (ws1.__posts || []).some((p) => p.target === "/settings/notify/test"), "");
      ok("test result shown", $s("whState").textContent.includes("test delivered ✓"),
         $s("whState").textContent);

      $s("whClear").dispatchEvent(new ws1.MouseEvent("click", { bubbles: true }));
      await tick();
      const cleared = (ws1.__posts || []).filter((p) => p.target === "/settings/notify").pop();
      ok("Clear posts an empty url", cleared && cleared.url === "", JSON.stringify(cleared));
      ok("state back to not configured", $s("whState").textContent === "not configured",
         $s("whState").textContent);
      ok("test + clear disabled after clear",
         $s("whTest").disabled && $s("whClear").disabled, "");

      // Legacy gateway: the settings page is read-only, no status fetch.
      const ws0 = build(SETTINGS_HTML, false);
      const $s0 = (id) => ws0.document.getElementById(id);
      setTimeout(() => {
        ok("legacy settings page shows the read-only note",
           $s0("offlineNote").classList.contains("show"), $s0("offlineNote").className);
        ok("legacy settings state says read-only",
           $s0("whState").textContent.includes("read-only"), $s0("whState").textContent);
        ok("legacy settings controls all disabled",
           $s0("whSave").disabled && $s0("whTest").disabled && $s0("whClear").disabled, "");
        ok("legacy settings page never fetches status",
           (ws0.__gets || []).length === 0, JSON.stringify(ws0.__gets || []));

        // ---- history replay: a stale retained block must not be painted as
        // recent. board2 offline > 30 min leaves the gateway's retention with
        // a hole; shifting it to "now" fabricated an AI outage that had
        // actually ended long before (seen live 2026-12-06 13:37).
        const wl = build(HTML, true);
        const $l = (id) => wl.document.getElementById(id);
        setTimeout(() => {
          const gapMin = 53.5, tailMin = 6, blockMin = 30;
          const newest = Date.now() - gapMin * 60000;
          const stale = [];
          for (let ms = newest - blockMin * 60000 + 1000; ms <= newest; ms += 1000) {
            const age = (newest - ms) / 60000;
            stale.push([ms, { type: "telemetry", mq135: 1600, mqScore: 100,
              mqLevel: "Good", soundDb: 55, fanMode: "auto", fanPercent: 0,
              aiDecision: age < tailMin ? "fallback" : "off", aiConfidence: 0.99,
              board1Online: true, temperature: 24.8, humidity: 58, pir: 0, lux: 100 }]);
          }
          wl.__emit({ type: "history", samples: stale });

          const d = JSON.parse(wl.eval(`JSON.stringify({
            n: series.ai.length, last: series.ai[series.ai.length - 1].t,
            now: Date.now() })`));
          ok("stale replay keeps true timestamps (newest stays ~53 min old)",
             Math.abs(d.now - d.last - gapMin * 60000) < 5000,
             `newest ${((d.now - d.last) / 60000).toFixed(1)} min old, want ${gapMin}`);

          // Live data after the replay: the stale block is all >30 min old,
          // so the sliding retention drops it and the row shows only real,
          // current state — no amber carried to the live edge (under the old
          // shift the whole row stayed warn).
          wl.__emit({ ...baseTelemetry, fw: "2.1.0", aiDecision: "off", aiConfidence: 0.99 });
          wl.eval("pushBars(); 0");
          const bars = [...$l("barsAi").children];
          const blanks = bars.filter((b) => !b.className).length;
          const warnBars = bars.filter((b) => b.className === "warn").length;
          const okBars = bars.filter((b) => b.className === "ok").length;
          ok("stale block does not glue to the live edge (row not full)", blanks > 0,
             `${blanks}/${bars.length} blank buckets`);
          ok("no amber fabricated at the live edge",
             warnBars === 0 && okBars >= 1, `warn ${warnBars}, ok ${okBars}`);

          // A gateway clock ahead of the browser is still pulled back to now.
          const wf = build(HTML, true);
          setTimeout(() => {
            const nf = Date.now() + 90000;
            const fut = [];
            for (let ms = nf - 60000; ms <= nf; ms += 1000) {
              fut.push([ms, { type: "telemetry", mq135: 1600, mqScore: 100,
                mqLevel: "Good", soundDb: 55, fanMode: "auto", fanPercent: 0,
                aiDecision: "off", aiConfidence: 0.99, board1Online: true,
                temperature: 24.8, humidity: 58, pir: 0, lux: 100 }]);
            }
            wf.__emit({ type: "history", samples: fut });
            const df = JSON.parse(wf.eval(`JSON.stringify({
              last: series.ai[series.ai.length - 1].t, now: Date.now() })`));
            ok("future-skewed replay is clamped to now",
               Math.abs(df.now - df.last) < 1500,
               `newest ${((df.now - df.last) / 1000).toFixed(1)}s from now`);

            // A current replay still seeds and renders normally.
            const wcur = build(HTML, true);
            setTimeout(() => {
              const nc = Date.now();
              const cur = [];
              for (let ms = nc - 120000; ms <= nc; ms += 1000) {
                cur.push([ms, { type: "telemetry", mq135: 1600, mqScore: 100,
                  mqLevel: "Good", soundDb: 55, fanMode: "auto", fanPercent: 0,
                  aiDecision: "off", aiConfidence: 0.99, board1Online: true,
                  temperature: 24.8, humidity: 58, pir: 0, lux: 100 }]);
              }
              wcur.__emit({ type: "history", samples: cur });
              const okBars = [...wcur.document.getElementById("barsAi").children]
                .filter((b) => b.className === "ok").length;
              ok("current replay still paints the row", okBars > 50,
                 `${okBars}/60 ok buckets`);
              ok("current replay never lands in the future",
                 JSON.parse(wcur.eval(
                   "JSON.stringify(series.ai[series.ai.length - 1].t)")) <= Date.now() + 50,
                 "");

              console.log(`\n${checks - fails}/${checks} checks passed`);
              process.exit(fails ? 1 : 0);
            }, 50);
          }, 50);
        }, 50);
      }, 100);
    }, 100);
  }, 100);
}, 100);
