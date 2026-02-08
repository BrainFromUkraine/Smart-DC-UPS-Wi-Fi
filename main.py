# main.py (MicroPython)
from machine import I2C, Pin
import network, socket, time, ujson, os
import uasyncio as asyncio

# =======================
# CONFIG
# =======================
I2C_ID   = 0
SCL_PIN  = 22
SDA_PIN  = 21
I2C_FREQ = 100000

INA_ADDR   = 0x40
SHUNT_OHMS = 0.1

LOG_FILE   = "ina_log.csv"
WIFI_FILE  = "wifi.json"

SAMPLE_SEC = 1
WIN_SIZE   = 6

# Thresholds relative to baseline (mA)
THRESH_CHARGE_mA    = -15   # charging
THRESH_DISCHARGE_mA =  15   # discharge

# AP provisioning
AP_SSID = "INA-SETUP"
AP_PASS = "12345678"   # міняй якщо хочеш
AP_CH   = 6

# After STA connected: disable AP after N seconds
AP_DISABLE_DELAY_SEC = 5

# SSE ring buffer
RING_MAX = 120

# =======================
# INA219 low-level
# =======================
REG_CONFIG = 0x00
REG_SHUNT  = 0x01
REG_BUS    = 0x02
REG_CAL    = 0x05

def w16(i2c, r, v):
    i2c.writeto_mem(INA_ADDR, r, v.to_bytes(2, "big"))

def r16(i2c, r):
    b = i2c.readfrom_mem(INA_ADDR, r, 2)
    return (b[0] << 8) | b[1]

def s16(x):
    return x - 65536 if x & 0x8000 else x

def ina_init(i2c):
    # 0x399F: typical config (32V, 320mV, ADC settings)
    w16(i2c, REG_CONFIG, 0x399F)
    # calibration (approx for 0.1R shunt; ok for relative)
    w16(i2c, REG_CAL, 4096)

def bus_V(i2c):
    raw = r16(i2c, REG_BUS)
    return (((raw >> 3) & 0x1FFF) * 4) / 1000

def shunt_mV(i2c):
    return s16(r16(i2c, REG_SHUNT)) * 0.01

def mA_from_mV(mV):
    return (mV / SHUNT_OHMS)

# =======================
# Time utils
# =======================
def ts_hms():
    lt = time.localtime()
    return "%02d:%02d:%02d" % (lt[3], lt[4], lt[5])

def now_ms():
    try:
        return time.ticks_ms()
    except:
        return int(time.time() * 1000)

# =======================
# Simple storage
# =======================
def load_wifi():
    try:
        with open(WIFI_FILE, "r") as f:
            return ujson.loads(f.read())
    except:
        return None

def save_wifi(ssid, pwd):
    with open(WIFI_FILE, "w") as f:
        f.write(ujson.dumps({"ssid": ssid, "password": pwd}))

def wifi_forget():
    try:
        os.remove(WIFI_FILE)
    except:
        pass

# =======================
# Global state
# =======================
STATE = {
    "start_s": time.time(),
    "baseline_mA": 0.0,
    "baseline_noise_mA": 0.0,
    "invert": False,
    "last_state": "UNKNOWN",
    "mAh": 0.0,
    "sta_ip": "",
    "ap_ip": "192.168.4.1",
    "ap_on": False,
    "sta_on": False,
    "connected": False,
}

ring = []          # last text lines for UI
ring_lock = asyncio.Lock()

def ring_add(line):
    # in-memory ring + print
    print(line)
    try:
        # avoid big memory spikes
        if len(line) > 220:
            line = line[:220] + "..."
    except:
        pass
    async def _add():
        async with ring_lock:
            ring.append(line)
            if len(ring) > RING_MAX:
                del ring[:len(ring)-RING_MAX]
    try:
        asyncio.create_task(_add())
    except:
        # if scheduler not ready yet
        ring.append(line)
        if len(ring) > RING_MAX:
            del ring[:len(ring)-RING_MAX]

def log_csv(line):
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")

def uptime_s():
    return time.time() - STATE["start_s"]

# =======================
# Wi-Fi helpers
# =======================
wlan_ap  = network.WLAN(network.AP_IF)
wlan_sta = network.WLAN(network.STA_IF)

def ap_start():
    wlan_ap.active(True)
    wlan_ap.config(essid=AP_SSID, password=AP_PASS, channel=AP_CH, authmode=network.AUTH_WPA_WPA2_PSK)
    # default ip 192.168.4.1 on MicroPython
    STATE["ap_on"] = True
    ring_add("[%s] AP ON: %s  pass:%s  ip:%s" % (ts_hms(), AP_SSID, AP_PASS, STATE["ap_ip"]))

def ap_stop():
    try:
        wlan_ap.active(False)
    except:
        pass
    STATE["ap_on"] = False
    ring_add("[%s] AP OFF (hidden now)" % (ts_hms(),))

def sta_start():
    wlan_sta.active(True)
    STATE["sta_on"] = True

def sta_disconnect():
    try:
        wlan_sta.disconnect()
    except:
        pass

def sta_is_connected():
    try:
        return wlan_sta.isconnected()
    except:
        return False

def sta_ip():
    try:
        return wlan_sta.ifconfig()[0]
    except:
        return ""

async def sta_connect(ssid, pwd, timeout_s=20):
    sta_start()
    sta_disconnect()
    await asyncio.sleep(0.2)
    ring_add("[%s] STA connecting to: %s" % (ts_hms(), ssid))
    try:
        wlan_sta.connect(ssid, pwd)
    except Exception as e:
        ring_add("[%s] STA connect error: %s" % (ts_hms(), e))
        return False, ""

    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if sta_is_connected():
            ip = sta_ip()
            STATE["sta_ip"] = ip
            STATE["connected"] = True
            ring_add("[%s] STA CONNECTED: %s  ip:%s" % (ts_hms(), ssid, ip))
            return True, ip
        await asyncio.sleep(0.3)

    ring_add("[%s] STA CONNECT TIMEOUT (%ss)" % (ts_hms(), timeout_s))
    return False, ""

def wifi_scan():
    sta_start()
    nets = []
    try:
        res = wlan_sta.scan()  # (ssid, bssid, channel, RSSI, authmode, hidden)
        for r in res:
            ssid = r[0].decode() if isinstance(r[0], bytes) else str(r[0])
            rssi = int(r[3])
            ch   = int(r[2])
            auth = int(r[4])
            if ssid:
                nets.append({"ssid": ssid, "rssi": rssi, "ch": ch, "auth": auth})
        # sort: best RSSI first
        nets.sort(key=lambda x: x["rssi"], reverse=True)
    except Exception as e:
        nets = [{"ssid": "", "rssi": -999, "ch": 0, "auth": 0, "err": str(e)}]
    return nets

# =======================
# INA task (baseline + polarity + monitoring)
# =======================
async def ina_task():
    i2c = I2C(I2C_ID, scl=Pin(SCL_PIN), sda=Pin(SDA_PIN), freq=I2C_FREQ)
    ina_init(i2c)

    # CSV header
    if LOG_FILE not in os.listdir():
        log_csv("time,ms,uptime_s,bus_V,raw_mA,itotal_mA,avg_mA,state,mAh")

    # Baseline: 240V ON, no load changes
    ring_add("[%s] Up: %.1fs Do NOT touch wiring. Measuring baseline (240V ON, NO load changes)..." % (ts_hms(), uptime_s()))
    samples = []
    for _ in range(30):
        raw = mA_from_mV(shunt_mV(i2c))
        samples.append(raw)
        await asyncio.sleep(0.1)

    baseline = sum(samples) / len(samples)
    noise = (max(samples) - min(samples)) if samples else 0.0
    STATE["baseline_mA"] = baseline
    STATE["baseline_noise_mA"] = noise

    ring_add("[%s] Up: %.1fs BASELINE %.1fmA  noise %.2fmA" % (ts_hms(), uptime_s(), baseline, noise))

    # Polarity test: ask user to turn OFF 240V for ~3s then ON.
    # We'll detect sign by measuring delta (after event vs before).
    ring_add("[%s] POLARITY TEST: turn OFF 240V for ~3s, then ON" % (ts_hms(),))

    # Take "before" average for 2s
    b = []
    for _ in range(10):
        b.append(mA_from_mV(shunt_mV(i2c)))
        await asyncio.sleep(0.2)
    before = sum(b)/len(b) if b else baseline

    # Wait 8s for you to do OFF->ON
    await asyncio.sleep(8)

    a = []
    for _ in range(10):
        a.append(mA_from_mV(shunt_mV(i2c)))
        await asyncio.sleep(0.2)
    after = sum(a)/len(a) if a else before

    event_delta = after - before

    # Heuristic:
    # If turning 240V ON makes current go "more negative" (delta < 0),
    # then our sign may be inverted relative to our logic -> invert = True.
    invert = (event_delta < 0)
    STATE["invert"] = invert
    ring_add("[%s] POLARITY RESULT invert=%s (event_delta=%.1fmA)" % (ts_hms(), invert, event_delta))

    ring_add("[%s] Logging started -> %s" % (ts_hms(), LOG_FILE))

    win = []
    STATE["last_state"] = "UNKNOWN"
    STATE["mAh"] = 0.0

    while True:
        up = uptime_s()
        ms = now_ms()
        bus = bus_V(i2c)

        raw = mA_from_mV(shunt_mV(i2c))
        if STATE["invert"]:
            raw = -raw

        itotal = raw - STATE["baseline_mA"]

        win.append(itotal)
        if len(win) > WIN_SIZE:
            win.pop(0)
        avg = sum(win)/len(win)

        # state decision based on avg relative to baseline
        if avg > THRESH_DISCHARGE_mA:
            st = "MAINS_LOST_DISCHARGE"
        elif avg < THRESH_CHARGE_mA:
            st = "MAINS_OK_CHARGING"
        else:
            st = "IDLE"

        STATE["last_state"] = st

        # mAh only when discharge
        if st == "MAINS_LOST_DISCHARGE":
            discharge = avg if avg > 0 else 0.0
            STATE["mAh"] += discharge * (SAMPLE_SEC / 3600.0)

        line = "[%s | %d] Up:%5.1fs Bus:%5.3fV Raw:%7.1fmA Itotal:%7.1fmA Avg:%7.1fmA %s mAh:%.3f" % (
            ts_hms(), ms, up, bus, raw, itotal, avg, st, STATE["mAh"]
        )
        ring_add(line)

        csv = "%s,%d,%.1f,%.3f,%.1f,%.1f,%.1f,%s,%.3f" % (
            ts_hms(), ms, up, bus, raw, itotal, avg, st, STATE["mAh"]
        )
        log_csv(csv)

        await asyncio.sleep(SAMPLE_SEC)

# =======================
# Web UI + API + SSE
# =======================
HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1"/>
  <title>INA Live</title>
  <style>
    body{font-family:Arial;margin:12px}
    .row{display:flex;gap:8px;flex-wrap:wrap}
    select,input,button{padding:10px;font-size:16px}
    #log{white-space:pre-wrap;background:#111;color:#0f0;padding:10px;border-radius:8px;height:55vh;overflow:auto}
    .muted{color:#555}
  </style>
</head>
<body>
  <h3>INA Live</h3>

  <div class="row">
    <button onclick="scan()">Scan Wi-Fi</button>
    <select id="ssid"></select>
    <input id="pwd" type="password" placeholder="Wi-Fi password"/>
    <button onclick="connect()">Connect</button>
  </div>

  <p class="muted" id="status">...</p>

  <div class="row">
    <button onclick="downloadCsv()">Download CSV</button>
    <button onclick="restart()">Restart</button>
    <button onclick="forget()">Forget Wi-Fi (enable AP)</button>
  </div>

  <h4>Live log</h4>
  <div id="log"></div>

<script>
let es=null;

function setStatus(t){ document.getElementById('status').innerText=t; }

async function api(path, body=null){
  const opt = body ? {method:"POST",headers:{'Content-Type':'application/json'},body:JSON.stringify(body)} : {};
  const r = await fetch(path,opt);
  return await r.json();
}

async function scan(){
  setStatus("Scanning...");
  const j = await api("/api/scan");
  const s = document.getElementById("ssid");
  s.innerHTML="";
  (j.networks||[]).forEach(n=>{
    const o=document.createElement("option");
    o.value=n.ssid;
    o.text = `${n.ssid}  (${n.rssi}dBm ch${n.ch})`;
    s.appendChild(o);
  });
  setStatus("Select network, enter password, press Connect.");
}

async function connect(){
  const ssid=document.getElementById("ssid").value;
  const pwd=document.getElementById("pwd").value;
  if(!ssid){ alert("Pick SSID"); return; }
  setStatus("Connecting...");
  const j = await api("/api/connect",{ssid,pwd});
  setStatus(j.ok ? ("Connected! New IP: "+j.ip+"  (AP will turn off)") : ("Connect failed: "+j.err));
}

async function status(){
  const j = await api("/api/status");
  setStatus(`STA:${j.sta_connected}  STA_IP:${j.sta_ip}  AP:${j.ap_on}  State:${j.state}  mAh:${j.mAh}`);
}

function startSSE(){
  if(es) es.close();
  es = new EventSource("/events");
  es.onmessage = (ev)=>{
    const log=document.getElementById("log");
    log.textContent += ev.data + "\\n";
    log.scrollTop = log.scrollHeight;
  };
  es.onerror = ()=>{ /* keep trying silently */ };
}

async function downloadCsv(){
  window.location = "/api/download";
}

async function restart(){
  await api("/api/restart",{});
}

async function forget(){
  await api("/api/forget",{});
}

scan();
status();
startSSE();
setInterval(status, 2000);
</script>
</body>
</html>
"""

def http_send(cl, status="200 OK", ctype="text/html", body=""):
    if isinstance(body, str):
        body = body.encode()
    hdr = "HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % (
        status, ctype, len(body)
    )
    cl.send(hdr.encode() + body)

def http_send_json(cl, obj, status="200 OK"):
    body = ujson.dumps(obj)
    http_send(cl, status=status, ctype="application/json", body=body)

def parse_req(data):
    try:
        s = data.decode()
    except:
        s = str(data)
    line = s.split("\r\n")[0]
    parts = line.split()
    if len(parts) < 2:
        return None, None
    method, path = parts[0], parts[1]
    # body starts after \r\n\r\n
    body = ""
    if "\r\n\r\n" in s:
        body = s.split("\r\n\r\n", 1)[1]
    return method, path, body

async def sse_handler(cl):
    # SSE headers
    hdr = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: keep-alive\r\n\r\n"
    cl.send(hdr.encode())

    # send current ring first
    async with ring_lock:
        snap = ring[:]
    for ln in snap:
        try:
            cl.send(("data: %s\n\n" % ln).encode())
        except:
            try:
                cl.close()
            except:
                pass
            return

    last_len = len(snap)
    while True:
        await asyncio.sleep(0.5)
        async with ring_lock:
            cur = ring[:]
        if len(cur) > last_len:
            new = cur[last_len:]
            last_len = len(cur)
            for ln in new:
                try:
                    cl.send(("data: %s\n\n" % ln).encode())
                except:
                    try:
                        cl.close()
                    except:
                        pass
                    return

async def handle_client(cl):
    try:
        cl.settimeout(2)
        data = cl.recv(2048)
        if not data:
            cl.close()
            return
        method, path, body = parse_req(data)

        if path == "/" and method == "GET":
            http_send(cl, body=HTML)

        elif path == "/events" and method == "GET":
            # upgrade to SSE
            await sse_handler(cl)
            return

        elif path == "/api/status" and method == "GET":
            http_send_json(cl, {
                "sta_connected": sta_is_connected(),
                "sta_ip": sta_ip(),
                "ap_on": STATE["ap_on"],
                "state": STATE["last_state"],
                "mAh": round(STATE["mAh"], 3),
                "baseline_mA": round(STATE["baseline_mA"], 2),
                "invert": STATE["invert"],
            })

        elif path == "/api/scan" and method == "GET":
            nets = wifi_scan()
            http_send_json(cl, {"ok": True, "networks": nets})

        elif path == "/api/connect" and method == "POST":
            try:
                j = ujson.loads(body or "{}")
                ssid = j.get("ssid", "")
                pwd  = j.get("pwd", "")
                if not ssid:
                    http_send_json(cl, {"ok": False, "err": "no ssid"})
                else:
                    ok, ip = await sta_connect(ssid, pwd, timeout_s=25)
                    if ok:
                        save_wifi(ssid, pwd)
                        http_send_json(cl, {"ok": True, "ip": ip})
                        # disable AP shortly after connect
                        async def _later():
                            await asyncio.sleep(AP_DISABLE_DELAY_SEC)
                            if sta_is_connected():
                                ap_stop()
                        asyncio.create_task(_later())
                    else:
                        http_send_json(cl, {"ok": False, "err": "timeout / wrong password"})
            except Exception as e:
                http_send_json(cl, {"ok": False, "err": str(e)})

        elif path == "/api/restart" and method == "POST":
            http_send_json(cl, {"ok": True})
            await asyncio.sleep(0.2)
            import machine
            machine.reset()

        elif path == "/api/forget" and method == "POST":
            wifi_forget()
            sta_disconnect()
            ap_start()
            http_send_json(cl, {"ok": True, "ap": True, "ip": STATE["ap_ip"]})

        elif path == "/api/download" and method == "GET":
            try:
                with open(LOG_FILE, "rb") as f:
                    data = f.read()
                # force download
                hdr = "HTTP/1.1 200 OK\r\nContent-Type: text/csv\r\nContent-Disposition: attachment; filename=%s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % (
                    LOG_FILE, len(data)
                )
                cl.send(hdr.encode() + data)
            except Exception as e:
                http_send(cl, status="404 Not Found", body="no file: %s" % e)

        else:
            http_send(cl, status="404 Not Found", body="404")

        cl.close()
    except Exception:
        try:
            cl.close()
        except:
            pass

async def web_server_task():
    addr = socket.getaddrinfo("0.0.0.0", 80)[0][-1]
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(addr)
    s.listen(5)
    s.setblocking(False)
    ring_add("[%s] HTTP server ON: 0.0.0.0:80" % (ts_hms(),))

    while True:
        try:
            cl, _ = s.accept()
            asyncio.create_task(handle_client(cl))
        except:
            await asyncio.sleep(0.05)

# =======================
# Boot logic
# =======================
async def boot_task():
    # Start AP always first (provision)
    ap_start()

    # If saved Wi-Fi exists -> try connect
    cfg = load_wifi()
    if cfg and cfg.get("ssid"):
        ssid = cfg.get("ssid", "")
        pwd  = cfg.get("password", "")
        ring_add("[%s] Saved Wi-Fi found. Trying auto-connect..." % (ts_hms(),))
        ok, ip = await sta_connect(ssid, pwd, timeout_s=15)
        if ok:
            # AP off after connect
            await asyncio.sleep(AP_DISABLE_DELAY_SEC)
            if sta_is_connected():
                ap_stop()
        else:
            ring_add("[%s] Auto-connect failed. AP stays ON." % (ts_hms(),))

async def main():
    # start tasks
    asyncio.create_task(boot_task())
    asyncio.create_task(web_server_task())
    asyncio.create_task(ina_task())

    while True:
        await asyncio.sleep(5)

try:
    asyncio.run(main())
finally:
    try:
        asyncio.new_event_loop()
    except:
        pass
