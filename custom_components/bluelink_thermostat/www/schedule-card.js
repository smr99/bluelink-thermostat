/* Shows a BlueLink thermostat's weekly schedule and edits it.
 *
 *   type: custom:bluelink-schedule-card
 *   entity: sensor.hallway_schedule_period
 *   climate: climate.hallway  # Optional: normally found from the sensor's device
 *
 * The integration loads this file itself, so it isn't added as a resource.
 */

const DAYS = [
  ["mon", "Mon", "Monday"],
  ["tue", "Tue", "Tuesday"],
  ["wed", "Wed", "Wednesday"],
  ["thu", "Thu", "Thursday"],
  ["fri", "Fri", "Friday"],
  ["sat", "Sat", "Saturday"],
  ["sun", "Sun", "Sunday"],
];
const PERIODS = ["morning", "day", "evening", "night"];
const DAY_GROUPS = [
  ["Mon–Fri", [0, 1, 2, 3, 4]],
  ["Sat–Sun", [5, 6]],
  ["All", [0, 1, 2, 3, 4, 5, 6]],
];
const PROGRESS = {
  waiting: "Waiting for thermostat…",
  checking: "Change received. Checking that it lasts, which takes a few minutes…",
  failed: "The last change failed. This is the thermostat's actual schedule.",
};
const PRESETS = {
  hold: "A hold is active, so the schedule isn't being followed.",
  override: "An override is active until the next period starts.",
};

const STYLE = `
  :host { display: block; }
  ha-card { display: block; padding: 16px; color: var(--primary-text-color, #212121); }
  h2 { margin: 0 0 4px; font-size: 1.25rem; font-weight: 500; }
  p { margin: 0; }
  .legend { color: var(--secondary-text-color, #616161); font-size: .85rem; margin-bottom: 12px; }
  .heat { color: var(--bluelink-heat-color, light-dark(#b23c00, #ff9a62)); }
  .cool { color: var(--bluelink-cool-color, light-dark(#0b63b5, #74b9ff)); }
  .note { margin-bottom: 12px; padding: 8px 12px; border-radius: 8px; font-size: .9rem;
    background: var(--secondary-background-color, #eee); }
  .note.failed, .error { border-left: 4px solid var(--error-color, #db4437); }
  .note.busy { border-left: 4px solid var(--primary-color, #03a9f4); }
  [hidden] { display: none !important; }
  .grid { display: grid; grid-template-columns: auto repeat(4, minmax(0, 1fr)); gap: 4px; }
  .grid > div { align-self: center; font-size: .85rem; }
  .head { text-align: center; color: var(--secondary-text-color, #616161); }
  .dayname { padding-right: 6px; font-weight: 500; }
  .dayname.edited::after { content: " •"; color: var(--primary-color, #03a9f4); }
  button { font: inherit; color: inherit; cursor: pointer; }
  button:focus-visible, input:focus-visible { outline: 2px solid var(--primary-color, #03a9f4); outline-offset: 1px; }
  .cell { display: flex; flex-direction: column; align-items: center; gap: 2px; min-height: 48px;
    justify-content: center; padding: 4px 2px; border-radius: 8px; border: 2px solid transparent;
    background: var(--secondary-background-color, #eee); }
  .cell:disabled { cursor: default; }
  .cell[aria-current] { border-color: var(--primary-color, #03a9f4); }
  .cell.selected { background: color-mix(in srgb, var(--primary-color, #03a9f4) 25%, transparent); }
  .time { font-weight: 500; font-size: .9rem; white-space: nowrap; }
  .temps { font-size: .8rem; white-space: nowrap; }
  form { margin-top: 16px; padding-top: 16px; border-top: 1px solid var(--divider-color, #ddd); }
  h3 { margin: 0 0 12px; font-size: 1rem; font-weight: 500; }
  .fields { display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 12px; }
  label { display: flex; flex-direction: column; gap: 4px; font-size: .85rem; flex: 1 1 90px; }
  input { font: inherit; font-size: 1rem; color: inherit; box-sizing: border-box; width: 100%; min-height: 40px;
    padding: 6px 8px; border-radius: 6px; border: 1px solid var(--secondary-text-color, #757575);
    background: var(--card-background-color, #fff); }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }
  .chips button, .actions button { min-height: 40px; padding: 0 12px; border-radius: 20px;
    border: 1px solid var(--secondary-text-color, #757575); background: none; }
  .chips button[aria-pressed="true"], .actions .save { border-color: transparent;
    background: var(--primary-color, #03a9f4); color: var(--text-primary-color, #fff); }
  .groups button { border-style: dashed; }
  .actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 12px; }
  .actions button:disabled { opacity: .5; cursor: default; }
  .error { padding: 8px 12px; margin-top: 8px; }
`;

function make(tag, properties = {}, ...children) {
  const element = Object.assign(document.createElement(tag), properties);
  element.append(...children);
  return element;
}

class BluelinkScheduleCard extends HTMLElement {
  static getConfigForm() {
    return {
      schema: [
        {
          name: "entity",
          required: true,
          selector: {
            entity: {
              filter: { integration: "bluelink_thermostat", domain: "sensor", device_class: "enum" },
            },
          },
        },
        { name: "title", selector: { text: {} } },
      ],
    };
  }

  static getStubConfig(hass) {
    const entity = Object.keys(hass.states).find(
      (id) => id.startsWith("sensor.") && "program_1" in hass.states[id].attributes
    );
    return { entity: entity || "" };
  }

  setConfig(config) {
    if (!config.entity) throw new Error("Choose the thermostat's schedule period sensor");
    this._config = config;
    this._edit = null;
    this._build();
    if (this._hass) this._update();
  }

  set hass(hass) {
    this._hass = hass;
    if (this._config) this._update();
  }

  getCardSize() {
    return 8;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: "auto" };
  }

  // ---- What Home Assistant reports

  get _sensor() {
    return this._hass.states[this._config.entity];
  }

  /** The climate entity of the same thermostat. */
  get _climateId() {
    if (this._config.climate) return this._config.climate;
    const entities = this._hass.entities || {};
    const device = entities[this._config.entity]?.device_id;
    return (
      device &&
      Object.keys(entities).find(
        (id) => id.startsWith("climate.") && entities[id].device_id === device
      )
    );
  }

  _program(day) {
    return this._sensor?.attributes[`program_${day + 1}`];
  }

  /** The [day, period] the thermostat is in, or null. */
  _now() {
    const period = this._sensor?.state;
    if (!PERIODS.includes(period)) return null;
    const parts = Object.fromEntries(
      new Intl.DateTimeFormat("en-GB", {
        timeZone: this._hass.config?.time_zone,
        weekday: "short",
        hour: "2-digit",
        minute: "2-digit",
        hourCycle: "h23",
      })
        .formatToParts(new Date())
        .map((part) => [part.type, part.value])
    );
    let day = DAYS.findIndex(([, short]) => short === parts.weekday);
    // The last period runs past midnight, so early on it is still yesterday's.
    const morning = this._program(day)?.morning.time;
    if (period === "night" && morning && `${parts.hour}:${parts.minute}` < morning) {
      day = (day + 6) % 7;
    }
    return [day, period];
  }

  _formatTime(time) {
    const { language = "en", time_format: format } = this._hass.locale || {};
    const options = { hour: "numeric", minute: "2-digit", timeZone: "UTC" };
    if (format === "24") options.hourCycle = "h23";
    if (format === "12") options.hour12 = true;
    const locale = format === "system" ? undefined : language;
    return new Intl.DateTimeFormat(locale, options).format(new Date(`2000-01-01T${time}:00Z`));
  }

  // ---- The week

  _build() {
    const root = this.shadowRoot || this.attachShadow({ mode: "open" });
    this._title = make("h2");
    this._preset = make("p", { className: "note" });
    this._progress = make("p", { className: "note" });
    this._progress.setAttribute("role", "status");
    this._message = make("p", { className: "note" });
    this._unit = make("span");
    this._legend = make(
      "p",
      { className: "legend" },
      "Start time, then ",
      make("span", { className: "heat", textContent: "heat" }),
      " / ",
      make("span", { className: "cool", textContent: "cool" }),
      " in ",
      this._unit
    );
    this._grid = make("div", { className: "grid" });
    this._grid.append(
      make("div"),
      ...PERIODS.map((p) => make("div", { className: "head", textContent: capitalize(p) }))
    );
    this._rows = DAYS.map(([, short], day) => {
      const name = make("div", { className: "dayname", textContent: short });
      const cells = PERIODS.map((period) => {
        const time = make("span", { className: "time" });
        const heat = make("span", { className: "heat" });
        const cool = make("span", { className: "cool" });
        const temps = make("span", { className: "temps" }, heat, " / ", cool);
        const button = make("button", { type: "button", className: "cell" }, time, temps);
        button.addEventListener("click", () => this._open(day, period));
        return { button, time, heat, cool, temps };
      });
      this._grid.append(name, ...cells.map((cell) => cell.button));
      return { name, cells };
    });
    this._editor = make("div");
    root.replaceChildren(
      make("style", { textContent: STYLE }),
      make(
        "ha-card",
        {},
        this._title,
        this._preset,
        this._progress,
        this._message,
        this._legend,
        this._grid,
        this._editor
      )
    );
  }

  _update() {
    const sensor = this._sensor;
    const climate = this._hass.states[this._climateId];
    this._title.textContent = this._config.title || "Schedule";

    const programs = DAYS.map((_, day) => this._program(day));
    const any = programs.some(Boolean);
    const complete = programs.every(Boolean);
    const unit = sensor?.attributes.temperature_unit;
    this._editable = complete && !!unit && !!climate;
    let message = "";
    if (!sensor) message = `${this._config.entity} wasn't found.`;
    else if (sensor.state === "unavailable") {
      message = "The thermostat is offline, so its schedule can't be shown.";
    } else if (!any) message = "The thermostat's schedule couldn't be read.";
    else if (!unit) message = "The thermostat's temperature unit couldn't be read, so the schedule can't be edited.";
    else if (!complete) message = "Part of the schedule couldn't be read, so it can't be edited.";
    else if (!climate) message = "The thermostat's climate entity wasn't found, so the schedule can't be edited.";
    this._show(this._message, message);
    this._show(this._preset, any && PRESETS[climate?.attributes.preset_mode]);

    const status = sensor?.attributes.edit_status;
    this._show(this._progress, PROGRESS[status]);
    this._progress.className = `note ${status === "failed" ? "failed" : "busy"}`;

    this._grid.hidden = !any;
    this._legend.hidden = !any || !unit;
    this._unit.textContent = unit ?? "";
    const now = this._now();
    const edited = sensor?.attributes.edited_days || [];
    this._rows.forEach(({ name, cells }, day) => {
      name.classList.toggle("edited", edited.includes(DAYS[day][0]));
      cells.forEach((cell, index) => {
        const period = PERIODS[index];
        const value = programs[day]?.[period];
        const current = !!now && now[0] === day && now[1] === period;
        const time = value ? this._formatTime(value.time) : "–";
        cell.time.textContent = time;
        cell.temps.hidden = !value || value.heat === null;
        cell.heat.textContent = value?.heat ?? "";
        cell.cool.textContent = value?.cool ?? "";
        cell.button.disabled = !this._editable;
        cell.button.classList.toggle(
          "selected",
          !!this._edit && this._edit.period === period && this._edit.days.has(day)
        );
        if (current) cell.button.setAttribute("aria-current", "true");
        else cell.button.removeAttribute("aria-current");
        cell.button.setAttribute(
          "aria-label",
          `${DAYS[day][2]} ${period}, ${time}` +
            (cell.temps.hidden ? "" : `, heat ${value.heat}, cool ${value.cool}`) +
            (current ? ", current period" : "")
        );
      });
    });
    if (this._edit && !this._editable) this._close();
  }

  _show(element, text) {
    element.hidden = !text;
    if (text && element.textContent !== text) element.textContent = text;
  }

  // ---- Editing one period

  _open(day, period) {
    const value = this._program(day)[period];
    // Both are for the thermostat's own unit, unlike the climate entity's limits.
    const unit = this._sensor.attributes.temperature_unit;
    const step = this._hass.states[this._climateId].attributes.target_temp_step;
    const number = (v) => make("input", { type: "number", step, required: true, value: v });
    const edit = (this._edit = {
      day,
      period,
      days: new Set([day]),
      before: this._snapshot(),
      time: make("input", { type: "time", step: 600, required: true, value: value.time }),
      heat: number(value.heat),
      cool: number(value.cool),
      error: make("p", { className: "error", hidden: true }),
      save: make("button", { type: "submit", className: "save", textContent: "Save" }),
    });
    edit.error.setAttribute("role", "alert");

    edit.chips = DAYS.map(([, short, long], index) => {
      const chip = make("button", { type: "button", textContent: short });
      chip.setAttribute("aria-label", long);
      chip.addEventListener("click", () => {
        if (!edit.days.delete(index)) edit.days.add(index);
        this._updateEditor();
      });
      return chip;
    });
    const groups = DAY_GROUPS.map(([textContent, days]) => {
      const button = make("button", { type: "button", textContent });
      button.addEventListener("click", () => {
        edit.days = new Set(days);
        this._updateEditor();
      });
      return button;
    });
    const cancel = make("button", { type: "button", textContent: "Cancel" });
    cancel.addEventListener("click", () => this._close(true));

    // The integration checks the values, and explains what is wrong with them.
    const form = make(
      "form",
      { noValidate: true },
      make("h3", { textContent: `${capitalize(period)} period` }),
      make(
        "div",
        { className: "fields" },
        make("label", {}, "Starts at", edit.time),
        make("label", {}, `Heat (${unit})`, edit.heat),
        make("label", {}, `Cool (${unit})`, edit.cool)
      ),
      make("p", { className: "legend", textContent: "Use these values on:" }),
      make("div", { className: "chips" }, ...edit.chips),
      make("div", { className: "chips groups" }, ...groups),
      edit.error,
      make("div", { className: "actions" }, cancel, edit.save)
    );
    form.addEventListener("input", () => this._updateEditor());
    form.addEventListener("keydown", (event) => {
      if (event.key === "Escape") this._close(true);
    });
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      this._save();
    });
    this._editor.replaceChildren(form);
    this._updateEditor();
    edit.time.focus({ preventScroll: true });
    form.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  /** The schedule as it is now, to tell whether it changes during editing. */
  _snapshot() {
    return DAYS.map((_, day) => this._program(day));
  }

  _updateEditor() {
    const edit = this._edit;
    edit.chips.forEach((chip, day) => chip.setAttribute("aria-pressed", String(edit.days.has(day))));
    const filled = [edit.time, edit.heat, edit.cool].every((input) => input.value !== "");
    const differs = [...edit.days].some((day) => {
      const was = edit.before[day][edit.period];
      return (
        was.time !== edit.time.value.slice(0, 5) ||
        was.heat !== Number(edit.heat.value) ||
        was.cool !== Number(edit.cool.value)
      );
    });
    edit.save.disabled = edit.saving || !filled || !differs;
    edit.save.textContent = edit.saving ? "Saving…" : "Save";
    this._update();
  }

  _close(refocus = false) {
    const edit = this._edit;
    this._edit = null;
    this._editor.replaceChildren();
    this._update();
    if (refocus) this._rows[edit.day].cells[PERIODS.indexOf(edit.period)].button.focus();
  }

  async _save() {
    const edit = this._edit;
    if (edit.save.disabled) return;
    const days = [...edit.days].sort();
    edit.saving = true;
    edit.error.hidden = true;
    this._updateEditor();
    try {
      await this._hass.callService(
        "bluelink_thermostat",
        "set_schedule",
        {
          days: days.map((day) => DAYS[day][0]),
          period: edit.period,
          start_time: edit.time.value,
          heat: Number(edit.heat.value),
          cool: Number(edit.cool.value),
          based_on: Object.fromEntries(days.map((day) => [`program_${day + 1}`, edit.before[day]])),
        },
        { entity_id: this._climateId },
        false
      );
    } catch (error) {
      const message = error?.message || "The change couldn't be saved.";
      edit.saving = false;
      if (this._edit !== edit) {
        // The editor was closed meanwhile, so show it like Home Assistant's own errors.
        document
          .querySelector("home-assistant")
          ?.dispatchEvent(new CustomEvent("hass-notification", { detail: { message } }));
        return;
      }
      edit.error.textContent = message;
      edit.error.hidden = false;
      // The week above now shows the change that caused this, so saving again means that
      // it has been seen. After other errors, it can still show the failed edit instead.
      if (error?.translation_key === "schedule_changed") edit.before = this._snapshot();
      this._updateEditor();
      return;
    }
    if (this._edit === edit) this._close(true);
  }
}

function capitalize(text) {
  return text[0].toUpperCase() + text.slice(1);
}

if (!customElements.get("bluelink-schedule-card")) {
  customElements.define("bluelink-schedule-card", BluelinkScheduleCard);
  (window.customCards ||= []).push({
    type: "bluelink-schedule-card",
    name: "BlueLink schedule",
    description: "Shows and edits a BlueLink thermostat's weekly schedule",
    preview: true,
  });
}
