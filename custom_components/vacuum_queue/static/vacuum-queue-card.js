/* global customElements, HTMLElement, window */

const VACUUM_QUEUE_DOMAIN = "vacuum_queue";

// A failed discovery (e.g. the integration loads after the dashboard) is
// retried after this delay instead of sticking until a page reload.
const DISCOVERY_RETRY_MS = 30000;

const ACTION_ORDER = ["heavy", "start", "skip", "return_home"];

// Debug logging: set `debug: true` in the card config, or run
// `localStorage.setItem("vacuum-queue-card-debug", "1")` in the browser
// console and reload. Errors from service calls are always logged.
const DEBUG_STORAGE_KEY = "vacuum-queue-card-debug";
const LOG_PREFIX = "[vacuum-queue-card]";

// Attributes worth tracing; everything else changes too often or is static.
const TRACED_ATTRIBUTES = [
  "queue_active",
  "return_pending",
  "can_skip",
  "current_area",
  "observed_area",
  "assigned_area",
  "queued_areas",
  "issued_areas",
  "vacuum_activity",
  "resend_pending",
  "heavy_mode",
  "heavy_passes",
  "dock_trip",
  "task_sensor",
];

function storageDebugFlag() {
  try {
    return window.localStorage?.getItem(DEBUG_STORAGE_KEY) === "1";
  } catch (error) {
    return false;
  }
}

const DEFAULT_LABELS = {
  rooms: "Rooms",
  actions: "Actions",
  start: "Start vacuum",
  skip: "Skip room",
  return_home: "Return home",
  heavy_mode: "Heavy mode",
  heavy_mode_on: "Selected rooms run heavy",
  heavy_mode_off: "Selected rooms run normal",
  no_current_room: "No current room",
  no_device: "No Vacuum Queue device found",
  multiple_devices: "Set device_id because multiple queues exist",
  loading: "Loading Vacuum Queue...",
  queue_running: "Queue is running",
  dock_trip: "At the dock mid-run, queue kept",
  cleaning: "Cleaning {room}",
  queued_one: "1 room queued",
  queued_many: "{count} rooms queued",
};

const CARD_STYLE = `
  :host { display: block; }
  :host [hidden] { display: none !important; }
  .card { color: var(--primary-text-color); }
  .status { color: var(--secondary-text-color); font-size: 13px; margin-bottom: 18px; }
  .rooms { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  button { font: inherit; color: inherit; cursor: pointer; border: 0; }
  .room { min-height: 76px; border: 1px solid color-mix(in srgb, var(--primary-text-color) 12%, transparent); border-radius: 14px; background: color-mix(in srgb, var(--ha-card-background, var(--card-background-color)) 92%, var(--primary-text-color)); display: flex; align-items: center; gap: 11px; padding: 10px 13px 10px 10px; text-align: left; transition: background .18s ease, border-color .18s ease; }
  .room:hover { border-color: color-mix(in srgb, var(--primary-color) 55%, transparent); }
  .room.on { background: var(--primary-color); border-color: var(--primary-color); color: var(--text-primary-color, white); }
  .icon { --mdc-icon-size: 25px; width: 46px; height: 46px; display: grid; place-items: center; border-radius: 11px; background: color-mix(in srgb, var(--primary-text-color) 9%, transparent); flex: 0 0 46px; }
  .room.on .icon { background: color-mix(in srgb, black 22%, transparent); }
  .room-name { font-size: 14px; font-weight: 650; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 20px; }
  .action { flex: 1 1 135px; min-height: 48px; border: 1px solid color-mix(in srgb, var(--primary-text-color) 18%, transparent); border-radius: 10px; background: transparent; display: flex; align-items: center; justify-content: center; gap: 8px; padding: 6px 12px; text-align: center; transition: border-color .18s ease, background .18s ease; }
  .action:hover { border-color: color-mix(in srgb, var(--primary-color) 55%, transparent); }
  .action-start { background: var(--primary-color); border-color: var(--primary-color); color: var(--text-primary-color, white); }
  .action-start .icon { background: transparent; }
  .action-heavy.on { border-color: var(--primary-color); background: color-mix(in srgb, var(--primary-color) 14%, transparent); color: var(--primary-color); }
  .room-badge { margin-left: auto; font-size: 11px; font-weight: 700; padding: 1px 7px; border-radius: 999px; background: color-mix(in srgb, currentColor 18%, transparent); flex: 0 0 auto; }
  .action .icon { width: 30px; height: 30px; flex: 0 0 30px; --mdc-icon-size: 20px; background: color-mix(in srgb, var(--primary-text-color) 9%, transparent); }
  .action-text { display: grid; gap: 1px; min-width: 0; }
  .action-label { font-size: 13px; font-weight: 700; white-space: nowrap; }
  .action-subtitle { color: var(--secondary-text-color); font-size: 11px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .message { color: var(--secondary-text-color); padding: 8px 0; }
  @media (max-width: 420px) { .rooms { grid-template-columns: 1fr; } .action { flex-basis: 100%; } }
`;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

class VacuumQueueCard extends HTMLElement {
  setConfig(config) {
    if (!config || config.type !== "custom:vacuum-queue-card") {
      throw new Error("Vacuum Queue card requires a valid configuration");
    }
    this._config = config;
    this._debug = config.debug === true || storageDebugFlag();
    this._traced = new Map();
    this._log("setConfig", config);
    this._deviceId = null;
    this._entities = [];
    this._discoveryKey = null;
    this._discoveryDone = false;
    this._discovering = false;
    this._retryAt = 0;
    this._error = null;
    this._renderKey = null;
    this._render();
  }

  set hass(hass) {
    if (!this._hass) this._log("first hass object received");
    this._hass = hass;
    this._discoverEntities();
    this._traceStates();
    this._render();
  }

  _log(...args) {
    if (this._debug) console.log(LOG_PREFIX, ...args);
  }

  // Log each queue entity's state/attribute transitions once, with the HA
  // context, so it is visible who (user, automation, integration) changed it.
  _traceStates() {
    if (!this._debug || !this._hass || !this._entities?.length) return;
    for (const entry of this._entities) {
      const state = this._state(entry);
      const traced = state
        ? {
            state: state.state,
            ...Object.fromEntries(
              TRACED_ATTRIBUTES.filter((key) => key in state.attributes).map(
                (key) => [key, state.attributes[key]],
              ),
            ),
          }
        : { state: "<missing from hass.states>" };
      const signature = JSON.stringify(traced);
      const previous = this._traced.get(entry.entity_id);
      if (previous === signature) continue;
      this._traced.set(entry.entity_id, signature);
      this._log(
        previous === undefined ? "initial" : "changed",
        entry.entity_id,
        traced,
        state
          ? {
              last_changed: state.last_changed,
              last_updated: state.last_updated,
              context: state.context,
            }
          : {},
      );
    }
  }

  getCardSize() {
    return 6;
  }

  static getStubConfig() {
    return {
      show_return_home: false,
    };
  }

  async _callWebSocket(message) {
    if (this._hass.callWS) {
      return this._hass.callWS(message);
    }
    return this._hass.connection.sendMessagePromise(message);
  }

  async _discoverEntities() {
    if (!this._hass || !this._config) return;

    const requestedDevice = this._config.device_id || "auto";
    if (this._discovering) return;
    if (
      this._discoveryKey === requestedDevice &&
      this._discoveryDone &&
      !(this._error && Date.now() >= this._retryAt)
    ) {
      return;
    }
    this._discoveryKey = requestedDevice;
    this._discoveryDone = false;
    this._discovering = true;
    this._log("discovering entities", { device: requestedDevice });

    try {
      let queues;
      try {
        queues = await this._callWebSocket({ type: "vacuum_queue/list" });
      } catch (error) {
        this._log("vacuum_queue/list failed, falling back to registries", error);
        queues = undefined;
      }
      if (Array.isArray(queues)) {
        this._log("vacuum_queue/list returned", queues);
        this._applyQueues(queues);
        return;
      }

      const [devicesResponse, entitiesResponse] = await Promise.all([
        this._callWebSocket({ type: "config/device_registry/list" }),
        this._callWebSocket({ type: "config/entity_registry/list" }),
      ]);
      const devices = Array.isArray(devicesResponse)
        ? devicesResponse
        : devicesResponse.devices || [];
      const entities = Array.isArray(entitiesResponse)
        ? entitiesResponse
        : entitiesResponse.entities || [];
      const queueDevices = devices.filter((device) =>
        (device.identifiers || []).some(
          (identifier) =>
            Array.isArray(identifier) && identifier[0] === VACUUM_QUEUE_DOMAIN,
        ),
      );

      let device;
      if (this._config.device_id) {
        device = devices.find((candidate) => candidate.id === this._config.device_id);
      } else if (queueDevices.length === 1) {
        device = queueDevices[0];
      } else if (queueDevices.length > 1) {
        this._setError(DEFAULT_LABELS.multiple_devices);
        return;
      }

      if (!device) {
        this._setError(DEFAULT_LABELS.no_device);
        return;
      }

      this._deviceId = device.id;
      this._entities = entities
        .filter(
          (entry) =>
            entry.device_id === this._deviceId &&
            (entry.domain === "switch" || entry.domain === "button"),
        )
        .sort((left, right) => left.entity_id.localeCompare(right.entity_id));
      this._finishDiscovery();
    } catch (error) {
      console.error(LOG_PREFIX, "entity discovery failed", error);
      this._setError(error.message || "Unable to discover Vacuum Queue entities");
    } finally {
      this._discovering = false;
    }
  }

  _applyQueues(queues) {
    const target = this._config.device_id
      ? queues.find((queue) => queue.device_id === this._config.device_id)
      : queues.length === 1
        ? queues[0]
        : null;

    if (queues.length > 1 && !this._config.device_id) {
      this._setError(DEFAULT_LABELS.multiple_devices);
      return;
    }
    if (!target) {
      this._setError(DEFAULT_LABELS.no_device);
      return;
    }

    this._deviceId = target.device_id;
    this._entities = [
      ...(target.switches || []).map((entry) => ({
        entity_id: entry.entity_id,
        domain: "switch",
        unique_id: entry.unique_id,
      })),
      ...(target.buttons || []).map((entry) => ({
        entity_id: entry.entity_id,
        domain: "button",
        unique_id: entry.unique_id,
      })),
    ].sort((left, right) => left.entity_id.localeCompare(right.entity_id));
    this._finishDiscovery();
  }

  _finishDiscovery() {
    this._log(
      "discovery finished",
      { device: this._deviceId },
      this._entities.map((entry) => entry.entity_id),
    );
    this._traced = new Map();
    this._discoveryDone = true;
    if (!this._entities.length) {
      this._retryAt = Date.now() + DISCOVERY_RETRY_MS;
      this._error = `No Vacuum Queue switch or button entities found (device ${this._deviceId || "unknown"})`;
    } else {
      this._error = null;
    }
    this._render();
  }

  _setError(message) {
    this._log("discovery error", message);
    this._error = message;
    this._retryAt = Date.now() + DISCOVERY_RETRY_MS;
    this._entities = [];
    this._deviceId = null;
    this._discoveryDone = true;
    this._render();
  }

  _labels() {
    return { ...DEFAULT_LABELS, ...(this._config.labels || {}) };
  }

  _state(entry) {
    return entry ? this._hass?.states?.[entry.entity_id] : undefined;
  }

  _button(action) {
    return this._entities.find(
      (entry) =>
        entry.domain === "button" && entry.unique_id?.endsWith(`_${action}`),
    );
  }

  _isModeSwitch(entry) {
    if (
      entry.domain !== "switch" ||
      !Boolean(entry.unique_id?.endsWith("_heavy_mode"))
    ) {
      return false;
    }
    // The attribute is authoritative once HA reports state; before that, the
    // unique_id keeps the heavy switch out of the room grid.
    const attributes = this._state(entry)?.attributes;
    return attributes ? attributes.mode_switch === true : true;
  }

  _modeSwitch() {
    return this._entities.find((entry) => this._isModeSwitch(entry));
  }

  async _callService(domain, service, entityId) {
    this._log("calling", `${domain}.${service}`, entityId);
    try {
      await this._hass.callService(domain, service, { entity_id: entityId });
      this._log("done", `${domain}.${service}`, entityId);
    } catch (error) {
      // Without this, a failed action is an unhandled rejection and the
      // card gives no hint why nothing happened.
      console.error(LOG_PREFIX, `${domain}.${service} failed`, entityId, error);
    }
  }

  async _toggleRoom(entityId, turnOn) {
    await this._callService("switch", turnOn ? "turn_on" : "turn_off", entityId);
  }

  async _press(action) {
    const button = this._button(action);
    if (!button) {
      console.error(LOG_PREFIX, `no ${action} button entity`, this._entities);
      return;
    }
    await this._callService("button", "press", button.entity_id);
  }

  _icon(iconName, className = "icon") {
    const icon = element("ha-icon", className);
    icon.setAttribute("icon", iconName || "mdi:home-floor-1");
    return icon;
  }

  _ensureRoot() {
    if (this._root) return;
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this._style = element("style");
    this._style.textContent = CARD_STYLE;
    this._root = element("div", "card");
    this._status = element("div", "status");
    this._rooms = element("div", "rooms");
    this._actions = element("div", "actions");
    this._message = element("div", "message");
    const section = element("section", "section");
    section.append(this._status, this._rooms);
    this._root.append(section, this._actions, this._message);
    this.shadowRoot.replaceChildren(this._style, this._root);
    this._mode = null;
    this._roomTiles = new Map();
    this._actionRows = new Map();
  }

  _createRoomTile(entityId) {
    const node = element("button", "room");
    node.type = "button";
    const icon = this._icon();
    const name = element("span", "room-name");
    const badge = element("span", "room-badge");
    badge.hidden = true;
    node.append(icon, name, badge);
    node.addEventListener("click", () => {
      const entry = this._entities.find(
        (candidate) => candidate.entity_id === entityId,
      );
      const isOn = this._state(entry)?.state === "on";
      this._toggleRoom(entityId, !isOn);
    });
    const tile = { entityId, node, icon, name, badge };
    this._roomTiles.set(entityId, tile);
    return tile;
  }

  _updateRoomTile(tile, room) {
    tile.node.classList.toggle("on", room.on);
    const icon = room.icon || "mdi:home-floor-1";
    if (tile.icon.getAttribute("icon") !== icon) {
      tile.icon.setAttribute("icon", icon);
    }
    if (tile.name.textContent !== room.name) {
      tile.name.textContent = room.name;
    }
    if (room.badge) {
      tile.badge.hidden = false;
      if (tile.badge.textContent !== room.badge) {
        tile.badge.textContent = room.badge;
      }
    } else {
      tile.badge.hidden = true;
      tile.badge.textContent = "";
    }
  }

  _syncRooms(rooms) {
    const wanted = new Set(rooms.map((room) => room.entityId));
    for (const [entityId, tile] of [...this._roomTiles]) {
      if (!wanted.has(entityId)) {
        tile.node.remove();
        this._roomTiles.delete(entityId);
      }
    }
    const nodes = [];
    for (const room of rooms) {
      const tile =
        this._roomTiles.get(room.entityId) ||
        this._createRoomTile(room.entityId);
      this._updateRoomTile(tile, room);
      nodes.push(tile.node);
    }
    nodes.forEach((node, index) => {
      if (this._rooms.children[index] !== node) {
        this._rooms.insertBefore(node, this._rooms.children[index] || null);
      }
    });
  }

  _createActionRow(action) {
    const row = element("button", "action");
    row.type = "button";
    const icon = this._icon();
    const text = element("span", "action-text");
    const label = element("span", "action-label");
    const subtitle = element("span", "action-subtitle");
    text.append(label, subtitle);
    row.append(icon, text);
    row.addEventListener("click", () => {
      if (action === "heavy") {
        const entry = this._modeSwitch();
        if (!entry) return;
        const isOn = this._state(entry)?.state === "on";
        this._toggleRoom(entry.entity_id, !isOn);
      } else {
        this._press(action);
      }
    });
    const data = { row, icon, label, subtitle };
    this._actionRows.set(action, data);
    this._actions.append(row);
    return data;
  }

  _syncActions(actions) {
    for (const model of actions) {
      const data =
        this._actionRows.get(model.key) || this._createActionRow(model.key);
      data.row.hidden = false;
      data.row.className = `action action-${model.key}${model.on ? " on" : ""}`;
      const icon = model.icon || "mdi:home-floor-1";
      if (data.icon.getAttribute("icon") !== icon) {
        data.icon.setAttribute("icon", icon);
      }
      if (data.label.textContent !== model.label) {
        data.label.textContent = model.label;
      }
      if (model.subtitle) {
        data.subtitle.hidden = false;
        if (data.subtitle.textContent !== model.subtitle) {
          data.subtitle.textContent = model.subtitle;
        }
      } else {
        data.subtitle.hidden = true;
        data.subtitle.textContent = "";
      }
    }
    const visible = new Set(actions.map((model) => model.key));
    for (const [key, data] of this._actionRows) {
      if (!visible.has(key)) data.row.hidden = true;
    }
    const desired = ACTION_ORDER.map((key) => this._actionRows.get(key)).filter(
      Boolean,
    );
    desired.forEach((data, index) => {
      if (this._actions.children[index] !== data.row) {
        this._actions.insertBefore(
          data.row,
          this._actions.children[index] || null,
        );
      }
    });
  }

  _queueStatus(skipState, roomEntries) {
    const labels = this._labels();
    if (skipState?.attributes?.return_pending) {
      return labels.return_home;
    }
    if (skipState?.attributes?.queue_active && skipState.attributes.dock_trip) {
      return labels.dock_trip;
    }
    if (skipState?.attributes?.queue_active) {
      const currentRoom = skipState.attributes.current_room;
      return currentRoom
        ? labels.cleaning.replace("{room}", currentRoom)
        : labels.queue_running;
    }
    const queued = roomEntries.filter((entry) => this._state(entry)?.state === "on").length;
    return queued
      ? (queued === 1 ? labels.queued_one : labels.queued_many.replace("{count}", queued))
      : "";
  }

  _buildModel() {
    const labels = this._labels();
    const roomEntries = this._entities
      .filter((entry) => entry.domain === "switch" && !this._isModeSwitch(entry))
      .sort((left, right) => {
        const leftOrder = this._state(left)?.attributes?.queue_order ?? Number.MAX_SAFE_INTEGER;
        const rightOrder = this._state(right)?.attributes?.queue_order ?? Number.MAX_SAFE_INTEGER;
        return leftOrder - rightOrder || left.entity_id.localeCompare(right.entity_id);
      });
    const skipState = this._state(this._button("skip"));
    this._heavyOn = this._state(this._modeSwitch())?.state === "on";

    const rooms = roomEntries.map((entry) => {
      const state = this._state(entry);
      const passes = Number(state?.attributes?.heavy_passes);
      return {
        entityId: entry.entity_id,
        on: state?.state === "on",
        icon: state?.attributes?.icon || null,
        name:
          state?.attributes?.room_name ||
          state?.attributes?.friendly_name ||
          entry.entity_id,
        badge: this._heavyOn && passes > 1 ? `${passes}×` : "",
      };
    });

    const actions = [];
    if (this._modeSwitch()) {
      actions.push({
        key: "heavy",
        icon: "mdi:weight-lifter",
        label: labels.heavy_mode,
        subtitle: this._heavyOn
          ? labels.heavy_mode_on
          : labels.heavy_mode_off,
        on: this._heavyOn,
        hidden: false,
      });
    }
    const currentRoom = skipState?.attributes?.current_room;
    const returnPending = skipState?.attributes?.return_pending === true;
    if (!returnPending) {
      actions.push({
        key: "start",
        icon: "mdi:play-circle-outline",
        label: labels.start,
        subtitle: "",
        on: false,
        hidden: false,
      });
    }
    const canSkip =
      skipState?.attributes?.queue_active === true &&
      (skipState.attributes.can_skip ?? Boolean(currentRoom));
    if (canSkip) {
      actions.push({
        key: "skip",
        icon: "mdi:skip-next",
        label: labels.skip,
        subtitle: currentRoom || labels.no_current_room,
        on: false,
        hidden: false,
      });
    }
    if (
      this._config.show_return_home &&
      (skipState?.attributes?.queue_active === true || returnPending)
    ) {
      actions.push({
        key: "return_home",
        icon: "mdi:home-import-outline",
        label: labels.return_home,
        subtitle: "",
        on: false,
        hidden: false,
      });
    }

    return {
      status: this._queueStatus(skipState, roomEntries),
      rooms,
      actions,
    };
  }

  _showMessage(text) {
    if (this._mode === "message" && this._message.textContent === text) {
      return;
    }
    this._mode = "message";
    this._renderKey = null;
    this._message.textContent = text;
    this._message.hidden = false;
    this._status.hidden = true;
    this._rooms.hidden = true;
    this._actions.hidden = true;
  }

  _render() {
    if (!this._config) return;
    this._ensureRoot();

    if (this._error) {
      this._showMessage(this._error);
      return;
    }
    if (!this._entities.length) {
      this._showMessage(this._labels().loading);
      return;
    }

    const model = this._buildModel();
    const key = JSON.stringify(model);
    // Lovelace hands the card a new ``hass`` object for every state change in
    // the house. Rebuilding identical DOM on each one drops :hover for a
    // frame, so skip unchanged renders and patch the rest in place.
    if (this._mode === "card" && key === this._renderKey) return;
    this._log("render", {
      status: model.status,
      on: model.rooms.filter((room) => room.on).map((room) => room.entityId),
      actions: model.actions.map((action) => action.key),
    });
    this._mode = "card";
    this._renderKey = key;
    this._message.hidden = true;
    this._status.hidden = false;
    this._rooms.hidden = false;
    this._actions.hidden = false;
    this._status.textContent = model.status;
    this._syncRooms(model.rooms);
    this._syncActions(model.actions);
  }
}

if (!customElements.get("vacuum-queue-card")) {
  customElements.define("vacuum-queue-card", VacuumQueueCard);
}

window.customCards = window.customCards || [];
if (!window.customCards.some((card) => card.type === "vacuum-queue-card")) {
  window.customCards.push({
    type: "vacuum-queue-card",
    name: "Vacuum Queue",
    description: "Room switches and queue actions for Vacuum Queue.",
    preview: true,
  });
}
