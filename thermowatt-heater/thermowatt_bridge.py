import sys, json, time, uuid, os, requests, urllib3
import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# --- CONFIGURATION ---
EMAIL = sys.argv[1] if len(sys.argv) > 1 else None
PASSWORD = sys.argv[2] if len(sys.argv) > 2 else None
CONFIG_FILE = "/data/thermowatt_config.json" if os.path.exists("/data") else "thermowatt_config.json"
MQTT_HOST = os.getenv("MQTT_HOST", "core-mosquitto")
MQTT_PORT = int(os.getenv("MQTT_PORT", 1883))
MQTT_USER = os.getenv("MQTT_USER")
MQTT_PASS = os.getenv("MQTT_PASSWORD")

class MyThermowattBridge:
    API_KEY = "YVjArWssxKH631jv1dnnWOTr6gijsSAGz7rQJ4hJoUNRffxYvbQaMbePBEZalena"
    BASE_URL = "https://myapp-connectivity.com/api/v1"
    # Thermann/Thermowatt enforce a DAILY request cap per account (shared with the phone app).
    # Polling every 20s (~4,300 requests/day) exhausts it and locks out the app, so default to 5 min.
    POLL_INTERVAL = max(60, int(os.getenv("POLL_INTERVAL", "300")))  # seconds (idle)
    # While the element is heating, poll faster so heating start/stop times (and so energy) are tracked
    # more accurately. 0 disables. Guarded by DAILY_BUDGET so the shared daily cap is never approached.
    HEATING_POLL_INTERVAL = int(os.getenv("HEATING_POLL_INTERVAL", "180"))
    HEATING_POLL_INTERVAL = 0 if HEATING_POLL_INTERVAL <= 0 else max(60, HEATING_POLL_INTERVAL)
    DAILY_BUDGET = max(50, int(os.getenv("DAILY_BUDGET", "250")))  # max bridge requests per day (container clock)
    LIMIT_BACKOFF = 3600  # seconds to pause after a "daily request limit" response
    STATUS_LOG_INTERVAL = 300  # 5 minutes

    def __init__(self):
        self.config = self._load_config()
        # Create a SINGLE session instance - this preserves cookies from AWS load balancers
        self.session = requests.Session()
        self.mqtt_client = mqtt.Client(CallbackAPIVersion.VERSION2)
        if MQTT_USER: self.mqtt_client.username_pw_set(MQTT_USER, MQTT_PASS)
        
        # Polling state
        self.poll_count = 0
        self.success_count = 0
        self.error_count = 0
        self.last_status_log_time = time.time()
        self.rate_limit_backoff = 0  # consecutive 429s; interval doubles each time (max 1h)
        self.current_poll_interval = self.POLL_INTERVAL
        self.any_heating = False
        self.req_day = time.strftime("%Y-%m-%d")
        self.req_count = 0
        self.budget_warned = False

    def _load_config(self):
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE, 'r') as f:
                config = json.load(f)
                if 'devices' not in config:
                    config['devices'] = {}
                return config
        return {"device_uuid": str(uuid.uuid4()), "access_token": None, "refresh_token": None, "devices": {}}

    def _save_config(self):
        with open(CONFIG_FILE, 'w') as f: json.dump(self.config, f)

    def _reset_headers(self):
        """Reset headers like their ResetHeaders() - keeps Authorization, removes others, then adds app/platform/version/lang"""
        # Keep Authorization if it exists
        auth_header = self.session.headers.get("Authorization")
        
        # Clear all headers
        self.session.headers.clear()
        
        # Restore Authorization if it was there
        if auth_header:
            self.session.headers["Authorization"] = auth_header
        
        # Add required headers (exactly like their C# code)
        self.session.headers.update({
            "app": "MyThermowatt",
            "platform": "iOS",
            "version": "3.14",
            "lang": "en"
        })

    def _update_auth(self, access, refresh):
        self.config.update({"access_token": access, "refresh_token": refresh})
        self.session.headers["Authorization"] = f"Bearer {access}"
        self._save_config()

    def login(self):
        """Login using the SAME session instance to preserve cookies"""
        self._reset_headers()
        self.session.headers["x-api-key"] = self.API_KEY
        
        payload = {"username": EMAIL, "password": PASSWORD, "device_id": self.config["device_uuid"]}
        r = self.session.post(f"{self.BASE_URL}/login", json=payload, verify=False)
        r.raise_for_status()
        res = r.json()['result']
        self._update_auth(res['accessToken'], res['refreshToken'])

    def refresh_session(self):
        """Refresh token using the SAME session instance"""
        self._reset_headers()
        self.session.headers["x-api-key"] = self.API_KEY
        
        payload = {"username": EMAIL, "refreshToken": self.config["refresh_token"]}
        r = self.session.post(f"{self.BASE_URL}/refresh", json=payload, verify=False)
        if r.status_code == 200:
            res = r.json()['result']
            self._update_auth(res['accessToken'], res['refreshToken'])
            return True
        return False

    def _count_request(self):
        today = time.strftime("%Y-%m-%d")
        if today != self.req_day:
            print(f"[BUDGET] {self.req_day}: {self.req_count} requests")
            self.req_day, self.req_count, self.budget_warned = today, 0, False
        self.req_count += 1

    def request(self, method, endpoint, serial=None, **kwargs):
        """Make request using the SAME session instance - preserves cookies"""
        self._count_request()
        self._reset_headers()
        
        url = f"{self.BASE_URL}{endpoint}"
        if serial:
            self.session.headers["seriale"] = serial
        
        resp = self.session.request(method, url, verify=False, **kwargs)
        
        # Handle 401 - try refresh
        if resp.status_code == 401:
            if self.refresh_session():
                # Retry with refreshed token
                self._reset_headers()
                if serial:
                    self.session.headers["seriale"] = serial
                resp = self.session.request(method, url, verify=False, **kwargs)
        
        return resp

    def publish_discovery(self, serial, name):
        # Water Heater entity
        topic = f"homeassistant/water_heater/{serial}/config"
        payload = {
            "unique_id": f"thermowatt_{serial}_v314",
            "name": f"Boiler {name}",
            "temp_unit": "C", 
            "min_temp": 20, 
            "max_temp": 75,
            "optimistic": True,  
            "current_temperature_topic": f"P/{serial}/STATUS",
            "current_temperature_template": "{{ value_json.result.T_Avg | default(0) | float }}",
            "temperature_state_topic": f"P/{serial}/STATUS",
            "temperature_state_template": "{{ value_json.result.T_SetPoint | default(0) | float }}",
            "temperature_command_topic": f"P/{serial}/CMD/TEMP",
            "mode_state_topic": f"P/{serial}/STATUS",
            "mode_state_template": (
                "{% set cmd = value_json.result.Cmd | default(0) | int %}"
                "{% if cmd == 9 %}Manual"
                "{% elif cmd == 3 %}Eco"
                "{% elif cmd == 17 %}Auto"
                "{% elif cmd == 65 %}Holiday"
                "{% elif cmd == 16 %}off"
                "{% else %}Off{% endif %}" 
            ),
            "mode_command_topic": f"P/{serial}/CMD/MODE",
            "modes": ["Off", "Eco", "Manual", "Auto", "Holiday"],
            "json_attributes_topic": f"P/{serial}/STATUS",
            "json_attributes_template": "{{ value_json.result | tojson }}",
            "device": {"identifiers": [f"tw_{serial}"], "manufacturer": "Thermowatt", "name": name}
        }
        self.mqtt_client.publish(topic, json.dumps(payload), retain=True)
        
        # Binary Sensor for Heating Status (flame icon indicator)
        heating_topic = f"homeassistant/binary_sensor/{serial}/heating/config"
        heating_payload = {
            "unique_id": f"thermowatt_{serial}_heating",
            "name": f"Boiler {name} Heating",
            "state_topic": f"P/{serial}/STATUS",
            "value_template": "{{ (value_json.result.WaterHeaterSts | default(0) | int) & 1 != 0 }}",
            "device_class": "heat",
            "payload_on": "true",
            "payload_off": "false",
            "icon": "mdi:fire",
            "device": {
                "identifiers": [f"tw_{serial}"],
                "manufacturer": "Thermowatt",
                "name": name
            }
        }
        self.mqtt_client.publish(heating_topic, json.dumps(heating_payload), retain=True)

    def on_mqtt_message(self, client, userdata, msg):
        """Local HA -> REST API (Commands)"""
        try:
            payload = msg.payload.decode()
            parts = msg.topic.split('/')
            if len(parts) < 2:
                return
            sn = parts[1]
            
            device_config = self.config.get('devices', {}).get(sn, {})
            if not device_config:
                print(f"⚠️  Unknown device serial: {sn}")
                return
            
            current_fav = device_config.get("last_setpoint", 60)

            if f"P/{sn}/CMD/TEMP" in msg.topic:
                temp = int(float(payload))
                print(f"[CMD] Setting Temperature to {temp}C for {sn}...")
                self.request("POST", "/manual", serial=sn, json={"T_SetPoint": temp})
                device_config["last_setpoint"] = temp
                self.config['devices'][sn] = device_config
                self._inject_fake_status(sn, {"T_SetPoint": str(temp)})
            
            elif f"P/{sn}/CMD/MODE" in msg.topic:
                print(f"[CMD] Setting Mode to {payload} for {sn}...")
                
                if payload == "Manual":
                    self.request("POST", "/manual", serial=sn, json={"T_SetPoint": current_fav})
                    self._inject_fake_status(sn, {"Cmd": "9", "T_SetPoint": str(current_fav)})
                elif payload == "Eco":
                    self.request("POST", "/eco", serial=sn, headers={"Content-Type": "text/plain"}, data="")
                    self._inject_fake_status(sn, {"Cmd": "3"})
                elif payload == "Auto":
                    self.request("POST", "/auto", serial=sn, headers={"Content-Type": "text/plain"}, data="")
                    self._inject_fake_status(sn, {"Cmd": "17"})
                elif payload == "Holiday":
                    import datetime
                    future_date = (datetime.datetime.now() + datetime.timedelta(days=30)).strftime("%Y-%m-%d")
                    print(f"[CMD] Setting Holiday Mode until {future_date} for {sn}...")
                    self.request("POST", "/holiday", serial=sn, json={"end_date": future_date})
                    self._inject_fake_status(sn, {"Cmd": "65"})
                elif payload == "Off":
                    print(f"[CMD] Turning Boiler OFF for {sn}...")
                    resp = self.request("POST", "/off", serial=sn, headers={"Content-Type": "text/plain"}, data="")
                    self._inject_fake_status(sn, {"Cmd": "16"})
                    if resp:
                        print(f"[SUCCESS] Boiler {sn} is now OFF: {resp.text}")
            self._save_config()
        except Exception as e:
            print(f"MQTT Cmd Error: {e}")

    def _inject_fake_status(self, serial, overrides):
        """Immediately updates HA state to prevent flipping while cloud syncs"""
        try:
            r = self.request("GET", "/status", serial=serial)
            status = r.json()
            mqtt_status = status.get('result', {})
            for k, v in overrides.items():
                mqtt_status[k] = str(v)
            # Compute and add heating status (bit 0 of WaterHeaterSts)
            water_heater_sts = int(mqtt_status.get('WaterHeaterSts', 0))
            mqtt_status['heating'] = (water_heater_sts & 1) != 0
            # Publish the full response format (with 'result' wrapper) to match HA templates
            self.mqtt_client.publish(f"P/{serial}/STATUS", json.dumps(status), retain=True)
        except Exception as e:
            print(f"⚠️  Status injection failed for {serial}: {e}")

    def poll_status(self, serial):
        """Poll status for a device - returns (success, status_code).
        status_code is "LIMIT" when the backend reports the daily request cap was hit."""
        try:
            r = self.request("GET", "/status", serial=serial)
            status_code = r.status_code
            body = r.text or ""

            if "limit" in body.lower() and "exceed" in body.lower():
                return (False, "LIMIT")
            if status_code == 429:
                return (False, 429)

            if status_code == 200:
                try:
                    status_data = r.json()
                except ValueError:
                    return (False, "BADJSON")
                # Only publish real status payloads - never overwrite good data in HA with an error body
                if not isinstance(status_data.get('result'), dict):
                    print(f"[WARN] Status response without data: {body[:200]}")
                    return (False, "NODATA")
                water_heater_sts = int(status_data['result'].get('WaterHeaterSts', 0))
                # Heating is active if bit 0 is set (matches manufacturer's app logic)
                status_data['result']['heating'] = (water_heater_sts & 1) != 0

                if status_data['result']['heating']:
                    self.any_heating = True

                # Publish to MQTT with computed field
                self.mqtt_client.publish(f"P/{serial}/STATUS", json.dumps(status_data), retain=True)
                return (True, status_code)
            return (False, status_code)
        except Exception as e:
            print(f"Poll error for {serial}: {e}")
            return (False, None)

    PROBE_ENDPOINTS = [
        "/consumption", "/consumptions", "/consumi", "/consumo", "/energy", "/energy-consumption",
        "/statistics", "/statistiche", "/stats", "/history", "/storico", "/report", "/reports",
        "/chart", "/charts", "/grafico", "/daily-consumption", "/consumption/daily", "/consumption/day",
        "/consumi/giornalieri", "/consumption-monitor", "/monitor", "/power", "/kwh", "/costs", "/cost",
        "/settings", "/device-info", "/info", "/program", "/programma",
    ]
    PROBE_PARAMS = [{}, {"date": None}, {"period": "day", "date": None}, {"type": "day", "data": None}]

    def probe(self, serial):
        """One-off, read-only (GET) search for the consumption endpoint. Logs status + start of body."""
        today = time.strftime("%Y-%m-%d")
        print(f"[PROBE] Starting endpoint probe for {serial} ({len(self.PROBE_ENDPOINTS)} paths)")
        try:
            ui = self.request("GET", "/user-info").json().get("result", {})
            for d in ui.get("termostati", []):
                print(f"[PROBE] user-info device keys: {sorted(d.keys())}")
            print(f"[PROBE] user-info keys: {sorted(ui.keys())}")
        except Exception as e:
            print(f"[PROBE] user-info failed: {e}")
        hits = []
        for ep in self.PROBE_ENDPOINTS:
            for params in self.PROBE_PARAMS:
                q = {k: (v if v is not None else today) for k, v in params.items()}
                try:
                    r = self.request("GET", ep, serial=serial, params=q or None)
                except Exception as e:
                    print(f"[PROBE] {ep} {q} -> error {e}")
                    break
                body = (r.text or "").replace("\n", " ")[:300]
                print(f"[PROBE] {ep} {q} -> {r.status_code} {body}")
                if "limit" in body.lower() and "exceed" in body.lower():
                    print("[PROBE] Daily limit reached - stopping probe")
                    return
                if r.status_code == 404:
                    break  # path doesn't exist; skip param variants
                if r.status_code == 200:
                    hits.append(f"{ep} {q}")
                time.sleep(1)
        print(f"[PROBE] Done. 200 responses: {hits or 'none'}")

    STATS_MODES = ["day", "daily", "d", "D", "giorno", "giornaliero", "hour", "hourly", "week", "weekly",
                   "month", "monthly", "mese", "year", "yearly", "anno", "0", "1", "2", "3", "4"]

    def probe_stats(self, serial):
        """One-off, read-only search for the /stats 'mode' value. Tries it as query param and header."""
        today = time.strftime("%Y-%m-%d")
        print(f"[PROBE2] /stats mode search for {serial}")
        for mode in self.STATS_MODES:
            for where in ("query", "header"):
                try:
                    if where == "query":
                        r = self.request("GET", "/stats", serial=serial, params={"mode": mode})
                    else:
                        r = self.request("GET", "/stats", serial=serial, headers={"mode": mode})
                except Exception as e:
                    print(f"[PROBE2] {mode}/{where} -> error {e}")
                    continue
                body = (r.text or "").replace("\n", " ")
                if "limit" in body.lower() and "exceed" in body.lower():
                    print("[PROBE2] Daily limit reached - stopping"); return
                if "Wrong mode" in body:
                    continue
                print(f"[PROBE2] {mode}/{where} -> {r.status_code} {body[:1500]}")
                if r.status_code == 200 and where == "query":
                    for extra in ({"date": today}, {"data": today}, {"day": today}):
                        r2 = self.request("GET", "/stats", serial=serial, params={"mode": mode, **extra})
                        print(f"[PROBE2] {mode} {extra} -> {r2.status_code} {(r2.text or '')[:1500]}")
                        time.sleep(1)
                time.sleep(1)
        print("[PROBE2] Done.")

    def log_status_summary(self):
        """Log polling statistics every 5 minutes"""
        elapsed = time.time() - self.last_status_log_time
        if elapsed >= self.STATUS_LOG_INTERVAL:
            print(f"[STATUS] Polled {self.poll_count} times, got {self.success_count} x 200, {self.error_count} errors")
            self.poll_count = 0
            self.success_count = 0
            self.error_count = 0
            self.last_status_log_time = time.time()

    def run(self):
        print("--- BOOT SEQUENCE START ---")
        
        # 1. Credentials Check
        if not EMAIL or not PASSWORD:
            print("FAILED: Step 1 - Missing EMAIL/PASSWORD in addon config.")
            sys.exit(1)
        print("OK: Step 1 - Credentials present.")

        # 2 & 3. MQTT Check
        try:
            self.mqtt_client.connect(MQTT_HOST, MQTT_PORT, 60)
            print("OK: Step 2 & 3 - Connected and authenticated with local MQTT.")
        except Exception as e:
            print(f"FAILED: Step 2/3 - MQTT Connection Error: {e}")
            sys.exit(1)

        # 4. Backend Login (using the SAME session that will be used for polling)
        try:
            self.login()
            print("OK: Step 4 - Logged in to Thermowatt backend.")
        except Exception as e:
            print(f"FAILED: Step 4 - Backend authentication failed: {e}")
            sys.exit(1)

        # 5. Discover Heaters
        try:
            r = self.request("GET", "/user-info")
            devices = r.json().get('result', {}).get('termostati', [])
            if not devices: raise Exception("Zero devices returned")
            
            if 'devices' not in self.config:
                self.config['devices'] = {}
            
            print(f"OK: Step 5 - Found {len(devices)} thermostats.")
            
            for dev in devices:
                serial = dev['seriale']
                name = dev.get('nome', 'Boiler')
                
                if serial not in self.config['devices']:
                    self.config['devices'][serial] = {"name": name, "last_setpoint": 60}
                else:
                    self.config['devices'][serial]["name"] = name
                
                self.publish_discovery(serial, name)
                self.mqtt_client.subscribe(f"P/{serial}/CMD/#")
                print(f"🌉 Bridge active for: {name} ({serial})")
            
            self._save_config()
            
        except Exception as e:
            print(f"FAILED: Step 5 - Could not retrieve thermostat list: {e}")
            sys.exit(1)

        print("OK: Step 6 - Booted successfully.")

        if os.getenv("PROBE_ENDPOINTS", "false").lower() == "true":
            for serial in list(self.config.get('devices', {}).keys()):
                if os.getenv("PROBE_STAGE", "stats") == "all":
                    self.probe(serial)
                self.probe_stats(serial)
        
        # Setup local MQTT message handler for commands
        self.mqtt_client.on_message = self.on_mqtt_message
        self.mqtt_client.loop_start()
        
        fast = f"{self.HEATING_POLL_INTERVAL}s while heating" if self.HEATING_POLL_INTERVAL else "off"
        print(f"OK: Step 7 - Starting polling loop (idle: {self.POLL_INTERVAL}s, fast: {fast}, daily budget: {self.DAILY_BUDGET}).")
        
        # Main polling loop
        while True:
            try:
                rate_limited = False
                self.any_heating = False

                # Poll all devices
                for serial in self.config.get('devices', {}).keys():
                    self.poll_count += 1
                    success, status_code = self.poll_status(serial)
                    
                    if success:
                        self.success_count += 1
                        # Reset backoff on success
                        if self.rate_limit_backoff > 0 or self.current_poll_interval != self.POLL_INTERVAL:
                            self.rate_limit_backoff = 0
                            self.current_poll_interval = self.POLL_INTERVAL
                    else:
                        self.error_count += 1
                        if status_code == "LIMIT":
                            self.current_poll_interval = self.LIMIT_BACKOFF
                            print(f"[RATE LIMIT] Daily request limit reached - pausing {self.LIMIT_BACKOFF // 60} min")
                            break
                        elif status_code == 429:
                            self.rate_limit_backoff += 1
                            self.current_poll_interval = min(self.POLL_INTERVAL * (2 ** self.rate_limit_backoff), self.LIMIT_BACKOFF)
                            print(f"[RATE LIMIT] 429 received, backing off to {self.current_poll_interval}s interval")
                            break
                        elif status_code in (401, 403):
                            # Auth problem - re-login (but never on rate-limit responses)
                            print(f"[ERROR] Got status {status_code}, re-logging in...")
                            try:
                                self.login()
                            except Exception as e:
                                print(f"[ERROR] Re-login failed: {e}")
                        elif status_code is not None:
                            print(f"[ERROR] Poll returned {status_code}, will retry next interval")
                
                # Log status summary every 5 minutes
                self.log_status_summary()

                # Poll faster while heating, unless backing off or the daily budget is used up
                sleep_for = self.current_poll_interval
                if (self.any_heating and self.HEATING_POLL_INTERVAL
                        and self.current_poll_interval == self.POLL_INTERVAL):
                    if self.req_count < self.DAILY_BUDGET:
                        sleep_for = min(self.HEATING_POLL_INTERVAL, self.POLL_INTERVAL)
                    elif not self.budget_warned:
                        print(f"[BUDGET] {self.req_count} requests today - fast polling paused until midnight")
                        self.budget_warned = True

                time.sleep(sleep_for)
                
            except KeyboardInterrupt:
                print("Stopping...")
                break
            except Exception as e:
                print(f"[ERROR] Polling loop error: {e}")
                time.sleep(self.current_poll_interval)
        
        self.mqtt_client.disconnect()

if __name__ == "__main__":
    bridge = MyThermowattBridge()
    bridge.run()
