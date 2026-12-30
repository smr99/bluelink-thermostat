import logging
import os
import queue
import threading
import tkinter as tk
from tkinter import ttk
from datetime import datetime
import json
from dotenv import load_dotenv
from custom_components.bluelink_thermostat import BluelinkClient

# How often the main thread checks for results posted by background
# network threads (ms). Tkinter calls must stay on the main thread, so
# workers hand results back via a thread-safe queue instead of touching
# widgets or calling self.after() themselves.
UI_QUEUE_POLL_MS = 100

# The log has a login token and private details of the thermostats, so if this
# creates it, only this user can read it.
os.umask(0o077)

# Everything shown in the GUI log pane is also written here, plus any
# warnings/exceptions logged by BluelinkClient (e.g. failed requests,
# conversion errors) that would otherwise only go to the GUI or nowhere.
LOG_FILE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dev-app.log")
logging.basicConfig(
    filename=LOG_FILE_PATH,
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# Credentials are read from the environment (optionally via a .env file),
# not hardcoded. Set BLUELINK_USERNAME and BLUELINK_PASSWORD.
load_dotenv()
USERNAME = os.environ.get("BLUELINK_USERNAME")
PASSWORD = os.environ.get("BLUELINK_PASSWORD")


class ThreePaneApp(tk.Tk):
    def __init__(self, client):
        super().__init__()
        self.title("Three-Pane GUI Example")
        self.geometry("1600x1200")
        
        self.client = client
        self._device_map = {}
        self._selected_device = None
        self._last_raw = {}
        self._ui_queue = queue.Queue()
        self.after(UI_QUEUE_POLL_MS, self._drain_ui_queue)

        # Create main vertical layout
        self.paned = ttk.PanedWindow(self, orient=tk.VERTICAL)
        self.paned.pack(fill=tk.BOTH, expand=True)

        # --- Top pane: Button grid ---
        self.button_frame = ttk.Frame(self.paned, padding=10)
        self.create_buttons(self.button_frame)
        self.paned.add(self.button_frame, weight=1)

        # --- Middle pane: Dynamic status labels ---
        self.status_frame = ttk.Frame(self.paned, padding=10)
        self.create_status_area(self.status_frame)
        self.create_device_area(self.status_frame)
        self.paned.add(self.status_frame, weight=1)

        # --- Bottom pane: Log output ---
        self.log_frame = ttk.Frame(self.paned, padding=10)
        self.create_log_area(self.log_frame)
        self.paned.add(self.log_frame, weight=2)

    def create_buttons(self, parent):
        ttk.Button(parent, text='Login', command=self.login).grid(row=0, column=0, padx=5, pady=5, sticky="nsew")
        ttk.Button(parent, text='Load Devices', command=self.load_devices).grid(row=0, column=1, padx=5, pady=5, sticky="nsew")
        self.create_device_dropdown(parent, 0, 2)

        ttk.Button(parent, text='Update Status', command=self.poll_status).grid(row=1, column=0, padx=5, pady=5, sticky="nsew")
        self.create_fan_mode_controls(parent, 1, 1)
        self.create_system_mode_controls(parent, 2, 1)
        self.create_hold_controls(parent, 3, 1)
        self.create_setpoint_controls(parent, 4, 1)
        self.create_override_controls(parent, 5, 1)

    def create_fan_mode_controls(self, parent, row, column):
        """Dropdown + button to call BluelinkClient.set_fan_mode."""
        ttk.Label(parent, text="Fan Mode:", font=("Segoe UI", 10, "bold")).grid(row=row, column=column, sticky="w", pady=5)
        self.fan_mode_var = tk.StringVar()
        fan_mode_dropdown = ttk.Combobox(
            parent, textvariable=self.fan_mode_var,
            values=sorted(BluelinkClient.FAN_MODE_TO_VALUE), state="readonly")
        fan_mode_dropdown.grid(row=row, column=column + 1, sticky="w", pady=5)
        ttk.Button(parent, text='Set Fan Mode', command=self.set_fan_mode) \
            .grid(row=row, column=column + 2, padx=5, pady=5, sticky="nsew")

    def create_system_mode_controls(self, parent, row, column):
        """Dropdown + button to call BluelinkClient.set_system_mode."""
        ttk.Label(parent, text="System Mode:", font=("Segoe UI", 10, "bold")).grid(row=row, column=column, sticky="w", pady=5)
        self.system_mode_var = tk.StringVar()
        system_mode_dropdown = ttk.Combobox(
            parent, textvariable=self.system_mode_var,
            values=sorted(BluelinkClient.SYSTEM_MODE_TO_VALUE), state="readonly")
        system_mode_dropdown.grid(row=row, column=column + 1, sticky="w", pady=5)
        ttk.Button(parent, text='Set System Mode', command=self.set_system_mode) \
            .grid(row=row, column=column + 2, padx=5, pady=5, sticky="nsew")

    def create_hold_controls(self, parent, row, column):
        """Dropdown + button to call BluelinkClient.set_hold."""
        ttk.Label(parent, text="Hold:", font=("Segoe UI", 10, "bold")).grid(row=row, column=column, sticky="w", pady=5)
        self.hold_var = tk.StringVar()
        hold_dropdown = ttk.Combobox(
            parent, textvariable=self.hold_var,
            values=["on", "off"], state="readonly")
        hold_dropdown.grid(row=row, column=column + 1, sticky="w", pady=5)
        ttk.Button(parent, text='Set Hold', command=self.set_hold) \
            .grid(row=row, column=column + 2, padx=5, pady=5, sticky="nsew")

    def create_setpoint_controls(self, parent, row, column):
        """Entry + button to call BluelinkClient.set_setpoint, in the
        thermostat's own unit."""
        ttk.Label(parent, text="Setpoint:", font=("Segoe UI", 10, "bold")).grid(row=row, column=column, sticky="w", pady=5)
        self.setpoint_var = tk.StringVar()
        setpoint_entry = ttk.Entry(parent, textvariable=self.setpoint_var, width=10)
        setpoint_entry.grid(row=row, column=column + 1, sticky="w", pady=5)
        ttk.Button(parent, text='Set Setpoint', command=self.set_setpoint) \
            .grid(row=row, column=column + 2, padx=5, pady=5, sticky="nsew")

    def create_override_controls(self, parent, row, column):
        """Dropdown + button to call BluelinkClient.set_override.
        Both on and off are confirmed live."""
        ttk.Label(parent, text="Override:", font=("Segoe UI", 10, "bold")).grid(row=row, column=column, sticky="w", pady=5)
        self.override_var = tk.StringVar()
        override_dropdown = ttk.Combobox(
            parent, textvariable=self.override_var,
            values=["on", "off"], state="readonly")
        override_dropdown.grid(row=row, column=column + 1, sticky="w", pady=5)
        ttk.Button(parent, text='Set Override', command=self.set_override) \
            .grid(row=row, column=column + 2, padx=5, pady=5, sticky="nsew")

    def create_device_dropdown(self, parent, row, column):
        """Add a device selection combobox with handler."""
        ttk.Label(parent, text="Select Device:", font=("Segoe UI", 10, "bold")).grid(row=row, column=column, sticky="w", pady=5)
        self.device_var = tk.StringVar()
        self.device_dropdown = ttk.Combobox(parent, textvariable=self.device_var, values=[], state="readonly")
        self.device_dropdown.grid(row=row, column=column+1, sticky="w", pady=5)
    
        # Bind selection change
        self.device_dropdown.bind("<<ComboboxSelected>>", self.on_device_select)

    # -------------------------------
    def on_device_select(self, event):
        selected = self.device_var.get()
        self._selected_device = self._device_map.get(selected)
        self.log_message(f"Device selected: {selected}")
        if self._selected_device is not None:
            self.update_device_info(self._selected_device)

    # -------------------------------
    def create_status_area(self, parent):
        """Create a set of text labels that can be updated."""

        self.status = {}
        fields = BluelinkClient.ThermostatStatus("").field_names

        for idx, key in enumerate(fields):
            ttk.Label(parent, text=f"{key}:", font=("Segoe UI", 10, "bold")) \
                .grid(row=idx, column=0, sticky="w", pady=2)

            value_label = ttk.Label(parent, text="N/A")
            value_label.grid(row=idx, column=1, sticky="w", pady=2)
            self.status[key] = value_label

        parent.columnconfigure(1, weight=1)

    # -------------------------------
    def create_device_area(self, parent):
        """Labels for Device-level fields (uuid, name, timestamps, etc.),
        shown alongside the ThermostatStatus labels in columns 2/3."""

        self.device_info = {}
        fields = BluelinkClient.Device({}).field_names

        for idx, key in enumerate(fields):
            ttk.Label(parent, text=f"{key}:", font=("Segoe UI", 10, "bold")) \
                .grid(row=idx, column=2, sticky="w", pady=2, padx=(20, 0))

            value_label = ttk.Label(parent, text="N/A")
            value_label.grid(row=idx, column=3, sticky="w", pady=2)
            self.device_info[key] = value_label

        parent.columnconfigure(3, weight=1)

    # -------------------------------
    def update_device_info(self, device: BluelinkClient.Device):
        """Update the Device-level labels. Unlike update_status, this
        doesn't log every field -- Device info is mostly static metadata
        from the device list, not the volatile live state worth diffing."""
        for key in device.field_names:
            self.device_info[key].configure(text=getattr(device, key))

    # -------------------------------
    def update_status(self, dev_status: BluelinkClient.ThermostatStatus):
        """Update a status label dynamically."""
        self.log_message(f'Raw status data: {json.dumps(dev_status.raw, indent=4, sort_keys=True)}')
        self._log_raw_diff(dev_status.raw)
        for key in dev_status.field_names:
            self.log_message(f"Processing field '{key}'")   
            value = getattr(dev_status, key)
            self.status[key].configure(text=str(value))
            self.log_message(f"Updated '{key}' to '{value}'")

    # -------------------------------
    def _log_raw_diff(self, raw: dict):
        """Log which raw fields changed since the last poll of this device.

        This is the main tool for learning the protocol: change one thing
        on the phone app or thermostat, poll again, and see exactly which
        raw field(s) moved.
        """
        device = self._selected_device
        if device is None:
            return

        previous = self._last_raw.get(device.uuid)
        if previous is None:
            self.log_message(f"First snapshot captured ({len(raw)} fields)")
        else:
            diff = BluelinkClient.diff_raw_status(previous, raw)
            if diff:
                lines = [f"  {k}: {old!r} -> {new!r}" for k, (old, new) in sorted(diff.items())]
                self.log_message("Changed fields since last poll:\n" + "\n".join(lines))
            else:
                self.log_message("No raw fields changed since last poll")

        self._last_raw[device.uuid] = raw

    # -------------------------------
    def create_log_area(self, parent):
        """Scrolling text log."""
        self.log_text = tk.Text(parent, height=10, wrap=tk.WORD, state=tk.DISABLED)
        scrollbar = ttk.Scrollbar(parent, orient=tk.VERTICAL, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scrollbar.set)

        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

    # -------------------------------
    def _drain_ui_queue(self):
        """Run any callbacks background threads posted, then reschedule."""
        try:
            while True:
                callback = self._ui_queue.get_nowait()
                callback()
        except queue.Empty:
            pass
        self.after(UI_QUEUE_POLL_MS, self._drain_ui_queue)

    # -------------------------------
    def log_message(self, message):
        """Append message to the log pane (with timestamp) and to the log file."""
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, f"[{timestamp}] {message}\n")
        self.log_text.configure(state=tk.DISABLED)
        self.log_text.see(tk.END)
        logger.info(message)

            
    def login(self):
        def worker():
            status = self.client.login()
            self._ui_queue.put(lambda: self.log_message(
                f'Login status: {status}, token: {self.client.auth_token}'))
        threading.Thread(target=worker, daemon=True).start()

    def load_devices(self):
        def worker():
            self.client.load_device_list()
            self._ui_queue.put(self._show_devices)
        threading.Thread(target=worker, daemon=True).start()

    def _show_devices(self):
        devices = self.client.device_list
        self._device_map = {str(d): d for d in devices}
        self.device_dropdown.configure(values=list(self._device_map.keys()))
        if devices:
            first = str(devices[0])
            self.device_var.set(first)
            self._selected_device = self._device_map[first]
            self.update_device_info(self._selected_device)
            self.update_status(self._selected_device.status)
        else:
            self.device_var.set("")
            self.update_device_info(BluelinkClient.Device({}))
            self.update_status(BluelinkClient.ThermostatStatus({}))

    def poll_status(self):
        if not self._selected_device: return
        device = self._selected_device

        def worker():
            status = self.client.get_device_status(device)
            self._ui_queue.put(lambda: self._show_status(status))
        threading.Thread(target=worker, daemon=True).start()

    def _show_status(self, status):
        if status is None:
            self.log_message("Failed to fetch device status")
            return
        self.update_status(status)

    def set_fan_mode(self):
        if not self._selected_device: return
        mode = self.fan_mode_var.get()
        if not mode: return
        device = self._selected_device
        self.log_message(f"Setting fan mode to '{mode}'...")

        def worker():
            status = self.client.set_fan_mode(device, mode)
            self._ui_queue.put(lambda: self._show_set_result(f"Set fan mode to '{mode}'", status))
        threading.Thread(target=worker, daemon=True).start()

    def set_system_mode(self):
        if not self._selected_device: return
        mode = self.system_mode_var.get()
        if not mode: return
        device = self._selected_device
        self.log_message(f"Setting system mode to '{mode}'...")

        def worker():
            status = self.client.set_system_mode(device, mode)
            self._ui_queue.put(lambda: self._show_set_result(f"Set system mode to '{mode}'", status))
        threading.Thread(target=worker, daemon=True).start()

    def set_hold(self):
        if not self._selected_device: return
        choice = self.hold_var.get()
        if not choice: return
        active = choice == "on"
        device = self._selected_device
        self.log_message(f"Setting hold to '{choice}'...")

        def worker():
            status = self.client.set_hold(device, active)
            self._ui_queue.put(lambda: self._show_set_result(f"Set hold to '{choice}'", status))
        threading.Thread(target=worker, daemon=True).start()

    def set_override(self):
        if not self._selected_device: return
        choice = self.override_var.get()
        if not choice: return
        active = choice == "on"
        device = self._selected_device
        self.log_message(f"Setting override to '{choice}'...")

        def worker():
            status = self.client.set_override(device, active)
            self._ui_queue.put(lambda: self._show_set_result(f"Set override to '{choice}'", status))
        threading.Thread(target=worker, daemon=True).start()

    def set_setpoint(self):
        if not self._selected_device: return
        text = self.setpoint_var.get().strip()
        if not text: return
        try:
            degrees = float(text)
        except ValueError:
            self.log_message(f"Invalid setpoint '{text}' (expected a number)")
            return
        device = self._selected_device
        self.log_message(f"Setting setpoint to {degrees} degrees...")

        def worker():
            try:
                status = self.client.set_setpoint(device, degrees)
            except ValueError as e:
                message = f"Setpoint not sent. {e}"
                self._ui_queue.put(lambda: self.log_message(message))
                return
            self._ui_queue.put(lambda: self._show_set_result(f"Set setpoint to {degrees} degrees", status))
        threading.Thread(target=worker, daemon=True).start()

    def _show_set_result(self, action_label, status):
        if status is None:
            self.log_message(f"{action_label} failed (no response)")
            return
        # Confirmed live: a setstateattr write response's own body can
        # echo a field in a different/inconsistent encoding than a real
        # GET poll (e.g. a raw, non-doubled setpoint -- 22 instead of
        # 44 -- which would display as 11.0C through the normal /2
        # decoding). Writes have also been observed to be silently
        # rejected or delayed until the device's next check-in. So the
        # write response isn't a trustworthy status snapshot: don't
        # display it or feed it into update_status (which would also
        # corrupt the diff baseline in _last_raw). Log it raw for
        # debugging only, and tell the user to poll for ground truth.
        self.log_message(
            f"{action_label}: request completed. Raw response (not necessarily reliable): "
            f"{json.dumps(status.raw, indent=4, sort_keys=True)}"
        )
        self.log_message("Poll Update Status to confirm the actual applied value.")


if __name__ == "__main__":
    if not USERNAME or not PASSWORD:
        raise SystemExit(
            "Set BLUELINK_USERNAME and BLUELINK_PASSWORD environment variables before running."
        )
    client = BluelinkClient.BluelinkClient(USERNAME, PASSWORD)
    app = ThreePaneApp(client)
    app.mainloop()
