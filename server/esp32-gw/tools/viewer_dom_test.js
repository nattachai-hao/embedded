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
  ok("firmware row shows 2.0.0", $("fw2Row").textContent === "2.0.0", $("fw2Row").textContent);
  ok("no caps -> TURBO hidden", $("turboBtn").style.display === "none", $("turboBtn").style.display);
  ok("temperature tile renders", $("temperature").textContent.startsWith("31.5"), $("temperature").textContent);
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

  // instant OTA check: rides the same socket, same token, no fan payload
  ok("check-for-update button renders", !!$("otaBtn"), $("otaBtn") && $("otaBtn").textContent);
  ok("ota button enabled while board2 online", $("otaBtn").disabled === false, String($("otaBtn").disabled));
  w.localStorage.setItem("esp32gwToken", "dom-token");
  $("otaBtn").dispatchEvent(new w.MouseEvent("click", { bubbles: true }));
  const sentOta = (w.__sent || []).slice(-1)[0];
  ok("ota click sends type:cmd op:ota with token",
     sentOta && sentOta.type === "cmd" && sentOta.op === "ota" && sentOta.token === "dom-token",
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

  console.log(`\n${checks - fails}/${checks} checks passed`);
  process.exit(fails ? 1 : 0);
}, 100);
