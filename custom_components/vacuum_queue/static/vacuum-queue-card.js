/* global customElements, HTMLElement, window */

const VACUUM_QUEUE_DOMAIN = "vacuum_queue";

// A failed discovery (e.g. the integration loads after the dashboard) is
// retried after this delay instead of sticking until a page reload.
const DISCOVERY_RETRY_MS = 30000;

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
  cleaning: "Cleaning {room}",
  queued_one: "1 room queued",
  queued_many: "{count} rooms queued",
};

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
    this._deviceId = null;
    this._entities = [];
    this._discoveryKey = null;
    this._discoveryDone = false;
    this._discovering = false;
    this._retryAt = 0;
    this._error = null;
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._discoverEntities();
    this._render();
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

    try {
      let queues;
      try {
        queues = await this._callWebSocket({ type: "vacuum_queue/list" });
      } catch (error) {
        queues = undefined;
      }
      if (Array.isArray(queues)) {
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

  async _toggleRoom(entityId, turnOn) {
    await this._hass.callService("switch", turnOn ? "turn_on" : "turn_off", {
      entity_id: entityId,
    });
  }

  async _press(action) {
    const button = this._button(action);
    if (!button) return;
    await this._hass.callService("button", "press", {
      entity_id: button.entity_id,
    });
  }

  _icon(iconName, className = "icon") {
    const icon = element("ha-icon", className);
    icon.setAttribute("icon", iconName || "mdi:home-floor-1");
    return icon;
  }

  _renderRoom(entry) {
    const state = this._state(entry);
    const isOn = state?.state === "on";
    const room = element("button", `room${isOn ? " on" : ""}`);
    room.type = "button";
    room.append(this._icon(state?.attributes?.icon));
    const roomName =
      state?.attributes?.room_name || state?.attributes?.friendly_name || entry.entity_id;
    room.append(element("span", "room-name", roomName));
    const heavyPasses = Number(state?.attributes?.heavy_passes);
    if (this._heavyOn && heavyPasses > 1) {
      room.append(element("span", "room-badge", `${heavyPasses}×`));
    }
    room.addEventListener("click", () => this._toggleRoom(entry.entity_id, !isOn));
    return room;
  }

  _renderHeavyModeToggle() {
    const entry = this._modeSwitch();
    if (!entry) return null;
    const isOn = this._state(entry)?.state === "on";
    const labels = this._labels();
    const row = element("button", `action action-heavy${isOn ? " on" : ""}`);
    row.type = "button";
    row.append(this._icon("mdi:weight-lifter"));
    const text = element("span", "action-text");
    text.append(element("span", "action-label", labels.heavy_mode));
    text.append(
      element(
        "span",
        "action-subtitle",
        isOn ? labels.heavy_mode_on : labels.heavy_mode_off,
      ),
    );
    row.append(text);
    row.addEventListener("click", () => this._toggleRoom(entry.entity_id, !isOn));
    return row;
  }

  _renderAction(action, icon, label, currentRoom) {
    const button = this._button(action);
    if (!button) return null;
    const row = element("button", `action action-${action}`);
    row.type = "button";
    row.append(this._icon(icon));
    const text = element("span", "action-text");
    text.append(element("span", "action-label", label));
    if (action === "skip") {
      text.append(
        element(
          "span",
          "action-subtitle",
          currentRoom || this._labels().no_current_room,
        ),
      );
    }
    row.append(text);
    row.addEventListener("click", () => this._press(action));
    return row;
  }

  _queueStatus(skipState, roomEntries) {
    const labels = this._labels();
    if (skipState?.attributes?.return_pending) {
      return labels.return_home;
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

  _render() {
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    const labels = this._labels();
    const root = element("div", "card");
    const style = element("style");
    style.textContent = `
      :host { display: block; }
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

    if (this._error) {
      root.append(element("div", "message", this._error));
      this.shadowRoot.replaceChildren(style, root);
      return;
    }
    if (!this._entities.length) {
      root.append(element("div", "message", labels.loading));
      this.shadowRoot.replaceChildren(style, root);
      return;
    }

    const roomEntries = this._entities
      .filter((entry) => entry.domain === "switch" && !this._isModeSwitch(entry))
      .sort((left, right) => {
        const leftOrder = this._state(left)?.attributes?.queue_order ?? Number.MAX_SAFE_INTEGER;
        const rightOrder = this._state(right)?.attributes?.queue_order ?? Number.MAX_SAFE_INTEGER;
        return leftOrder - rightOrder || left.entity_id.localeCompare(right.entity_id);
      });
    const roomsSection = element("section", "section");
    const skipState = this._state(this._button("skip"));
    this._heavyOn = this._state(this._modeSwitch())?.state === "on";
    roomsSection.append(element("div", "status", this._queueStatus(skipState, roomEntries)));
    const rooms = element("div", "rooms");
    roomEntries.forEach((entry) => rooms.append(this._renderRoom(entry)));
    roomsSection.append(rooms);
    root.append(roomsSection);

    const currentRoom = skipState?.attributes?.current_room;
    const returnPending = skipState?.attributes?.return_pending === true;
    const actions = element("div", "actions");
    const heavy = this._renderHeavyModeToggle();
    if (heavy) actions.append(heavy);
    const start = returnPending
      ? null
      : this._renderAction("start", "mdi:play-circle-outline", labels.start);
    const canSkip = skipState?.attributes?.queue_active === true &&
      (skipState.attributes.can_skip ?? Boolean(currentRoom));
    const skip = canSkip
      ? this._renderAction("skip", "mdi:skip-next", labels.skip, currentRoom)
      : null;
    if (start) actions.append(start);
    if (skip) actions.append(skip);
    if (this._config.show_return_home &&
        (skipState?.attributes?.queue_active === true || returnPending)) {
      const returnHome = this._renderAction(
        "return_home",
        "mdi:home-import-outline",
        labels.return_home,
      );
      if (returnHome) actions.append(returnHome);
    }
    root.append(actions);
    this.shadowRoot.replaceChildren(style, root);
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
