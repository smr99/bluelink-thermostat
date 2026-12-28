"""A local stand-in for the BlueLink cloud and one thermostat.

Behaviour is based on recorded traffic: a write the thermostat picks up returns
in about 1.5 s, and one it ignores still returns 200, after about 7.2 s. In the
"checkin" plan it only picks up writes sent up to 12 s before it checks in, or
during the few seconds it then stays awake. In the "undone" plan a write shows
straight away, but the thermostat never got it, so its next report undoes it.

The auto and emergency heat modes haven't been recorded. They follow the user manual
and the code of BlueLink's web app.
Run directly to serve it for manual testing: python tests/simulator.py [port]
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sys
import threading
import time

PATH = "/api/v1/braeburn"
UUID = "sim-1"
PASSWORD = "secret"

# Thermostats with serial numbers like the first store Celsius setpoints in half
# degrees. Others use whole degrees.
HALF_DEGREE_SERIAL = "BL04SIM1"
WHOLE_DEGREE_SERIAL = "BL01SIM1"

# What changes with the unit. The schedule is the factory one, as in the app's code
# and the user manual: 70, 62, 70, 62 for heat and 78, 85, 78, 82 for cool.
FAHRENHEIT_STATE = {
    "User_Setting_04": "70", "User_Setting_05": "78",
    "Installer_Setting_07": "3", "Installer_Setting_09": "1",
    "Installer_Setting_11": "9045", "Installer_Setting_13": "9045",
    **{f"PGM_0{n}": "06007000800620180070022006200600780080085018007802200820"
       for n in range(1, 8)},
}
WHOLE_CELSIUS_STATE = {
    "User_Setting_04": "21", "User_Setting_05": "25",
    **{f"PGM_0{n}": "07002000800200180020022001500700250080023018002502200280"
       for n in range(1, 8)},
}
# A conventional system without auto mode is the default.
AUTO = {"Installer_Setting_06": "1"}
HEAT_PUMP = {"Installer_Setting_03": "4"}


class Simulator:
    def __init__(self, port=0, scale=1.0, host="127.0.0.1"):
        self.scale = scale
        self.lock = threading.Lock()
        self.token = "token-1"
        self.password = PASSWORD
        self.serial = HALF_DEGREE_SERIAL
        self.online = True
        self.fail_status = None  # HTTP status for every request, if set
        self.state = {
            "Status_01": "6800", "Status_03": "200", "Status_04": "0", "Status_05": "0", "Status_06": "00:00",
            "User_Setting_02": "1", "User_Setting_03": "0",
            "User_Setting_04": "42", "User_Setting_05": "50",
            "Installer_Setting_03": "1", "Installer_Setting_06": "0",
            "Installer_Setting_07": "2", "Installer_Setting_09": "0",
            "Installer_Setting_11": "3207", "Installer_Setting_13": "3207",
            "WiFiSSID": "private-wifi", "timezone": "US/Eastern", "state_version": 7, "Status_14": "2",
            "mcu_update_attempt": 0, "mcu_update_last_version": "7.1", "custom_broker": None,
            **{f"PGM_0{n}": "07004000800400180040022003000700500080046018005002200560"
               for n in range(1, 8)},
        }
        # What to do with each successive write: "apply", "drop", or a number
        # of seconds after which a dropped-looking write applies. The last
        # one repeats.
        self.plan = ["apply"]
        self.last_seen = 0
        self.awake_until = 0.0
        self.queued = None  # (expiry, body), for the "checkin" plan
        self.undo = {}  # What the thermostat really has, for the "undone" plan
        self.writes = []  # (seconds, body)
        self.reads = []  # seconds
        sim = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                sim.handle(self, None)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                sim.handle(self, json.loads(self.rfile.read(length) or "{}"))

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}{PATH}"

    def start(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    @property
    def per_degree(self):
        half = self.state.get("Installer_Setting_09") == "0" and self.serial == HALF_DEGREE_SERIAL
        return 2 if half else 1

    def flags(self):
        """Status_07: what is running, from the mode, fan and temperatures."""
        room = int(self.state.get("Status_01", 6800)) / 100
        if self.state.get("Installer_Setting_09") == "0":
            room = (room - 32) / 1.8
        cold = room < int(self.state.get("User_Setting_04", 0)) / self.per_degree
        hot = room > int(self.state.get("User_Setting_05", 99)) / self.per_degree
        mode = self.state.get("User_Setting_02")
        if mode in ("4", "5"):  # Auto: it changes over by itself
            mode = self.state["User_Setting_02"] = "4" if cold else "5" if hot else mode
        heat = mode in ("1", "3", "4") and cold
        cool = mode in ("2", "5") and hot
        # A heat pump heats with its compressor, except in emergency heat.
        pump = heat and mode != "3" and self.state.get("Installer_Setting_03") in ("3", "4", "5")
        fan = heat or cool or self.state.get("User_Setting_03") == "1"
        return f"{cool or pump:d}0{heat and not pump:d}0{fan:d}0000"

    def keep_gap(self, changed):
        """With auto enabled, move the setpoint that wasn't set, if they are too close."""
        heat, cool = (int(self.state[f"User_Setting_0{n}"]) for n in (4, 5))
        gap = int(self.state["Installer_Setting_07"]) * self.per_degree
        if self.state["Installer_Setting_06"] == "1" and cool - heat < gap:
            if "User_Setting_04" in changed:
                self.state["User_Setting_05"] = str(heat + gap)
            else:
                self.state["User_Setting_04"] = str(cool - gap)

    def device(self):
        with self.lock:
            return {
                "uuid": UUID, "name": "Hallway", "serial_number": self.serial,
                "firmware_version": "7.1", "is_online": self.online,
                "last_seen": f"2026-12-26T00:00:{self.last_seen:02}Z",
                "owners": ["private-owner"], "latitude": 12.34567, "longitude": None,
                "geofence": {"latitude": 12.34567}, "geofence_enabled": False,
                "device_detail_url": f"/device/{UUID}/",
                "product": {"name": "Simulated", "vendor": {"name": "Braeburn"}},
                "state_data": {"Status_07": self.flags(), **self.state},
            }

    def apply(self, body):
        with self.lock:
            # Assumed: only the days flagged in PGM_08 are taken. The app's
            # spaces don't appear in what is reported.
            flags = body.get("PGM_08", "0000000")
            body = {k: v.replace(" ", "") if k.startswith("PGM_") else v
                    for k, v in body.items()
                    if not k.startswith("PGM_") or (k != "PGM_08" and flags[int(k[-1]) - 1] == "1")}
            for key, value in body.items():
                self.state[key] = str(value)
                if key == "Status_04" and value == 1:
                    self.state["Status_05"] = "0"
                if key in ("User_Setting_04", "User_Setting_05"):
                    self.keep_gap(body)
                    if self.state["Status_04"] == "0":
                        self.state["Status_05"] = "1"

    def report(self):
        """The thermostat tells the cloud its settings."""
        with self.lock:
            self.state.update(self.undo)
            self.undo = {}
            self.state["state_version"] += 1

    def check_in(self):
        """The thermostat contacts the cloud, collecting any unexpired write."""
        now = time.monotonic()
        self.last_seen += 1
        self.awake_until = now + 5 * self.scale
        if self.queued and now < self.queued[0]:
            self.apply(self.queued[1])
        self.queued = None

    def check_in_after(self, seconds):
        timer = threading.Timer(seconds * self.scale, self.check_in)
        timer.daemon = True
        timer.start()

    def handle(self, request, body):
        path = request.path.split("?")[0]
        if self.fail_status:
            return self.reply(request, self.fail_status, {})
        if path == f"{PATH}/rest-auth/login/":
            if body.get("password") != self.password:
                return self.reply(request, 400, {})
            return self.reply(request, 200, {"key": self.token})
        if request.headers.get("Authorization") != f"Token {self.token}":
            return self.reply(request, 401, {})
        if path == f"{PATH}/devices/":
            return self.reply(request, 200, [self.device()])
        if path == f"{PATH}/devices/{UUID}/":
            self.reads.append(time.monotonic())
            return self.reply(request, 200, self.device())
        if path == f"{PATH}/manage/{UUID}/setstateattr/":
            step = self.plan[min(len(self.writes), len(self.plan) - 1)]
            self.writes.append((time.monotonic(), body))
            if step == "checkin" and time.monotonic() < self.awake_until:
                time.sleep(0.6 * self.scale)
                self.apply(body)
            elif step == "checkin":
                self.queued = (time.monotonic() + 12 * self.scale, body)
                time.sleep(7.2 * self.scale)
            elif step == "undone":
                time.sleep(1.5 * self.scale)
                before = dict(self.state)
                self.apply(body)
                self.undo = {k: before[k] for k in body if k in before}
            elif step == "apply":
                time.sleep(1.5 * self.scale)
                self.apply(body)
            else:
                if step != "drop":
                    timer = threading.Timer(step * self.scale, self.apply, [body])
                    timer.daemon = True
                    timer.start()
                time.sleep(7.2 * self.scale)
            return self.reply(request, 200, self.device())
        return self.reply(request, 404, {})

    def reply(self, request, status, data):
        payload = json.dumps(data).encode()
        request.send_response(status)
        request.send_header("Content-Type", "application/json")
        request.send_header("Content-Length", str(len(payload)))
        request.end_headers()
        try:
            request.wfile.write(payload)
        except OSError:
            pass


if __name__ == "__main__":
    sim = Simulator(port=int(sys.argv[1]) if len(sys.argv) > 1 else 8099)
    if len(sys.argv) > 2:
        sim.plan = [p if p in ("apply", "drop") else float(p) for p in sys.argv[2].split(",")]
    print("Serving", sim.url, "password:", PASSWORD, flush=True)
    sim.server.serve_forever()
