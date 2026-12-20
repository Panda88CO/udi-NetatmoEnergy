"""Unit tests for NetatmoController, udiNetatmoEnergyRoom, and udiNetatmoEnergyValve."""

from __future__ import annotations

import ast
import copy
from pathlib import Path
import unittest
from unittest.mock import patch

from tests.mock_udi import MockPolyglot, install_mock_udi_interface
from tests.test_api_oauth import SAMPLE_HOMESDATA, SAMPLE_HOMESTATUS

install_mock_udi_interface()
from udiNetatmoEnergy import NetatmoController  # noqa: E402
from udiNetatmoEnergyRoom import udiNetatmoEnergyRoom  # noqa: E402
from udiNetatmoEnergyValve import udiNetatmoEnergyValve  # noqa: E402


class TestNodesAndLifecycle(unittest.TestCase):
    def setUp(self):
        self.stale_db_nodes = [
            {"address": "controller", "primaryNode": "controller", "name": "Netatmo Energy"},
            {"address": "room9999999999", "primaryNode": "room9999999999", "name": "Old Room"},
            {"address": "090000009999", "primaryNode": "room1112223334", "name": "Orphan Valve"},
        ]
        self.poly = MockPolyglot(db_nodes=self.stale_db_nodes)

    def _FakeApi(self, method, url, body=None):
        if url.startswith("/homesdata"):
            return copy.deepcopy(SAMPLE_HOMESDATA)
        if url.startswith("/homestatus"):
            return copy.deepcopy(SAMPLE_HOMESTATUS)
        return {"status": "ok"}

    def test_dynamic_profile_and_nodes_loaded_only_after_configdone(self):
        with patch("time.sleep"):
            ctrl = NetatmoController(self.poly, "controller", "controller", "Netatmo Energy")

            # Neither dynamic profile nor any node (including controller) may be added before CONFIGDONE
            self.assertEqual(len(self.poly.json_profiles), 0)
            self.assertEqual(self.poly.nodes(), [])
            self.assertEqual(self.poly.lifecycle_events, [])
            self.assertEqual(ctrl.id, "CONTROLLER")
            self.assertEqual(ctrl.drivers[0]["name"], "NodeServer State")
            self.assertFalse(ctrl._ensure_controller_node())
            ctrl.addNodes()
            self.assertEqual(self.poly.lifecycle_events, [])

            # Trigger CONFIGDONE and verify dynamic JSON profile is published FIRST, then controller node is added
            ctrl.configDoneHandler()

        self.assertTrue(ctrl.configDone)
        self.assertEqual(len(self.poly.json_profiles), 1)
        published_payload, options = self.poly.json_profiles[0]
        self.assertEqual(options, {"waitResponse": True})
        self.assertEqual(
            [nd["id"] for nd in published_payload["nodedefs"]],
            ["CONTROLLER", "ROOM", "VALVE"],
        )
        self.assertIsNotNone(self.poly.getNode("controller"))
        self.assertEqual(
            self.poly.lifecycle_events,
            [
                ("setCustomParamsDoc", None),
                ("updateJsonProfile", ["CONTROLLER", "ROOM", "VALVE"]),
                ("addNode", "controller"),
            ],
        )

        # Changing TEMP_UNIT via customParamsHandler after CONFIGDONE updates the dynamic profile
        ctrl.customParamsHandler({"TEMP_UNIT": "F"})
        self.assertEqual(len(self.poly.json_profiles), 2)
        self.assertEqual(ctrl.temp_unit, 1)

    def test_full_startup_node_discovery_driver_updates_and_db_cleanup(self):
        with patch("time.sleep"):
            ctrl = NetatmoController(self.poly, "controller", "controller", "Netatmo Energy")
            ctrl.customParamsHandler({
                "TEMP_UNIT": "C",
                "Main House": "1",  # string '1' as saved by PG3x UI
            })
            ctrl.myNetatmo.customNsHandler("nsdata", {})
            self.assertEqual(self.poly.lifecycle_events, [])
            ctrl.configDoneHandler()

            with (
                patch.object(ctrl.myNetatmo, "_callApi", side_effect=self._FakeApi),
                patch.object(ctrl.myNetatmo, "testWebhook", side_effect=lambda b: ctrl.webhook({"event": "webhook-test"})),
                patch.object(ctrl.myNetatmo, "add_webhook", return_value=True),
            ):
                ctrl.start()

                room_node = self.poly.getNode("room1112223334")
                self.assertIsNotNone(room_node)
                self.assertIsInstance(room_node, udiNetatmoEnergyRoom)
                self.assertEqual(room_node.id, "ROOM")
                self.assertTrue(room_node.node_ready)

                valve_node = self.poly.getNode("090000000202")
                self.assertIsNotNone(valve_node)
                self.assertIsInstance(valve_node, udiNetatmoEnergyValve)
                self.assertEqual(valve_node.id, "VALVE")
                self.assertTrue(valve_node.node_ready)

        # Verify strict lifecycle order: config doc & profile first, then controller, webhookStart, room, valve, then stale cleanup
        self.assertEqual(
            self.poly.lifecycle_events,
            [
                ("setCustomParamsDoc", None),
                ("updateJsonProfile", ["CONTROLLER", "ROOM", "VALVE"]),
                ("addNode", "controller"),
                ("webhookStart", {"name": "NetatmoEnergy"}),
                ("addNode", "room1112223334"),
                ("addNode", "090000000202"),
                ("delNode", "room9999999999"),
                ("delNode", "090000009999"),
            ],
        )
        self.assertEqual(ctrl.driver_values["GV30"]["value"], 2)
        self.assertEqual(ctrl.driver_values["GV29"]["value"], 1)

        # Verify stale room and orphaned valve were both deleted
        self.assertIn("room9999999999", self.poly.deleted_nodes)
        self.assertIn("090000009999", self.poly.deleted_nodes)
        self.assertNotIn("controller", self.poly.deleted_nodes)

        # Verify Room drivers (Celsius + uom=151 timestamp)
        self.assertEqual(room_node.driver_values["ST"]["value"], 1)
        self.assertEqual(room_node.driver_values["CLITEMP"]["value"], 20.5)
        self.assertEqual(room_node.driver_values["CLITEMP"]["uom"], 4)
        self.assertEqual(room_node.driver_values["CLISPH"]["value"], 21.0)
        self.assertEqual(room_node.driver_values["CLIMD"]["value"], 0)
        self.assertEqual(room_node.driver_values["GV0"]["value"], 45)
        self.assertEqual(room_node.driver_values["GV1"]["value"], 0)
        self.assertEqual(room_node.driver_values["GV2"]["value"], 1)
        self.assertEqual(room_node.driver_values["GV3"]["value"], 1730000123)
        self.assertEqual(room_node.driver_values["GV3"]["uom"], 151)

        # Verify Valve drivers (including Last Update Time GV3)
        self.assertEqual(valve_node.driver_values["ST"]["value"], 1)
        self.assertEqual(valve_node.driver_values["GV0"]["value"], 2)  # 'high' -> 2
        self.assertEqual(valve_node.driver_values["GV1"]["value"], -64)
        self.assertEqual(valve_node.driver_values["GV1"]["uom"], 131)
        self.assertEqual(valve_node.driver_values["GV2"]["value"], 3.1)
        self.assertEqual(valve_node.driver_values["GV2"]["uom"], 72)
        self.assertEqual(valve_node.driver_values["GV3"]["value"], 1730000123)
        self.assertEqual(valve_node.driver_values["GV3"]["uom"], 151)

        ctrl.stopHandler()
        self.assertEqual(ctrl.driver_values["GV29"]["value"], 0)

    def test_room_commands_setpoint_and_opmode_and_stop_offline(self):
        with patch("time.sleep"):
            ctrl = NetatmoController(self.poly, "controller", "controller", "Netatmo Energy")
            ctrl.customParamsHandler({"TEMP_UNIT": "F"})
            ctrl.myNetatmo.customNsHandler("nsdata", {})
            ctrl.configDoneHandler()

            with (
                patch.object(ctrl.myNetatmo, "_callApi", side_effect=self._FakeApi),
                patch.object(ctrl.myNetatmo, "testWebhook", side_effect=lambda b: ctrl.webhook({"event": "webhook-test"})),
                patch.object(ctrl.myNetatmo, "add_webhook", return_value=True),
            ):
                ctrl.start()
                room_node = self.poly.getNode("room1112223334")
                room_node.start()
                valve_node = self.poly.getNode("090000000202")
                valve_node.start()

                with patch.object(ctrl.myNetatmo, "execute_set_setpoint", return_value={"status": "ok"}) as mock_sp:
                    room_node.set_setpoint({
                        "address": "room1112223334",
                        "cmd": "SETPOINT",
                        "query": {"STEMP.uom17": "68.9", "SPMODE.uom25": "0", "ACTIVET.uom44": "0"},
                    })
                    mock_sp.assert_called_once_with("home_energy_1", "1112223334", 20.5, "manual", 0)

                    # Manual mode with missing STEMP should not call API
                    mock_sp.reset_mock()
                    room_node.set_setpoint({"address": "room1112223334", "cmd": "SETPOINT", "query": {}})
                    mock_sp.assert_not_called()

                with patch.object(ctrl.myNetatmo, "execute_set_mode", return_value={"status": "ok"}) as mock_mode:
                    room_node.set_opmode({
                        "address": "room1112223334",
                        "cmd": "OPMODE",
                        "query": {"OPMODE.uom25": "2", "ACTIVET.uom44": "0"},
                    })
                    mock_mode.assert_called_once_with("home_energy_1", "hg", 0)

                    # Missing OPMODE should not call API
                    mock_mode.reset_mock()
                    room_node.set_opmode({"address": "room1112223334", "cmd": "OPMODE", "query": {}})
                    mock_mode.assert_not_called()

        # Verify stopHandler marks all nodes offline
        ctrl.stopHandler()
        self.assertTrue(self.poly.stopped)
        self.assertEqual(ctrl.driver_values["ST"]["value"], 0)
        self.assertEqual(room_node.driver_values["ST"]["value"], 0)
        self.assertEqual(valve_node.driver_values["ST"]["value"], 0)

    def test_system_poll_guard_and_offline_drivers(self):
        with patch("time.sleep"):
            ctrl = NetatmoController(self.poly, "controller", "controller", "Netatmo Energy")
            # Poll before nodeDefineDone should be a no-op
            with patch.object(ctrl.myNetatmo, "get_home_status") as mock_status:
                ctrl.systemPoll("shortPoll")
                mock_status.assert_not_called()

            ctrl.customParamsHandler({"TEMP_UNIT": "C"})
            ctrl.myNetatmo.customNsHandler("nsdata", {})
            ctrl.configDoneHandler()

            with (
                patch.object(ctrl.myNetatmo, "_callApi", side_effect=self._FakeApi),
                patch.object(ctrl.myNetatmo, "testWebhook", side_effect=lambda b: ctrl.webhook({"event": "webhook-test"})),
                patch.object(ctrl.myNetatmo, "add_webhook", return_value=True),
            ):
                ctrl.start()
                room_node = self.poly.getNode("room1112223334")
                valve_node = self.poly.getNode("090000000202")

                # Test shortPoll and longPoll only poll enabled energy homes
                with patch.object(ctrl.myNetatmo, "get_home_status", wraps=ctrl.myNetatmo.get_home_status) as spy_status:
                    ctrl.systemPoll("shortPoll")
                    spy_status.assert_called_once_with("home_energy_1")
                    self.assertEqual(ctrl.reported_cmds[-1], ("DON", 2))
            ctrl.stopHandler()

            # Mark room and valve unreachable and verify ST=0 without overwriting last valid measurements or timestamps with uom=25
            ctrl.myNetatmo.energy_data["home_energy_1"]["rooms"]["1112223334"]["reachable"] = False
            ctrl.myNetatmo.energy_data["home_energy_1"]["modules"]["09:00:00:00:02:02"]["reachable"] = False
            room_node.updateISYdrivers()
            valve_node.updateISYdrivers()

            self.assertEqual(room_node.driver_values["ST"]["value"], 0)
            self.assertEqual(room_node.driver_values["CLITEMP"]["value"], 20.5)
            self.assertEqual(room_node.driver_values["CLITEMP"]["uom"], 4)
            self.assertEqual(room_node.driver_values["CLISPH"]["value"], 21.0)
            self.assertEqual(room_node.driver_values["CLISPH"]["uom"], 4)
            self.assertEqual(room_node.driver_values["GV3"]["value"], 1730000123)
            self.assertEqual(room_node.driver_values["GV3"]["uom"], 151)
            self.assertEqual(valve_node.driver_values["ST"]["value"], 0)
            self.assertEqual(valve_node.driver_values["GV0"]["value"], 2)
            self.assertEqual(valve_node.driver_values["GV1"]["value"], -64)
            self.assertEqual(valve_node.driver_values["GV1"]["uom"], 131)
            self.assertEqual(valve_node.driver_values["GV2"]["value"], 3.1)
            self.assertEqual(valve_node.driver_values["GV2"]["uom"], 72)
            self.assertEqual(valve_node.driver_values["GV3"]["value"], 1730000123)
            self.assertEqual(valve_node.driver_values["GV3"]["uom"], 151)

            # Empty/invalid room or valve payload must NOT bump GV3 or GV28 timestamps
            prev_gv28 = ctrl.driver_values["GV28"]["value"]
            with patch.object(ctrl.myNetatmo, "get_home_status", return_value=None):
                ctrl.update()
            self.assertEqual(ctrl.driver_values["GV28"]["value"], prev_gv28)
            ctrl.myNetatmo.energy_data["home_energy_1"]["meas_time"] = 1730099999
            ctrl.myNetatmo.energy_data["home_energy_1"]["rooms"]["1112223334"] = {"id": "1112223334", "reachable": True}
            ctrl.myNetatmo.energy_data["home_energy_1"]["modules"]["09:00:00:00:02:02"] = {"id": "09:00:00:00:02:02", "reachable": True}
            room_node.updateISYdrivers()
            valve_node.updateISYdrivers()
            self.assertEqual(room_node.driver_values["GV3"]["value"], 1730000123)
            self.assertEqual(valve_node.driver_values["GV3"]["value"], 1730000123)

    def test_start_callback_during_addnode_does_not_raise_missing_node_attr(self):
        """Regression test for PG3x race where START fires during addNode before wait_for_node_done returns."""
        orig_add_node = self.poly.addNode

        def add_node_and_fire_start(node, conn_status=None, rename=False):
            res = orig_add_node(node, conn_status=conn_status, rename=rename)
            if node.address != "controller":
                for event, callback, addr in list(self.poly.subscriptions):
                    if event == self.poly.START and addr == node.address:
                        callback()
            return res

        with patch("time.sleep"), patch.object(self.poly, "addNode", side_effect=add_node_and_fire_start):
            ctrl = NetatmoController(self.poly, "controller", "controller", "Netatmo Energy")
            ctrl.customParamsHandler({"TEMP_UNIT": "C"})
            ctrl.myNetatmo.customNsHandler("nsdata", {})
            ctrl.configDoneHandler()

            with (
                patch.object(ctrl.myNetatmo, "_callApi", side_effect=self._FakeApi),
                patch.object(ctrl.myNetatmo, "testWebhook", side_effect=lambda b: ctrl.webhook({"event": "webhook-test"})),
                patch.object(ctrl.myNetatmo, "add_webhook", return_value=True),
            ):
                ctrl.start()

        valve_node = self.poly.getNode("090000000202")
        self.assertIsNotNone(valve_node)
        self.assertEqual(valve_node.driver_values["ST"]["value"], 1)
        self.assertEqual(valve_node.driver_values["GV0"]["value"], 2)
        self.assertEqual(valve_node.driver_values["GV1"]["value"], -64)
        self.assertEqual(valve_node.driver_values["GV2"]["value"], 3.1)
        ctrl.stopHandler()

    def test_drivers_only_publish_when_values_change(self):
        with patch("time.sleep"):
            ctrl = NetatmoController(self.poly, "controller", "controller", "Netatmo Energy")
            ctrl.customParamsHandler({"TEMP_UNIT": "C"})
            ctrl.myNetatmo.customNsHandler("nsdata", {})
            ctrl.configDoneHandler()

            with (
                patch.object(ctrl.myNetatmo, "_callApi", side_effect=self._FakeApi),
                patch.object(ctrl.myNetatmo, "testWebhook", side_effect=lambda b: ctrl.webhook({"event": "webhook-test"})),
                patch.object(ctrl.myNetatmo, "add_webhook", return_value=True),
            ):
                ctrl.start()

            room_node = self.poly.getNode("room1112223334")
            valve_node = self.poly.getNode("090000000202")

            # Repeat updates with identical data must publish zero changes
            ctrl.driver_publish_log.clear()
            room_node.driver_publish_log.clear()
            valve_node.driver_publish_log.clear()

            ctrl.updateISYdrivers()
            room_node.updateISYdrivers()
            valve_node.updateISYdrivers()
            self.assertEqual(ctrl.driver_publish_log, [])
            self.assertEqual(room_node.driver_publish_log, [])
            self.assertEqual(valve_node.driver_publish_log, [])

            # Change only one field per node + timestamp and verify only changed drivers publish
            ctrl.myNetatmo.energy_data["home_energy_1"]["meas_time"] = 1730000500
            ctrl.myNetatmo.energy_data["home_energy_1"]["rooms"]["1112223334"]["meas_time"] = 1730000500
            ctrl.myNetatmo.energy_data["home_energy_1"]["rooms"]["1112223334"]["therm_measured_temperature"] = 21.5
            ctrl.myNetatmo.energy_data["home_energy_1"]["modules"]["09:00:00:00:02:02"]["meas_time"] = 1730000500
            ctrl.myNetatmo.energy_data["home_energy_1"]["modules"]["09:00:00:00:02:02"]["rf_strength"] = 70
            room_node.updateISYdrivers()
            valve_node.updateISYdrivers()

            self.assertEqual(
                room_node.driver_publish_log,
                [("CLITEMP", 21.5, 4), ("GV3", 1730000500, 151)],
            )
            self.assertEqual(
                valve_node.driver_publish_log,
                [("GV1", -70, 131), ("GV3", 1730000500, 151)],
            )
            ctrl.stopHandler()

        # Static AST verification: ensure no setDriver call passes force=True (4th positional arg or keyword)
        root = Path(__file__).resolve().parent.parent
        for py_name in ("netatmo_core.py", "udiNetatmoEnergy.py", "udiNetatmoEnergyRoom.py", "udiNetatmoEnergyValve.py", "udiNetatmoLib.py"):
            tree = ast.parse((root / py_name).read_text(encoding="utf-8"), filename=py_name)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setDriver":
                    if len(node.args) >= 4:
                        self.assertFalse(
                            isinstance(node.args[3], ast.Constant) and node.args[3].value is True,
                            f"{py_name}:{node.lineno} passes force=True positionally to setDriver",
                        )
                    for kw in node.keywords:
                        if kw.arg == "force":
                            self.assertFalse(
                                isinstance(kw.value, ast.Constant) and kw.value.value is True,
                                f"{py_name}:{node.lineno} passes force=True keyword to setDriver",
                            )

    def test_empty_home_discovery_at_boot_recovers_on_next_poll(self):
        with patch("time.sleep"):
            ctrl = NetatmoController(self.poly, "controller", "controller", "Netatmo Energy")
            ctrl.customParamsHandler({"TEMP_UNIT": "C"})
            ctrl.myNetatmo.customNsHandler("nsdata", {})
            ctrl.configDoneHandler()

            # Simulate DNS/network unavailable at boot
            with (
                patch.object(ctrl.myNetatmo, "_callApi", return_value=None),
                patch.object(ctrl.myNetatmo, "testWebhook", side_effect=RuntimeError("DNS down")),
                patch.object(ctrl.myNetatmo, "add_webhook", return_value=False),
            ):
                ctrl.start()

            self.assertTrue(ctrl.nodeDefineDone)
            self.assertEqual(ctrl.home_ids, {})
            self.assertEqual(ctrl.home_list, [])
            self.assertEqual(self.poly.deleted_nodes, [])
            self.assertIsNone(self.poly.getNode("room1112223334"))

            # Network recovers before next shortPoll
            with (
                patch.object(ctrl.myNetatmo, "_callApi", side_effect=self._FakeApi),
                patch.object(ctrl.myNetatmo, "testWebhook", side_effect=lambda b: ctrl.webhook({"event": "webhook-test"})),
                patch.object(ctrl.myNetatmo, "add_webhook", return_value=True),
            ):
                ctrl.systemPoll("shortPoll")

            self.assertIn("home_energy_1", ctrl.home_ids)
            self.assertEqual(len(ctrl.home_list), 1)
            room_node = self.poly.getNode("room1112223334")
            valve_node = self.poly.getNode("090000000202")
            self.assertIsNotNone(room_node)
            self.assertIsNotNone(valve_node)
            self.assertEqual(room_node.driver_values["CLITEMP"]["value"], 20.5)
            self.assertEqual(ctrl.driver_values["ST"]["value"], 1)
            self.assertIn("GV28", ctrl.driver_values)
            ctrl.stopHandler()


if __name__ == "__main__":
    unittest.main()
