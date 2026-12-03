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

- `TEMP_UNIT`: Preferred temperature display unit in IoX/Admin Console (`C` for Celsius by default, or `F` for Fahrenheit).
- `<Home Name>`: Automatically populated after initial discovery for each Netatmo home with Energy devices (`1` = Enabled by default, `0` = Disabled). If you change a home to `0`, restart the node server to remove its nodes.

## Polling & Webhook Drivers
- **Controller Drivers**: `GV29` (`Connection Status`), `GV30` (`Webhook Test`), and `GV28` (`Last Update`). Use **Test Connection** in the Admin Console to verify end-to-end portal webhook delivery.
- `shortPoll` (default: 300s / 5 min): Toggles the controller heartbeat (`DON`/`DOF`) and runs a safety-net status sync (`/homestatus`), while Netatmo webhooks deliver instant real-time updates between polls.
- `longPoll` (default: 3600s / 60 min): Refreshes OAuth tokens, verifies/re-registers webhooks if disconnected, refreshes home topology (`/homesdata`), and updates room/valve status.
