# main.py (MicroPython) - IMPROVED VERSION
from machine import I2C, Pin
import network, socket, time, ujson, os
import uasyncio as asyncio
import gc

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
# Adjusted based on real measurements:
# - When 240V ON: Itotal ≈ -10mA (charging, negative after invert)
# - When 240V OFF: Itotal ≈ +170mA (discharge, positive)
THRESH_CHARGE_mA    = -50   # charging (negative = charging)

# Mains detection thresholds with hysteresis (based on discharge_mA which is always positive)
MAINS_OFF_DISCHARGE_mA = 60  # Mains OFF when discharge > 60mA
MAINS_ON_DISCHARGE_mA = 20   # Mains ON when discharge < 20mA

# Load detection thresholds with hysteresis (only active during MAINS_OFF)
# Based on EXTRA discharge above base UPS consumption
LOAD_ON_mA = 60      # Extra discharge to detect load connected
LOAD_OFF_mA = 20     # Extra discharge to detect load disconnected
LOAD_DEBOUNCE_SEC = 4  # Debounce time for load state changes
BASE_DISCHARGE_MEASURE_SEC = 4  # Time to measure base discharge after mains lost
BASE_INVALID_MARGIN_mA = 25  # Margin for detecting invalid base (discharge < base - margin)
BASE_INVALID_STABLE_SEC = 3  # Seconds to confirm base is invalid

# AP provisioning
AP_SSID = "INA-SETUP"
AP_PASS = "12345678"   # міняй якщо хочеш
AP_CH   = 6

# After STA connected: disable AP after N seconds
AP_DISABLE_DELAY_SEC = 5

# SSE ring buffer
RING_MAX = 120

# Wi-Fi watchdog
WIFI_CHECK_INTERVAL = 30  # Check Wi-Fi every 30 seconds
WIFI_RECONNECT_ATTEMPTS = 3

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
    try:
        with open(WIFI_FILE, "w") as f:
            f.write(ujson.dumps({"ssid": ssid, "password": pwd}))
    except Exception as e:
        print("Error saving Wi-Fi config:", e)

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
    "wifi_saved_ssid": "",
    "wifi_saved_pwd": "",
    # Event tracking for user-friendly display
    "mains_connected": True,
    "load_connected": False,
    "last_mains_on": "",
    "last_mains_off": "",
    "last_load_on": "",
    "last_load_off": "",
    "discharge_mA": 0.0,  # Current discharge level (always positive)
    "mains_state": "UNKNOWN",  # MAINS_ON or MAINS_OFF
    "load_state": "UNKNOWN",   # LOAD_ON or LOAD_OFF (only valid when mains_state == MAINS_OFF)
}

ring = []          # last text lines for UI
ring_lock = asyncio.Lock()
events = []        # user-friendly events
events_lock = asyncio.Lock()

def add_event(msg):
    """Add user-friendly event"""
    try:
        events.append({"time": ts_hms(), "msg": msg})
        if len(events) > 20:  # Keep last 20 events
            del events[:len(events)-20]
    except:
        pass

def ring_add(line):
    # in-memory ring + print
    print(line)
    try:
        # avoid big memory spikes
        if len(line) > 220:
            line = line[:220] + "..."
    except:
        pass
    
    # Synchronous add to avoid task creation issues
    try:
        ring.append(line)
        if len(ring) > RING_MAX:
            del ring[:len(ring)-RING_MAX]
    except:
        pass

def log_csv(line):
    try:
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except Exception as e:
        print("CSV log error:", e)

def uptime_s():
    return time.time() - STATE["start_s"]

# =======================
# Wi-Fi helpers with improvements
# =======================
wlan_ap  = network.WLAN(network.AP_IF)
wlan_sta = network.WLAN(network.STA_IF)

def ap_start():
    try:
        wlan_ap.active(True)
        wlan_ap.config(essid=AP_SSID, password=AP_PASS, channel=AP_CH, authmode=network.AUTH_WPA_WPA2_PSK)
        STATE["ap_on"] = True
        ring_add("[%s] AP ON: %s  pass:%s  ip:%s" % (ts_hms(), AP_SSID, AP_PASS, STATE["ap_ip"]))
    except Exception as e:
        ring_add("[%s] AP start error: %s" % (ts_hms(), e))

def ap_stop():
    try:
        wlan_ap.active(False)
        STATE["ap_on"] = False
        ring_add("[%s] AP OFF" % (ts_hms(),))
    except Exception as e:
        ring_add("[%s] AP stop error: %s" % (ts_hms(), e))

def sta_start():
    try:
        wlan_sta.active(True)
        STATE["sta_on"] = True
    except Exception as e:
        ring_add("[%s] STA start error: %s" % (ts_hms(), e))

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
    await asyncio.sleep(0.5)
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
            STATE["wifi_saved_ssid"] = ssid
            STATE["wifi_saved_pwd"] = pwd
            ring_add("[%s] STA CONNECTED: %s  ip:%s" % (ts_hms(), ssid, ip))
            return True, ip
        await asyncio.sleep(0.5)

    ring_add("[%s] STA CONNECT TIMEOUT (%ss)" % (ts_hms(), timeout_s))
    STATE["connected"] = False
    return False, ""

def wifi_scan():
    sta_start()
    nets = []
    try:
        res = wlan_sta.scan()
        for r in res:
            ssid = r[0].decode() if isinstance(r[0], bytes) else str(r[0])
            rssi = int(r[3])
            ch   = int(r[2])
            auth = int(r[4])
            if ssid:
                nets.append({"ssid": ssid, "rssi": rssi, "ch": ch, "auth": auth})
        nets.sort(key=lambda x: x["rssi"], reverse=True)
    except Exception as e:
        ring_add("[%s] Wi-Fi scan error: %s" % (ts_hms(), e))
        nets = [{"ssid": "", "rssi": -999, "ch": 0, "auth": 0, "err": str(e)}]
    return nets

# =======================
# Wi-Fi Watchdog Task
# =======================
async def wifi_watchdog_task():
    """Monitor Wi-Fi connection and reconnect if lost"""
    await asyncio.sleep(60)  # Wait 1 min before starting watchdog
    
    while True:
        try:
            if STATE["wifi_saved_ssid"] and not sta_is_connected():
                ring_add("[%s] Wi-Fi LOST! Attempting reconnect..." % (ts_hms(),))
                
                for attempt in range(WIFI_RECONNECT_ATTEMPTS):
                    ok, ip = await sta_connect(STATE["wifi_saved_ssid"], STATE["wifi_saved_pwd"], timeout_s=15)
                    if ok:
                        ring_add("[%s] Wi-Fi RECONNECTED!" % (ts_hms(),))
                        break
                    await asyncio.sleep(5)
                else:
                    ring_add("[%s] Wi-Fi reconnect FAILED. Enabling AP..." % (ts_hms(),))
                    if not STATE["ap_on"]:
                        ap_start()
            
            # Update state
            if sta_is_connected():
                STATE["connected"] = True
                STATE["sta_ip"] = sta_ip()
            else:
                STATE["connected"] = False
                
        except Exception as e:
            ring_add("[%s] Watchdog error: %s" % (ts_hms(), e))
        
        await asyncio.sleep(WIFI_CHECK_INTERVAL)

# =======================
# INA task (baseline + polarity + monitoring)
# =======================
async def ina_task():
    try:
        i2c = I2C(I2C_ID, scl=Pin(SCL_PIN), sda=Pin(SDA_PIN), freq=I2C_FREQ)
        ina_init(i2c)
    except Exception as e:
        ring_add("[%s] INA219 init error: %s" % (ts_hms(), e))
        return

    # CSV header
    try:
        if LOG_FILE not in os.listdir():
            log_csv("time,ms,uptime_s,bus_V,raw_mA,itotal_mA,avg_mA,discharge_mA,state,mAh")
    except:
        pass

    # BUG A FIX: Check if starting on battery
    # Quick check for mains presence before baseline/polarity
    battery_startup = False
    quick_samples = []
    for _ in range(5):
        try:
            raw = mA_from_mV(shunt_mV(i2c))
            quick_samples.append(raw)
        except:
            pass
        await asyncio.sleep(0.1)
    
    if quick_samples:
        quick_avg = sum(quick_samples) / len(quick_samples)
        # If discharge is high (>60mA absolute), likely on battery
        if abs(quick_avg) > 60:
            battery_startup = True
            ring_add("[%s] BOOT_MODE: MAINS_PRESENT=0 battery_startup=1" % (ts_hms(),))
            ring_add("[%s] Starting on BATTERY - skipping baseline/polarity test" % (ts_hms(),))
            # Use minimal baseline for battery mode
            STATE["baseline_mA"] = 0.0
            STATE["baseline_noise_mA"] = 0.0
            STATE["invert"] = False  # Will be determined later if mains returns
        else:
            ring_add("[%s] BOOT_MODE: MAINS_PRESENT=1 battery_startup=0" % (ts_hms(),))

    # Only do baseline and polarity test if NOT on battery startup
    if not battery_startup:
        # Baseline: 240V ON, no load changes
        ring_add("[%s] Up: %.1fs Do NOT touch wiring. Measuring baseline (240V ON, NO load changes)..." % (ts_hms(), uptime_s()))
        samples = []
        for _ in range(30):
            try:
                raw = mA_from_mV(shunt_mV(i2c))
                samples.append(raw)
            except:
                pass
            await asyncio.sleep(0.1)

        baseline = sum(samples) / len(samples) if samples else 0.0
        noise = (max(samples) - min(samples)) if samples else 0.0
        STATE["baseline_mA"] = baseline
        STATE["baseline_noise_mA"] = noise

        ring_add("[%s] Up: %.1fs BASELINE %.1fmA  noise %.2fmA" % (ts_hms(), uptime_s(), baseline, noise))

        # Polarity test
        ring_add("[%s] POLARITY TEST: turn OFF 240V for ~3s, then ON" % (ts_hms(),))

        b = []
        for _ in range(10):
            try:
                b.append(mA_from_mV(shunt_mV(i2c)))
            except:
                pass
            await asyncio.sleep(0.2)
        before = sum(b)/len(b) if b else baseline

        await asyncio.sleep(8)

        a = []
        for _ in range(10):
            try:
                a.append(mA_from_mV(shunt_mV(i2c)))
            except:
                pass
            await asyncio.sleep(0.2)
        after = sum(a)/len(a) if a else before

        event_delta = after - before
        invert = (event_delta < 0)
        STATE["invert"] = invert
        ring_add("[%s] POLARITY RESULT invert=%s (event_delta=%.1fmA)" % (ts_hms(), invert, event_delta))
    
    ring_add("[%s] Logging started -> %s" % (ts_hms(), LOG_FILE))

    win = []
    STATE["last_state"] = "UNKNOWN"
    STATE["mAh"] = 0.0
    
    # Initialize mains_connected based on first real measurement
    first_measurement = True
    
    # Load detection state machine (only active during MAINS_OFF)
    load_debounce_counter = 0
    load_pending_state = None
    base_discharge_mA = 0.0  # Base UPS consumption when mains OFF
    base_discharge_samples = []  # Samples for measuring base discharge
    base_discharge_ready = False  # Flag indicating base discharge is measured
    base_invalid_counter = 0  # Counter for detecting invalid base

    while True:
        try:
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

            # Calculate discharge level (always positive)
            if STATE["invert"]:
                DISCHARGE_LEVEL_mA = max(-avg, 0)
            else:
                DISCHARGE_LEVEL_mA = max(avg, 0)
            
            STATE["discharge_mA"] = DISCHARGE_LEVEL_mA

            # === MAINS STATE MACHINE ===
            prev_state = STATE["last_state"]
            prev_mains_state = STATE["mains_state"]
            
            # Determine mains state using discharge_mA (always positive) with hysteresis
            if DISCHARGE_LEVEL_mA > MAINS_OFF_DISCHARGE_mA:
                # High discharge - mains is OFF
                st = "MAINS_LOST_DISCHARGE"
                STATE["mains_state"] = "MAINS_OFF"
            elif DISCHARGE_LEVEL_mA < MAINS_ON_DISCHARGE_mA:
                # Low discharge - mains is ON, determine if charging or idle
                if STATE["invert"]:
                    # Inverted: charging when avg > +50 (positive = charging)
                    if avg > -THRESH_CHARGE_mA:
                        st = "MAINS_OK_CHARGING"
                    else:
                        st = "IDLE"
                else:
                    # Normal: charging when avg < -50 (negative = charging)
                    if avg < THRESH_CHARGE_mA:
                        st = "MAINS_OK_CHARGING"
                    else:
                        st = "IDLE"
                STATE["mains_state"] = "MAINS_ON"
            else:
                # In hysteresis zone - maintain current state
                st = STATE["last_state"] if STATE["last_state"] != "UNKNOWN" else "IDLE"
                # Keep previous mains_state (no change in hysteresis zone)

            # Set initial mains state on first real measurement
            if first_measurement and st != "UNKNOWN":
                if STATE["mains_state"] == "MAINS_OFF":
                    STATE["mains_connected"] = False
                    add_event("⚠️ Система запущена: Роутер працює від батареї (світло відсутнє)")
                else:
                    STATE["mains_connected"] = True
                    add_event("✅ Система запущена: Мережа 240V підключена")
                first_measurement = False

            # Detect mains state changes
            if prev_mains_state != STATE["mains_state"] and prev_mains_state != "UNKNOWN":
                if STATE["mains_state"] == "MAINS_OFF":
                    # Mains power lost
                    STATE["mains_connected"] = False
                    STATE["last_mains_off"] = ts_hms()
                    add_event("⚠️ СВІТЛО ВІДКЛЮЧЕНО! Роутер працює від батареї")
                    ring_add("[%s] >>> EVENT: MAINS POWER LOST <<<" % (ts_hms(),))
                    
                    # FORCE RESET load_connected on MAINS_LOST
                    STATE["load_connected"] = False
                    STATE["load_state"] = "LOAD_OFF"
                    
                    # Reset load detection timers
                    load_debounce_counter = 0
                    load_pending_state = None
                    
                    # Start measuring base discharge
                    base_discharge_samples = []
                    base_discharge_ready = False
                    ring_add("[%s] Measuring base UPS discharge... (load_connected RESET)" % (ts_hms(),))
                    
                elif STATE["mains_state"] == "MAINS_ON" and prev_mains_state == "MAINS_OFF":
                    # Mains power restored
                    STATE["mains_connected"] = True
                    STATE["last_mains_on"] = ts_hms()
                    add_event("✅ Світло з'явилось! Батарея заряджається")
                    ring_add("[%s] >>> EVENT: MAINS POWER RESTORED <<<" % (ts_hms(),))
                    
                    # Reset mAh counter when mains restored
                    if STATE["mAh"] > 0:
                        add_event("📊 Використано батареї: %.1f mAh" % STATE["mAh"])
                    STATE["mAh"] = 0.0
                    
                    # Force load_connected to False when mains returns
                    if STATE["load_connected"]:
                        STATE["load_connected"] = False
                        STATE["load_state"] = "LOAD_OFF"
                        ring_add("[%s] Mains restored: load_connected reset to False" % (ts_hms(),))
                    
                    # Reset load detection state
                    load_debounce_counter = 0
                    load_pending_state = None
                    base_discharge_ready = False

            STATE["last_state"] = st

            # === LOAD STATE MACHINE (only active during MAINS_OFF) ===
            if STATE["mains_state"] == "MAINS_OFF":
                # BUG C FIX: Check if base is invalid (discharge significantly below base)
                if base_discharge_ready and DISCHARGE_LEVEL_mA < (base_discharge_mA - BASE_INVALID_MARGIN_mA):
                    base_invalid_counter += SAMPLE_SEC
                    if base_invalid_counter >= BASE_INVALID_STABLE_SEC:
                        # Base is invalid - reset and remeasure
                        ring_add("[%s] BASE_RESET: reason=discharge_below_base discharge=%.1fmA base=%.1fmA" % (ts_hms(), DISCHARGE_LEVEL_mA, base_discharge_mA))
                        base_discharge_ready = False
                        base_discharge_samples = []
                        STATE["load_connected"] = False
                        STATE["load_state"] = "LOAD_OFF"
                        load_debounce_counter = 0
                        load_pending_state = None
                        base_invalid_counter = 0
                else:
                    base_invalid_counter = 0
                
                # Measure base discharge if not ready
                if not base_discharge_ready:
                    base_discharge_samples.append(DISCHARGE_LEVEL_mA)
                    
                    if len(base_discharge_samples) >= BASE_DISCHARGE_MEASURE_SEC:
                        # BUG B FIX: Use minimum stable value to ensure load is not connected
                        # Calculate both min and median for validation
                        sorted_samples = sorted(base_discharge_samples)
                        min_discharge = sorted_samples[0]
                        
                        # Use median to avoid outliers
                        mid = len(sorted_samples) // 2
                        if len(sorted_samples) % 2 == 0:
                            median_discharge = (sorted_samples[mid-1] + sorted_samples[mid]) / 2
                        else:
                            median_discharge = sorted_samples[mid]
                        
                        # Calculate noise in window
                        noise_in_window = sorted_samples[-1] - sorted_samples[0]
                        
                        # Use minimum to ensure we're measuring UPS alone
                        base_discharge_mA = min_discharge
                        
                        base_discharge_ready = True
                        ring_add("[%s] BASE_SET: base=%.1fmA window=%dsec noise=%.1fmA base_ready=True" % (ts_hms(), base_discharge_mA, BASE_DISCHARGE_MEASURE_SEC, noise_in_window))
                        
                        # FORCE RESET load_connected after base_ready
                        STATE["load_connected"] = False
                        STATE["load_state"] = "LOAD_OFF"
                        load_debounce_counter = 0
                        load_pending_state = None
                        ring_add("[%s] base_ready=True: load_connected FORCE RESET to False" % (ts_hms(),))
                else:
                    # Calculate extra discharge above base UPS consumption (using INSTANT discharge, not averaged)
                    extra_mA = max(0, DISCHARGE_LEVEL_mA - base_discharge_mA)
                    
                    # Determine desired load state based on EXTRA discharge
                    if extra_mA > LOAD_ON_mA:
                        desired_load_state = "LOAD_ON"
                    elif extra_mA < LOAD_OFF_mA:
                        desired_load_state = "LOAD_OFF"
                    else:
                        # In hysteresis zone - maintain current state
                        desired_load_state = STATE["load_state"]
                    
                    # Debounce logic
                    if desired_load_state != STATE["load_state"]:
                        if load_pending_state == desired_load_state:
                            # Continue counting
                            load_debounce_counter += SAMPLE_SEC
                            
                            if load_debounce_counter >= LOAD_DEBOUNCE_SEC:
                                # State change confirmed
                                prev_load_state = STATE["load_state"]
                                STATE["load_state"] = desired_load_state
                                
                                if desired_load_state == "LOAD_ON":
                                    STATE["load_connected"] = True
                                    STATE["last_load_on"] = ts_hms()
                                    add_event("🔌 Навантаження підключено (+%.1f mA)" % extra_mA)
                                    ring_add("[%s] >>> EVENT: LOAD CONNECTED (+%.1f mA extra, total %.1f mA) <<<" % (ts_hms(), extra_mA, DISCHARGE_LEVEL_mA))
                                else:
                                    STATE["load_connected"] = False
                                    STATE["last_load_off"] = ts_hms()
                                    add_event("⚠️ Навантаження відключено")
                                    ring_add("[%s] >>> EVENT: LOAD DISCONNECTED (extra %.1f mA < %.1f mA threshold) <<<" % (ts_hms(), extra_mA, LOAD_OFF_mA))
                                
                                # Reset debounce
                                load_debounce_counter = 0
                                load_pending_state = None
                        else:
                            # New pending state
                            load_pending_state = desired_load_state
                            load_debounce_counter = SAMPLE_SEC
                    else:
                        # State matches - reset debounce
                        load_debounce_counter = 0
                        load_pending_state = None
                    
                    # LOG EVERY SECOND: discharge, base_discharge, extra, thresholds for debugging
                    ring_add("[%s] LOAD_DEBUG: discharge=%.1f base=%.1f extra=%.1f | LOAD_ON_thresh=%.1f LOAD_OFF_thresh=%.1f | load_state=%s desired=%s debounce=%d" % (
                        ts_hms(), DISCHARGE_LEVEL_mA, base_discharge_mA, extra_mA, 
                        LOAD_ON_mA, LOAD_OFF_mA, STATE["load_state"], desired_load_state, load_debounce_counter
                    ))

            # mAh accumulation only when discharge
            if STATE["mains_state"] == "MAINS_OFF":
                STATE["mAh"] += DISCHARGE_LEVEL_mA * (SAMPLE_SEC / 3600.0)

            line = "[%s | %d] Up:%5.1fs Bus:%5.3fV Raw:%7.1fmA Itotal:%7.1fmA Avg:%7.1fmA Discharge:%6.1fmA %s mAh:%.3f" % (
                ts_hms(), ms, up, bus, raw, itotal, avg, DISCHARGE_LEVEL_mA, st, STATE["mAh"]
            )
            ring_add(line)

            csv = "%s,%d,%.1f,%.3f,%.1f,%.1f,%.1f,%.1f,%s,%.3f" % (
                ts_hms(), ms, up, bus, raw, itotal, avg, DISCHARGE_LEVEL_mA, st, STATE["mAh"]
            )
            log_csv(csv)
            
            # Periodic garbage collection
            if int(up) % 60 == 0:
                gc.collect()

        except Exception as e:
            ring_add("[%s] INA read error: %s" % (ts_hms(), e))
        
        await asyncio.sleep(SAMPLE_SEC)

# =======================
# Web UI + API + SSE (IMPROVED)
# =======================
HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1"/>
  <title>INA Live</title>
  <style>
    body{font-family:Arial;margin:12px;background:#f5f5f5}
    .row{display:flex;gap:8px;flex-wrap:wrap}
    select,input,button{padding:10px;font-size:16px}
    #log{white-space:pre-wrap;background:#111;color:#0f0;padding:10px;border-radius:8px;height:40vh;overflow:auto;font-family:monospace;font-size:11px}
    .muted{color:#555}
    .status{padding:8px;background:#fff;border-radius:4px;margin:8px 0;border:1px solid #ddd}
    .info-panel{background:#fff;padding:15px;border-radius:8px;margin:10px 0;border:1px solid #ddd}
    .info-row{display:flex;justify-content:space-between;padding:8px 0;border-bottom:1px solid #eee}
    .info-row:last-child{border-bottom:none}
    .info-label{font-weight:bold;color:#333}
    .info-value{color:#666}
    .power-on{color:#28a745;font-weight:bold}
    .power-off{color:#dc3545;font-weight:bold}
    .events-box{background:#fffbf0;padding:10px;border-radius:6px;margin:10px 0;max-height:150px;overflow-y:auto;border:1px solid #ffd700}
    .event-item{padding:4px 0;font-size:14px}
    .event-time{color:#888;font-size:12px;margin-right:8px}
    h4{margin:15px 0 8px 0;color:#333}
  </style>
</head>
<body>
  <h3>⚡ Інтернет без світла - Smart UPS</h3>

  <div class="info-panel">
    <div class="info-row">
      <span class="info-label">Стан мережі 240V:</span>
      <span class="info-value" id="mains-status">Завантаження...</span>
    </div>
    <div class="info-row">
      <span class="info-label">Розряд батареї:</span>
      <span class="info-value" id="discharge-level">0 mA</span>
    </div>
    <div class="info-row">
      <span class="info-label">Використано батареї:</span>
      <span class="info-value" id="battery-used">0 mAh</span>
    </div>
    <div class="info-row">
      <span class="info-label">Останнє відключення:</span>
      <span class="info-value" id="last-off">-</span>
    </div>
    <div class="info-row">
      <span class="info-label">Останнє підключення:</span>
      <span class="info-value" id="last-on">-</span>
    </div>
  </div>

  <div id="events-container"></div>

  <div class="row">
    <button onclick="scan()">Scan Wi-Fi</button>
    <select id="ssid"></select>
    <input id="pwd" type="password" placeholder="Wi-Fi password"/>
    <button onclick="connect()">Connect</button>
  </div>

  <div class="status" id="status">Loading...</div>

  <div class="row">
    <button onclick="downloadCsv()">Download CSV</button>
    <button onclick="restart()">Restart</button>
    <button onclick="forget()">Forget Wi-Fi</button>
  </div>

  <h4>Технічні логи</h4>
  <div id="log"></div>

<script>
let es=null;
let reconnectAttempts=0;
const MAX_RECONNECT=5;

function setStatus(t){ 
  document.getElementById('status').innerHTML=t; 
}

async function api(path, body=null){
  try{
    const opt = body ? {method:"POST",headers:{'Content-Type':'application/json'},body:JSON.stringify(body)} : {};
    const r = await fetch(path,opt);
    if(!r.ok) throw new Error('HTTP '+r.status);
    return await r.json();
  }catch(e){
    console.error('API error:',e);
    return {ok:false,err:e.message};
  }
}

async function scan(){
  setStatus("Scanning...");
  const j = await api("/api/scan");
  const s = document.getElementById("ssid");
  s.innerHTML="";
  if(j.networks && j.networks.length>0){
    j.networks.forEach(n=>{
      const o=document.createElement("option");
      o.value=n.ssid;
      o.text = `${n.ssid}  (${n.rssi}dBm ch${n.ch})`;
      s.appendChild(o);
    });
    setStatus("Select network, enter password, press Connect.");
  }else{
    setStatus("No networks found. Try again.");
  }
}

async function connect(){
  const ssid=document.getElementById("ssid").value;
  const pwd=document.getElementById("pwd").value;
  if(!ssid){ alert("Pick SSID"); return; }
  setStatus("Connecting to "+ssid+"...");
  const j = await api("/api/connect",{ssid,pwd});
  if(j.ok){
    setStatus("✅ Connected! IP: "+j.ip+" (AP will turn off in 5s)");
    setTimeout(()=>location.reload(),6000);
  }else{
    setStatus("❌ Connect failed: "+(j.err||"unknown"));
  }
}

async function updateInfo(){
  const j = await api("/api/status");
  
  // Update mains status
  const mainsEl = document.getElementById("mains-status");
  if(j.mains_connected){
    mainsEl.innerHTML = '<span class="power-on">✅ Підключено</span>';
  }else{
    mainsEl.innerHTML = '<span class="power-off">⚠️ ВІДКЛЮЧЕНО!</span>';
  }
  
  // Update discharge level
  document.getElementById("discharge-level").textContent = j.discharge_mA.toFixed(1) + " mA";
  
  // Update battery usage
  document.getElementById("battery-used").textContent = j.mAh.toFixed(1) + " mAh";
  
  // Update last events
  document.getElementById("last-off").textContent = j.last_mains_off || "-";
  document.getElementById("last-on").textContent = j.last_mains_on || "-";
  
  // Update connection status
  if(j.sta_connected){
    setStatus(`✅ Wi-Fi: ${j.sta_ip} | ${j.mains_connected ? "Світло є" : "НА БАТАРЕЇ!"}`);
  }else if(j.ap_on){
    setStatus(`📡 AP Mode | SSID: INA-SETUP | IP: 192.168.4.1`);
  }else{
    setStatus(`⚠️ Disconnected`);
  }
}

async function updateEvents(){
  const j = await api("/api/events");
  const container = document.getElementById("events-container");
  
  if(j.events && j.events.length > 0){
    let html = '<div class="events-box"><h4 style="margin-top:0">📋 Події:</h4>';
    j.events.slice().reverse().forEach(e=>{
      html += `<div class="event-item"><span class="event-time">[${e.time}]</span>${e.msg}</div>`;
    });
    html += '</div>';
    container.innerHTML = html;
  }else{
    container.innerHTML = '';
  }
}

async function status(){
  await updateInfo();
  await updateEvents();
}

function startSSE(){
  if(es) es.close();
  es = new EventSource("/events");
  
  es.onmessage = (ev)=>{
    const log=document.getElementById("log");
    log.textContent += ev.data + "\\n";
    log.scrollTop = log.scrollHeight;
    reconnectAttempts=0;
  };
  
  es.onerror = ()=>{
    console.log('SSE error, reconnecting...');
    es.close();
    reconnectAttempts++;
    if(reconnectAttempts<MAX_RECONNECT){
      setTimeout(startSSE, 2000*reconnectAttempts);
    }else{
      setStatus("⚠️ Connection lost. Refresh page.");
    }
  };
  
  es.onopen = ()=>{
    console.log('SSE connected');
    reconnectAttempts=0;
  };
}

async function downloadCsv(){
  window.location = "/api/download";
}

async function restart(){
  if(confirm("Restart ESP32?")){
    await api("/api/restart",{});
    setStatus("Restarting... Wait 10 seconds.");
    setTimeout(()=>location.reload(),10000);
  }
}

async function forget(){
  if(confirm("Forget Wi-Fi and enable AP mode?")){
    await api("/api/forget",{});
    setStatus("Wi-Fi forgotten. AP enabled. Reconnect to INA-SETUP.");
    setTimeout(()=>location.reload(),3000);
  }
}

// Auto-start
scan();
status();
startSSE();
setInterval(status, 1000);  // Update every 1 second for live updates
</script>
</body>
</html>
"""

def http_send(cl, status="200 OK", ctype="text/html", body=""):
    try:
        if isinstance(body, str):
            body = body.encode()
        hdr = "HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % (
            status, ctype, len(body)
        )
        cl.send(hdr.encode() + body)
    except Exception as e:
        print("HTTP send error:", e)

def http_send_json(cl, obj, status="200 OK"):
    try:
        body = ujson.dumps(obj)
        http_send(cl, status=status, ctype="application/json", body=body)
    except Exception as e:
        print("JSON send error:", e)

def parse_req(data):
    try:
        s = data.decode()
    except:
        s = str(data)
    
    try:
        line = s.split("\r\n")[0]
        parts = line.split()
        if len(parts) < 2:
            return None, None, ""
        method, path = parts[0], parts[1]
        body = ""
        if "\r\n\r\n" in s:
            body = s.split("\r\n\r\n", 1)[1]
        return method, path, body
    except:
        return None, None, ""

async def sse_handler(cl):
    try:
        hdr = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: keep-alive\r\n\r\n"
        cl.send(hdr.encode())

        # Send current ring
        snap = ring[:]
        for ln in snap:
            try:
                cl.send(("data: %s\n\n" % ln).encode())
            except:
                return

        last_len = len(snap)
        keepalive_count = 0
        
        # Infinite loop for live updates
        while True:
            await asyncio.sleep(0.5)
            cur = ring[:]
            
            if len(cur) > last_len:
                new = cur[last_len:]
                last_len = len(cur)
                keepalive_count = 0
                
                for ln in new:
                    try:
                        cl.send(("data: %s\n\n" % ln).encode())
                    except:
                        return
            else:
                keepalive_count += 1
                
                # Send keepalive every 10 seconds to prevent timeout
                if keepalive_count % 20 == 0:
                    try:
                        cl.send(": keepalive\n\n".encode())
                    except:
                        return
    except Exception as e:
        print("SSE error:", e)
    finally:
        try:
            cl.close()
        except:
            pass

async def handle_client(cl):
    try:
        cl.settimeout(5)  # Increased from 3 to 5 seconds
        data = cl.recv(2048)
        if not data:
            cl.close()
            return
            
        method, path, body = parse_req(data)
        
        if not method or not path:
            cl.close()
            return

        if path == "/" and method == "GET":
            http_send(cl, body=HTML)

        elif path == "/events" and method == "GET":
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
                "mains_connected": STATE["mains_connected"],
                "load_connected": STATE["load_connected"],
                "last_mains_on": STATE["last_mains_on"],
                "last_mains_off": STATE["last_mains_off"],
                "last_load_on": STATE["last_load_on"],
                "last_load_off": STATE["last_load_off"],
                "discharge_mA": round(STATE["discharge_mA"], 1),
                "mains_state": STATE["mains_state"],
                "load_state": STATE["load_state"],
            })

        elif path == "/api/events" and method == "GET":
            http_send_json(cl, {"events": events[:]})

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
                        
                        # Disable AP after delay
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
            await asyncio.sleep(0.5)
            import machine
            machine.reset()

        elif path == "/api/forget" and method == "POST":
            wifi_forget()
            sta_disconnect()
            STATE["wifi_saved_ssid"] = ""
            STATE["wifi_saved_pwd"] = ""
            ap_start()
            http_send_json(cl, {"ok": True, "ap": True, "ip": STATE["ap_ip"]})

        elif path == "/api/download" and method == "GET":
            try:
                with open(LOG_FILE, "rb") as f:
                    data = f.read()
                hdr = "HTTP/1.1 200 OK\r\nContent-Type: text/csv\r\nContent-Disposition: attachment; filename=%s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % (
                    LOG_FILE, len(data)
                )
                cl.send(hdr.encode() + data)
            except Exception as e:
                http_send(cl, status="404 Not Found", body="File not found: %s" % e)

        else:
            http_send(cl, status="404 Not Found", body="404 Not Found")

        cl.close()
        
    except Exception as e:
        print("Client handler error:", e)
    finally:
        try:
            cl.close()
        except:
            pass
        gc.collect()

async def web_server_task():
    addr = socket.getaddrinfo("0.0.0.0", 80)[0][-1]
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(addr)
    s.listen(3)  # Reduced from 5 to save memory
    s.setblocking(False)
    ring_add("[%s] HTTP server ON: 0.0.0.0:80" % (ts_hms(),))

    while True:
        try:
            cl, addr = s.accept()
            asyncio.create_task(handle_client(cl))
        except OSError:
            await asyncio.sleep(0.1)
        except Exception as e:
            ring_add("[%s] Server error: %s" % (ts_hms(), e))
            await asyncio.sleep(1)

# =======================
# Boot logic
# =======================
async def boot_task():
    # Start AP first
    ap_start()

    # Try saved Wi-Fi
    cfg = load_wifi()
    if cfg and cfg.get("ssid"):
        ssid = cfg.get("ssid", "")
        pwd  = cfg.get("password", "")
        STATE["wifi_saved_ssid"] = ssid
        STATE["wifi_saved_pwd"] = pwd
        
        ring_add("[%s] Saved Wi-Fi found. Trying auto-connect..." % (ts_hms(),))
        ok, ip = await sta_connect(ssid, pwd, timeout_s=20)
        
        if ok:
            await asyncio.sleep(AP_DISABLE_DELAY_SEC)
            if sta_is_connected():
                ap_stop()
        else:
            ring_add("[%s] Auto-connect failed. AP stays ON." % (ts_hms(),))

async def main():
    ring_add("[%s] === Smart Wi-Fi UPS Starting ===" % (ts_hms(),))
    
    # Start all tasks
    asyncio.create_task(boot_task())
    asyncio.create_task(web_server_task())
    asyncio.create_task(ina_task())
    asyncio.create_task(wifi_watchdog_task())
    
    # Main loop with periodic GC
    while True:
        await asyncio.sleep(30)
        gc.collect()

# =======================
# Entry point
# =======================
try:
    asyncio.run(main())
finally:
    try:
        asyncio.new_event_loop()
    except:
        pass
