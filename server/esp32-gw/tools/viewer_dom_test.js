// DOM-level check of the viewer's contract: telemetry render, caps feature
// detection, offline state, AI badge, and the exact cmds each control sends.
// Uses a fake WebSocket, so no browser is needed.
//
//   npm i jsdom@25   (in any scratch dir with this script on NODE_PATH)
//   node tools/viewer_dom_test.js
const fs = require("fs");
const path = require("path");
const { JSDOM } = require("jsdom");

const HTML = fs.readFileSync(path.join(__dirname, "..", "app", "viewer.html"), "utf8");

let checks = 0;
let fails = 0;
function ok(label, cond, detail) {
  checks++;
  if (cond) console.log("PASS  " + label + (detail ? "  [" + detail + "]" : ""));
  else { fails++; console.log("FAIL  " + label + "  [" + detail + "]"); }
}

const dom = new JSDOM(HTML, {
  url: "https://env-gw.example/",
  runScripts: "dangerously",
  pretendToBeVisual: true,
  beforeParse(window) {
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
  },
});

const w = dom.window;
const $ = (id) => w.document.getElementById(id);
const baseTelemetry = {
  type: "telemetry", mq135: 2450, mqScore: 82, mqLevel: "Good", soundDb: 41.2,
  fanMode: "auto", fanPercent: 0, board1Online: true,
  temperature: 31.5, humidity: 62, pir: 1, lux: 180,
};

setTimeout(() => {
  ok("viewer opens /ws/viewer", w.__sockets[0].url.endsWith("/ws/viewer"), w.__sockets[0].url);

  // 2.0.0: fw shown, no TURBO
  w.__emit({ ...baseTelemetry, fw: "2.0.0" });
  ok("firmware row shows 2.0.0", $("fwRow").textContent === "2.0.0", $("fwRow").textContent);
  ok("no caps -> TURBO hidden", $("turboBtn").style.display === "none", $("turboBtn").style.display);
  ok("temperature tile renders", $("temperature").textContent.startsWith("31.5"), $("temperature").textContent);
  ok("board1 dot online", $("b1Text").textContent === "Board 1 online", $("b1Text").textContent);

  // 2.1.0: caps turbo -> button appears without reload
  w.__emit({ ...baseTelemetry, fw: "2.1.0", caps: "turbo" });
  ok("caps:turbo -> TURBO shown", $("turboBtn").style.display === "", $("turboBtn").style.display || '""');
  ok("firmware row shows 2.1.0", $("fwRow").textContent === "2.1.0", $("fwRow").textContent);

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
  ok("offline clears fw row", $("fwRow").textContent === "?", $("fwRow").textContent);

  w.__emit({ type: "status", board2: true, board1: true, fw: "2.0.0" });
  w.__emit({ ...baseTelemetry, fw: "2.0.0" });
  ok("telemetry clears offline banner", !$("offline").classList.contains("show"), $("offline").className);

  console.log(`\n${checks - fails}/${checks} checks passed`);
  process.exit(fails ? 1 : 0);
}, 100);
