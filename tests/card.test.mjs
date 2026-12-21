// The rooms card without a browser: node's own test runner and a minimal stand-in for the DOM.
// Run by tests/test_card.py, or directly with `node --test tests/card.test.mjs`.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const source = readFileSync(
  new URL("../custom_components/home_heating_optimisation/frontend/hho-rooms-card.js", import.meta.url),
  "utf8"
);
const NOW = Date.parse("2026-01-10T12:00:00Z");
const ENTITY = "sensor.home_heating_optimisation_rooms_overview";

class Label {
  constructor() {
    this.classes = new Set();
    this.classList = { toggle: (name, on) => (on ? this.classes.add(name) : this.classes.delete(name)) };
  }
}

class HTMLElement {
  attachShadow() {
    const label = new Label();
    this.shadowRoot = {
      innerHTML: "",
      addEventListener() {},
      querySelector: (selector) => (selector === ".freshness" ? label : null),
    };
  }
}

function card(state, config = {}) {
  let Card;
  const customElements = { get: () => undefined, define: (_name, cls) => (Card = cls) };
  class FixedDate extends Date {
    static now() {
      return NOW;
    }
  }
  vm.runInNewContext(source, { HTMLElement, customElements, window: {}, Date: FixedDate, console });
  const element = new Card();
  element.setConfig(config);
  element.hass = { states: { [ENTITY]: state } };
  return { html: element.shadowRoot.innerHTML, label: element.shadowRoot.querySelector(".freshness") };
}

const room = (changes = {}) => ({
  id: "study", name: "Study", state: "active", air: 20.5, target: 20.0, overdrive: 0, spread: null,
  cooling: null, evohome: 20, demand: 0, calling: false, preheat: null, climate: "climate.study", ...changes,
});
const overview = (rooms, minutesAgo = 1, house = {}) => ({
  state: "0",
  last_updated: new Date(NOW - minutesAgo * 60000).toISOString(),
  attributes: { rooms, house, hot_water: null },
});

test("figures are stale only after two missed five-minute turns", () => {
  assert.equal(card(overview([room()], 9)).label.classes.has("stale"), false);
  const old = card(overview([room()], 11)).label;
  assert.equal(old.classes.has("stale"), true);
  assert.match(old.textContent, /stale/);
});

test("an unloaded integration is named, not shown as a house without rooms", () => {
  const { html, label } = card({ state: "unavailable", last_updated: new Date(NOW).toISOString(), attributes: {} });
  assert.match(html, /is not running/);
  assert.equal(label.hidden, true);
  assert.match(card(undefined).html, /not found/);
});

test("names, notes and settings are escaped", () => {
  const evil = '<img src=x onerror="alert(1)">';
  const rooms = [room({ name: evil, sensor_note: evil, climate: evil, state: "failed" })];
  const { html } = card(overview(rooms, 1, { paused: evil }), { title: evil });
  assert.equal(html.includes("<img"), false);
  assert.match(html, /&lt;img src=x/);
  assert.match(html, /Not controlled/);
});

test("a room over its target is an overshoot only when the heating put it there", () => {
  const shown = (changes) => card(overview([room(changes)])).html;
  assert.match(shown({}), /class="room above"/);
  assert.match(shown({ cooling: "schedule" }), /class="room cooling"/);
  assert.match(shown({ spread: 0.3 }), /class="room spreading"/);
  assert.match(shown({ air: 20.1 }), /class="room ok"/);
  assert.match(shown({ air: 19.0 }), /class="room below"/);
  assert.match(shown({ state: "no_data" }), /Waiting for data/);
});
