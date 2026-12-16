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
  assert.ok(card.$("#watch").hidden);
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
