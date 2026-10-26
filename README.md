# Vacuum Queue

Maintains one cleaning queue per vacuum. Select Home Assistant areas, map the
values from a current-room tracker, and arm rooms with the generated switches.
Start the queue with the **Start** button or `vacuum_queue.start`; rooms are
cleaned by least-recently-cleaned time, and the **Skip** button moves on to the
next room.

## Setup

1. Add **Vacuum Queue** from Settings → Devices & services.
2. Select a vacuum, its current-room sensor, and the Home Assistant areas to
   clean. If the vacuum has its own segment mapping, room mapping is derived
   automatically; otherwise enter the tracker state values for each room.
3. Turn on the room switches and press **Start**.

## State handling

The queue distinguishes the room reported by the tracker from the room that
Vacuum Queue actually dispatched. This prevents an observed room from being
checked off before it was part of a successful cleaning command.

- **Tracker mapped value:** updates the observed location. Leaving the current
  dispatched room completes exactly that room; entering a later room in the
  issued command proves that the earlier assignment advanced.
- **Tracker `unknown` or `unavailable`:** pauses completion decisions and keeps
  the last assignment. Movement is reconciled when a mapped value returns.
- **Vacuum `cleaning`:** allows debounced replacement of a changed room list.
- **Vacuum `idle`, `paused`, `stopped`, `error`, `complete`, `unknown`, or
  `unavailable`:** retains armed rooms and run state for recovery.
- **Transition to `returning`, `returning_to_dock`, `docked`, or `charging`:**
  ends the run and clears armed rooms. Re-reporting the same home activity does
  not flush again.
- **Explicit actions:** Start is a no-op while a room is already in flight;
  Skip records completion and continues; Return home stops replacement commands
  and flushes when Home Assistant reports a home activity. If the vacuum stops
  somewhere else instead (`idle`, `paused`, `error`, ...), the pending return is
  dropped, armed rooms are kept, and Start works again.

If the vacuum's tracker reports a selected room at Start, that room is always
first in the command. The same invariant is retained for replacement commands.
Room ordering after that first room is least-recently-completed, with configured
room order breaking ties.

## Tests

The core queue state machine has no Home Assistant dependency and can be tested
with the Python standard library:

```sh
python3 -m unittest discover -s tests
```

Setup, config flow, services, entities and the Lovelace resource are tested
against a real Home Assistant core (Python 3.14):

```sh
pip install -r requirements_test.txt
python3 -m pytest
```

## Install with HACS

1. Open HACS → three-dot menu → **Custom repositories**.
2. Enter `https://github.com/poesterlin/ha-vacuum-queue`, select **Integration**,
   and add.
3. Download **Vacuum Queue**, restart Home Assistant, and add it from
   **Settings → Devices & services**.

## Dashboard card

A custom Lovelace card registers itself automatically. Restart Home Assistant
and add one card to the dashboard:

![Vacuum Queue dashboard card](brand/card-screenshot.png)

```yaml
type: custom:vacuum-queue-card
show_return_home: false
```

If one Vacuum Queue device exists, the card finds it automatically. With
multiple queues, set `device_id` to the Vacuum Queue device ID.