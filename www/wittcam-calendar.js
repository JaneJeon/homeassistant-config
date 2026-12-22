// Calendar keys are camera dates. Keep them as ISO strings, even when the
// viewer's phone is a day ahead. UTC here is just for calendar arithmetic.
const dayMs = 86400000;
const stamp = (date) => Date.parse(date + "T00:00:00Z");
const iso = (ms) => new Date(ms).toISOString().slice(0, 10);
const format = (date, options) =>
  new Date(stamp(date)).toLocaleDateString("en-US", {
    timeZone: "UTC",
    ...options,
  });
const shortDate = (date) =>
  format(date, { month: "short", day: "numeric", year: "numeric" });
const folder =
  "/media-browser/browser/app%2Cmedia-source%3A%2F%2Fmedia_source/%2Cmedia-source%3A%2F%2Fmedia_source%2Flocal%2FWittCam";

class WittcamCalendar extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.shadowRoot.innerHTML = `
      <style>
        :host {display:block; --accent:var(--primary-color); --muted:var(--secondary-text-color); --line:var(--divider-color)}
        .actions {display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:var(--grid-card-gap,8px)}
        .actions button,.actions a {display:flex; align-items:center; justify-content:center; gap:8px; width:100%; min-height:52px; box-sizing:border-box; font-size:14px; font-weight:500; color:var(--primary-text-color); border:0; border-radius:var(--ha-card-border-radius,12px); text-decoration:none}
        ha-icon {color:var(--accent); --mdc-icon-size:22px}
        dialog {box-sizing:border-box; width:min(440px,calc(100% - 24px)); max-width:none; max-height:calc(100dvh - 32px); overflow:auto; overscroll-behavior:contain; border:0; border-radius:20px; padding:0 20px 20px; background:var(--card-background-color,#fff); color:var(--primary-text-color); font:inherit; font-size:14px; box-shadow:0 8px 32px #0003}
        dialog::backdrop {background:rgb(0 0 0 / .5)}
        header {position:sticky; top:0; background:inherit; z-index:1; padding-top:8px}
        #close {display:grid;place-items:center;border:0;width:44px;margin-right:-8px}
        #close ha-icon {color:inherit}
        @media (max-width:360px) {dialog {padding-inline:12px} .actions button,.actions a {gap:4px}}
        header,nav,.row {display:flex; align-items:center; gap:8px; justify-content:space-between}
        h2 {font-size:18px; font-weight:500; margin:0}
        button, input {font:inherit; cursor:pointer; accent-color:var(--accent)}
        button {background:transparent;min-height:44px; color:inherit; border:1px solid var(--line);border-radius:12px;padding:8px; font-weight:500}
        button:focus-visible,a:focus-visible {outline:2px solid var(--accent);outline-offset:1px}
        button:disabled {cursor:default;opacity:.36}
        button:not(:disabled):hover {box-shadow:inset 0 0 0 2px var(--accent)}
        [hidden]{display:none!important}
        .row button {flex:1; text-align:left; padding:9px 12px; font-size:15px}
        .row button[aria-expanded=true] {border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent)}
        small {display:block;color:var(--muted);font-size:12px;line-height:1.6; font-weight:400}
        #zone {margin:0 0 12px}
        #calendar {margin:8px 0;border-bottom:1px solid var(--line);padding-bottom:8px}
        nav button {width:44px; border:0; font-size:23px;line-height:1}
        #grid {display:grid; grid-template-columns:repeat(7,minmax(0,1fr)); text-align:center;gap:2px 0}
        #grid small {padding:4px 0}
        #grid button {padding:0;border:0;min-height:40px;border-radius:10px;font-weight:500}
        #grid button:disabled {font-weight:400}
        #grid .inside {background:color-mix(in srgb,var(--accent) 12%,transparent);border-radius:0}
        #grid [aria-pressed=true]:enabled,#make {background:var(--accent); color:var(--text-primary-color,#fff)}
        #calendar p,#summary,#recovery-note {margin:10px 0 2px;color:var(--muted);line-height:1.45}
        label {display:flex;align-items:center;gap:8px;min-height:42px}
        input {width:18px;height:18px;margin:0}
        #make,#watch,#cancel {width:100%;margin:12px 0 4px}
        #watch,#retry,#cancel {color:var(--accent)}
        #status:not(:empty),#error:not(:empty) {margin-top:10px;line-height:1.5}
        #error {color:var(--error-color)}
        video {display:block;width:100%;max-height:60vh;background:#000;border-radius:10px;margin-top:12px}
        #retry {margin-top:8px}
      </style>
      <div class="actions">
        <ha-card><button id="open" aria-haspopup="dialog" aria-controls="dialog"><ha-icon icon="mdi:timelapse" aria-hidden="true"></ha-icon>Time-lapse</button></ha-card>
        <ha-card><a href="${folder}"><ha-icon icon="mdi:movie-open-play-outline" aria-hidden="true"></ha-icon>Recordings</a></ha-card>
      </div>
      <dialog id="dialog" aria-labelledby="title" aria-describedby="zone">
        <header>
          <h2 id="title" tabindex="-1" autofocus>Time-lapse</h2>
          <button id="close" aria-label="Close time-lapse"><ha-icon icon="mdi:close" aria-hidden="true"></ha-icon></button>
        </header>
        <small id="zone"></small>
        <div id="range" hidden>
          <div class="row">
            <button id="start" aria-controls="calendar"><small>First day</small><span></span></button>
            <button id="end" aria-controls="calendar"><small>Last day</small><span></span></button>
          </div>
          <div id="calendar" hidden>
            <nav aria-label="Calendar month"><button id="prev" aria-label="Previous month">‹</button>
              <strong id="month" aria-live="polite"></strong>
              <button id="next" aria-label="Next month">›</button></nav>
            <div id="grid"></div>
            <p id="hint"></p>
            <small id="recovery-legend" hidden>* Recovered from saved video</small>
          </div>
          <label hidden><input type="checkbox" id="daily">One photo per day, closest to noon</label>
          <p id="summary" aria-live="polite"></p>
          <p id="recovery-note" aria-live="polite" hidden></p>
          <button id="make">Create time-lapse</button>
          <small>Replaces the last custom video. Your photos stay saved.</small>
        </div>
        <div id="status" role="status"></div>
        <button id="cancel" hidden>Cancel this time-lapse</button>
        <div id="error" role="alert"></div>
        <button id="retry" hidden>Reload dates</button>
        <button id="watch" hidden>Watch latest time-lapse</button>
        <video controls playsinline hidden></video>
      </dialog>`;
    this.$ = (selector) => this.shadowRoot.querySelector(selector);
    const dialog = this.$("#dialog");
    this.$("#open").onclick = () => {
      dialog.showModal();
      dialog.scrollTop = 0;
      this.load();
    };
    this.$("#close").onclick = () => dialog.close();
    // A drag that starts in the calendar or video shouldn't dismiss the dialog.
    const outside = (event) => {
      const rect = dialog.getBoundingClientRect();
      return (
        event.target === dialog &&
        (event.clientX < rect.left ||
          event.clientX > rect.right ||
          event.clientY < rect.top ||
          event.clientY > rect.bottom)
      );
    };
    let backdrop = false;
    dialog.onpointerdown = (event) => {
      backdrop = outside(event);
    };
    dialog.onclick = (event) => {
      if (backdrop && outside(event)) dialog.close();
      backdrop = false;
    };
    dialog.onclose = () => {
      if (dialog.open) return;
      this.revision++;
      this.editing = null;
      this.clearVideo();
      if (this.isConnected) this.$("#open").focus({ preventScroll: true });
    };
    this.$("#start").onclick = () => this.toggle("start");
    this.$("#end").onclick = () => this.toggle("end");
    this.$("#prev").onclick = () => this.move(-1);
    this.$("#next").onclick = () => this.move(1);
    this.$("#grid").onclick = (event) => {
      const date = event.target.dataset.day;
      if (!date || !this.allowed(date)) return;
      if (this.editing === "start") {
        this.start = date;
        if (this.end < date) this.end = date;
        this.editing = "end";
      } else {
        this.end = date;
        this.editing = null;
      }
      this.touched = true;
      this.draw();
      this.$("#end").focus({ preventScroll: true });
    };
    this.$("#daily").onchange = () => this.draw();
    this.$("#make").onclick = () => this.submit();
    this.$("#cancel").onclick = () => this.cancel();
    this.$("#retry").onclick = () => this.load();
    this.$("#watch").onclick = () => this.watch();
    this.onVisible = () => {
      if (!document.hidden && dialog.open) this.load();
    };
    this.revision = 0;
    this.playbackRequest = 0;
  }
  setConfig(config) {
    if (!config.entity)
      throw new Error("Select the WittCam last capture sensor.");
    this.entity = config.entity;
    this.sync();
  }
  set hass(value) {
    this.ha = value;
    this.sync();
  }
  connectedCallback() {
    document.addEventListener("visibilitychange", this.onVisible);
    this.sync();
  }
  disconnectedCallback() {
    document.removeEventListener("visibilitychange", this.onVisible);
    this.revision++;
    this.bound = false;
    if (this.$("#dialog").open) this.$("#dialog").close();
  }
  sync() {
    if (!this.ha || !this.entity || !this.isConnected) return;
    const sensor = this.ha.states[this.entity];
    if (
      this.bound &&
      this.sensor === sensor &&
      this.connection === this.ha.connection
    )
      return;
    const refresh =
      !this.bound ||
      this.connection !== this.ha.connection ||
      this.sensor?.state !== sensor?.state;
    this.sensor = sensor;
    this.connection = this.ha.connection;
    this.bound = true;
    const a = sensor?.attributes;
    if (this.pending && a?.export_id === this.pending) this.pending = null;
    if (this.playing && this.playing !== this.latest) this.clearVideo();
    if (!this.$("#dialog").open) return;
    if (refresh) this.load();
    else this.draw();
  }
  async call(service, service_data = {}) {
    const result = await this.ha.callWS({
      type: "call_service",
      domain: "wittcam",
      service,
      service_data,
      return_response: true,
    });
    return result.response;
  }
  async load() {
    const rev = ++this.revision;
    this.error = "";
    this.loading = true;
    this.draw();
    try {
      const {
        days,
        timezone,
        recovered_days = [],
      } = await this.call("available_days");
      if (rev !== this.revision) return;
      this.loadedAt = Date.now();
      this.days = days;
      this.recoveredDays = new Set(recovered_days);
      this.zone =
        timezone === "America/Los_Angeles" ? "Pacific time" : timezone;
      this.dates = Object.keys(days).sort();
      const latest = this.dates.at(-1);
      // A new capture may arrive while the calendar is open.
      if (
        (!this.touched && !this.editing) ||
        !days[this.start] ||
        !days[this.end]
      ) {
        if (this.touched)
          this.error =
            "Those dates are no longer available. Check the new selection.";
        this.start = this.end = latest;
        this.editing = null;
        this.touched = false;
      }
    } catch {
      if (rev !== this.revision) return;
      this.dates = null;
      this.error = "Couldn’t load recording dates. Try again.";
    } finally {
      if (rev === this.revision) {
        this.loading = false;
        this.draw();
      }
    }
  }
  allowed(date) {
    return !!this.days[date] && (this.editing !== "end" || date >= this.start);
  }
  toggle(field) {
    this.editing = this.editing === field ? null : field;
    this.month = this[field].slice(0, 7);
    this.draw();
    this.$("#" + field).focus({ preventScroll: true });
    if (this.editing && Date.now() - this.loadedAt > 60000) this.load();
  }
  move(step) {
    this.month = this.months[this.months.indexOf(this.month) + step];
    this.draw();
  }
  calendar() {
    this.months = [
      ...new Set(
        this.dates
          .filter((day) => this.allowed(day))
          .map((day) => day.slice(0, 7)),
      ),
    ];
    // Retention can remove the last selectable day of the visible month.
    if (!this.months.includes(this.month))
      this.month = this[this.editing].slice(0, 7);
    const first = this.month + "-01";
    this.$("#month").textContent = format(first, {
      month: "long",
      year: "numeric",
    });
    this.$("#prev").disabled = this.month === this.months[0];
    this.$("#next").disabled = this.month === this.months.at(-1);
    const grid = this.$("#grid");
    grid.innerHTML = ["Su", "Mo", "Tu", "We", "Th", "Fr", "Sa"]
      .map((d) => `<small>${d}</small>`)
      .join("");
    for (let i = 0; i < new Date(stamp(first)).getUTCDay(); i++)
      grid.append(document.createElement("span"));
    for (let ms = stamp(first); iso(ms).startsWith(this.month); ms += dayMs) {
      const date = iso(ms);
      const button = document.createElement("button");
      button.dataset.day = date;
      const recovered = this.recoveredDays.has(date);
      button.textContent = Number(date.slice(-2)) + (recovered ? "*" : "");
      button.disabled = !this.allowed(date);
      const count = this.days[date];
      const info = !count
        ? "no photos"
        : button.disabled
          ? "before first day"
          : count === 1
            ? "1 photo"
            : count + " photos";
      button.setAttribute(
        "aria-label",
        shortDate(date) +
          ", " +
          info +
          (recovered ? ", recovered from saved video" : ""),
      );
      button.setAttribute(
        "aria-pressed",
        date === this.start || date === this.end,
      );
      if (!button.disabled && date > this.start && date < this.end)
        button.className = "inside";
      grid.append(button);
    }
    this.$("#recovery-legend").hidden = ![...this.recoveredDays].some((day) =>
      day.startsWith(this.month),
    );
    this.$("#hint").textContent =
      this.editing === "start"
        ? "Choose a first day with photos."
        : "Choose the last day. For one day, tap the first day again.";
  }
  get phase() {
    if (this.sending || this.pending) return "sending";
    const a = this.sensor?.attributes;
    return a?.export_phase ?? a?.export_state;
  }
  get busy() {
    return ["sending", "waiting", "queued", "running"].includes(this.phase);
  }
  // The dates above can differ from those of the export in progress, for example
  // on another phone. The app's message ends with its interval.
  get coverage() {
    const [, start, end] =
      this.sensor?.attributes.export_message?.match(
        /(\d{4}-\d\d-\d\d) \S+ through (\d{4}-\d\d-\d\d)/,
      ) ?? [];
    if (!start || this.phase === "sending") return "";
    return (
      "This time-lapse covers " +
      shortDate(start) +
      (end === start ? "" : " to " + shortDate(end)) +
      ". "
    );
  }
  // The export that Latest.mp4 holds. Rendering a new one leaves it playable.
  get latest() {
    const a = this.sensor?.attributes;
    return (
      a?.latest_export_id ?? (a?.export_state === "complete" && a.export_id)
    );
  }
  draw() {
    const ready = !!this.dates?.length;
    const a = this.sensor?.attributes;
    const phase = this.phase;
    const offline = !a?.export_state || this.sensor.state === "unavailable";
    this.$("#zone").textContent = ready
      ? this.zone
      : this.loading
        ? "Loading recording dates…"
        : this.dates
          ? "No daylight photos yet."
          : "";
    this.$("#range").hidden = !ready;
    this.$("#retry").hidden = ready || this.loading;
    if (ready) {
      for (const field of ["start", "end"]) {
        this.$("#" + field + " span").textContent =
          shortDate(this[field]) +
          (this.recoveredDays.has(this[field]) ? " · Recovered" : "");
        this.$("#" + field).setAttribute(
          "aria-expanded",
          this.editing === field,
        );
      }
      this.$("#calendar").hidden = !this.editing;
      if (this.editing) this.calendar();
      const dates = this.dates.filter(
        (day) => day >= this.start && day <= this.end,
      );
      const skipped =
        (stamp(this.end) - stamp(this.start)) / dayMs + 1 - dates.length;
      const daily = this.$("#daily");
      daily.parentElement.hidden = dates.length < 2;
      if (dates.length < 2) daily.checked = false;
      const count = daily.checked
        ? dates.length
        : dates.reduce((sum, day) => sum + this.days[day], 0);
      const seconds = count / (daily.checked ? 4 : 12);
      this.$("#summary").textContent = [
        count.toLocaleString() + (count === 1 ? " photo" : " photos"),
        seconds < 1
          ? "Under 1 sec"
          : seconds < 60
            ? Math.round(seconds) + " sec"
            : Math.round(seconds / 60) + " min",
        skipped
          ? skipped +
            (skipped === 1 ? " day skipped" : " days skipped") +
            " (no photos)"
          : "",
      ]
        .filter(Boolean)
        .join(" · ");
      const recoveredCount = dates.filter((day) =>
        this.recoveredDays.has(day),
      ).length;
      this.$("#recovery-note").hidden = recoveredCount === 0;
      this.$("#recovery-note").textContent =
        recoveredCount === 0
          ? ""
          : (recoveredCount === 1
              ? "1 recovered day"
              : recoveredCount + " recovered days") +
            ". " +
            (daily.checked
              ? "Uses the original near-noon photos for those dates."
              : "Frames come from saved videos. Daylight selection is approximate and capture times are unknown.");
      this.$("#make").disabled = this.busy || this.loading || !count || offline;
    }
    this.$("#make").textContent =
      {
        sending: "Creating time-lapse…",
        waiting: "Waiting for the renderer…",
        queued: "Queued…",
        running: "Rendering…",
      }[phase] ?? "Create time-lapse";
    this.$("#status").textContent =
      ready && offline
        ? "Waiting for WittCam to reconnect…"
        : this.busy
          ? this.coverage +
            (phase === "waiting"
              ? "The renderer can’t be reached. The video starts by itself when it’s back. "
              : phase === "queued"
                ? "Your video is next. "
                : "") +
            "You can close this dialog. Home Assistant will notify you."
          : a?.export_state === "failed"
            ? a.export_message.split("\n")[0]
            : "";
    this.$("#error").textContent = [this.submissionError, this.error]
      .filter(Boolean)
      .join(" ");
    this.$("#cancel").hidden =
      offline || !["waiting", "queued"].includes(phase) || !a.export_phase;
    this.$("#cancel").disabled = !!this.cancelling;
    this.$("#watch").textContent =
      this.submissionError || this.busy || phase === "failed"
        ? "Watch previous time-lapse"
        : "Watch latest time-lapse";
    this.$("#watch").hidden = offline || !this.latest || !!this.playing;
  }
  clearVideo() {
    this.playbackRequest++;
    const video = this.$("video");
    video.onerror = null;
    video.hidden = true;
    video.removeAttribute("src");
    video.load();
    this.playing = null;
  }
  async watch() {
    this.error = "";
    const id = this.latest;
    const request = ++this.playbackRequest;
    const current = () =>
      request === this.playbackRequest &&
      id === this.latest &&
      this.$("#dialog").open &&
      this.isConnected;
    try {
      const { url } = await this.ha.callWS({
        type: "media_source/resolve_media",
        media_content_id:
          "media-source://media_source/local/WittCam/Custom/Latest.mp4",
      });
      if (!current()) return;
      const video = this.$("video");
      this.playing = id;
      video.onerror = () => {
        this.clearVideo();
        this.error =
          "Couldn’t play this video. Try again or open Recordings → Custom.";
        this.draw();
      };
      video.hidden = false;
      video.src = url;
      video.scrollIntoView({ block: "nearest" });
      this.draw();
      await video.play().catch(() => {
        /* Native controls remain available on mobile. */
      });
    } catch {
      if (!current()) return;
      this.error = "Couldn’t open the video. Try Recordings → Custom.";
      this.draw();
    }
  }
  async cancel() {
    this.error = "";
    this.submissionError = "";
    this.cancelling = true;
    this.draw();
    try {
      await this.ha.callWS({
        type: "call_service",
        domain: "wittcam",
        service: "cancel_timelapse",
        service_data: { id: this.sensor.attributes.export_id },
      });
    } catch (error) {
      this.submissionError =
        error.message || "Couldn’t cancel the time-lapse. Try again.";
    } finally {
      this.cancelling = false;
      this.draw();
    }
  }
  async submit() {
    if (this.busy || this.$("#make").disabled) return;
    this.error = "";
    this.submissionError = "";
    this.sending = true;
    this.editing = null;
    this.draw();
    const previous = this.sensor.attributes.export_id;
    try {
      const { id } = await this.call("render_timelapse", {
        start_date: this.start,
        end_date: this.end,
        daily: this.$("#daily").checked,
      });
      if (this.sensor?.attributes.export_id === previous) {
        this.pending = id;
        setTimeout(() => {
          if (this.pending !== id) return;
          this.pending = null;
          this.submissionError =
            "The app hasn’t confirmed the result. Check Home Assistant notifications.";
          this.draw();
        }, 45000);
      }
    } catch (error) {
      if (this.$("#dialog").open) await this.load();
      this.submissionError =
        error.message || "Couldn’t start the time-lapse. Try again.";
    } finally {
      this.sending = false;
      this.draw();
    }
  }
}
if (!customElements.get("wittcam-calendar"))
  customElements.define("wittcam-calendar", WittcamCalendar);
