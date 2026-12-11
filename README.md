# Netatmo Energy Node Server (`udi-NetatmoEnergy`)

Polyglot v3x (PG3x) node server for Netatmo Smart Heating / Energy devices (Smart Radiator Valves, Smart Thermostats, and OpenTherm/Smarther Thermostats) with real-time **Netatmo Webhook** updates and **PG3 Shared OAuth2** authentication.

## Features
- **Controller Node (`CONTROLLER`)**:
  - Reports NodeServer connection state (`ST`), Last Update timestamp (`GV28`, `uom=151`), Webhook Connection Status (`GV29`), and Webhook Test status (`GV30`).
  - Supports **Force Update** (`UPDATE`) and **Test Connection** (`TESTCON`) commands, and sends a `DON`/`DOF` heartbeat on each `shortPoll`.
  - Dynamically loads the JSON profile after PG3x completes initialization (`CONFIGDONE`).
- **Room Node (`ROOM`)**:
  - Created for each room in enabled Netatmo homes that contains a Netatmo radiator valve (`NRV`) or thermostat (`NATherm1`, `OTM`, `BNS`).
  - Reports Room State (`ST`), Measured Temperature (`CLITEMP`), Set Point (`CLISPH`), Mode (`CLIMD`: Schedule, Away, Frost Guard, Manual), Energy Request (`GV0`), Window Open (`GV1`), Predictive Heating (`GV2`), and Last Update Time (`GV3`, Unix timestamp `uom=151`).
  - Supports **Set Setpoint** (`SETPOINT`: target temperature, Manual or Home/Schedule mode, and optional active duration in minutes) and **Set Mode** (`OPMODE`: Schedule, Away, or Frost Guard mode with optional active duration in minutes).
- **Valve / Thermostat Subnode (`VALVE`)**:
  - Created under each Room node for each radiator valve or wireless thermostat in that room.
  - Reports Valve State (`ST`), Battery Level (`GV0`: Maximum, Full, High, Medium, Low, Very Low), RF Signal Strength (`GV1` in dBm), and Battery Reading (`GV2` in Volts).

## System Requirements
- **PG3x** 3.3.0 or greater (PG3 is not supported because OAuth2 and Webhooks require PG3x)
- **`udi_interface`** 3.3.10 or greater
- Active Universal Devices Portal (`https://my.isy.io`) license with **PG3 Remote Connection** enabled (for real-time webhook push events)

---

## Quick Start Guide for New Users

### 1. Enable External Webhook Access (PG3 Remote Connection)
Netatmo delivers real-time heating updates to your eISY/Polisy through the ISY Portal webhook endpoint:
1. Log in to [https://my.isy.io](https://my.isy.io).
2. Navigate to **Select Tool | PG3 | Remote connection**.
3. Ensure the remote connection is enabled and reads **"Current status: Connected"** (it may take up to a minute after enabling to take effect).

### 2. Configure & Authenticate in PG3x
1. Install and start the **Netatmo Energy** node server from the PG3x Node Server Store.
2. Authentication uses **PG3 Managed OAuth2** automatically—no credential parameters are shown or needed. Simply click the **Authenticate** button at the top of the PG3x UI.
3. Sign in with your Netatmo account and click **Accept** to grant access (`read_thermostat` and `write_thermostat`).
4. Once redirected back to PG3x, the node server will automatically verify the webhook connection, register with Netatmo (`/webhooks/v1/`), and discover your Netatmo Energy homes, rooms, and valves.
5. *(Optional)* To change the temperature display unit, set `TEMP_UNIT` under **Configuration -> Custom Configuration Parameters** to `C` (default) for Celsius or `F` for Fahrenheit, then click **Save Changes**. *(Note: Netatmo hardware natively displays Celsius on physical valves, while IoX displays and accepts setpoints in your chosen `TEMP_UNIT`.)*

### 3. Selecting Homes (Optional)
- After initial discovery, each Netatmo home with Energy devices is added as a custom parameter in PG3x Configuration with a default value of `1` (Enabled).
- To exclude a home, change its parameter value to `0`, click **Save Changes**, and **Restart** the node server.

*(Advanced users who prefer to use their own Netatmo Developer App may manually create `clientID` and `clientSecret` entries under Custom Configuration Parameters, restart, and click **Authenticate**; otherwise, leave those fields absent to use PG3 OAuth.)*

---

## Polling & Webhook Diagnostics
- **Connection Status (`GV29`)**: `1` (**Connected**) when webhook test and Netatmo registration succeed or webhook events arrive; `0` (**Disconnected**) when operating in polling fallback mode.
- **Webhook Test (`GV30`)**: Shows the result of the startup or on-demand **Test Connection** (`TESTCON`) portal loopback test (`0: Idle`, `1: Testing...`, `2: Success`, `3: Timeout`, `4: Failure`).
- **Last Update (`GV28`, `uom=151`)**: Unix timestamp of the most recent Netatmo data or webhook update on the Controller node.
- **Short Poll (`shortPoll`)**: Default is **300 seconds (5 minutes)**. Toggles the controller heartbeat (`DON`/`DOF`) and performs a safety-net status sync (`/homestatus`) for enabled homes, while webhooks push instant setpoint/mode updates between polls.
- **Long Poll (`longPoll`)**: Default is **3600 seconds (60 minutes)**. Refreshes OAuth tokens, verifies/re-registers webhooks if disconnected, refreshes home topology (`/homesdata`), and updates all room and valve drivers.

## Release Notes
- **0.3.2**
  - Parsed Netatmo `extra_params` webhook payloads (including `temperature_variation_event`) inline without redundant `/homestatus` API calls.
  - Added per-node `meas_time` tracking and targeted webhook diffing so only the specific Room or Valve node(s) whose values changed are updated.
- **0.3.1**
  - Switched profile editors to single-UOM definitions based on configured `TEMP_UNIT` (`uom=4` Celsius or `uom=17` Fahrenheit) and removed `uom=25` error/missing fallbacks on measurement drivers.
  - Added `GV3` (`Last Update Time`, `uom=151`) to `VALVE` nodes and restricted timestamp updates (`GV3` on Room/Valve, `GV28` on Controller) to only advance when valid data is received.
  - Switched all driver updates to change-only publishing (`force=False`) so values are only sent to PG3x/IoX when changed.
- **0.3.0**
  - Added real-time **Netatmo Webhook API** support (`/webhooks/v1/` + legacy fallback), ISY Portal loopback self-test (`GV30`, `TESTCON`), connection status (`GV29`), last update timestamp (`GV28`), and HMAC-SHA256 signature verification.
  - Added **PG3 Shared OAuth Credentials** support (clicking **Authenticate** works directly without exposing `clientID`/`clientSecret` in Custom Configuration Parameters, while still supporting manually created user overrides).
  - Extracted reusable `netatmo_core.py` (`NetatmoOAuthBase`, `NetatmoWebhookControllerMixin`) with HTTP retries and strict credential/token log redaction for sharing across Netatmo node servers.
- **0.2.2**
  - Enforced strict post-`CONFIGDONE` initialization order: dynamic profile is published first after PG3x completes initialization, followed by controller, room, and valve node creation.
  - Added per-node startup synchronization (`_start_lock`) and live `TEMP_UNIT` dynamic profile refresh.
  - Added HTTP request timeouts (`timeout=15`), broader `RequestException` handling, and `0.5°C` precision for Fahrenheit-to-Celsius setpoint conversions.
- **0.2.1**
  - Rejected default PG3x placeholder credentials and fixed valve startup attribute race conditions.
- **0.2.0**
  - Added dynamic JSON profile loading (`updateJsonProfile`) after PG3x `CONFIGDONE` initialization.
  - Updated all node definitions, editors, and NLS identifiers to uppercase alphanumeric and added human-readable driver names.
  - Updated Room `GV3` (`TTIMESTAMP`) to report Last Update Time as a Unix timestamp (`uom=151`).
  - Added support for Netatmo thermostat/gateway types (`NATherm1`, `OTH`, `OTM`, `BNS`) alongside `NRV` valves.
  - Improved API error handling, stale/orphaned node cleanup, and added unit test suite (`run_tests.py`).
- **0.1.8**
  - Initial PG3x OAuth2 release.

## License
MIT License
