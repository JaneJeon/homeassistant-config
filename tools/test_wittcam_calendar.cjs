// Exercise the real dashboard card without a browser or a live camera.
// The DOM stub only supplies the controls the card uses for date selection.
const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const vm = require("node:vm");

class Element {
  dataset = {};
  parentElement = {};
  children = [];
  set innerHTML(value) {
    this.children = [];
  }
  append(child) {
    this.children.push(child);
  }
  setAttribute(key, value) {
    this[key] = value;
  }
  attachShadow() {
    const controls = new Map();
    this.shadowRoot = {
      querySelector(selector) {
        if (!controls.has(selector)) controls.set(selector, new Element());
        return controls.get(selector);
      },
    };
  }
  addEventListener() {}
  focus() {}
  removeAttribute() {}
  load() {}
}
let Calendar;
vm.runInNewContext(
  fs.readFileSync(require.resolve("../www/wittcam-calendar.js"), "utf8"),
  {
    HTMLElement: Element,
    document: { createElement: () => new Element() },
    customElements: {
      get() {},
      define(name, constructor) {
        Calendar = constructor;
      },
    },
    setTimeout() {},
  },
);

const first = "2026-10-31",
  last = "2026-12-15";
function fixture() {
  const card = new Calendar();
  const archive = {
    timezone: "America/Los_Angeles",
    days: { [first]: 8, "2026-12-01": 2, [last]: 3 },
  };
  card.sensor = {
    state: "2026-12-16T00:50:00Z",
    attributes: { export_id: "old", export_state: "complete" },
  };
  const requests = [];
  card.ha = {
    async callWS(request) {
      if (request.service === "available_days") return { response: archive };
      requests.push(request);
      return { response: { id: "next" } };
    },
  };
  const button = (day) =>
    card.$("#grid").children.find((b) => b.dataset.day === day);
  const click = (day) => card.$("#grid").onclick({ target: button(day) });
  return { card, archive, requests, button, click };
}

test("defaults, disabled dates, gaps, refresh during selection and playback pending", async () => {
  const { card, requests, button, click } = fixture();
  await card.load();
  assert.equal(card.start, last);
  assert.equal(card.end, last);
  assert.equal(card.$("#end span").textContent, "Dec 15, 2026");
  card.toggle("end");
  assert.ok(button("2026-12-01").disabled);
  assert.ok(button("2026-12-16").disabled);
  card.toggle("start");
  card.move(-1);
  await card.load();
  assert.equal(card.editing, "start");
  assert.equal(card.month, "2026-10");
  click(first);
  card.move(1);
  assert.ok(button("2026-12-14").disabled);
  click("2026-12-14");
  assert.equal(card.editing, "end");
  click(last);
  assert.match(card.$("#summary").textContent, /13 photos.*43 days skipped/);
  await card.submit();
  await card.submit();
  assert.equal(requests.length, 1);
  assert.deepEqual(
    { ...requests[0].service_data },
    { start_date: first, end_date: last, daily: false },
  );
  // The previous video stays available until the new one replaces it.
  assert.equal(card.$("#make").textContent, "Creating time-lapse…");
  assert.equal(card.$("#watch").hidden, false);
  assert.equal(card.$("#watch").textContent, "Watch previous time-lapse");
});

test("each phase says what happens, and only a waiting export can be cancelled", async () => {
  const { card, requests } = fixture();
  await card.load();
  const show = (export_phase, latest_export_id = "old") => {
    const export_state =
      { waiting: "queued", cancelled: "idle" }[export_phase] ?? export_phase;
    card.sensor = {
      state: card.sensor.state,
      attributes: {
        export_id: "new",
        export_state,
        export_phase,
        latest_export_id,
        export_message:
          "Export failed. Broken photo\n\n2026-12-07 00:00:00 through " +
          "2026-12-15 23:59:59 (America/Los_Angeles).",
      },
    };
    card.draw();
    return {
      make: card.$("#make").textContent,
      disabled: card.$("#make").disabled,
      status: card.$("#status").textContent,
      cancel: !card.$("#cancel").hidden,
      watch: card.$("#watch").hidden ? "" : card.$("#watch").textContent,
    };
  };
  const previous = "Watch previous time-lapse";
  const covers = "This time-lapse covers Dec 7, 2026 to Dec 15, 2026. ";
  const close = "You can close this dialog. Home Assistant will notify you.";
  assert.deepEqual(show("waiting"), {
    make: "Waiting for the renderer…",
    disabled: true,
    status:
      covers +
      "The renderer can’t be reached. The video starts by itself when it’s back. " +
      close,
    cancel: true,
    watch: previous,
  });
  assert.deepEqual(show("queued"), {
    make: "Queued…",
    disabled: true,
    status: covers + "Your video is next. " + close,
    cancel: true,
    watch: previous,
  });
  assert.deepEqual(show("running"), {
    make: "Rendering…",
    disabled: true,
    status: covers + close,
    cancel: false,
    watch: previous,
  });
  const ready = { make: "Create time-lapse", disabled: false, cancel: false };
  assert.deepEqual(show("failed"), {
    ...ready,
    status: "Export failed. Broken photo",
    watch: previous,
  });
  assert.deepEqual(show("cancelled"), {
    ...ready,
    status: "",
    watch: "Watch latest time-lapse",
  });
  assert.deepEqual(show("complete", "new"), {
    ...ready,
    status: "",
    watch: "Watch latest time-lapse",
  });
  assert.equal(show("running", "").watch, "");
  card.sensor.attributes.export_message =
    "Rendering.\n\n2026-12-15 00:00:00 through 2026-12-15 23:59:59 (UTC).";
  card.draw();
  assert.equal(
    card.$("#status").textContent,
    "This time-lapse covers Dec 15, 2026. " + close,
  );

  show("queued");
  await card.cancel();
  assert.equal(requests[0].service, "cancel_timelapse");
  assert.equal(requests[0].service_data.id, "new");
  card.ha.callWS = async () => {
    throw new Error("It already renders.");
  };
  await card.cancel();
  assert.equal(card.$("#error").textContent, "It already renders.");
  assert.equal(card.$("#cancel").disabled, false);
});

test("an app without phases still works", async () => {
  const { card } = fixture();
  await card.load();
  assert.equal(card.$("#watch").textContent, "Watch latest time-lapse");
  card.sensor.attributes.export_state = "queued";
  card.draw();
  assert.ok(card.$("#cancel").hidden);
  assert.ok(card.$("#watch").hidden);
  assert.ok(card.$("#make").disabled);
});

test("the previous video keeps playing until the new one replaces it", async () => {
  const { card } = fixture();
  card.isConnected = true;
  card.$("#dialog").open = true;
  const video = card.$("video");
  video.scrollIntoView = () => {};
  video.play = async () => {};
  const update = (changes) => {
    card.ha.states = {
      sensor: {
        state: card.sensor.state,
        attributes: { ...card.sensor.attributes, ...changes },
      },
    };
    card.sync();
  };
  const callWS = card.ha.callWS;
  card.ha.callWS = async (request) =>
    request.type === "media_source/resolve_media"
      ? { url: "/media/latest.mp4" }
      : callWS(request);
  card.ha.states = { sensor: card.sensor };
  card.setConfig({ entity: "sensor" });
  await new Promise(setImmediate);
  update({ latest_export_id: "old", export_phase: "complete" });
  await card.watch();
  assert.equal(video.hidden, false);
  update({
    export_id: "new",
    export_state: "running",
    export_phase: "running",
  });
  assert.equal(video.hidden, false);
  assert.ok(card.$("#watch").hidden);
  update({
    export_state: "complete",
    export_phase: "complete",
    latest_export_id: "new",
  });
  assert.ok(video.hidden);
  assert.equal(card.$("#watch").hidden, false);
});

test("one day, moving the first day forward, expiry and empty archive", async () => {
  const { card, archive, click } = fixture();
  await card.load();
  card.toggle("start");
  card.move(-1);
  click(first);
  click(first);
  assert.equal(card.end, first);
  card.toggle("start");
  card.move(1);
  click(last);
  assert.equal(card.end, last);
  click(last);
  delete archive.days[last];
  await card.load();
  assert.equal(card.start, "2026-12-01");
  assert.equal(card.start, card.end);
  assert.match(card.error, /no longer available/);
  archive.days = {};
  await card.load();
  assert.ok(card.$("#range").hidden);
  assert.match(card.$("#zone").textContent, /No daylight photos/);
});

test("the dialog loads on demand and ignores late playback after closing", async () => {
  const { card, archive } = fixture();
  const dialog = card.$("#dialog");
  const opener = card.$("#open");
  const video = card.$("video");
  let reads = 0,
    focus = false,
    resolve;
  card.isConnected = true;
  card.ha.states = { camera_status: card.sensor };
  card.ha.callWS = async (request) => {
    if (request.type === "media_source/resolve_media")
      return new Promise((done) => {
        resolve = done;
      });
    reads++;
    return { response: archive };
  };
  card.setConfig({ entity: "camera_status" });
  assert.equal(reads, 0);
  dialog.showModal = () => {
    dialog.open = true;
  };
  dialog.close = () => {
    dialog.open = false;
    dialog.onclose();
  };
  opener.focus = () => {
    focus = true;
  };
  opener.onclick();
  await new Promise(setImmediate);
  assert.equal(reads, 1);
  assert.equal(card.end, last);
  card.toggle("start");
  const play = card.watch();
  card.$("#close").onclick();
  assert.equal(card.editing, null);
  assert.ok(focus);
  opener.onclick();
  resolve({ url: "/media/old.mp4" });
  await play;
  assert.equal(video.src, undefined);
  assert.ok(video.hidden);
  assert.equal(reads, 2);
});

test("reopening retains rejected exports but discards obsolete playback errors", async () => {
  const { card, archive } = fixture();
  const dialog = card.$("#dialog");
  dialog.showModal = () => {
    dialog.open = true;
  };
  dialog.close = () => {
    dialog.open = false;
    dialog.onclose();
  };
  card.isConnected = true;
  let reject;
  card.ha.callWS = async (req) =>
    req.service === "available_days"
      ? { response: archive }
      : new Promise((_, fail) => {
          reject = fail;
        });
  const open = async () => {
    card.$("#open").onclick();
    await new Promise(setImmediate);
  };
  await open();
  const job = card.submit();
  dialog.close();
  reject(new Error("Export denied"));
  await job;
  await open();
  assert.match(card.$("#error").textContent, /Export denied/);
  assert.equal(card.$("#watch").textContent, "Watch previous time-lapse");
  const play = card.watch();
  dialog.close();
  await open();
  reject(new Error("Expired URL"));
  await play;
  assert.equal(card.$("#error").textContent, "Export denied");
});

test("recovered days stay selectable and explain the source of footage", async () => {
  const { card, archive, button, click, requests } = fixture();
  archive.days["2026-12-08"] = 54;
  archive.recovered_days = ["2026-12-08"];
  await card.load();
  card.toggle("start");
  const recovered = button("2026-12-08");
  assert.equal(recovered.disabled, false);
  assert.match(recovered.textContent, /\*/);
  assert.match(recovered["aria-label"], /recovered from saved video/);
  assert.equal(card.$("#recovery-legend").hidden, false);
  click("2026-12-08");
  click(last);
  assert.match(card.$("#start span").textContent, /Recovered/);
  assert.match(card.$("#summary").textContent, /57 photos/);
  assert.match(
    card.$("#recovery-note").textContent,
    /1 recovered day.*approximate/,
  );
  card.$("#daily").checked = true;
  card.draw();
  assert.match(card.$("#summary").textContent, /2 photos/);
  assert.match(
    card.$("#recovery-note").textContent,
    /original near-noon photos/,
  );
  await card.submit();
  assert.deepEqual(
    { ...requests[0].service_data },
    { start_date: "2026-12-08", end_date: last, daily: true },
  );
});
