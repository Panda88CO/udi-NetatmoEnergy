#!/usr/bin/env python3

### Your external service class
"""Netatmo Energy OAuth2 and REST/Webhook cloud client.

Copyright (C) 2023 Universal Devices

MIT License
"""
import time
import urllib.parse

from netatmo_core import NetatmoOAuthBase

try:
    from udi_interface import LOGGER

    logging = LOGGER
except ImportError:
    import logging

    logging.basicConfig(level=logging.DEBUG)


# Implements the API calls to Netatmo Energy (inherits shared OAuth & Webhook base)
class NetatmoCloud(NetatmoOAuthBase):
    def __init__(self, polyglot, scope):
        super().__init__(polyglot, scope, webhook_app_type="app_thermostat")
        self.scopeList = [
            "read_station",
            "read_magellan",
            "write_magellan",
            "read_bubendorff",
            "write_bubendorff",
            "read_smarther",
            "write_smarther",
            "read_thermostat",
            "write_thermostat",
            "read+_camera",
            "write_camera",
            "access_camera",
            "read_boorbell",
            "access_doorbell",
            "read_mx",
            "write_mx",
            "read_presence",
            "write_presence",
            "access_presence",
            "read_homecoach",
            "read_carbonmonoxidedetector",
            "read_smokedetector",
            "read_mhs1",
            "write_mhs1",
        ]

        self._dev_list = ["NAPlug", "NRV", "NATherm1", "OTH", "OTM", "BNS"]

        self.energy_data = {}
        self.energy_in_homes = {}
        self.last_webhook_targets = {"homes": set(), "rooms": set(), "modules": set()}
        self._last_status_changes = {"rooms": set(), "modules": set()}
        self.GW_modules = ["NAPlug", "OTH"]
        self.valves = ["NRV"]
        self.thermostat = ["NATherm1", "OTM", "BNS"]

    def main_module_enabled(self, node_name):
        logging.debug("main_module_enabled called {}".format(node_name))
        if node_name in self.customParameters:
            return int(self.customParameters[node_name]) == 1
        else:
            self.customParameters[node_name] = 1  # add and enable by default
            self.poly.Notices[
                "home_id"
            ] = "Check config to select which home/modules should be used (1 - used, 0 - not used) - then restart"
            return True

    ### Main node server code

    # POST "https://api.netatmo.com/api/setroomthermpoint?home_id=1&room_id=2&mode=manual&temp=21&endtime=123"
    def execute_set_setpoint(self, home_id, room_id, Ctemp, mode, t_stop=0):
        logging.debug("execute_setpoint {} {} {}".format(Ctemp, mode, t_stop))
        home_id_str = urllib.parse.quote_plus(home_id)
        room_id_str = urllib.parse.quote_plus(room_id)
        if mode == "manual":
            api_str = (
                "/setroomthermpoint?home_id="
                + home_id_str
                + "&room_id="
                + room_id_str
                + "&mode=manual"
                + "&temp="
                + str(Ctemp)
            )
            if t_stop != 0:  # do not add stop time
                api_str = api_str + "&endtime=" + str(int(t_stop))
        elif mode == "max":
            api_str = (
                "/setroomthermpoint?home_id="
                + home_id_str
                + "&room_id="
                + room_id_str
                + "&mode=max"
            )
            if t_stop == 0:  # do not add stop time
                logging.warning("Warning no stop time specified - setting to 3 hours ")
                t_stop = int(time.time() + 3 * 60 * 60)
            api_str = api_str + "&endtime=" + str(int(t_stop))
        else:
            api_str = (
                "/setroomthermpoint?home_id="
                + home_id_str
                + "&room_id="
                + room_id_str
                + "&mode=home"
            )
            if t_stop != 0:  # do not add stop time
                api_str = api_str + "&endtime=" + str(int(t_stop))
        temp = self._callApi("POST", api_str)
        return temp

    # POST "https://api.netatmo.com/api/setthermmode?home_id=12345&mode=away&endtime=12345"
    def execute_set_mode(self, home_id, mode, t_stop=0):
        logging.debug("execute_set_mode {} {}".format(mode, t_stop))
        home_id_str = urllib.parse.quote_plus(home_id)
        api_str = "/setthermmode?home_id=" + home_id_str + "&mode=" + mode
        if t_stop != 0 and (mode == "away" or mode == "hg"):
            api_str = api_str + "&endtime=" + str(int(t_stop))
        temp = self._callApi("POST", api_str)
        logging.debug("execute_set_mode return: {} - {}".format(api_str, temp))
        return temp

    _ROOM_TRACKED_KEYS = (
        "reachable",
        "therm_measured_temperature",
        "therm_setpoint_temperature",
        "therm_setpoint_mode",
        "heating_power_request",
        "open_window",
        "anticipating",
    )
    _MODULE_TRACKED_KEYS = (
        "reachable",
        "battery_state",
        "battery_level",
        "rf_strength",
    )

    def get_home_status(self, home_id, only_changed_timestamps: bool = False):
        status = {}
        logging.debug("get_home_status {}".format(home_id))
        try:
            if home_id:
                home_id_str = urllib.parse.quote_plus(home_id)
                api_str = "/homestatus?home_id=" + str(home_id_str)

                tmp = self._callApi("GET", api_str)
                logging.debug("get_home_status - tmp: {}".format(tmp))
                if tmp:
                    meas_time = tmp.get("time_server", int(time.time()))
                    if "errors" in tmp:
                        status["error"] = tmp["errors"]
                    elif "error" in tmp:
                        status["error"] = tmp["error"]

                    prev_home = self.energy_data.get(home_id, {})
                    prev_rooms = prev_home.get("rooms", {}) if isinstance(prev_home, dict) else {}
                    prev_modules = prev_home.get("modules", {}) if isinstance(prev_home, dict) else {}
                    changed_rooms = set()
                    changed_modules = set()

                    if "body" in tmp and "home" in tmp["body"]:
                        tmp = tmp["body"]["home"]
                        status[home_id] = home_id
                        logging.debug("get_home_status - tmp: {}".format(tmp))
                        if "modules" in tmp:
                            status["modules"] = {}
                            status["module_types"] = []
                            for mod in tmp["modules"]:
                                mod_entry = dict(mod)
                                m_id = str(mod_entry["id"])
                                prev_mod = prev_modules.get(m_id)
                                changed = prev_mod is None or any(
                                    prev_mod.get(k) != mod_entry.get(k)
                                    for k in self._MODULE_TRACKED_KEYS
                                )
                                if changed:
                                    changed_modules.add((home_id, m_id))
                                    mod_entry["meas_time"] = meas_time
                                elif only_changed_timestamps and prev_mod.get("meas_time") is not None:
                                    mod_entry["meas_time"] = prev_mod["meas_time"]
                                else:
                                    mod_entry["meas_time"] = meas_time
                                status["modules"][mod_entry["id"]] = mod_entry
                                status["module_types"].append(mod_entry["type"])
                        logging.debug(status)
                        if "rooms" in tmp:
                            status["rooms"] = {}
                            for room in tmp["rooms"]:
                                room_entry = dict(room)
                                r_id = str(room_entry["id"])
                                prev_room = prev_rooms.get(r_id)
                                changed = prev_room is None or any(
                                    prev_room.get(k) != room_entry.get(k)
                                    for k in self._ROOM_TRACKED_KEYS
                                )
                                if changed:
                                    changed_rooms.add((home_id, r_id))
                                    room_entry["meas_time"] = meas_time
                                elif only_changed_timestamps and prev_room.get("meas_time") is not None:
                                    room_entry["meas_time"] = prev_room["meas_time"]
                                else:
                                    room_entry["meas_time"] = meas_time
                                status["rooms"][room_entry["id"]] = room_entry
                        status["meas_time"] = meas_time
                        self.energy_data[home_id] = status
                    self._last_status_changes = {
                        "rooms": changed_rooms,
                        "modules": changed_modules,
                    }

                    logging.debug("energy_data : {} {}".format(home_id, self.energy_data))
                    return status
                else:
                    return None
        except Exception as e:
            logging.error("Error get home status : {}".format(e))
            return None

    def _resolve_home_id(self, home_id=None, room_id=None, module_id=None):
        """Resolve owning Energy home_id from explicit ID, room_id, or module_id."""
        known_homes = {}
        if getattr(self, "energy_in_homes", None):
            known_homes.update(self.energy_in_homes)
        if getattr(self, "homes_list", None):
            for h_id, h_data in self.homes_list.items():
                known_homes.setdefault(h_id, h_data)

        if home_id and (home_id in known_homes or home_id in self.energy_data):
            return home_id

        for h_id, h_data in known_homes.items():
            if not isinstance(h_data, dict):
                continue
            if room_id:
                for room in h_data.get("rooms", []):
                    if isinstance(room, dict) and str(room.get("id")) == str(room_id):
                        return h_id
            if module_id:
                for mod in h_data.get("modules", []):
                    if isinstance(mod, dict) and str(mod.get("id")) == str(module_id):
                        return h_id

        for h_id, status_data in self.energy_data.items():
            if not isinstance(status_data, dict):
                continue
            if room_id and str(room_id) in status_data.get("rooms", {}):
                return h_id
            if module_id and str(module_id) in status_data.get("modules", {}):
                return h_id

        return home_id

    def process_webhook_data(self, payload) -> set:
        """Process incoming Netatmo Energy webhook payload and return updated home_ids."""
        updated_homes = set()
        self.last_webhook_targets = {"homes": set(), "rooms": set(), "modules": set()}
        if not isinstance(payload, dict):
            logging.warning(
                f"[WEBHOOK EVENT] Expected dict payload but received {type(payload)}"
            )
            return updated_homes

        nested_data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        extra_params = payload.get("extra_params") if isinstance(payload.get("extra_params"), dict) else {}
        push_type = (
            payload.get("push_type")
            or payload.get("event_type")
            or extra_params.get("event_type")
        )
        event_type = (
            payload.get("event_type")
            or extra_params.get("event_type")
            or nested_data.get("event_type")
        )
        if push_type == "webhook_activation":
            logging.info(
                "[WEBHOOK EVENT] Netatmo webhook activation handshake confirmed by Netatmo server!"
            )
            return updated_homes
        if push_type == "webhook_deletion":
            logging.warning(
                f"[WEBHOOK EVENT] Netatmo webhook deletion event received: {payload}"
            )
            return updated_homes

        home_id = (
            payload.get("home_id")
            or extra_params.get("home_id")
            or nested_data.get("home_id")
        )
        room_id = (
            payload.get("room_id")
            or extra_params.get("room_id")
            or nested_data.get("room_id")
        )
        module_id = (
            payload.get("module_id")
            or extra_params.get("module_id")
            or nested_data.get("module_id")
            or payload.get("device_id")
            or extra_params.get("device_id")
            or nested_data.get("device_id")
        )
        event_ts = int(
            payload.get("time_stamp")
            or payload.get("ts")
            or payload.get("time_server")
            or extra_params.get("ts")
            or extra_params.get("time_stamp")
            or nested_data.get("time_stamp")
            or nested_data.get("ts")
            or int(time.time())
        )

        resolved_home = self._resolve_home_id(home_id, room_id, module_id)
        logging.info(
            f'[WEBHOOK EVENT] push_type="{push_type}", event_type="{event_type}", '
            f'home_id="{resolved_home}", room_id="{room_id}", module_id="{module_id}"'
        )

        if not resolved_home:
            known_homes = getattr(self, "energy_in_homes", None) or {}
            if known_homes:
                for h_id in list(known_homes.keys()):
                    if self.get_home_status(h_id, only_changed_timestamps=True) is not None:
                        changed_r = self._last_status_changes.get("rooms", set())
                        changed_m = self._last_status_changes.get("modules", set())
                        self.last_webhook_targets["rooms"].update(changed_r)
                        self.last_webhook_targets["modules"].update(changed_m)
                        if changed_r or changed_m:
                            updated_homes.add(h_id)
            else:
                logging.warning(
                    "[WEBHOOK EVENT] Could not identify Energy home for webhook payload"
                )
            return updated_homes

        # For home-wide mode changes or setpoint cancellations, or if home isn't cached yet,
        # fetch authoritative status via /homestatus and record only the rooms/modules that changed.
        if resolved_home not in self.energy_data or event_type in (
            "therm_mode",
            "cancel_set_point",
            "schedule",
            "connection_event",
        ) or push_type in ("therm_mode", "cancel_set_point"):
            if self.get_home_status(resolved_home, only_changed_timestamps=True) is not None:
                changed_r = self._last_status_changes.get("rooms", set())
                changed_m = self._last_status_changes.get("modules", set())
                self.last_webhook_targets["rooms"].update(changed_r)
                self.last_webhook_targets["modules"].update(changed_m)
                if changed_r or changed_m:
                    updated_homes.add(resolved_home)
            return updated_homes

        home_cache = self.energy_data[resolved_home]
        inline_updated = False

        # Merge inline rooms array if present
        rooms_payload = []
        for src in (payload, extra_params, nested_data):
            if isinstance(src, dict) and isinstance(src.get("rooms"), list):
                rooms_payload.extend(src["rooms"])
        for room_patch in rooms_payload:
            if isinstance(room_patch, dict) and room_patch.get("id") is not None:
                r_id = str(room_patch["id"])
                rooms_dict = home_cache.setdefault("rooms", {})
                existing_room = dict(rooms_dict.get(r_id, {}))
                existing_room.update(room_patch)
                existing_room["meas_time"] = event_ts
                rooms_dict[r_id] = existing_room
                self.last_webhook_targets["rooms"].add((resolved_home, r_id))
                inline_updated = True

        # Merge inline modules array if present
        modules_payload = []
        for src in (payload, extra_params, nested_data):
            if isinstance(src, dict) and isinstance(src.get("modules"), list):
                modules_payload.extend(src["modules"])
        for mod_patch in modules_payload:
            if isinstance(mod_patch, dict) and mod_patch.get("id") is not None:
                m_id = str(mod_patch["id"])
                mods_dict = home_cache.setdefault("modules", {})
                existing_mod = dict(mods_dict.get(m_id, {}))
                existing_mod.update(mod_patch)
                existing_mod["meas_time"] = event_ts
                mods_dict[m_id] = existing_mod
                self.last_webhook_targets["modules"].add((resolved_home, m_id))
                inline_updated = True

        # Handle single-room inline fields (e.g., temperature_variation_event / set_point / display_change)
        if room_id is not None:
            r_id = str(room_id)
            rooms_dict = home_cache.setdefault("rooms", {})
            if r_id in rooms_dict:
                existing_room = dict(rooms_dict[r_id])
                merged = {}
                for src in (payload, extra_params, nested_data):
                    if not isinstance(src, dict):
                        continue
                    if "therm_measured_temperature" in src:
                        merged["therm_measured_temperature"] = src[
                            "therm_measured_temperature"
                        ]
                    elif "measured_temperature" in src:
                        merged["therm_measured_temperature"] = src[
                            "measured_temperature"
                        ]
                    elif (
                        "temperature" in src
                        and src["temperature"] is not None
                        and (event_type == "temperature_variation_event" or "setpoint" in src)
                    ):
                        merged["therm_measured_temperature"] = src["temperature"]

                    for sp_key in ("therm_setpoint_temperature", "setpoint_temp", "setpoint"):
                        if sp_key in src and src[sp_key] is not None:
                            merged["therm_setpoint_temperature"] = src[sp_key]
                            break
                    else:
                        if (
                            "temperature" in src
                            and src["temperature"] is not None
                            and event_type == "set_point"
                        ):
                            merged["therm_setpoint_temperature"] = src["temperature"]

                    for mode_key in ("therm_setpoint_mode", "setpoint_mode"):
                        if mode_key in src and src[mode_key] is not None:
                            merged["therm_setpoint_mode"] = src[mode_key]
                            break
                    if (
                        "therm_setpoint_mode" not in merged
                        and event_type == "set_point"
                    ):
                        merged["therm_setpoint_mode"] = "manual"
                    for direct_key in (
                        "heating_power_request",
                        "open_window",
                        "anticipating",
                        "reachable",
                    ):
                        if direct_key in src:
                            merged[direct_key] = src[direct_key]
                if merged:
                    existing_room.update(merged)
                    existing_room["reachable"] = existing_room.get("reachable", True)
                    existing_room["meas_time"] = event_ts
                    rooms_dict[r_id] = existing_room
                    self.last_webhook_targets["rooms"].add((resolved_home, r_id))
                    inline_updated = True

        if inline_updated:
            updated_homes.add(resolved_home)
            return updated_homes

        # Fallback to authoritative status refresh, tracking only rooms/modules that changed
        if self.get_home_status(resolved_home, only_changed_timestamps=True) is not None:
            changed_r = self._last_status_changes.get("rooms", set())
            changed_m = self._last_status_changes.get("modules", set())
            self.last_webhook_targets["rooms"].update(changed_r)
            self.last_webhook_targets["modules"].update(changed_m)
            if changed_r or changed_m:
                updated_homes.add(resolved_home)
        return updated_homes

    def get_modules(self, home_id):
        """get_modules"""
        logging.debug("get_modules")
        if home_id in self.homes_list:
            return self.homes_list[home_id]["modules"]

    def get_rooms(self, home_id):
        """get_rooms"""
        logging.debug("get_rooms")
        if home_id in self.homes_list:
            return self.homes_list[home_id]["rooms"]

    def get_module_types(self, home_id):
        """get_module_types"""
        if home_id in self.homes_list:
            return self.homes_list[home_id]["module_types"]

    def get_home_name(self, home_id):
        """get_home_name"""
        if home_id in self.homes_list:
            return self.homes_list[home_id]["name"]

    def module_type(self, type):
        if type in self.GW_modules:
            return "GATEWAY"
        if type in self.valves:
            return "VALVE"
        if type in self.thermostat:
            return "THERMOSTAT"

    def get_time_since_last_update_sec(self, home_id):
        timenow = int(time.time())
        if home_id in self.energy_data and "meas_time" in self.energy_data[home_id]:
            delay_s = int(timenow - self.energy_data[home_id]["meas_time"])
            return delay_s
        return 0

    def get_last_update_time(self, home_id, room_id=None, valve_id=None):
        home_data = self.energy_data.get(home_id)
        if not isinstance(home_data, dict):
            return None
        if room_id is not None:
            room_ts = home_data.get("rooms", {}).get(str(room_id), {}).get("meas_time")
            if room_ts is not None:
                return int(room_ts)
        if valve_id is not None:
            valve_ts = home_data.get("modules", {}).get(str(valve_id), {}).get("meas_time")
            if valve_ts is not None:
                return int(valve_ts)
        if home_data.get("meas_time") is not None:
            return int(home_data["meas_time"])
        return None

    def get_room_temp(self, home_id, room_id):
        logging.debug("get_room_temp")
        if (
            home_id in self.energy_data
            and "rooms" in self.energy_data[home_id]
            and room_id in self.energy_data[home_id]["rooms"]
        ):
            return self.energy_data[home_id]["rooms"][room_id].get(
                "therm_measured_temperature"
            )
        else:
            return None

    def get_room_setpoint_temp(self, home_id, room_id):
        logging.debug("get_room_set_point_temp")
        if (
            home_id in self.energy_data
            and "rooms" in self.energy_data[home_id]
            and room_id in self.energy_data[home_id]["rooms"]
        ):
            return self.energy_data[home_id]["rooms"][room_id].get(
                "therm_setpoint_temperature"
            )
        else:
            return None

    def get_room_setpoint_mode(self, home_id, room_id):
        logging.debug("get_room_set_point_mode")
        if (
            home_id in self.energy_data
            and "rooms" in self.energy_data[home_id]
            and room_id in self.energy_data[home_id]["rooms"]
        ):
            return self.energy_data[home_id]["rooms"][room_id].get(
                "therm_setpoint_mode"
            )
        else:
            return None

    def get_room_online(self, home_id, room_id):
        logging.debug(
            "get_room_online - {} {} {}".format(home_id, room_id, self.energy_data)
        )
        if (
            home_id in self.energy_data
            and "rooms" in self.energy_data[home_id]
            and room_id in self.energy_data[home_id]["rooms"]
        ):
            return self.energy_data[home_id]["rooms"][room_id].get("reachable", False)
        else:
            return None

    def get_room_anticipating(self, home_id, room_id):
        logging.debug("get_room_anticipating")
        if (
            home_id in self.energy_data
            and "rooms" in self.energy_data[home_id]
            and room_id in self.energy_data[home_id]["rooms"]
        ):
            return self.energy_data[home_id]["rooms"][room_id].get("anticipating")
        else:
            return None

    def get_room_heat_power_request(self, home_id, room_id):
        logging.debug("get_room_heat_power_request")
        if (
            home_id in self.energy_data
            and "rooms" in self.energy_data[home_id]
            and room_id in self.energy_data[home_id]["rooms"]
        ):
            return self.energy_data[home_id]["rooms"][room_id].get(
                "heating_power_request"
            )
        else:
            return None

    def get_room_open_window(self, home_id, room_id):
        logging.debug("get_room_open_window")
        if (
            home_id in self.energy_data
            and "rooms" in self.energy_data[home_id]
            and room_id in self.energy_data[home_id]["rooms"]
        ):
            return self.energy_data[home_id]["rooms"][room_id].get("open_window")
        else:
            return None

    def get_valve_online(self, home_id, valve_id):
        logging.debug(
            "get_valve_online - data{} {} {}".format(
                home_id, valve_id, self.energy_data
            )
        )
        if (
            home_id in self.energy_data
            and "modules" in self.energy_data[home_id]
            and valve_id in self.energy_data[home_id]["modules"]
        ):
            return self.energy_data[home_id]["modules"][valve_id].get(
                "reachable", False
            )
        else:
            return None

    def get_valve_bat_state(self, home_id, valve_id):
        logging.debug("get_valve_bat_state")
        if (
            home_id in self.energy_data
            and "modules" in self.energy_data[home_id]
            and valve_id in self.energy_data[home_id]["modules"]
        ):
            return self.energy_data[home_id]["modules"][valve_id].get("battery_state")
        else:
            return None

    def get_valve_bat_level(self, home_id, valve_id):
        logging.debug("get_valve_bat_level")
        if (
            home_id in self.energy_data
            and "modules" in self.energy_data[home_id]
            and valve_id in self.energy_data[home_id]["modules"]
        ):
            return self.energy_data[home_id]["modules"][valve_id].get("battery_level")
        else:
            return None

    def get_valve_rf_strength(self, home_id, valve_id):
        logging.debug("get_valve_rf_strength")
        if (
            home_id in self.energy_data
            and "modules" in self.energy_data[home_id]
            and valve_id in self.energy_data[home_id]["modules"]
        ):
            return self.energy_data[home_id]["modules"][valve_id].get("rf_strength")
        else:
            return None

    def get_energy_homes(self):
        """def get_energy_homes(self):"""
        home_list = self.get_homes_info()
        logging.debug("get_energy_homes : {}".format(home_list))
        self.energy_in_homes = {}
        for home_id in home_list:
            found = False
            home = home_list[home_id]
            logging.debug("homeget_energy_homes: {}".format(home))
            if "modules" in home:
                for module in home["modules"]:
                    if module["type"] in self._dev_list:
                        found = True
                if found:
                    self.energy_in_homes[home_id] = home
        logging.debug("self.energy_in_homes {}".format(self.energy_in_homes))
        return self.energy_in_homes

    def get_GW_modules(self, home_id):
        """get_GW_modules"""
        tmp = self._get_modules(home_id, self.GW_modules)
        logging.debug("get_GW_modules {}".format(tmp))
        return self._get_modules(home_id, self.GW_modules)
