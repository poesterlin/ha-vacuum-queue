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
   automatically; otherwise enter the tracker state values for each room. Each
   room also gets a heavy profile pass count, editable from the integration's
   options.
3. Turn on the room switches and press **Start**.

## State handling

The queue distinguishes the room reported by the tracker from the room that
Vacuum Queue actually dispatched. This prevents an observed room from being
checked off before it was part of a successful cleaning command.

- **Tracker mapped value:** updates the observed location. Leaving the current
  dispatched room (after the tracker has observed the vacuum in it) completes
  that room and advances to the next room in the issued command. Driving through
  a later queued room (such as a hallway) on the way to the current room does
  not complete either room.
- **Tracker `unknown` or `unavailable`:** pauses completion decisions and keeps
  the last assignment. Movement is reconciled when a mapped value returns.
- **Vacuum `cleaning`:** allows debounced replacement of a changed room list.
- **Vacuum `idle`, `paused`, `stopped`, `error`, `complete`, `unknown`, or
  `unavailable`:** retains armed rooms and run state for recovery.
- **Transition to `returning`, `returning_to_dock`, `docked`, or `charging`
  during a run that Vacuum Queue did not send home:** a *dock trip* (mop wash,
  bin emptying, recharge). Armed rooms and the run are kept, and tracker
  movement on the way to and from the dock does not complete rooms. The run
  ends when the vacuum's task sensor (Roborock's diagnostic **Cleaning**
  binary sensor, found automatically on the vacuum's device) turns off, or,
  without one, after 15 minutes at the dock. Start during a dock trip begins a
  fresh run unless the task sensor says the task is still running.
- **Transition to a home activity otherwise** (after a return request or
  outside a run): ends the run and clears armed rooms. Re-reporting the same
  home activity does not flush again, and recovering from `unknown` or
  `unavailable` (for example after a restart) is not an arrival.
- **Explicit actions:** Start is a no-op while a room is already in flight;
  Skip records completion and continues; Return home stops replacement commands
  and flushes when Home Assistant reports a home activity. If the vacuum stops
  somewhere else instead (`idle`, `paused`, `error`, ...), the pending return is
  dropped, armed rooms are kept, and Start works again.

If the vacuum's tracker reports a selected room at Start, that room is always
first in the command. The same invariant is retained for replacement commands.
Room ordering after that first room is least-recently-completed, with configured
room order breaking ties.

## Heavy mode

Every room has a heavy profile, a pass count of 1–3 (default 2), configured on
the second options page. The **Heavy mode** switch on the Vacuum Queue device
makes every selected room run its heavy profile; off, rooms run a single pass.
The switch is persisted, so it also survives a restart.

Each pass is its own cleaning task. Roborock's `app_segment_clean` has a
`repeat` field, but at least a Qrevo Curv ignores it and cleans once, so heavy
mode never relies on it. Every command is a single pass (`vacuum.clean_area`,
or `app_segment_clean` with `repeat: 1` when that fails). When a room finishes a
pass and still owes another, it stays armed but is left out of the running
command. Once the vacuum ends its task (Roborock's **Cleaning** task sensor
turns off, or, without that sensor, the vacuum stays at the dock for the grace
period), the rooms that owe a pass are sent again as the next round. So with
Küche at 2 passes and Flur at 1, the vacuum cleans Küche and Flur, returns to
the dock, then cleans Küche again.

Toggling Heavy mode during a run sends nothing; it only changes how many rounds
follow. Turning it off finishes rooms that were only waiting for another pass.

## Debugging

Enable **debug logging** on the integration's page (Settings → Devices &
services → Vacuum Queue). Every decision is logged with a snapshot of the queue
state: dispatched commands (including heavy-mode `app_segment_clean` params),
why Start or Skip did nothing, dock trips, and what was saved or restored. The
action buttons also expose `queued_areas`, `issued_areas`, `vacuum_activity`,
`next_pass_areas`, `resend_pending`, `dock_trip` and `task_sensor` as attributes.

Dispatches, activity changes and the end of a run also log a `robot:` report
from the vacuum's own entities: fan speed, status, cleaning time and area, and
the cleaning/mop mode selects. To check that heavy mode really ran extra passes,
compare the cleaning time at the end of a heavy run with a normal run of the
same room; a fan speed or mop mode of `custom`/`smart_mode` means the vacuum's
own per-room settings may override the pass count.

For the card, add `debug: true` to its config (or run
`localStorage.setItem("vacuum-queue-card-debug", "1")` in the browser console)
to log discovery, service calls and every queue entity change with its HA
context. Failed service calls are always logged as errors.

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