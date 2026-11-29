import sys, json, time, uuid, os, requests, urllib3, datetime
from zoneinfo import ZoneInfo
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
SUPERVISOR_TOKEN = os.getenv("SUPERVISOR_TOKEN")
HA_API = "http://supervisor/core/api"
GRID_POWER_ENTITY = os.getenv("GRID_POWER_ENTITY", "sensor.grid_power")  # W, +import / -export
GRID_RATE = float(os.getenv("GRID_RATE", "0") or 0)  # $/kWh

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

    STATS_INTERVAL = 3600  # fetch the tank's own heating log hourly

    def publish_energy_discovery(self, serial, name):
        dev = {"identifiers": [f"tw_{serial}"], "manufacturer": "Thermowatt", "name": name}
        base = f"P/{serial}/ENERGY"
        sensors = {
            "energy": {"name": f"Boiler {name} Energy", "unit_of_measurement": "kWh", "device_class": "energy",
                       "state_class": "total_increasing", "value_template": "{{ value_json.total_kwh }}",
                       "icon": "mdi:water-boiler"},
            "energy_today": {"name": f"Boiler {name} Energy Today", "unit_of_measurement": "kWh",
                             "device_class": "energy", "state_class": "total_increasing",
                             "value_template": "{{ value_json.today_kwh }}", "json_attributes_topic": base,
                             "json_attributes_template": "{{ {'hourly_minutes': value_json.today_hourly, 'reference': value_json.reference, 'power_w': value_json.power} | tojson }}"},
            "heating_minutes_today": {"name": f"Boiler {name} Heating Minutes Today", "unit_of_measurement": "min",
                                      "state_class": "total_increasing", "icon": "mdi:timer-outline",
                                      "value_template": "{{ value_json.today_minutes }}"},
            "energy_yesterday": {"name": f"Boiler {name} Energy Yesterday", "unit_of_measurement": "kWh",
                                 "device_class": "energy", "value_template": "{{ value_json.yesterday_kwh }}"},
        }
        if SUPERVISOR_TOKEN:
            sensors.update({
                "grid_energy": {"name": f"Boiler {name} Grid Energy", "unit_of_measurement": "kWh",
                                "device_class": "energy", "state_class": "total_increasing",
                                "value_template": "{{ value_json.grid_total_kwh }}", "icon": "mdi:transmission-tower-import"},
                "grid_energy_today": {"name": f"Boiler {name} Grid Energy Today", "unit_of_measurement": "kWh",
                                      "device_class": "energy", "state_class": "total_increasing",
                                      "value_template": "{{ value_json.grid_today_kwh }}"},
            })
            if GRID_RATE > 0:
                sensors.update({
                    "grid_cost": {"name": f"Boiler {name} Grid Cost", "unit_of_measurement": "AUD",
                                  "device_class": "monetary", "state_class": "total",
                                  "value_template": "{{ value_json.grid_total_cost }}"},
                    "grid_cost_today": {"name": f"Boiler {name} Grid Cost Today", "unit_of_measurement": "AUD",
                                        "device_class": "monetary", "state_class": "total",
                                        "value_template": "{{ value_json.grid_today_cost }}"},
                })
        for key, cfg in sensors.items():
            cfg.update({"unique_id": f"thermowatt_{serial}_{key}", "state_topic": base, "device": dev})
            self.mqtt_client.publish(f"homeassistant/sensor/{serial}/{key}/config", json.dumps(cfg), retain=True)

    @staticmethod
    def _minutes(entry):
        total = 0
        for v in (entry or {}).values():
            try:
                total += int(float(v))
            except (TypeError, ValueError):
                pass
        return total

    def fetch_stats(self, serial, mode):
        """The tank's own heating log, as used by the app's Consumption Monitor.
        Returns result dict: power (W), reference (date), data {"HH:MM": {"f1": min, "f23": min}}."""
        r = self.request("GET", "/stats", serial=serial, headers={"mode": mode})
        body = r.json() if r.status_code == 200 else {}
        if not body.get("success"):
            print(f"[STATS] {mode} failed: {r.status_code} {(r.text or '')[:200]}")
            return None
        return body.get("result")

    def _ha_get(self, path, **params):
        r = requests.get(f"{HA_API}{path}", params=params, timeout=30,
                         headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"})
        r.raise_for_status()
        return r.json()

    def _tz(self):
        if not getattr(self, "_ha_tz", None):
            self._ha_tz = ZoneInfo(self._ha_get("/config").get("time_zone", "UTC"))
        return self._ha_tz

    def grid_import_kwh(self, start, end):
        """kWh imported from the grid between start and end (aware datetimes), from HA history."""
        hist = self._ha_get(f"/history/period/{start.isoformat()}", end_time=end.isoformat(),
                            filter_entity_id=GRID_POWER_ENTITY, minimal_response="", no_attributes="",
                            significant_changes_only="0")
        pts = []
        for st in (hist[0] if hist else []):
            if not st.get("last_changed"):
                continue
            t = max(datetime.datetime.fromisoformat(st["last_changed"]), start)
            try:
                w = max(float(st["state"]), 0.0)
            except (TypeError, ValueError):
                w = 0.0  # unavailable/unknown
            pts.append((t, w))
        if not pts:
            raise ValueError("no grid history")
        wh = 0.0
        for (t0, w), (t1, _) in zip(pts, pts[1:] + [(end, 0)]):
            if t1 > t0:
                wh += w * (t1 - t0).total_seconds() / 3600
        return wh / 1000

    def update_grid(self, dev, results, power):
        """Hot water energy that came from the grid, hour by hour: min(tank kWh, house grid import kWh)."""
        if not SUPERVISOR_TOKEN:
            return
        tz = self._tz()
        now = datetime.datetime.now(tz)
        basis = dev.setdefault("grid_basis", {})  # key -> [minutes, share_kwh, complete]
        for res in results.values():
            ref = res.get("reference")
            for hour, entry in (res.get("data") or {}).items():
                key = f"{ref} {hour}"
                mins = self._minutes(entry)
                old = basis.get(key)
                if mins == 0 and not old:
                    continue
                if old and old[0] == mins and old[2]:
                    continue
                start = datetime.datetime.strptime(key, "%Y-%m-%d %H:%M").replace(tzinfo=tz)
                end = start + datetime.timedelta(hours=1)
                try:
                    grid = self.grid_import_kwh(start, min(end, now))
                except Exception as e:
                    print(f"[GRID] {key}: history unavailable ({e})")
                    continue
                share = round(min(mins / 60 * power / 1000, grid), 4)
                dev["grid_total_kwh"] = dev.get("grid_total_kwh", 0.0) + share - (old[1] if old else 0.0)
                basis[key] = [mins, share, now >= end + datetime.timedelta(minutes=10)]
        for k in sorted(basis)[:-72]:
            del basis[k]

    def update_energy(self, serial):
        dev = self.config['devices'][serial]
        seen = dev.setdefault("stats_seen", {})  # "YYYY-MM-DD HH:MM" -> minutes already counted
        results = {}
        res = self.fetch_stats(serial, "lastday")
        if not res:
            return
        results["lastday"] = res
        # After the tank's day rolls over, also read "prevday" for the next few fetches so the last
        # hours of yesterday (which upload late) are still counted.
        if res.get("reference") != dev.get("last_reference"):
            dev["prevday_left"] = 3
            dev["last_reference"] = res.get("reference")
        if dev.get("prevday_left", 0) > 0:
            dev["prevday_left"] -= 1
            prev = self.fetch_stats(serial, "prevday")
            if prev:
                results["prevday"] = prev
        power = float(results.get("lastday", next(iter(results.values()))).get("power") or 3000)
        added = 0
        for res in results.values():
            ref = res.get("reference")
            for hour, entry in (res.get("data") or {}).items():
                key = f"{ref} {hour}"
                mins = self._minutes(entry)
                if mins > seen.get(key, 0):
                    added += mins - seen.get(key, 0)
                    seen[key] = mins
        dev["total_minutes"] = dev.get("total_minutes", 0) + added
        # keep ~3 days of hourly keys
        for k in sorted(seen)[:-72]:
            del seen[k]
        self.update_grid(dev, results, power)
        today = results.get("lastday")
        today_hourly = {h: self._minutes(e) for h, e in ((today or {}).get("data") or {}).items()}
        today_minutes = sum(today_hourly.values())
        yesterday = results.get("prevday")
        if yesterday:
            dev["yesterday_minutes"] = sum(self._minutes(e) for e in (yesterday.get("data") or {}).values())
        payload = {
            "total_kwh": round(dev["total_minutes"] / 60 * power / 1000, 3),
            "today_kwh": round(today_minutes / 60 * power / 1000, 3),
            "today_minutes": today_minutes,
            "today_hourly": today_hourly,
            "yesterday_kwh": round(dev.get("yesterday_minutes", 0) / 60 * power / 1000, 3),
            "reference": (today or {}).get("reference"),
            "power": power,
        }
        if SUPERVISOR_TOKEN:
            ref = payload["reference"]
            grid_today = sum(v[1] for k, v in dev.get("grid_basis", {}).items() if k.startswith(f"{ref} "))
            payload.update({
                "grid_total_kwh": round(dev.get("grid_total_kwh", 0.0), 3),
                "grid_today_kwh": round(grid_today, 3),
                "grid_total_cost": round(dev.get("grid_total_kwh", 0.0) * GRID_RATE, 2),
                "grid_today_cost": round(grid_today * GRID_RATE, 2),
            })
        self.config['devices'][serial] = dev
        self._save_config()
        self.mqtt_client.publish(f"P/{serial}/ENERGY", json.dumps(payload), retain=True)
        print(f"[STATS] {payload['reference']}: today {today_minutes} min = {payload['today_kwh']} kWh (+{added} min), "
              f"from grid today {payload.get('grid_today_kwh', '-')} kWh")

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
                self.publish_energy_discovery(serial, name)
                self.mqtt_client.subscribe(f"P/{serial}/CMD/#")
                print(f"🌉 Bridge active for: {name} ({serial})")
            
            self._save_config()
            
        except Exception as e:
            print(f"FAILED: Step 5 - Could not retrieve thermostat list: {e}")
            sys.exit(1)

        print("OK: Step 6 - Booted successfully.")
        self.next_stats = 0

        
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
                
                # Hourly: the tank's own heating log (exact per-hour heating minutes)
                if time.time() >= self.next_stats:
                    self.next_stats = time.time() + self.STATS_INTERVAL
                    for serial in list(self.config.get('devices', {}).keys()):
                        try:
                            self.update_energy(serial)
                        except Exception as e:
                            print(f"[STATS] error for {serial}: {e}")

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
