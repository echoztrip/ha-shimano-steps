# Shimano STEPS for Home Assistant

Read Shimano STEPS battery, motor odometer, and estimated range through Home Assistant Bluetooth. The test release targets the EP800 drive unit with an SC-EM800 display and an ESPHome proxy that supports active Bluetooth connections.

## Install

1. Open **Settings → Marketplace** (or HACS) and add this repository as a custom **Integration** repository.
2. Download the latest release and restart Home Assistant.
3. In **Settings → Devices & services**, configure the discovered **Shimano STEPS** device or add **Shimano STEPS** manually with the Bluetooth address of the bike's display.
4. Power on the bike or tap a non-power button on the display while it is awake. The first reading should appear on the **Shimano STEPS** device page.

## Ride history

Each successful sync records **Battery**, **Odometer**, **Trip distance**, **Eco range**, **Trail range**, **Boost range**, and **Last sync**. **Assist mode** is recorded when the bike sends a recognized mode during the short session. Range values are the bike's estimates in each mode at the time of sync.

**Odometer** is the drive unit's lifetime total and is unaffected by resetting the trip on the display. **Trip distance** follows the display's resettable trip counter.

**Distance since previous sync** is the difference between two consecutive odometer readings. The first sync after installing this release establishes its baseline, which survives restarts. Sync before leaving and again when you return to measure one ride. If you take several rides between syncs, the result combines their distances. A lower odometer establishes a new baseline.

The integration records snapshots within range of Home Assistant Bluetooth. Use **History** to view or export those readings. Recorder controls how long detailed history is kept. The motor odometer is marked as a cumulative total so Home Assistant can retain long-term statistics. [Home Assistant history](https://www.home-assistant.io/integrations/history/)

Positive distance changes are also saved in a local ride log that survives Recorder purges. Use **Developer tools → Actions → Shimano STEPS: Get ride log** to retrieve distances, sync timestamps, ending odometer readings, and battery percentages. A sync with no movement does not add a ride.

## Battery readings

**Battery** is the pack's state of charge at the last sync. **Battery change since previous sync** shows the net change in percentage points (`pp`). For example, a change from 60% to 48% is −12 pp. The ride log stores this change with a positive-distance record when both charge readings are known. Any charging between syncs is included in the net change.

The first sync after installing v0.3.0 or later establishes the charge baseline if none exists. Earlier ride entries remain available.

**Battery health** and **Battery charge cycles** are read from the bike through the display's E-TUBE Bluetooth service. The display only accepts this over a paired, encrypted Bluetooth link. Press **Read battery diagnostics** on the device page while the bike is awake: the Bluetooth adapter or proxy pairs with the display, logs in with the display's passkey, and asks the drive unit for its battery values. The session only reads values; it does not change any bike settings.

The drive unit only answers these reads inside a service session, which the integration starts and then ends before disconnecting. A bike left in the session does not power off from its power button. An EP800 left this way switched itself off within about 20 minutes once the link was closed; if it is still on after that, remove its battery for a few seconds. The end request is repeated up to three times after a Bluetooth error. If the session still cannot be ended, Home Assistant logs a warning, shows a notification, fires the `shimano_steps_service_session_left_open` event (with `entry_id` and `name`) for your own automations, and sets the `service_session_ended` attribute of the battery health and charge cycle sensors to `false`. The notification is cleared after a later read that ends its session. Check that the bike powers off normally after your first read.

Reads happen only when you press the button. To repeat the read after a sync (at most once every 20 hours, until Home Assistant restarts), turn on the automatic read in the integration's **Configure** options.

Pairing is experimental. It needs an adapter or ESPHome proxy that supports pairing, and the display must accept pairing without entering a code. A display remembers a limited number of paired devices, so a phone app may need to pair again afterwards.

The display passkey is `000000` unless it has been changed. To change the passkey or turn the automatic read on or off, open the integration's **Configure** options. If you entered battery values manually in an earlier version, those values remain until the first successful read from the bike.

Charge cycles are recorded by Shimano batteries. Third-party batteries may report no cycles or a fixed health value.

## Usage counters

The same session reads the drive unit's usage counters. Sensors whose names end in **(?)** are decoded from a single capture and their meaning is not yet confirmed. Their history is recorded so it can confirm or correct them over time:

- **Lifetime ride time (?)** and **Trip ride time (?)**: counters that appear to be minutes of riding.
- **Lifetime assist energy (?)** and **Trip assist energy (?)**: counters that appear to be motor energy in 0.1 Wh steps.
- **Lifetime rides (?)**, **Usage counted since (?)** and **Trip started (?)**: a date followed by a count, which appears to be the number of rides since that date.
- **Lifetime mode share A/B: Eco, Trail, Boost (?)**: two records of three shares that each add up to just under 100%, likely distance and time spent in each assist mode. Which record is distance and which is time is unknown, and the mode order may be Boost, Trail, Eco instead. The equivalent **Trip mode share** sensors are disabled by default.
- **Usage counters (raw)**: the raw bytes of every counter as attributes, for decoding further values.

The integration listens for a fresh advertisement and opens a short connection. It takes one successful sample per advertising burst, accounting for a new burst after at least 30 seconds of silence. It keeps the last readings while the bike sleeps and restores them after a restart.

A proxy must be within Bluetooth range of the display. Disconnect any phone app that is currently using the bike's Bluetooth connection before testing. The standard Bluetooth Battery Level read and the Shimano D-Fly notification subscription are sufficient for displays that allow this telemetry without a passkey prompt.

The EP800 and SC-EM800 transport and payload decoding were validated with a standalone probe over an ESPHome Bluetooth proxy. Support for other Shimano models is unverified.

## Protocol reference

The battery value is the standard Battery Level characteristic (`0x2A19`). The motor odometer, trip distance, and range estimates come from D-Fly notification type `0x03`. On the EP800, the counter in bytes 1–4 is the trip rather than the lifetime odometer described in the reference, so the decoder treats the larger of the two counters as the odometer. Assist mode comes from notification type `0x02`. The decoder follows the published protocol description independently. [Kteps protocol specification](https://github.com/indigo-dev/kteps/blob/9522888351aa85f4c425d597c03f7d35842736bc/docs/ble-protocol.md)

Battery health and charge cycles use the E-TUBE service (`0x18FF`). The gateway login and command channels follow the open [cranklink](https://github.com/plainoss/cranklink) implementation. After routing commands to the drive unit (slot `0`), command group `0x32`, operation `0xBC` with parameters `01 00`, `01 01` and `01 02` returns charge cycles (16-bit), state of charge and battery health. These reads were identified from a Bluetooth capture of an EP800 with an SC-EM800 display.

When reporting a problem, include the drive unit, display model, Home Assistant version, and adapter type. Redact Bluetooth addresses, network information, credentials, and actual ride data.
