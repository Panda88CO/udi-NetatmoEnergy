"""Mock udi_interface harness for unit testing without a live PG3x broker."""

from __future__ import annotations

import logging
import re
import sys
import types


class MockCustom(dict):
    def __init__(self, poly, name):
        super().__init__()
        self.poly = poly
        self.name = name

    def load(self, data):
        if isinstance(data, dict):
            self.update(data)

    def delete(self, key):
        self.pop(key, None)


class MockNode:
    def __init__(self, polyglot, primary, address, name):
        self.poly = polyglot
        self.primary = primary
        self.address = address
        self.name = name
        self.driver_values = {}
        self.driver_publish_log = []
        self.reported_cmds = []

    def setDriver(self, driver, value, report=True, force=False, uom=None):
        existing = self.driver_values.get(driver)
        if existing is not None:
            prev_val = existing["value"]
            prev_uom = existing["uom"]
        else:
            initial = next(
                (
                    d
                    for d in getattr(self, "drivers", [])
                    if isinstance(d, dict) and d.get("driver") == driver
                ),
                None,
            )
            prev_val = initial.get("value") if initial else None
            prev_uom = initial.get("uom") if initial else None

        target_uom = uom if uom is not None else prev_uom
        changed = existing is None or prev_val != value or prev_uom != target_uom

        self.driver_values[driver] = {
            "value": value,
            "report": report,
            "force": force,
            "uom": target_uom,
        }
        if report and (force or changed):
            self.driver_publish_log.append((driver, value, target_uom))

    def reportCmd(self, cmd, value=None):
        self.reported_cmds.append((cmd, value))


class MockOAuth:
    def __init__(self, polyglot):
        self.poly = polyglot
        self._oauth_settings = {}
        self.oauthConfig = {}
        self._access_token = "mock-access-token"

    def customDataHandler(self, data):
        pass

    def customNsHandler(self, key, data):
        if key == "oauth" and isinstance(data, dict):
            self.oauthConfig.update(data)

    def oauthHandler(self, token):
        pass

    def updateOauthSettings(self, settings):
        if isinstance(settings, dict):
            self._oauth_settings.update(settings)

    def getOauthSettings(self):
        return dict(self._oauth_settings)

    def getAccessToken(self):
        if self._access_token is None:
            raise ValueError("Access token is not available")
        return self._access_token


class MockPolyglot:
    STOP = "STOP"
    START = "START"
    CUSTOMPARAMS = "CUSTOMPARAMS"
    CUSTOMDATA = "CUSTOMDATA"
    CUSTOMNS = "CUSTOMNS"
    OAUTH = "OAUTH"
    CONFIGDONE = "CONFIGDONE"
    ADDNODEDONE = "ADDNODEDONE"
    POLL = "POLL"
    WEBHOOK = "WEBHOOK"

    def __init__(self, db_nodes=None, uuid="00:21:b9:02:74:8c", profile_num=16):
        self.Notices = MockCustom(self, "notices")
        self.subscriptions = []
        self._nodes = {}
        self._db_nodes = list(db_nodes or [])
        self._config = {"uuid": uuid, "profileNum": profile_num, "shortPoll": 300}
        self.deleted_nodes = []
        self.json_profiles = []
        self.lifecycle_events = []
        self.webhook_configs = []
        self.custom_params_doc_calls = 0
        self.static_profile_updates = 0
        self.ready_called = 0
        self.stopped = False
        self.restart_calls = 0

    def getConfig(self):
        return dict(self._config)

    def setCustomParamsDoc(self):
        self.lifecycle_events.append(("setCustomParamsDoc", None))
        self.custom_params_doc_calls += 1

    def webhookStart(self, config=None):
        self.lifecycle_events.append(("webhookStart", config))
        self.webhook_configs.append(config)

    def subscribe(self, event, callback, address=None):
        self.subscriptions.append((event, callback, address))

    def addNode(self, node, conn_status=None, rename=False):
        self.lifecycle_events.append(("addNode", node.address))
        self._nodes[node.address] = node
        # Immediately fire ADDNODEDONE callbacks so wait_for_node_done() unblocks
        payload = {"address": node.address}
        for event, callback, _ in list(self.subscriptions):
            if event == self.ADDNODEDONE:
                callback(payload)
        return node

    def getNode(self, address):
        return self._nodes.get(address)

    def nodes(self):
        return list(self._nodes.values())

    def getNodes(self):
        return dict(self._nodes)

    def getNodesFromDb(self):
        return list(self._db_nodes)

    def delNode(self, address):
        self.lifecycle_events.append(("delNode", address))
        self.deleted_nodes.append(address)
        self._nodes.pop(address, None)

    def getValidName(self, name):
        return re.sub(r"[^A-Za-z0-9_ -]", "", str(name)).strip()

    def getValidAddress(self, address):
        clean = re.sub(r"[^A-Za-z0-9_]", "", str(address)).lower()
        return clean[:14]

    def updateJsonProfile(self, payload, options=None):
        if isinstance(payload, dict):
            payload["requestId"] = "mock-req-id"
        self.lifecycle_events.append(("updateJsonProfile", [nd["id"] for nd in payload.get("nodedefs", [])]))
        self.json_profiles.append((payload, options))

    def updateProfile(self):
        self.lifecycle_events.append(("updateProfile", None))
        self.static_profile_updates += 1

    def ready(self):
        self.ready_called += 1

    def stop(self):
        self.stopped = True

    def restart(self):
        self.restart_calls += 1


def install_mock_udi_interface():
    """Install mock udi_interface (and fallback requests) into sys.modules."""
    logger = logging.getLogger("udi_NetatmoEnergy_test")
    logger.setLevel(logging.CRITICAL)
    logger.propagate = False
    if not logger.handlers:
        logger.addHandler(logging.NullHandler())

    mod = types.ModuleType("udi_interface")
    mod.LOGGER = logger
    mod.Custom = MockCustom
    mod.Node = MockNode
    mod.OAuth = MockOAuth
    mod.Interface = MockPolyglot
    sys.modules["udi_interface"] = mod

    try:
        import requests  # noqa: F401
    except ImportError:
        req_mod = types.ModuleType("requests")
        exc_mod = types.ModuleType("requests.exceptions")

        class RequestException(Exception):
            pass

        class HTTPError(RequestException):
            pass

        class JSONDecodeError(RequestException):
            pass

        exc_mod.RequestException = RequestException
        exc_mod.HTTPError = HTTPError
        exc_mod.JSONDecodeError = JSONDecodeError
        req_mod.exceptions = exc_mod
        req_mod.get = lambda *a, **kw: None
        req_mod.post = lambda *a, **kw: None
        req_mod.patch = lambda *a, **kw: None
        req_mod.delete = lambda *a, **kw: None
        req_mod.put = lambda *a, **kw: None
        sys.modules["requests"] = req_mod
        sys.modules["requests.exceptions"] = exc_mod

    return mod
