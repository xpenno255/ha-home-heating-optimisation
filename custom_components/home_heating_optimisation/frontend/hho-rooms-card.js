/* Home Heating Optimisation: room-by-room warmth card.
 *
 * Reads sensor.home_heating_optimisation_rooms_overview (served with the integration), which
 * carries every room's temperature, target, overdrive or heat-spreading lift, Evohome target,
 * valve demand and pre-heat state. Usage: `type: custom:hho-rooms-card`.
 * A room over its target is an overshoot (orange) only when the heating put it there: one
 * still cooling to a target that was just lowered, or held open by heat spreading, is grey
 * ("0.9° above · cooling").
 * Rooms sit two abreast from a card width of 300 px (phones) and three from 760 px;
 * `columns` fixes the number. Optional `tolerance` sets the on-target band in degrees Celsius (default 0.15), `order` lists
 * room names in display order (others follow), and `hot_water: false` hides the cylinder tile.
 * Tapping a tile opens that room's thermostat (`more_info: false` turns this off).
 */

const DEFAULT_ENTITY = "sensor.home_heating_optimisation_rooms_overview";
const STATES = {
  manual: "Manual hold",
  window_open: "Window open",
  outside_window: "Outside hours",
  off: "Off",
  shadow: "Shadow",
  no_data: "Waiting for data",
  failed: "Not controlled",
};
// The sensor publishes at least every 5 minutes while the rooms are being checked, even when
// no figure changed, so two missed turns mean the figures have stopped.
const STALE_MS = 10 * 60 * 1000;

const FLAME =
  '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 2c1 4 6 6.5 6 12a6 6 0 0 1-12 0c0-3 2-5 3-7 .8 1.6 1.4 2.6 2 3 0-3 1-6 1-8z"/></svg>';
const ALERT =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3.5 2.8 19.5h18.4L12 3.5Z"/><path d="M12 10v4.5"/><path d="M12 17.2v.1"/></svg>';
const CLOCK =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/></svg>';

const STYLE = `
:host{display:block;min-width:0;line-height:1.4;--below:#5aa9e6;--above:#e8913a;--ok:#58c49a;--heat:#e3a23b;--pre:#b08de8;
 --ink:var(--primary-text-color,#f1f2ef);--muted:var(--secondary-text-color,#a8b0b4);--calm:var(--muted);
 --line:var(--divider-color,#3b4247);--tile:var(--ha-card-background,var(--card-background-color,#22272b));
 --track:color-mix(in srgb,var(--ink) 12%,var(--tile))}
*{box-sizing:border-box}
ha-card{display:block;overflow:hidden;container:hho / inline-size;color:var(--ink)}
.head{display:flex;flex-direction:column;align-items:flex-start;gap:12px;padding:18px 18px 14px}
.head h2{margin:0;font-size:19px;line-height:1.3;font-weight:600;color:var(--ink);overflow-wrap:anywhere}
.heading{display:flex;align-items:baseline;flex-wrap:wrap;gap:3px 12px}
.freshness{font-size:11px;font-weight:400;color:var(--muted);white-space:nowrap}
.freshness.stale{color:color-mix(in srgb,var(--heat) 45%,var(--ink));font-weight:500}
.head .sub{color:var(--muted);font-size:12px;margin-top:3px}
.summary{display:flex;gap:6px;flex-wrap:wrap}
.sum{font-size:12px;padding:4px 9px;border-radius:999px;background:color-mix(in srgb,var(--ink) 5%,var(--tile));color:var(--muted);white-space:nowrap}
.sum b{color:var(--ink);font-weight:600}.sum i{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:5px;vertical-align:1px}
.house{display:flex;flex-wrap:wrap;gap:8px 18px;padding:12px 18px;font-size:12px;color:var(--muted);border-top:1px solid var(--line);border-bottom:1px solid var(--line)}
.house>span{white-space:nowrap}.house b{color:var(--ink);font-size:13px;font-weight:600;margin-left:4px}
.house .on::before{content:"";display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--heat);margin-right:5px}
.grid{display:grid;grid-template-columns:repeat(var(--cols,1),minmax(0,1fr));gap:1px;background:var(--tile)}
.room{--accent:var(--ok);background:var(--tile);padding:12px 16px;position:relative;display:flex;flex-direction:column;gap:8px;min-width:0;container:hho-room / inline-size;box-shadow:1px 0 0 var(--line),0 1px 0 var(--line)}
.room::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--edge,transparent)}
.room.below{--accent:var(--below);--edge:var(--below)}.room.above{--accent:var(--above);--edge:var(--above)}
.room.cooling,.room.spreading{--accent:var(--calm);--edge:var(--calm)}
.room.no-data{--accent:var(--track)}
.room.preheating{background:color-mix(in srgb,var(--pre) 5%,var(--tile))}
.top{display:flex;align-items:baseline;justify-content:space-between;gap:4px 10px;flex-wrap:wrap}
.top h3{margin:0;font-size:15px;line-height:1.35;font-weight:600;color:var(--ink);overflow-wrap:anywhere}
.st{display:inline-flex;align-items:center;gap:4px;font-size:12px;color:var(--muted);white-space:nowrap}
.st.on{color:var(--ink)}.st svg{width:14px;height:14px;flex:none;color:var(--heat)}
.pair{display:grid;grid-template-columns:minmax(0,1fr) auto minmax(0,1fr);align-items:baseline;gap:3px 8px}
.now,.tgt{display:contents}.tgt{text-align:right}
.now>*{grid-column:1}.tgt>*{grid-column:3}
.lbl{grid-row:1;font-size:10.5px;line-height:1.5;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
.pair .v{grid-row:2}
.v{font-variant-numeric:tabular-nums;line-height:1.1;color:var(--ink);white-space:nowrap}
.now .v{font-size:32px;letter-spacing:-1.2px}.tgt .v{font-size:24px;letter-spacing:-.5px}
.v sup{font-size:.5em;vertical-align:baseline;position:relative;top:-.6em;margin-left:1px}
.delta{grid-column:2;grid-row:2;align-self:center;justify-self:center;font-size:12px;line-height:1.4;font-weight:600;padding:2px 8px;border-radius:999px;white-space:nowrap;color:var(--ink);background:color-mix(in srgb,var(--accent) 18%,var(--tile))}
.gap{position:relative;height:6px;border-radius:3px;background:var(--track);margin:3px 0}
.gap .c{position:absolute;left:50%;top:-4px;width:2px;height:14px;background:var(--muted);border-radius:1px;transform:translateX(-1px)}
.gap .f{position:absolute;top:0;bottom:0;border-radius:3px}
.gap .d{position:absolute;top:-4px;width:14px;height:14px;border-radius:50%;transform:translateX(-7px);border:3px solid var(--tile)}
.evo{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:6px 8px;font-size:11.5px;color:var(--muted)}
.evo>span{white-space:nowrap}.evo b{color:var(--ink);font-weight:500;font-size:12px}
.evo-drive{margin-left:auto;display:inline-flex;align-items:center;gap:5px}
.od{font-size:12px;line-height:1.4;font-weight:600;padding:2px 6px;border-radius:5px;background:color-mix(in srgb,var(--accent) 18%,var(--tile));color:var(--ink)}
.od.z{background:var(--track);color:var(--muted)}
.valve{display:flex;align-items:center;gap:10px;font-size:12px;color:var(--muted)}
.valve.zero b{color:var(--muted)}.valve.zero .meter{opacity:.5}
.meter{flex:1;min-width:0;height:5px;border-radius:3px;background:var(--track);overflow:hidden}.meter i{display:block;height:100%;background:var(--heat);border-radius:0 3px 3px 0}
.valve b{min-width:32px;text-align:right;color:var(--ink);font-weight:500;font-size:12px;font-variant-numeric:tabular-nums}
.tank{position:relative;height:6px;border-radius:3px;background:var(--track);overflow:hidden}.tank i{position:absolute;left:0;top:0;bottom:0;border-radius:3px;background:var(--heat)}
.room.hw{--edge:transparent}
.room[data-entity]{cursor:pointer}.room[data-entity]:hover{background:color-mix(in srgb,var(--ink) 4%,var(--tile))}.room[data-entity]:focus-visible{outline:2px solid var(--primary-color,#03a9f4);outline-offset:-2px}
.pre{display:flex;align-items:flex-start;gap:6px;font-size:12px;line-height:1.5;color:var(--ink);padding:6px 9px;border-left:2px solid var(--pre);border-radius:0 5px 5px 0;background:color-mix(in srgb,var(--pre) 10%,var(--tile))}
.pre svg{width:14px;height:14px;flex:none;margin-top:2px;color:var(--pre)}
.pre.warn{border-left-color:var(--heat);background:color-mix(in srgb,var(--heat) 12%,var(--tile))}
.pre.warn svg{color:var(--heat)}
.empty{padding:24px;color:var(--muted)}
/* The dashboard column, not the browser viewport, controls the tile count. */
@container hho (min-width:300px){.grid{--cols:2}}
@container hho (min-width:760px){.grid{--cols:3}.head{flex-direction:row;align-items:center}.summary{margin-left:auto;justify-content:flex-end}}
@container hho (max-width:429px){.house{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))}}
/* Two tiles side by side on a phone: less padding, and smaller figures in the narrowest tiles. */
@container hho (max-width:429px){.room{padding:10px 12px}.head{padding:14px 14px 12px}.house{padding:10px 14px}}
@container hho-room (max-width:170px){.now .v{font-size:27px;letter-spacing:-1px}.tgt .v{font-size:20px}.top h3{font-size:14px}.delta{max-width:100%;white-space:normal;border-radius:10px;padding:2px 7px}}
/* Keep both temperatures on one baseline; move the chip rather than squeezing them. */
@container hho-room (max-width:249px){
 .pair{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}
 .tgt>*{grid-column:2}
 .delta{grid-column:1 / -1;grid-row:3;justify-self:start;margin-top:2px}
}
`;


const hasNumber = (v) => v !== null && v !== undefined && v !== "" && Number.isFinite(Number(v));
const fmt = (v, d = 1) => (hasNumber(v) ? Number(v).toFixed(d) : "–");
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

class HhoRoomsCard extends HTMLElement {
  connectedCallback() {
    this._updateFreshness();
    // Age the timestamp even when Home Assistant stops sending entity updates.
    clearInterval(this._freshnessTimer);
    this._freshnessTimer = setInterval(() => this._updateFreshness(), 60000);
  }

  disconnectedCallback() {
    clearInterval(this._freshnessTimer);
    this._freshnessTimer = undefined;
  }

  _updateFreshness() {
    const label = this.shadowRoot?.querySelector(".freshness");
    if (!label) return;
    const updated = Date.parse(this._last?.last_updated);
    label.hidden = !Number.isFinite(updated) || !this._running();
    if (label.hidden) return;
    const stale = Date.now() - updated > STALE_MS;
    label.classList.toggle("stale", stale);
    label.textContent = `Updated ${this._time(this._last.last_updated)}${stale ? " · stale" : ""}`;
    label.title = `Last entity update: ${new Date(updated).toLocaleString(this._hass?.locale?.language || undefined)}${stale ? "; more than 10 minutes ago" : ""}`;
  }

  /* False while the integration is unloaded or starting: its sensor has no figures then. */
  _running() {
    return Array.isArray(this._last?.attributes?.rooms);
  }

  _open(event) {
    if (event.type === "keydown" && event.key !== "Enter" && event.key !== " ") return;
    const tile = event.composedPath().find((el) => el?.dataset?.entity);
    if (!tile) return;
    event.preventDefault();
    this.dispatchEvent(
      new CustomEvent("hass-more-info", { detail: { entityId: tile.dataset.entity }, bubbles: true, composed: true })
    );
  }

  setConfig(config) {
    this._config = { entity: DEFAULT_ENTITY, title: "Heating", ...config };
    const tolerance = Number(config.tolerance ?? 0.15);
    this._config.tolerance = Number.isFinite(tolerance) && tolerance >= 0 ? tolerance : 0.15;
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
      // Tapping a tile opens that room's Evohome thermostat (or the hot water heater).
      this.shadowRoot.addEventListener("click", (e) => this._open(e));
      this.shadowRoot.addEventListener("keydown", (e) => this._open(e));
    }
    this._last = undefined;
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    const state = hass.states[this._config?.entity];
    if (state === this._last) {
      this._updateFreshness();
      return;
    }
    this._last = state;
    this._render();
  }

  getCardSize() {
    return 9;
  }

  static getStubConfig() {
    return { entity: DEFAULT_ENTITY };
  }

  _time(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (!Number.isFinite(d.getTime())) return "";
    return d.toLocaleTimeString(this._hass?.locale?.language || undefined, { hour: "2-digit", minute: "2-digit" });
  }

  _comfort(r) {
    const has = r.state !== "no_data" && hasNumber(r.air) && hasNumber(r.target);
    // Remove floating-point noise without rounding away the tolerance boundary.
    const diff = has ? Math.round((r.air - r.target) * 1e6) / 1e6 : 0;
    let st = !has || diff === 0 || Math.abs(diff) < this._config.tolerance
      ? "ok" : diff < 0 ? "below" : "above";
    // Over the target, but not because the heating overshot: the target was just lowered
    // and the room is still cooling to it, or heat spreading is holding its valve open.
    if (st === "above" && (r.cooling === "away" || r.cooling === "schedule")) st = "cooling";
    else if (st === "above" && hasNumber(r.spread) && Number(r.spread) > 0) st = "spreading";
    return { has, diff, st };
  }

  _room(r) {
    if (r.state === "no_data") {
      r = { ...r, air: null, target: null, evohome: null, overdrive: null, demand: null, calling: false };
    }
    const { has, diff, st } = this._comfort(r);
    const col = { below: "var(--below)", above: "var(--above)", ok: "var(--ok)" }[st] || "var(--calm)";
    const p = Math.max(0, Math.min(100, 50 + (diff / 1.5) * 50));
    const size = `${Math.abs(diff).toFixed(1)}°`;
    const delta = !has ? "" : st === "ok" ? "on target" : st === "cooling" ? `${size} above · cooling` : st === "spreading" ? `${size} above · spreading` : `${size} ${st}`;
    const why = st === "cooling"
      ? (r.cooling === "away"
        ? "Everyone is out, so the target was lowered: the room is cooling to it, not overshooting"
        : "The schedule lowered the target: the room is cooling to it, not overshooting")
      : st === "spreading"
        ? "Over the target on purpose: heat spreading is holding this valve open to share the boiler's heat"
        : "Room temperature minus HHO target";
    const pre = r.preheat;
    const preheating = pre && pre.status === "active";
    // A heat-spreading lift stands in for the overdrive in the target sent to Evohome.
    const spread = !preheating && hasNumber(r.spread);
    const pushed = spread ? r.spread : r.overdrive;
    const od = hasNumber(pushed) ? Number(pushed) : 0;
    const odc = od === 0 ? "z" : st;
    const ods = !hasNumber(pushed) ? "–" : od > 0 ? `+${od.toFixed(1)}` : od < 0 ? `−${Math.abs(od).toFixed(1)}` : "0.0";
    const pushLabel = preheating ? "push" : spread ? "spreading" : "overdrive";
    const pushWhy = spread
      ? "Heat spreading: added to the target sent to Evohome to hold this valve open and share the boiler's heat; it stands in for the overdrive"
      : "Added to the target sent to Evohome so its valve opens harder (positive) or closes sooner (negative)";
    const flag = STATES[r.state] || (!has ? STATES.no_data : null);
    const status = flag
      ? `<span class="st flag">${esc(flag)}</span>`
      : r.calling
        ? `<span class="st on">${FLAME}Heating</span>`
        : `<span class="st">Idle</span>`;
    const preText = !pre
      ? ""
      : preheating
        ? `Pre-heating${pre.warm_by ? " · warm by " + this._time(pre.warm_by) : ""}`
        : `Pre-heat planned · starts ${this._time(pre.starts)}`;
    const hasDemand = hasNumber(r.demand);
    const demand = hasDemand ? Math.max(0, Math.min(100, Number(r.demand))) : 0;
    const quietValve = hasDemand && demand === 0 && !r.calling && !flag;
    const open = r.climate && this._config.more_info !== false ? ` data-entity="${esc(r.climate)}" role="button" tabindex="0" aria-label="${esc(r.name)}: open thermostat"` : "";
    return `<div${open} class="room ${st}${!has ? " no-data" : ""}${preheating ? " preheating" : ""}${["off", "outside_window"].includes(r.state) ? " quiet" : ""}">
      <div class="top"><h3 title="${esc(r.name)}">${esc(r.name)}</h3>${status}</div>
      <div class="pair">
        <div class="now"><div class="lbl">Room</div><div class="v">${fmt(r.air)}<sup>°</sup></div></div>
        ${delta ? `<span class="delta ${st}" title="${esc(why)}">${delta}</span>` : ""}
        <div class="tgt"><div class="lbl">${preheating ? "Pre-heat to" : "Target"}</div><div class="v">${fmt(r.target)}<sup>°</sup></div></div>
      </div>
      <div class="gap" role="img" aria-label="${esc(has ? `${delta}; centre is target, scale minus to plus 1.5 degrees` : "Temperature difference unavailable")}" title="±1.5 °C around the target"><div class="f" style="left:${Math.min(p, 50)}%;width:${Math.abs(p - 50)}%;background:${col}"></div><div class="c"></div>${has ? `<div class="d" style="left:${p}%;background:${col}"></div>` : ""}</div>
      <div class="evo"><span title="Target written to the Evohome zone: HHO target, sensor-match offset and overdrive or heat-spreading lift">Evohome told <b>${fmt(r.evohome)}°</b></span><span class="evo-drive">${pushLabel}<span class="od ${odc}" title="${esc(pushWhy)}">${ods}</span></span></div>
      <div class="valve${quietValve ? " zero" : ""}"><span>Valve</span><div class="meter"><i style="width:${demand}%"></i></div><b>${hasDemand ? `${Number(r.demand)}%` : "–"}</b></div>
      ${preText ? `<div class="pre">${CLOCK}<span>${esc(preText)}</span></div>` : ""}
      ${r.sensor_note ? `<div class="pre warn">${ALERT}<span>${esc(r.sensor_note)}</span></div>` : ""}
    </div>`;
  }

  _ordered(rooms) {
    const order = Array.isArray(this._config.order) ? this._config.order.map((n) => String(n).toLowerCase()) : [];
    if (!order.length) return rooms;
    const rank = (r) => {
      const i = order.indexOf(String(r.name ?? "").toLowerCase());
      return i < 0 ? order.length : i;
    };
    return rooms.map((r, i) => [r, i]).sort((x, y) => rank(x[0]) - rank(y[0]) || x[1] - y[1]).map(([r]) => r);
  }

  _hotWater(w) {
    const has = hasNumber(w.temp) && hasNumber(w.target);
    const temp = Number(w.temp), target = Number(w.target);
    const ready = has && temp >= target - 5;
    const chip = !has ? "" : ready ? `<span class="delta ok" title="Within Evohome's 5 °C differential of the target">ready</span>`
      : `<span class="delta below" title="Cylinder temperature minus target">${(target - temp).toFixed(1)}° below</span>`;
    const boost = ["temporary_override", "permanent_override", "countdown_override"].includes(w.mode);
    const status = w.charging
      ? `<span class="st on">${FLAME}Charging</span>`
      : w.scheduled_on === true ? `<span class="st">On</span>` : w.scheduled_on === false ? `<span class="st">Off</span>` : `<span class="st"></span>`;
    const lo = 20, fill = has ? Math.max(0, Math.min(100, ((temp - lo) / Math.max(1, target - lo)) * 100)) : 0;
    const next = w.next_change ? `${String(w.next_state || "").toLowerCase() === "on" ? "on" : "off"} at ${this._time(w.next_change)}` : "";
    const sched = w.scheduled_on === true ? "Schedule on" : w.scheduled_on === false ? "Schedule off" : "Schedule";
    const notes = [];
    if (boost) notes.push(`Override${w.until ? " until " + this._time(w.until) : ""}`);
    if (w.visitor) notes.push("Visitor mode");
    const open = w.entity && this._config.more_info !== false ? ` data-entity="${esc(w.entity)}" role="button" tabindex="0" aria-label="Hot water: open"` : "";
    return `<div${open} class="room hw">
      <div class="top"><h3>Hot water</h3>${status}</div>
      <div class="pair">
        <div class="now"><div class="lbl">Cylinder</div><div class="v">${fmt(w.temp)}<sup>°</sup></div></div>
        ${chip}
        <div class="tgt"><div class="lbl">Target</div><div class="v">${fmt(w.target, 0)}<sup>°</sup></div></div>
      </div>
      <div class="tank" role="img" title="Cylinder temperature from ${lo} °C to the target"><i style="width:${fill}%"></i></div>
      <div class="evo"><span>${esc(sched)}</span><span>${esc(next)}</span></div>
      ${notes.length ? `<div class="pre">${CLOCK}<span>${esc(notes.join(" · "))}</span></div>` : ""}
    </div>`;
  }

  _render() {
    if (!this.shadowRoot || !this._config) return;
    const state = this._last;
    const a = state?.attributes || {};
    const rooms = this._ordered(Array.isArray(a.rooms) ? a.rooms : []);
    const hw = this._config.hot_water !== false && a.hot_water ? this._hotWater(a.hot_water) : "";
    const h = a.house || {};
    let below = 0, ok = 0, above = 0, cooling = 0, spreading = 0;
    for (const r of rooms) {
      const { has, st } = this._comfort(r);
      if (!has) continue;
      if (st === "below") below++;
      else if (st === "above") above++;
      else if (st === "cooling") cooling++;
      else if (st === "spreading") spreading++;
      else ok++;
    }
    const setback = hasNumber(h.away_setback) ? Number(h.away_setback) : 0;
    const away = ["away", "deep"].includes(h.away_status) && setback > 0
      ? `<span title="Everyone is out: every room's target is lowered by this much">Away<b>−${setback.toFixed(1)}°</b></span>`
      : h.away_status === "heading_home"
        ? `<span title="Everyone is out, but someone has left work: targets are back to normal until someone is home">Away<b>heading home</b></span>`
        : "";
    const pausedWhy = String(h.paused || "");
    const pausedShort = /\bin away\b/.test(pausedWhy)
      ? "Evohome away"
      : /\bin off\b/.test(pausedWhy)
        ? "Evohome off"
        : "resuming";
    const paused = h.paused
      ? `<span title="${esc(pausedWhy)}: Home Heating Optimisation is not controlling anything until the controller is back in auto">Paused<b>${pausedShort}</b></span>`
      : "";
    const columns = Number(this._config.columns);
    const cols = Number.isInteger(columns) && columns > 0 ? `style="--cols:${columns}"` : "";
    const body = !state
      ? `<div class="empty">Entity ${esc(this._config.entity)} not found. Is Home Heating Optimisation 0.20 or later installed?</div>`
      : !this._running()
      ? `<div class="empty">No figures: Home Heating Optimisation is not running.</div>`
      : `<div class="grid" ${cols}>${rooms.map((r) => this._room(r)).join("")}${hw}</div>`;
    this.shadowRoot.innerHTML = `<style>${STYLE}</style><ha-card>
      <div class="head">
        <div><div class="heading"><h2>${esc(this._config.title)}</h2><span class="freshness" hidden></span></div><div class="sub">Home Heating Optimisation · ${rooms.length} rooms</div></div>
        <div class="summary">
          <span class="sum"><i style="background:var(--below)"></i><b>${below}</b> below</span>
          <span class="sum"><i style="background:var(--ok)"></i><b>${ok}</b> on target</span>
          <span class="sum"><i style="background:var(--above)"></i><b>${above}</b> above</span>
          ${cooling ? `<span class="sum" title="Over a target that was just lowered, and cooling to it"><i style="background:var(--calm)"></i><b>${cooling}</b> cooling</span>` : ""}
          ${spreading ? `<span class="sum" title="Over the target while heat spreading holds the valve open"><i style="background:var(--calm)"></i><b>${spreading}</b> spreading</span>` : ""}
        </div>
      </div>
      <div class="house">
        <span>Outside<b>${fmt(h.outdoor)}°</b></span>
        <span>Flow<b>${fmt(h.flow, 0)}°</b> / ${fmt(h.flow_target, 0)}°</span>
        <span>Return<b>${fmt(h.return, 0)}°</b></span>
        <span class="${h.burner ? "on" : ""}">Burner<b>${h.burner ? "on" : "off"}</b></span>
        ${String(h.mode || "").startsWith("dhw") ? "<span>Hot water <b>charging</b></span>" : ""}
        ${paused}
        ${away}
      </div>
      ${body}
    </ha-card>`;
    this._updateFreshness();
  }
}

if (!customElements.get("hho-rooms-card")) {
  customElements.define("hho-rooms-card", HhoRoomsCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "hho-rooms-card",
    name: "HHO rooms",
    description: "Every room's temperature, target, overdrive or spreading lift, valve and pre-heat (Home Heating Optimisation).",
  });
}
