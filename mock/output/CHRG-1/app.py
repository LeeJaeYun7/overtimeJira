from datetime import datetime, timedelta, timezone
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
import uvicorn

from fault_detector import detect_fault, detect_heartbeat_timeout, FaultResult

app = FastAPI()

# 초기 충전기 상태
chargers: dict[str, dict] = {
    "CHG-001": {"name": "강남 1번", "status": "Available", "errorCode": "NoError", "last_heartbeat": datetime.now(timezone.utc)},
    "CHG-002": {"name": "강남 2번", "status": "Available", "errorCode": "NoError", "last_heartbeat": datetime.now(timezone.utc)},
    "CHG-003": {"name": "서초 1번", "status": "Available", "errorCode": "NoError", "last_heartbeat": datetime.now(timezone.utc)},
    "CHG-004": {"name": "판교 1번", "status": "Available", "errorCode": "NoError", "last_heartbeat": datetime.now(timezone.utc)},
}


class StatusNotification(BaseModel):
    charger_id: str
    status: str
    errorCode: str = "NoError"


@app.post("/notify")
def notify(payload: StatusNotification):
    if payload.charger_id not in chargers:
        return {"error": "unknown charger"}

    chargers[payload.charger_id]["status"] = payload.status
    chargers[payload.charger_id]["errorCode"] = payload.errorCode
    chargers[payload.charger_id]["last_heartbeat"] = datetime.now(timezone.utc)

    result: FaultResult = detect_fault({"status": payload.status, "errorCode": payload.errorCode})
    return {"charger_id": payload.charger_id, "fault": result.is_fault, "severity": result.severity, "reason": result.reason}


@app.get("/status")
def get_status():
    result = []
    for cid, c in chargers.items():
        fault = detect_fault({"status": c["status"], "errorCode": c["errorCode"]})
        hb = detect_heartbeat_timeout(c["last_heartbeat"])
        is_fault = fault.is_fault or hb.is_fault
        severity = (fault.severity or hb.severity) if is_fault else None
        reason = fault.reason if fault.is_fault else (hb.reason if hb.is_fault else "정상")
        elapsed = int((datetime.now(timezone.utc) - c["last_heartbeat"]).total_seconds())
        result.append({
            "id": cid, "name": c["name"], "status": c["status"],
            "errorCode": c["errorCode"], "is_fault": is_fault,
            "severity": severity, "reason": reason, "heartbeat_elapsed": elapsed,
        })
    return result


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<title>충전기 고장 감지 대시보드</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, sans-serif; background: #0f1117; color: #e0e0e0; padding: 24px; }
  h1 { font-size: 20px; font-weight: 600; color: #fff; margin-bottom: 6px; }
  .subtitle { font-size: 13px; color: #666; margin-bottom: 28px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 16px; margin-bottom: 32px; }
  .card { background: #1a1d27; border: 1px solid #2a2d3a; border-radius: 12px; padding: 20px; transition: border-color .2s; }
  .card.fault-critical { border-color: #ef4444; background: #1f0f0f; }
  .card.fault-warning  { border-color: #f59e0b; background: #1f1a0f; }
  .card-header { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 14px; }
  .charger-name { font-size: 15px; font-weight: 600; color: #fff; }
  .charger-id { font-size: 11px; color: #555; margin-top: 2px; }
  .badge { font-size: 11px; font-weight: 600; padding: 3px 10px; border-radius: 20px; }
  .badge.ok       { background: #052e16; color: #4ade80; }
  .badge.critical { background: #450a0a; color: #f87171; }
  .badge.warning  { background: #451a03; color: #fbbf24; }
  .status-row { display: flex; justify-content: space-between; font-size: 13px; margin-top: 8px; color: #888; }
  .status-row span { color: #ccc; }
  .reason { font-size: 12px; color: #666; margin-top: 10px; padding-top: 10px; border-top: 1px solid #2a2d3a; }
  .controls { background: #1a1d27; border: 1px solid #2a2d3a; border-radius: 12px; padding: 20px; }
  .controls h2 { font-size: 14px; font-weight: 600; color: #fff; margin-bottom: 16px; }
  .control-row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; margin-bottom: 10px; }
  select, button { background: #0f1117; border: 1px solid #2a2d3a; color: #e0e0e0; border-radius: 8px; padding: 8px 14px; font-size: 13px; cursor: pointer; }
  button { font-weight: 600; transition: background .15s; }
  button.danger { border-color: #ef4444; color: #f87171; }
  button.danger:hover { background: #450a0a; }
  button.warn { border-color: #f59e0b; color: #fbbf24; }
  button.warn:hover { background: #451a03; }
  button.ok { border-color: #22c55e; color: #4ade80; }
  button.ok:hover { background: #052e16; }
  .hb-elapsed { font-size: 12px; color: #555; margin-top: 8px; }
  .pulse { animation: pulse 1.5s infinite; }
  @keyframes pulse { 0%,100%{opacity:1} 50%{opacity:.4} }
</style>
</head>
<body>
<h1>충전기 고장 감지 대시보드</h1>
<p class="subtitle">OCPP FaultDetector — 실시간 상태 모니터링 (1초 폴링)</p>

<div class="grid" id="grid"></div>

<div class="controls">
  <h2>StatusNotification 시뮬레이터</h2>
  <div class="control-row">
    <select id="sel-charger">
      <option value="CHG-001">CHG-001 강남 1번</option>
      <option value="CHG-002">CHG-002 강남 2번</option>
      <option value="CHG-003">CHG-003 서초 1번</option>
      <option value="CHG-004">CHG-004 판교 1번</option>
    </select>
    <button class="danger" onclick="send('Faulted','HighTemperature')">🔴 HighTemperature</button>
    <button class="danger" onclick="send('Faulted','InternalError')">🔴 InternalError</button>
    <button class="warn"   onclick="send('Faulted','ConnectorLockFailure')">🟡 ConnectorLockFailure</button>
    <button class="ok"     onclick="send('Available','NoError')">🟢 복구 (Available)</button>
    <button class="warn"   onclick="simulateHbTimeout()">⏱ Heartbeat 끊기 (180s 시뮬)</button>
  </div>
</div>

<script>
async function fetchStatus() {
  const res = await fetch('/status');
  const data = await res.json();
  const grid = document.getElementById('grid');
  grid.innerHTML = data.map(c => {
    const cls = c.is_fault ? (c.severity === 'critical' ? 'fault-critical' : 'fault-warning') : '';
    const badgeCls = c.is_fault ? (c.severity === 'critical' ? 'critical' : 'warning') : 'ok';
    const badgeTxt = c.is_fault ? (c.severity === 'critical' ? '🔴 CRITICAL' : '🟡 WARNING') : '🟢 정상';
    const hbCls = c.heartbeat_elapsed >= 180 ? 'pulse' : '';
    return `<div class="card ${cls}">
      <div class="card-header">
        <div><div class="charger-name">${c.name}</div><div class="charger-id">${c.id}</div></div>
        <span class="badge ${badgeCls}">${badgeTxt}</span>
      </div>
      <div class="status-row">OCPP Status <span>${c.status}</span></div>
      <div class="status-row">Error Code <span>${c.errorCode}</span></div>
      <div class="hb-elapsed ${hbCls}">Heartbeat: ${c.heartbeat_elapsed}초 전</div>
      <div class="reason">${c.reason}</div>
    </div>`;
  }).join('');
}

async function send(status, errorCode) {
  const id = document.getElementById('sel-charger').value;
  await fetch('/notify', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({charger_id: id, status, errorCode})
  });
  fetchStatus();
}

async function simulateHbTimeout() {
  const id = document.getElementById('sel-charger').value;
  await fetch('/notify', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({charger_id: id, status: '__hb_freeze__', errorCode: 'NoError'})
  });
}

fetchStatus();
setInterval(fetchStatus, 1000);
</script>
</body>
</html>"""


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
