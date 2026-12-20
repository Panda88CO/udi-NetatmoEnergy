# Netatmo Energy Node Server Configuration

## Step 1: Enable PG3 Remote Connection (Required for Real-Time Webhooks)
1. Log in to [https://my.isy.io](https://my.isy.io).
2. Navigate to **Select Tool | PG3 | Remote connection**.
3. Ensure remote connection is enabled and reads **"Current status: Connected"**.

## Step 2: Authenticate with Netatmo (PG3 Managed OAuth2)
1. Start the node server and click the **Authenticate** button at the top of the PG3x UI.
2. Sign in with your Netatmo account and click **Accept** to grant access (`read_thermostat` and `write_thermostat`).
3. You will be redirected back to PG3x, and the node server will automatically verify webhook delivery, register its Netatmo webhook, and discover your homes, rooms, and valves/thermostats.

*(Note: Client credentials are managed through PG3 OAuth and are not shown in Custom Configuration Parameters. If you previously had another Netatmo app override or are an advanced user creating your own Netatmo Developer App, you may manually add `clientID` and `clientSecret` parameters here, restart, and click **Authenticate**.)*

## Step 3: Optional Custom Parameters
Under **Configuration -> Custom Configuration Parameters**, you can adjust:

- `TEMP_UNIT`: Preferred single-UOM temperature display unit in IoX/Admin Console (`C` for Celsius / `uom=4` by default, or `F` for Fahrenheit / `uom=17`). Saving a change updates the dynamic profile immediately.
- `WATCHDOG_TIMEOUT`: *(Optional)* Seconds without PG3x poll activity before the self-healing watchdog restarts the plugin (`0` = disabled). When omitted, it automatically defaults to `max(3 * shortPoll, 900)` so irregular webhook push timing never causes false restarts.
- `<Home Name>`: Automatically populated after initial discovery for each Netatmo home with Energy devices (`1` = Enabled by default, `0` = Disabled). If you change a home to `0`, restart the node server to remove its nodes.

## Polling, Webhooks & Troubleshooting
- **Controller Drivers & Commands**: `GV29` (`Connection Status`), `GV30` (`Webhook Test`), and `GV28` (`Last Update`). Use **Test Connection** (`TESTCON`) in the Admin Console to verify end-to-end portal webhook delivery, and **Restart Plugin** (`RESTART`) from the Admin Console or an IoX Program to trigger a clean plugin restart.
- **Room & Valve Updates**: Room and Valve nodes each track `GV3` (`Last Update Time`, `uom=151`), which only advances when valid telemetry arrives for that specific node. Driver updates are published only when values change, and incoming webhook events (such as `temperature_variation_event`) update only the affected node(s).
- `shortPoll` (default: 300s / 5 min): Toggles the controller heartbeat (`DON`/`DOF`) and runs a safety-net status sync (`/homestatus`), while Netatmo webhooks deliver instant real-time updates between polls.
- `longPoll` (default: 3600s / 60 min): Refreshes OAuth tokens, verifies/re-registers webhooks if disconnected, refreshes home topology (`/homesdata`), and updates room/valve status.
- **Troubleshooting**: If `GV30` reports `Timeout`/`Failure` or `GV29` shows `Disconnected`, verify PG3 Remote Connection is **"Connected"** on `my.isy.io` and click **Test Connection** (`TESTCON`) or re-run **Authenticate**.
