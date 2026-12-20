"""Unit tests for PG3 Shared OAuth, Webhook registration, HMAC verification, and event handling."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import unittest
from unittest.mock import patch

from tests.mock_udi import MockPolyglot, install_mock_udi_interface
from tests.test_api_oauth import SAMPLE_HOMESDATA, SAMPLE_HOMESTATUS

install_mock_udi_interface()
from NetatmoOauthEnergy import NetatmoCloud  # noqa: E402
from udiNetatmoEnergy import NetatmoController  # noqa: E402


class TestWebhooksAndSharedOAuth(unittest.TestCase):
    def setUp(self):
        self.poly = MockPolyglot()

    def _FakeApi(self, method, url, body=None):
        if url.startswith("/homesdata"):
            return copy.deepcopy(SAMPLE_HOMESDATA)
        if url.startswith("/homestatus"):
            return copy.deepcopy(SAMPLE_HOMESTATUS)
        return {"status": "ok"}

    def test_pg3_shared_oauth_credentials_and_log_redaction(self):
        cloud = NetatmoCloud(self.poly, "read_thermostat write_thermostat")
        # Ignore default PG3 placeholders in customNs 'oauth'
        cloud.customNsHandler("oauth", {"client_id": "client_id", "client_secret": "client_secret"})
        self.assertIsNone(cloud.client_ID)
        self.assertIsNone(cloud.client_SECRET)

        # Valid PG3 Shared OAuth credentials are stored privately without exposing in customParameters or logs
        logger = logging.getLogger("udi_NetatmoEnergy_test")
        prev_level = logger.level
        logger.setLevel(logging.DEBUG)
        records = []

        class ListHandler(logging.Handler):
            def emit(self, record):
                records.append(self.format(record))

        handler = ListHandler()
        logger.addHandler(handler)
        try:
            cloud.customNsHandler(
                "oauth",
                {
                    "client_id": "shared_secret_cid_123",
                    "client_secret": "super_secret_val_456",
                    "redirect_uri": "https://my.isy.io/api/cloudlink/redirect",
                },
            )
            cloud.customParamsHandler({"TEMP_UNIT": "C"})
        finally:
            logger.removeHandler(handler)
            logger.setLevel(prev_level)

        self.assertEqual(cloud.client_ID, "shared_secret_cid_123")
        self.assertEqual(cloud.client_SECRET, "super_secret_val_456")
        self.assertNotIn("clientID", cloud.customParameters)
        self.assertNotIn("clientSecret", cloud.customParameters)
        combined_logs = "\n".join(records)
        self.assertNotIn("shared_secret_cid_123", combined_logs)
        self.assertNotIn("super_secret_val_456", combined_logs)

    def test_webhook_registration_paths_and_drop(self):
        cloud = NetatmoCloud(self.poly, "read_thermostat write_thermostat")
        expected_url = "https://my.isy.io/api/eisy/pg3/webhook/noresponse/00:21:b9:02:74:8c/16"
        self.assertEqual(cloud.get_webhook_url(), expected_url)

        # 1. Already registered via GET /webhooks/v1/
        with patch.object(cloud, "_callApi", return_value={"body": [{"url": expected_url}]}) as mock_api:
            self.assertTrue(cloud.add_webhook())
            mock_api.assert_called_once_with("GET", "/webhooks/v1/")

        # 2. Registers via POST /webhooks/v1/ when absent
        calls = []

        def fake_post_v1(method, url, body=None):
            calls.append((method, url, body))
            if method == "GET":
                return {"body": []}
            return {"status": "ok"}

        with patch.object(cloud, "_callApi", side_effect=fake_post_v1):
            self.assertTrue(cloud.add_webhook())
        self.assertEqual(calls[-1], ("POST", "/webhooks/v1/", {"url": expected_url}))

        # 3. Fallback to PUT /webhooks/v1/ then legacy /addwebhook with app_thermostat
        fallback_calls = []

        def fake_fallbacks(method, url, body=None):
            fallback_calls.append((method, url))
            if url == "/webhooks/v1/" and method in ("GET", "POST", "PUT"):
                return None if method != "GET" else {"body": []}
            if "app_type=app_thermostat" in url:
                return {"status": "ok"}
            return None

        with patch.object(cloud, "_callApi", side_effect=fake_fallbacks):
            self.assertTrue(cloud.add_webhook())
        self.assertTrue(any("app_type=app_thermostat" in u for _, u in fallback_calls))

        # 4. drop_webhook stops after successful DELETE /webhooks/v1/ without calling legacy /dropwebhook
        drop_v1_calls = []
        with patch.object(
            cloud,
            "_callApi",
            side_effect=lambda m, u, body=None: (drop_v1_calls.append((m, u)) or {"status": "ok"}),
        ):
            self.assertTrue(cloud.drop_webhook())
        self.assertEqual(drop_v1_calls, [("DELETE", "/webhooks/v1/")])

        # 5. drop_webhook falls back to legacy /dropwebhook when DELETE /webhooks/v1/ returns None
        drop_calls = []
        with patch.object(
            cloud,
            "_callApi",
            side_effect=lambda m, u, body=None: drop_calls.append((m, u)) and None,
        ):
            self.assertTrue(cloud.drop_webhook())
        self.assertIn(("DELETE", "/webhooks/v1/"), drop_calls)
        self.assertIn(("POST", "/dropwebhook"), drop_calls)
        self.assertIn(("POST", "/dropwebhook?app_type=app_thermostat"), drop_calls)

        # 6. _callApi handles HTTP 406 on /dropwebhook gracefully
        import requests

        err_resp = type("Resp", (), {"status_code": 406})()
        http_406 = requests.exceptions.HTTPError("406 Not Acceptable", response=err_resp)
        resp_406 = type(
            "Resp",
            (),
            {
                "status_code": 406,
                "raise_for_status": lambda self: (_ for _ in ()).throw(http_406),
            },
        )()
        with patch("requests.post", return_value=resp_406):
            self.assertIsNone(cloud._callApi("POST", "/dropwebhook"))

    def test_oauth_handler_re_registers_webhook_after_auth(self):
        cloud = NetatmoCloud(self.poly, "read_thermostat write_thermostat")
        cloud.customParamsHandler({})
        cloud.customNsHandler("oauth", {})
        with (
            patch("time.sleep"),
            patch.object(cloud, "drop_webhook", return_value=True) as mock_drop,
            patch.object(cloud, "add_webhook", return_value=True) as mock_add,
        ):
            cloud.oauthHandler({"access_token": "tok"})
        mock_drop.assert_called_once()
        mock_add.assert_called_once()

    def test_portal_loopback_webhook_test_and_timeout_and_hmac(self):
        with patch("time.sleep"):
            ctrl = NetatmoController(self.poly, "controller", "controller", "Netatmo Energy")
            ctrl.customParamsHandler({"TEMP_UNIT": "C"})
            ctrl.myNetatmo.customNsHandler("oauth", {"client_secret": "hmac_secret_key"})
            ctrl.configDoneHandler()

        # Verify HMAC signature checks
        raw_body = json.dumps({"event": "webhook-test"})
        sig = hmac.new(b"hmac_secret_key", raw_body.encode("utf-8"), hashlib.sha256).hexdigest()
        self.assertTrue(ctrl._verify_webhook_signature(raw_body, {"X-Netatmo-Secret": sig}))
        self.assertFalse(ctrl._verify_webhook_signature(raw_body, {"X-Netatmo-Secret": "0" * 64}))
        self.assertIsNone(ctrl._verify_webhook_signature(raw_body, {}))

        # Invalid signature should be dropped before activate()
        ctrl.webhook_registered = True
        ctrl.webhook({"headers": {"X-Netatmo-Secret": "bad"}, "body": raw_body})
        self.assertEqual(ctrl.webhookSuccess, "Unknown")
        self.assertNotIn("GV30", ctrl.driver_values)

        # Valid webhook_test loopback transitions GV30 -> 2 and GV29 -> 1
        def simulate_signed_loopback(body_obj):
            body_str = json.dumps(body_obj)
            signed = hmac.new(b"hmac_secret_key", body_str.encode("utf-8"), hashlib.sha256).hexdigest()
            ctrl.webhook({"headers": {"X-Netatmo-Secret": signed}, "body": body_str})

        with (
            patch.object(ctrl.myNetatmo, "get_webhooks", return_value={"body": [{"url": ctrl.myNetatmo.get_webhook_url()}]}),
            patch.object(ctrl.myNetatmo, "testWebhook", side_effect=simulate_signed_loopback) as mock_test,
        ):
            ctrl.webhook_test()
        mock_test.assert_called_once()
        self.assertEqual(ctrl.driver_values["GV30"]["value"], 2)
        self.assertEqual(ctrl.driver_values["GV29"]["value"], 1)

        # Timeout path marks GV30 = 3
        ctrl.webhookSuccess = "Unknown"
        ctrl.webhookTimeout()
        self.assertEqual(ctrl.driver_values["GV30"]["value"], 3)

        # Failure path marks GV30 = 4
        with patch.object(ctrl.myNetatmo, "testWebhook", side_effect=RuntimeError("Portal 503")):
            ctrl.webhook_test()
        self.assertEqual(ctrl.driver_values["GV30"]["value"], 4)

    def test_energy_webhook_event_processing_and_driver_updates(self):
        with patch("time.sleep"):
            ctrl = NetatmoController(self.poly, "controller", "controller", "Netatmo Energy")
            ctrl.customParamsHandler({"TEMP_UNIT": "C", "Main House": "1"})
            ctrl.myNetatmo.customNsHandler("nsdata", {})
            ctrl.configDoneHandler()

            with (
                patch.object(ctrl.myNetatmo, "_callApi", side_effect=self._FakeApi),
                patch.object(ctrl.myNetatmo, "testWebhook", side_effect=lambda b: ctrl.webhook({"event": "webhook-test"})),
                patch.object(ctrl.myNetatmo, "add_webhook", return_value=True),
            ):
                ctrl.start()

            # 1. webhook_activation & webhook_deletion do not trigger refreshes
            self.assertEqual(ctrl.myNetatmo.process_webhook_data({"push_type": "webhook_activation"}), set())
            self.assertEqual(ctrl.myNetatmo.process_webhook_data({"push_type": "webhook_deletion"}), set())

            # 2. Inline set_point event updates room setpoint & mode immediately
            ctrl._handle_webhook_message({
                "event_type": "set_point",
                "home_id": "home_energy_1",
                "room_id": "1112223334",
                "therm_setpoint_temperature": 23.5,
                "therm_setpoint_mode": "manual",
                "time_stamp": 1730000999,
            })
            room_node = self.poly.getNode("room1112223334")
            self.assertEqual(room_node.driver_values["CLISPH"]["value"], 23.5)
            self.assertEqual(room_node.driver_values["CLIMD"]["value"], 3)  # manual -> 3
            self.assertEqual(room_node.driver_values["GV3"]["value"], 1730000999)
            self.assertEqual(ctrl.driver_values["GV28"]["uom"], 151)
            self.assertEqual(ctrl.driver_values["GV29"]["value"], 1)

            # 3. therm_mode event fetches authoritative /homestatus
            with patch.object(ctrl.myNetatmo, "_callApi", side_effect=self._FakeApi) as spy_api:
                ctrl._handle_webhook_message({
                    "event_type": "therm_mode",
                    "home_id": "home_energy_1",
                    "therm_mode": "away",
                })
                spy_api.assert_called_once_with("GET", "/homestatus?home_id=home_energy_1")
                self.assertEqual(room_node.driver_values["CLISPH"]["value"], 21.0)
                self.assertEqual(room_node.driver_values["CLIMD"]["value"], 0)
            ctrl.stopHandler()

    def test_webhook_extra_params_updates_only_changed_node(self):
        multi_homesdata = {
            "status": "ok",
            "body": {
                "homes": [
                    {
                        "id": "home_energy_1",
                        "name": "Main House",
                        "modules": [
                            {"id": "70:ee:50:00:01:01", "type": "NAPlug", "name": "Relay"},
                            {"id": "09:00:00:00:02:02", "type": "NRV", "name": "Living Valve", "room_id": "1112223334"},
                            {"id": "09:00:00:00:03:03", "type": "NRV", "name": "Bed Valve", "room_id": "5556667778"},
                        ],
                        "rooms": [
                            {"id": "1112223334", "name": "Living Room", "module_ids": ["09:00:00:00:02:02"]},
                            {"id": "5556667778", "name": "Master Bedroom", "module_ids": ["09:00:00:00:03:03"]},
                        ],
                    }
                ]
            },
        }
        multi_homestatus = {
            "status": "ok",
            "time_server": 1730000100,
            "body": {
                "home": {
                    "id": "home_energy_1",
                    "modules": [
                        {
                            "id": "09:00:00:00:02:02",
                            "type": "NRV",
                            "reachable": True,
                            "battery_state": "high",
                            "battery_level": 3100,
                            "rf_strength": 64,
                        },
                        {
                            "id": "09:00:00:00:03:03",
                            "type": "NRV",
                            "reachable": True,
                            "battery_state": "full",
                            "battery_level": 3050,
                            "rf_strength": 55,
                        },
                    ],
                    "rooms": [
                        {
                            "id": "1112223334",
                            "reachable": True,
                            "therm_measured_temperature": 20.5,
                            "therm_setpoint_temperature": 21.0,
                            "therm_setpoint_mode": "schedule",
                            "heating_power_request": 45,
                            "open_window": False,
                            "anticipating": True,
                        },
                        {
                            "id": "5556667778",
                            "reachable": True,
                            "therm_measured_temperature": 15.0,
                            "therm_setpoint_temperature": 7.0,
                            "therm_setpoint_mode": "away",
                            "heating_power_request": 0,
                            "open_window": False,
                            "anticipating": False,
                        },
                    ],
                }
            },
        }

        def fake_multi_api(method, url, body=None):
            if url.startswith("/homesdata"):
                return copy.deepcopy(multi_homesdata)
            if url.startswith("/homestatus"):
                return copy.deepcopy(multi_homestatus)
            return {"status": "ok"}

        with patch("time.sleep"):
            ctrl = NetatmoController(self.poly, "controller", "controller", "Netatmo Energy")
            ctrl.customParamsHandler({"TEMP_UNIT": "C", "Main House": "1"})
            ctrl.myNetatmo.customNsHandler("nsdata", {})
            ctrl.configDoneHandler()

            with (
                patch.object(ctrl.myNetatmo, "_callApi", side_effect=fake_multi_api),
                patch.object(ctrl.myNetatmo, "testWebhook", side_effect=lambda b: ctrl.webhook({"event": "webhook-test"})),
                patch.object(ctrl.myNetatmo, "add_webhook", return_value=True),
            ):
                ctrl.start()

            living_room = self.poly.getNode("room1112223334")
            master_room = self.poly.getNode("room5556667778")
            living_valve = self.poly.getNode("090000000202")
            master_valve = self.poly.getNode("090000000303")

            for n in (living_room, master_room, living_valve, master_valve):
                n.driver_publish_log.clear()

            # 1. Exact live Netatmo temperature_variation_event payload with extra_params
            with (
                patch.object(ctrl.myNetatmo, "_callApi", side_effect=fake_multi_api) as spy_api,
                patch.object(living_room, "updateISYdrivers", wraps=living_room.updateISYdrivers) as spy_living,
                patch.object(master_room, "updateISYdrivers", wraps=master_room.updateISYdrivers) as spy_master,
                patch.object(living_valve, "updateISYdrivers", wraps=living_valve.updateISYdrivers) as spy_lv,
                patch.object(master_valve, "updateISYdrivers", wraps=master_valve.updateISYdrivers) as spy_mv,
            ):
                ctrl._handle_webhook_message({
                    "extra_params": {
                        "device_type": "NAPlug",
                        "event_type": "temperature_variation_event",
                        "room_id": "5556667778",
                        "setpoint": 7,
                        "temperature": 14.8,
                        "ts": 1730000555,
                    },
                    "push_type": "device_event",
                    "user_id": "user1",
                    "device_id": "70:ee:50:00:01:01",
                    "home_id": "home_energy_1",
                    "home_name": "Main House",
                })
                spy_api.assert_not_called()
                spy_master.assert_called_once()
                spy_living.assert_not_called()
                spy_lv.assert_not_called()
                spy_mv.assert_not_called()

            self.assertEqual(master_room.driver_values["CLITEMP"]["value"], 14.8)
            self.assertEqual(master_room.driver_values["CLISPH"]["value"], 7.0)
            self.assertEqual(master_room.driver_values["GV3"]["value"], 1730000555)
            self.assertEqual(
                master_room.driver_publish_log,
                [("CLITEMP", 14.8, 4), ("GV3", 1730000555, 151)],
            )
            self.assertEqual(living_room.driver_publish_log, [])
            self.assertEqual(living_valve.driver_publish_log, [])
            self.assertEqual(master_valve.driver_publish_log, [])
            self.assertEqual(living_room.driver_values["GV3"]["value"], 1730000100)
            self.assertEqual(master_valve.driver_values["GV3"]["value"], 1730000100)

            # 2. Fallback /homestatus webhook when only 1 room changed updates ONLY that room
            master_room.driver_publish_log.clear()
            multi_homestatus["time_server"] = 1730000777
            multi_homestatus["body"]["home"]["rooms"][0]["therm_measured_temperature"] = 20.8
            multi_homestatus["body"]["home"]["rooms"][1]["therm_measured_temperature"] = 14.8
            with (
                patch.object(ctrl.myNetatmo, "_callApi", side_effect=fake_multi_api) as spy_api,
                patch.object(living_room, "updateISYdrivers", wraps=living_room.updateISYdrivers) as spy_living,
                patch.object(master_room, "updateISYdrivers", wraps=master_room.updateISYdrivers) as spy_master,
                patch.object(living_valve, "updateISYdrivers", wraps=living_valve.updateISYdrivers) as spy_lv,
                patch.object(master_valve, "updateISYdrivers", wraps=master_valve.updateISYdrivers) as spy_mv,
            ):
                ctrl._handle_webhook_message({
                    "extra_params": {
                        "device_type": "NAPlug",
                        "event_type": "connection_event",
                        "ts": 1730000777,
                    },
                    "push_type": "device_event",
                    "device_id": "70:ee:50:00:01:01",
                    "home_id": "home_energy_1",
                })
                spy_api.assert_called_once_with("GET", "/homestatus?home_id=home_energy_1")
                spy_living.assert_called_once()
                spy_master.assert_not_called()
                spy_lv.assert_not_called()
                spy_mv.assert_not_called()

            self.assertEqual(living_room.driver_values["CLITEMP"]["value"], 20.8)
            self.assertEqual(living_room.driver_values["GV3"]["value"], 1730000777)
            self.assertEqual(master_room.driver_values["GV3"]["value"], 1730000555)
            self.assertEqual(master_room.driver_publish_log, [])

            # 3. Fallback /homestatus webhook with NO changed values updates zero nodes
            living_room.driver_publish_log.clear()
            multi_homestatus["time_server"] = 1730000888
            with (
                patch.object(ctrl.myNetatmo, "_callApi", side_effect=fake_multi_api),
                patch.object(living_room, "updateISYdrivers", wraps=living_room.updateISYdrivers) as spy_living,
                patch.object(master_room, "updateISYdrivers", wraps=master_room.updateISYdrivers) as spy_master,
                patch.object(living_valve, "updateISYdrivers", wraps=living_valve.updateISYdrivers) as spy_lv,
                patch.object(master_valve, "updateISYdrivers", wraps=master_valve.updateISYdrivers) as spy_mv,
            ):
                ctrl._handle_webhook_message({
                    "extra_params": {
                        "device_type": "NAPlug",
                        "event_type": "connection_event",
                        "ts": 1730000888,
                    },
                    "push_type": "device_event",
                    "device_id": "70:ee:50:00:01:01",
                    "home_id": "home_energy_1",
                })
                spy_living.assert_not_called()
                spy_master.assert_not_called()
                spy_lv.assert_not_called()
                spy_mv.assert_not_called()
            self.assertEqual(living_room.driver_values["GV3"]["value"], 1730000777)
            ctrl.stopHandler()

    def test_add_webhook_replaces_mismatched_url_and_handles_409(self):
        cloud = NetatmoCloud(self.poly, "read_thermostat write_thermostat")
        expected_url = "https://my.isy.io/api/eisy/pg3/webhook/noresponse/00:21:b9:02:74:8c/16"
        old_url = "https://my.isy.io/api/eisy/pg3/webhook/noresponse/00:0d:b9:59:39:80/8"

        # 1. Mismatched URL in GET /webhooks/v1/ triggers PUT /webhooks/v1/ replacement
        put_calls = []

        def fake_put_replace(method, url, body=None):
            put_calls.append((method, url, body))
            if method == "GET":
                return {"body": [{"url": old_url}]}
            if method == "PUT":
                return {"status": "ok"}
            return None

        with patch.object(cloud, "_callApi", side_effect=fake_put_replace):
            self.assertTrue(cloud.add_webhook())
        self.assertEqual(put_calls[-1], ("PUT", "/webhooks/v1/", {"url": expected_url}))

        # 2. If PUT fails to replace mismatched URL, drops old webhook then POSTs new URL
        drop_post_calls = []

        def fake_drop_then_post(method, url, body=None):
            drop_post_calls.append((method, url, body))
            if method == "GET":
                return {"body": [{"url": old_url}]}
            if method == "PUT":
                return None
            if method == "DELETE":
                return {"status": "ok"}
            if method == "POST" and url == "/webhooks/v1/":
                return {"status": "ok"}
            return None

        with patch("time.sleep"), patch.object(cloud, "_callApi", side_effect=fake_drop_then_post):
            self.assertTrue(cloud.add_webhook())
        self.assertIn(("DELETE", "/webhooks/v1/", None), drop_post_calls)
        self.assertEqual(drop_post_calls[-1], ("POST", "/webhooks/v1/", {"url": expected_url}))

        # 3. POST /webhooks/v1/ returning HTTP 409 is NOT treated as success; replaces via PUT
        conflict_calls = []

        def fake_409_then_put(method, url, body=None):
            conflict_calls.append((method, url, body))
            if method == "GET":
                return None
            if method == "POST":
                return {"status": "ok", "code": 409, "message": "already_registered"}
            if method == "PUT":
                return {"status": "ok"}
            return None

        with patch("time.sleep"), patch.object(cloud, "_callApi", side_effect=fake_409_then_put):
            self.assertTrue(cloud.add_webhook())
        self.assertEqual(conflict_calls[-1], ("PUT", "/webhooks/v1/", {"url": expected_url}))

        # 4. webhook_test() triggers add_webhook(force=True) when existing webhook URL mismatches
        with patch("time.sleep"):
            ctrl = NetatmoController(self.poly, "controller", "controller", "Netatmo Energy")
            ctrl.customParamsHandler({"TEMP_UNIT": "C"})
            ctrl.myNetatmo.customNsHandler("nsdata", {})
            ctrl.configDoneHandler()
            with (
                patch.object(ctrl.myNetatmo, "get_webhooks", return_value={"body": [{"url": old_url}]}),
                patch.object(ctrl.myNetatmo, "add_webhook", return_value=True) as mock_add,
                patch.object(ctrl.myNetatmo, "testWebhook", side_effect=lambda b: ctrl.webhook({"event": "webhook-test"})),
            ):
                ctrl.webhook_test()
            mock_add.assert_called_once_with(force=True)
            ctrl.stopHandler()


if __name__ == "__main__":
    unittest.main()
