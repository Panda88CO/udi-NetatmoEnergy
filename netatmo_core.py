#!/usr/bin/env python3
"""Shared Netatmo OAuth2, HTTP API retry, and Webhook core for UDI Polyglot v3x.

This module is product-agnostic so it can be shared across Netatmo node servers
(Energy, Home+Control, Weather) without leaking client credentials or tokens
to PG3 custom parameters or log files.
"""

import hashlib
import hmac
import json
import os
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from queue import Empty, Queue
from threading import Thread

import requests

try:
    from udi_interface import Custom, LOGGER, OAuth

    logging = LOGGER
except ImportError:
    import logging

    logging.basicConfig(level=logging.DEBUG)

    class Custom(dict):  # pragma: no cover - fallback when udi_interface unavailable
        def __init__(self, poly, name):
            super().__init__()
            self.poly = poly
            self.name = name

        def load(self, data):
            if isinstance(data, dict):
                self.update(data)

        def delete(self, key):
            self.pop(key, None)

    class OAuth:  # pragma: no cover - fallback when udi_interface unavailable
        def __init__(self, polyglot):
            self.poly = polyglot

        def customDataHandler(self, data):
            pass

        def customNsHandler(self, key, data):
            pass

        def oauthHandler(self, token):
            pass

        def updateOauthSettings(self, settings):
            pass

        def getOauthSettings(self):
            return {}

        def getAccessToken(self):
            raise ValueError("Access token is not available")


INVALID_CLIENT_IDS = {"", "enter client_id", "enter clientid", "client_id", "clientid"}
INVALID_CLIENT_SECRETS = {
    "",
    "enter client_secret",
    "enter clientsecret",
    "client_secret",
    "clientsecret",
}
_SECRET_KEY_MARKERS = (
    "secret",
    "token",
    "client_id",
    "clientid",
    "authorization",
    "password",
)


def _is_valid_credential(value, invalid_set: set) -> bool:
    """Return True if value is a non-empty, non-placeholder credential string."""
    if value is None:
        return False
    cleaned = str(value).strip()
    lowered = cleaned.lower()
    if lowered in invalid_set or lowered.startswith("enter "):
        return False
    return True


def _redact_dict(data) -> dict:
    """Return a shallow dict copy with credential/token values masked."""
    if not isinstance(data, dict):
        return {}
    redacted = {}
    for key, val in data.items():
        lower_key = str(key).lower().replace("-", "_")
        if any(marker in lower_key for marker in _SECRET_KEY_MARKERS):
            redacted[key] = "***"
        else:
            redacted[key] = val
    return redacted


class NetatmoOAuthBase(OAuth):
    """Shared Netatmo OAuth2, retry-capable HTTP client, and Webhook API base."""

    yourApiEndpoint = "https://api.netatmo.com/api"

    def __init__(self, polyglot, scope: str, webhook_app_type: str = None):
        super().__init__(polyglot)
        logging.info("OAuth initializing")
        self.poly = polyglot
        self.scope = scope
        self.webhook_app_type = webhook_app_type
        self.customParameters = Custom(self.poly, "customparams")
        self.apiEndpoint = "https://api.netatmo.com"

        self._client_id = None
        self._client_secret = None
        self._redirect_uri = None
        self._user_client_id = None
        self._user_client_secret = None
        self._oauth_ns_received = False
        self._oauth_cloudlink = True

        self.handleCustomParamsDone = False
        self.customNsHandlerDone = False
        self.customDataHandlerDone = False
        self.customOauthHandlerDone = False
        self.temp_unit = "C"

        self.homes_list = {}
        self.netatmo_systems = {}
        self._webhook_lock = threading.RLock()
        logging.info("External service connectivity initialized...")

    @property
    def client_ID(self):
        return self._client_id

    @client_ID.setter
    def client_ID(self, value):
        self._client_id = value

    @property
    def client_SECRET(self):
        return self._client_secret

    @client_SECRET.setter
    def client_SECRET(self, value):
        self._client_secret = value

    def _extract_oauth_credentials(self, key=None, data=None) -> None:
        """Load OAuth credentials from PG3 OAuth config without logging secrets."""
        sources = []
        if isinstance(data, dict):
            sources.append((f"customNs ({key})", data))
        for attr_name in ("oauthSettings", "oauthConfig", "_oauthConfig"):
            cfg = getattr(self, attr_name, None)
            if isinstance(cfg, dict):
                sources.append((f"self.{attr_name}", cfg))
        try:
            oauth_settings = self.getOauthSettings()
            if isinstance(oauth_settings, dict):
                sources.append(("self.getOauthSettings()", oauth_settings))
        except Exception:
            pass

        for src_name, src in sources:
            normalized = {
                str(k).lower().replace(" ", "_").replace("-", "_"): v
                for k, v in src.items()
            }
            cid = normalized.get("client_id") or normalized.get("clientid")
            csecret = normalized.get("client_secret") or normalized.get("clientsecret")
            ruri = normalized.get("redirect_uri") or normalized.get("redirecturi")

            if _is_valid_credential(cid, INVALID_CLIENT_IDS) and not self._client_id:
                self._client_id = str(cid).strip()
                logging.info(f"[OAUTH CONFIG] Obtained OAuth credential from {src_name}")
            if (
                _is_valid_credential(csecret, INVALID_CLIENT_SECRETS)
                and not self._client_secret
            ):
                self._client_secret = str(csecret).strip()
                logging.info(f"[OAUTH CONFIG] Obtained OAuth credential from {src_name}")
            if ruri and str(ruri).strip() and not self._redirect_uri:
                self._redirect_uri = str(ruri).strip()

    def has_valid_credentials(self) -> bool:
        """Return True if both client_id and client_secret are valid non-placeholders."""
        return bool(
            _is_valid_credential(self._client_id, INVALID_CLIENT_IDS)
            and _is_valid_credential(self._client_secret, INVALID_CLIENT_SECRETS)
        )

    def needs_oauth_credentials(self) -> bool:
        """Return True when PG3 oauth config was received without valid credentials."""
        if not (self._oauth_ns_received and self.handleCustomParamsDone):
            return False
        if self.has_valid_credentials() or self.authendicated():
            return False
        return True

    def refresh_credential_notice(self) -> None:
        """Keep PG3 Notices aligned with OAuth credential validity."""
        notices = getattr(self.poly, "Notices", None)
        if notices is None:
            return
        if self.needs_oauth_credentials():
            msg = (
                "PG3 OAuth client_id/client_secret are missing or placeholders. "
                "Configure real OAuth credentials in the PG3 Store, or add valid "
                "clientID and clientSecret in Custom Configuration Parameters, save, "
                "and restart."
            )
            if notices.get("client") != msg:
                notices["client"] = msg
            if "auth" in notices:
                notices.delete("auth")
        elif self.has_valid_credentials() and "client" in notices:
            notices.delete("client")

    def _sync_oauth_settings(self) -> None:
        """Push OAuth settings (and any user credential overrides) to PG3."""
        oauthSettingsUpdate = {
            "scope": self.scope,
            "auth_endpoint": "https://api.netatmo.com/oauth2/authorize",
            "token_endpoint": "https://api.netatmo.com/oauth2/token",
            "cloudlink": self._oauth_cloudlink,
            "addRedirect": True,
        }
        if self._user_client_id:
            self._client_id = self._user_client_id
            oauthSettingsUpdate["client_id"] = self._user_client_id
        if self._user_client_secret:
            self._client_secret = self._user_client_secret
            oauthSettingsUpdate["client_secret"] = self._user_client_secret
        if self._redirect_uri:
            oauthSettingsUpdate["redirect_uri"] = self._redirect_uri
        self.updateOauthSettings(oauthSettingsUpdate)
        self.refresh_credential_notice()

    def customDataHandler(self, data):
        logging.debug("customDataHandler called")
        super().customDataHandler(data)
        self.customDataHandlerDone = True
        logging.debug("customDataHandler Finished")

    def customNsHandler(self, key, data):
        logging.info(f'[OAUTH CONFIG] customNsHandler called with key="{key}"')
        super().customNsHandler(key, data)
        if key == "oauth":
            self._oauth_ns_received = True
            if isinstance(data, dict) and data.get("cloudlink") is not None:
                self._oauth_cloudlink = bool(data["cloudlink"])
        if isinstance(data, dict):
            self._extract_oauth_credentials(key, data)
        if key == "oauth":
            if (
                self._user_client_id
                or self._user_client_secret
                or self.handleCustomParamsDone
            ):
                self._sync_oauth_settings()
            else:
                self.refresh_credential_notice()
            if self.needs_oauth_credentials():
                logging.error(
                    "[OAUTH CONFIG] PG3 OAuth config has missing or placeholder "
                    "client_id/client_secret. Configure real OAuth credentials in the "
                    "PG3 Store or add valid clientID and clientSecret in Custom "
                    "Configuration Parameters, save, and restart."
                )
        self.customNsHandlerDone = True
        logging.debug("customNsHandler Finished")

    def oauthHandler(self, token):
        logging.debug("oauthHandler called")
        while not (self.customParamsDone() and self.customNsDone()):
            logging.debug("Waiting for oauthHandler to complete")
            time.sleep(5)
        super().oauthHandler(token)
        self.customOauthHandlerDone = True
        time.sleep(2)
        try:
            logging.info(
                "[WEBHOOK CONFIG] Dropping old webhook registrations before establishing new webhook..."
            )
            self.drop_webhook()
            time.sleep(1)
            self.add_webhook()
        except Exception as err:
            logging.warning(f"[WEBHOOK] Error registering webhook in oauthHandler: {err}")
        logging.debug("oauthHandler Finished")

    def customNsDone(self):
        return self.customNsHandlerDone

    def customDateDone(self):
        return self.customDataHandlerDone

    def customParamsDone(self):
        return self.handleCustomParamsDone

    def customParamsHandler(self, userParams):
        userParams = userParams or {}
        self.customParameters.load(userParams)
        logging.debug(f"customParamsHandler called {_redact_dict(userParams)}")

        # Optional user-created clientID override; never auto-created if absent
        client_id_val = (
            userParams.get("clientID")
            if "clientID" in userParams
            else userParams.get("ClientID")
        )
        if client_id_val is None:
            for k in ("clientID", "ClientID"):
                if k in self.customParameters:
                    client_id_val = self.customParameters[k]
                    break
        if client_id_val is not None:
            if _is_valid_credential(client_id_val, INVALID_CLIENT_IDS):
                cleaned_id = str(client_id_val).strip()
                self._user_client_id = cleaned_id
                self._client_id = cleaned_id
            else:
                self._user_client_id = None
                self._client_id = None
                for k in ("clientID", "ClientID"):
                    if k in self.customParameters:
                        self.customParameters.delete(k)
        else:
            self._user_client_id = None

        # Optional user-created clientSecret override; never auto-created if absent
        client_secret_val = (
            userParams.get("clientSecret")
            if "clientSecret" in userParams
            else userParams.get("ClientSecret")
        )
        if client_secret_val is None:
            for k in ("clientSecret", "ClientSecret"):
                if k in self.customParameters:
                    client_secret_val = self.customParameters[k]
                    break
        if client_secret_val is not None:
            if _is_valid_credential(client_secret_val, INVALID_CLIENT_SECRETS):
                cleaned_secret = str(client_secret_val).strip()
                self._user_client_secret = cleaned_secret
                self._client_secret = cleaned_secret
            else:
                self._user_client_secret = None
                self._client_secret = None
                for k in ("clientSecret", "ClientSecret"):
                    if k in self.customParameters:
                        self.customParameters.delete(k)
        else:
            self._user_client_secret = None

        self._extract_oauth_credentials()

        temp_unit_raw = (
            str(
                self.customParameters["TEMP_UNIT"]
                if "TEMP_UNIT" in self.customParameters
                else ""
            )
            .strip()
            .upper()
        )
        if temp_unit_raw.startswith("F"):
            self.temp_unit = "F"
        elif temp_unit_raw.startswith("C"):
            self.temp_unit = "C"
        else:
            self.temp_unit = "C"
            self.customParameters["TEMP_UNIT"] = "C"

        if "WEBHOOK_URL" in self.customParameters:
            self.customParameters.delete("WEBHOOK_URL")

        self.handleCustomParamsDone = True
        self._sync_oauth_settings()
        if self.needs_oauth_credentials():
            logging.error(
                "[OAUTH CONFIG] PG3 OAuth config has missing or placeholder "
                "client_id/client_secret. Configure real OAuth credentials in the "
                "PG3 Store or add valid clientID and clientSecret in Custom "
                "Configuration Parameters, save, and restart."
            )
        elif "client" in self.poly.Notices:
            self.poly.Notices.delete("client")

    def add_to_parameters(self, key, value):
        """Store parameter key/value in customParameters."""
        self.customParameters[key] = value

    def check_parameters(self, key, value):
        """Return True if key exists in customParameters and equals value."""
        if key in self.customParameters:
            return self.customParameters[key] == value
        return False

    def authendicated(self):
        try:
            self.getAccessToken()
            return True
        except ValueError:
            logging.debug("Access token is not yet available. Please authenticate.")
            return False

    def setOauthScope(self, scope):
        logging.debug(f"Set Scope to {scope}")
        self.updateOauthSettings({"scope": str(scope)})

    def setOauthName(self, name):
        logging.debug(f"Set name to {name}")
        self.updateOauthSettings({"name": str(name)})

    def _callApi(self, method="GET", url=None, body=None):
        """Invoke Netatmo REST API with timeouts and exponential/linear retries."""
        try:
            accessToken = self.getAccessToken()
        except ValueError:
            logging.warning("Access token is not yet available. Please authenticate.")
            self.poly.Notices["auth"] = "Please initiate authentication"
            return None
        if accessToken is None:
            logging.error("Access token is not available")
            return None

        if url is None:
            logging.error("url is required")
            return None

        if url.startswith("http://") or url.startswith("https://"):
            completeUrl = url
        elif url.startswith("/webhooks/"):
            completeUrl = self.apiEndpoint + url
        else:
            completeUrl = self.yourApiEndpoint + url

        headers = {"Authorization": f"Bearer {accessToken}"}

        if method == "PATCH" and body is None:
            logging.error(f"body is required when using {method} {completeUrl}")
        logging.debug(f"API call: {method} {completeUrl}")

        max_attempts = 3
        retry_statuses = {429, 500, 502, 503, 504}
        for attempt in range(1, max_attempts + 1):
            try:
                if method == "GET":
                    response = requests.get(completeUrl, headers=headers, timeout=15)
                elif method == "DELETE":
                    response = requests.delete(completeUrl, headers=headers, timeout=15)
                elif method == "PATCH":
                    response = requests.patch(
                        completeUrl, headers=headers, json=body, timeout=15
                    )
                elif method == "POST":
                    if body is not None:
                        response = requests.post(
                            completeUrl, headers=headers, json=body, timeout=15
                        )
                    else:
                        response = requests.post(
                            completeUrl, headers=headers, timeout=15
                        )
                elif method == "PUT":
                    if body is not None:
                        response = requests.put(
                            completeUrl, headers=headers, json=body, timeout=15
                        )
                    else:
                        response = requests.put(
                            completeUrl, headers=headers, timeout=15
                        )
                else:
                    logging.error(f"Unsupported HTTP method: {method}")
                    return None

                status_code = getattr(response, "status_code", None)
                if status_code == 406 and "/dropwebhook" in completeUrl:
                    logging.info(
                        f"Call {method} {completeUrl} returned HTTP 406 (no legacy webhook to drop)"
                    )
                    return None
                if status_code in retry_statuses and attempt < max_attempts:
                    delay = 1.5 * attempt
                    logging.warning(
                        f"Call {method} {completeUrl} returned HTTP {status_code} "
                        f"(attempt {attempt}/{max_attempts}); retrying in {delay}s..."
                    )
                    time.sleep(delay)
                    continue

                response.raise_for_status()
                try:
                    return response.json()
                except requests.exceptions.JSONDecodeError:
                    return response.text

            except requests.exceptions.HTTPError as error:
                status_code = (
                    error.response.status_code
                    if getattr(error, "response", None) is not None
                    else None
                )
                if status_code == 409:
                    logging.info(
                        f"Call {method} {completeUrl} returned HTTP 409 (already registered)"
                    )
                    return {
                        "status": "ok",
                        "code": 409,
                        "message": "already_registered",
                    }
                if status_code == 406 and "/dropwebhook" in completeUrl:
                    logging.info(
                        f"Call {method} {completeUrl} returned HTTP 406 (no legacy webhook to drop)"
                    )
                    return None
                if status_code in retry_statuses and attempt < max_attempts:
                    delay = 1.5 * attempt
                    logging.warning(
                        f"Call {method} {completeUrl} failed with HTTP {status_code} "
                        f"(attempt {attempt}/{max_attempts}); retrying in {delay}s..."
                    )
                    time.sleep(delay)
                    continue
                logging.error(f"Call {method} {completeUrl} failed: {error}")
                return None
            except requests.exceptions.RequestException as error:
                if attempt < max_attempts:
                    delay = 1.5 * attempt
                    logging.warning(
                        f"Request {method} {completeUrl} failed ({error}) "
                        f"(attempt {attempt}/{max_attempts}); retrying in {delay}s..."
                    )
                    time.sleep(delay)
                    continue
                logging.error(f"Request {method} {completeUrl} failed: {error}")
                return None
        return None

    def get_portal_webhook_url(self):
        try:
            config = self.poly.getConfig()
            uuid = config.get("uuid") if isinstance(config, dict) else None
            slot = config.get("profileNum") if isinstance(config, dict) else None
            if uuid and slot is not None:
                return f"https://my.isy.io/api/eisy/pg3/webhook/noresponse/{uuid}/{slot}"
        except Exception as err:
            logging.error(f"Error building portal webhook URL: {err}")
        return None

    def get_webhook_url(self):
        return self.get_portal_webhook_url()

    def testWebhook(self, body):
        config = self.poly.getConfig()
        uuid = config["uuid"]
        slot = config["profileNum"]
        headers = {"Content-Type": "application/json"}
        completeUrl = f"https://my.isy.io/api/eisy/pg3/webhook/noresponse/{uuid}/{slot}"
        logging.info(f"[WEBHOOK TEST] Calling {completeUrl}")
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                response = requests.post(
                    completeUrl, headers=headers, json=body, timeout=10
                )
                response.raise_for_status()
                try:
                    res_data = response.json()
                except requests.exceptions.JSONDecodeError:
                    res_data = response.text
                logging.info(f"[WEBHOOK TEST] ISY Portal test response: {res_data}")
                return res_data
            except requests.exceptions.HTTPError as error:
                logging.error(
                    f"[WEBHOOK TEST] Call post {completeUrl} failed: {error}"
                )
                status_code = (
                    error.response.status_code
                    if getattr(error, "response", None) is not None
                    else None
                )
                if status_code == 503:
                    logging.error(
                        "Error 503: The MQTT connection to the IoX for this UUID is not online - "
                        "check that Remote Connection is active in the ISY Portal "
                        "(Select Tool | PG3 | Remote connection -> Current status: Connected)."
                    )
                elif status_code == 423:
                    logging.error(
                        "Error 423: The UUID is not found in your portal account or does not have an active license"
                    )
                if attempt < max_attempts and status_code in {429, 500, 502, 503, 504}:
                    delay = 2 * attempt
                    logging.warning(
                        f"[WEBHOOK TEST] Webhook test HTTP {status_code} "
                        f"(attempt {attempt}/{max_attempts}); retrying in {delay}s..."
                    )
                    time.sleep(delay)
                    continue
                raise error
            except requests.exceptions.RequestException as error:
                if attempt < max_attempts:
                    delay = 2 * attempt
                    logging.warning(
                        f"[WEBHOOK TEST] Webhook test request failed ({error}) "
                        f"(attempt {attempt}/{max_attempts}); retrying in {delay}s..."
                    )
                    time.sleep(delay)
                    continue
                raise error

    def get_webhooks(self):
        logging.info(
            "[WEBHOOK CONFIG] Checking registered webhooks via GET https://api.netatmo.com/webhooks/v1/ ..."
        )
        res = self._callApi("GET", "/webhooks/v1/")
        logging.info(f"[WEBHOOK CONFIG] Current Netatmo webhooks: {res}")
        return res

    def _is_webhook_success(self, res) -> bool:
        return res is not None and not (
            isinstance(res, dict) and (res.get("error") or res.get("status") == "error")
        )

    def add_webhook(self, webhook_url=None, force=False) -> bool:
        with self._webhook_lock:
            if webhook_url is None:
                webhook_url = self.get_webhook_url()
            logging.info(
                f"[WEBHOOK CONFIG] add_webhook called for URL: {webhook_url} (force={force})"
            )
            if not webhook_url:
                logging.error(
                    "[WEBHOOK CONFIG] No webhook URL available to register with Netatmo"
                )
                return False

            has_other_webhook = False
            if force:
                logging.info(
                    "[WEBHOOK CONFIG] Force re-registration requested; dropping previous webhooks first"
                )
                self.drop_webhook()
                time.sleep(1)
            else:
                try:
                    current_webhooks = self.get_webhooks()
                    if isinstance(current_webhooks, dict):
                        body_list = current_webhooks.get("body", [])
                        if isinstance(body_list, list):
                            other_urls = []
                            for wh in body_list:
                                if not isinstance(wh, dict):
                                    continue
                                existing_url = wh.get("url")
                                if existing_url == webhook_url:
                                    logging.info(
                                        f"[WEBHOOK CONFIG] Webhook URL {webhook_url} is already registered on Netatmo"
                                    )
                                    return True
                                if existing_url:
                                    other_urls.append(existing_url)
                            if other_urls:
                                has_other_webhook = True
                                logging.info(
                                    f"[WEBHOOK CONFIG] Existing Netatmo webhook points to a different URL "
                                    f"({other_urls}); replacing with {webhook_url}"
                                )
                except Exception as err:
                    logging.warning(
                        f"[WEBHOOK CONFIG] Could not retrieve existing webhooks: {err}"
                    )

            if has_other_webhook:
                res_put = self._callApi("PUT", "/webhooks/v1/", body={"url": webhook_url})
                put_is_409 = isinstance(res_put, dict) and res_put.get("code") == 409
                if self._is_webhook_success(res_put) and not put_is_409:
                    logging.info(
                        f"[WEBHOOK CONFIG] Replaced Netatmo webhook via PUT /webhooks/v1/: {webhook_url}"
                    )
                    return True
                logging.warning(
                    f"[WEBHOOK CONFIG] PUT /webhooks/v1/ did not replace mismatched webhook; "
                    f"dropping existing webhook before re-registering {webhook_url}"
                )
                self.drop_webhook()
                time.sleep(1)

            # 1. Modern Netatmo endpoint: POST /webhooks/v1/
            res_v1 = self._callApi("POST", "/webhooks/v1/", body={"url": webhook_url})
            is_409 = isinstance(res_v1, dict) and res_v1.get("code") == 409
            if self._is_webhook_success(res_v1) and not is_409:
                logging.info(
                    f"[WEBHOOK CONFIG] Registered Netatmo webhook via POST /webhooks/v1/: {webhook_url}"
                )
                return True
            if is_409:
                logging.info(
                    f"[WEBHOOK CONFIG] POST /webhooks/v1/ returned HTTP 409; updating existing webhook to {webhook_url}"
                )
                res_put = self._callApi("PUT", "/webhooks/v1/", body={"url": webhook_url})
                put_is_409 = isinstance(res_put, dict) and res_put.get("code") == 409
                if self._is_webhook_success(res_put) and not put_is_409:
                    logging.info(
                        f"[WEBHOOK CONFIG] Registered Netatmo webhook via PUT /webhooks/v1/: {webhook_url}"
                    )
                    return True
                self.drop_webhook()
                time.sleep(1)
                res_retry = self._callApi("POST", "/webhooks/v1/", body={"url": webhook_url})
                retry_is_409 = isinstance(res_retry, dict) and res_retry.get("code") == 409
                if self._is_webhook_success(res_retry) and not retry_is_409:
                    logging.info(
                        f"[WEBHOOK CONFIG] Registered Netatmo webhook via POST /webhooks/v1/ after drop: {webhook_url}"
                    )
                    return True

            # 2. Modern Netatmo replace endpoint: PUT /webhooks/v1/
            if not has_other_webhook and not is_409:
                res_put = self._callApi("PUT", "/webhooks/v1/", body={"url": webhook_url})
                put_is_409 = isinstance(res_put, dict) and res_put.get("code") == 409
                if self._is_webhook_success(res_put) and not put_is_409:
                    logging.info(
                        f"[WEBHOOK CONFIG] Registered Netatmo webhook via PUT /webhooks/v1/: {webhook_url}"
                    )
                    return True

            # 3. Legacy /api/addwebhook fallback
            encoded_url = urllib.parse.quote_plus(webhook_url)
            res_default = self._callApi("POST", f"/addwebhook?url={encoded_url}")
            if isinstance(res_default, dict) and res_default.get("status") == "ok":
                logging.info(
                    f"[WEBHOOK CONFIG] Registered Netatmo webhook via /addwebhook: {webhook_url}"
                )
                return True

            # 4. Product-specific app_type fallback if configured
            if self.webhook_app_type:
                res_app = self._callApi(
                    "POST", f"/addwebhook?url={encoded_url}&app_type={self.webhook_app_type}"
                )
                if isinstance(res_app, dict) and res_app.get("status") == "ok":
                    logging.info(
                        f"[WEBHOOK CONFIG] Registered Netatmo webhook via app_type={self.webhook_app_type}: {webhook_url}"
                    )
                    return True

            logging.warning(
                "[WEBHOOK CONFIG] All webhook registration attempts failed or returned unexpected response"
            )
            return False

    def drop_webhook(self) -> bool:
        with self._webhook_lock:
            logging.info("[WEBHOOK CONFIG] drop_webhook called")
            res_v1 = self._callApi("DELETE", "/webhooks/v1/")
            if self._is_webhook_success(res_v1):
                logging.info(
                    "[WEBHOOK CONFIG] Dropped Netatmo webhook via DELETE /webhooks/v1/"
                )
                return True
            res_legacy = self._callApi("POST", "/dropwebhook")
            if isinstance(res_legacy, dict) and res_legacy.get("status") == "ok":
                return True
            if self.webhook_app_type:
                self._callApi("POST", f"/dropwebhook?app_type={self.webhook_app_type}")
            return True

    def process_homes_data(self, net_system):
        homes_list = {}
        if net_system and "homes" in net_system:
            for home in net_system["homes"]:
                homes_list[home["id"]] = home
        logging.debug("homes list count: {}".format(len(homes_list)))
        return homes_list

    def get_homes_info(self):
        logging.debug("get_homes_info")
        temp = self._callApi("GET", "/homesdata")
        if temp and "body" in temp:
            self.netatmo_systems = temp["body"]
            self.homes_list = self.process_homes_data(self.netatmo_systems)
        else:
            logging.error(f"Failed to retrieve homesdata: {temp}")
            self.homes_list = getattr(self, "homes_list", {})
        return self.homes_list


class NetatmoWebhookControllerMixin:
    """Mixin adding ISY Portal webhook lifecycle, HMAC check, and worker queue."""

    def _init_webhook_state(self, webhook_name: str, test_timeout: int = 5) -> None:
        self._webhook_name = webhook_name
        self.webhookTestTimeoutSeconds = test_timeout
        self.webhookSuccess = "Unknown"
        self.webhookTimer = None
        self.webhook_registered = False
        self.msg_queue = Queue()
        self.stop_processing_messages = False
        self._worker_loop_ts = time.monotonic()
        self._last_pg3_activity_ts = time.monotonic()
        self.message_thread = Thread(target=self.process_message, daemon=True)

    def init_webhook(self) -> None:
        logging.debug("init_webhook called")
        starter = getattr(self.poly, "webhookStart", None)
        if callable(starter):
            starter({"name": self._webhook_name})
            time.sleep(2)
        else:
            logging.warning("poly.webhookStart not available; skipping portal listener start")

    def webhook_test(self, param=None):
        logging.info(f"[WEBHOOK TEST] webhook_test called (param={param})")
        body = {
            "event": "webhook-test",
            "data": {"type": "test", "description": "webhook test"},
        }
        try:
            if self.webhookTimer is not None:
                self.webhookTimer.cancel()
                self.webhookTimer = None
            self.webhookSuccess = "Unknown"
            self.node.setDriver("GV30", 1, True, False)

            if hasattr(self.myNetatmo, "authendicated") and self.myNetatmo.authendicated():
                current = self.myNetatmo.get_webhooks()
                expected_url = self.myNetatmo.get_webhook_url()
                body_list = current.get("body") if isinstance(current, dict) else None
                has_matching_webhook = isinstance(body_list, list) and any(
                    isinstance(wh, dict) and wh.get("url") == expected_url
                    for wh in body_list
                )
                if param == "force" or not has_matching_webhook:
                    logging.info(
                        "[WEBHOOK TEST] Registering Netatmo webhook during connection test..."
                    )
                    self.webhook_registered = self.myNetatmo.add_webhook(force=True)

            self.myNetatmo.testWebhook(body)
            if self.webhookSuccess == "Unknown":
                self.webhookTimer = threading.Timer(
                    self.webhookTestTimeoutSeconds, self.webhookTimeout
                )
                self.webhookTimer.daemon = True
                self.webhookTimer.start()
        except Exception as err:
            logging.error(f"Error in webhook_test: {err}")
            self.node.setDriver("GV30", 4, True, False)
            self.webhookSuccess = "Failure"

    def webhookTimeout(self):
        if self.webhookSuccess == "Success":
            return
        logging.error(
            "Webhook test timed out - Please verify your setup for receiving webhook events."
        )
        self.node.setDriver("GV30", 3, True, False)
        self.webhookSuccess = "Timeout"

    def activate(self):
        logging.info("Webhook was invoked and the program has received it")
        if self.webhookTimer is not None:
            self.webhookTimer.cancel()
            self.webhookTimer = None
        self.node.setDriver("GV30", 2, True, False)
        self.webhookSuccess = "Success"
        if self.webhook_registered:
            self.node.setDriver("GV29", 1, True, False)
        if "webhook" in self.poly.Notices:
            self.poly.Notices.delete("webhook")

    def _verify_webhook_signature(self, raw_body, headers):
        if not headers or not isinstance(headers, dict):
            return None
        secret_header = next(
            (v for k, v in headers.items() if str(k).lower() == "x-netatmo-secret"),
            None,
        )
        client_secret = getattr(self.myNetatmo, "_client_secret", None)
        if not client_secret or not secret_header:
            return None
        try:
            if isinstance(raw_body, str):
                body_bytes = raw_body.encode("utf-8")
            elif isinstance(raw_body, (bytes, bytearray)):
                body_bytes = bytes(raw_body)
            else:
                body_bytes = json.dumps(raw_body).encode("utf-8")
            secret_bytes = str(client_secret).encode("utf-8")
            computed = hmac.new(secret_bytes, body_bytes, hashlib.sha256).hexdigest().lower()
            return hmac.compare_digest(computed, str(secret_header).strip().lower())
        except Exception as err:
            logging.warning(f"[WEBHOOK] Signature check error: {err}")
            return False

    def webhook(self, data):
        logging.debug("[WEBHOOK] Raw webhook callback triggered")
        if data is None:
            logging.warning("[WEBHOOK] Received None data in webhook callback")
            return
        self._last_pg3_activity_ts = time.monotonic()

        headers = data.get("headers", {}) if isinstance(data, dict) else {}
        user_agent = headers.get("user-agent", "Unknown")
        source_ip = (
            headers.get("x-forwarded-for")
            or headers.get("x-real-ip")
            or "Unknown"
        )
        secret_header = next(
            (v for k, v in headers.items() if str(k).lower() == "x-netatmo-secret"),
            None,
        )

        logging.info(
            f'[WEBHOOK EVENT] Source: IP={source_ip}, User-Agent="{user_agent}", '
            f'X-Netatmo-Secret={"present" if secret_header else "none"}'
        )

        payload = data
        raw_body = None
        if isinstance(payload, dict) and "body" in payload:
            raw_body = payload["body"]
            if isinstance(raw_body, str):
                try:
                    payload = json.loads(raw_body)
                except Exception as err:
                    logging.warning(f"[WEBHOOK] JSON parse error on payload body: {err}")
                    payload = data
            elif isinstance(raw_body, dict):
                payload = raw_body
        elif isinstance(payload, str):
            raw_body = payload
            try:
                payload = json.loads(payload)
            except Exception as err:
                logging.warning(f"[WEBHOOK] JSON parse error on string payload: {err}")
                return

        if secret_header:
            sig_valid = self._verify_webhook_signature(
                raw_body if raw_body is not None else payload, headers
            )
            logging.info(
                f"[WEBHOOK EVENT] HMAC-SHA256 signature verification result: {sig_valid}"
            )
            if sig_valid is False:
                logging.warning("[WEBHOOK EVENT] Invalid X-Netatmo-Secret signature; ignoring payload")
                return

        if isinstance(payload, dict) and payload.get("event") == "webhook-test":
            logging.info("[WEBHOOK EVENT] Webhook self-test event received successfully!")
            self.activate()
            return

        logging.info(f"[WEBHOOK EVENT] Queuing incoming webhook payload: {payload}")
        self.insert_message(payload)

    def insert_message(self, message):
        self.msg_queue.put(message)

    def _start_webhook_worker(self) -> None:
        self.stop_processing_messages = False
        if not self.message_thread.is_alive():
            self.message_thread.start()

    def _stop_webhook_worker(self) -> None:
        self.stop_processing_messages = True
        if self.webhookTimer is not None:
            self.webhookTimer.cancel()
            self.webhookTimer = None

    def process_message(self):
        logging.info("Starting Netatmo webhook message processor")
        while not self.stop_processing_messages:
            self._worker_loop_ts = time.monotonic()
            try:
                message = self.msg_queue.get(timeout=5)
                if message is not None:
                    self._handle_webhook_message(message)
                    self._worker_loop_ts = time.monotonic()
            except Empty:
                continue
            except Exception as err:
                logging.error(f"Error processing webhook message: {err}")


class NetatmoWatchdogMixin:
    """Mixin adding external RESTART command and webhook-safe self-healing watchdog."""

    def _init_watchdog_state(
        self,
        check_interval: float = 30.0,
        op_timeout: float = 180.0,
        startup_grace: float = 300.0,
        max_restarts_per_hour: int = 3,
        healthy_reset_seconds: float = 600.0,
        restart_delay: float = 2.0,
        escalation_timeout: float = 15.0,
        state_file: Path = None,
    ) -> None:
        self._watchdog_check_interval = check_interval
        self._watchdog_op_timeout = op_timeout
        self._watchdog_startup_grace = startup_grace
        self._watchdog_max_restarts_per_hour = max_restarts_per_hour
        self._watchdog_healthy_reset_seconds = healthy_reset_seconds
        self._watchdog_restart_delay = restart_delay
        self._watchdog_escalation_timeout = escalation_timeout
        self._watchdog_state_file = (
            Path(state_file)
            if state_file is not None
            else (Path(__file__).resolve().parent / ".watchdog_restarts.json")
        )
        now = time.monotonic()
        self._watchdog_started_ts = now
        self._last_pg3_activity_ts = getattr(self, "_last_pg3_activity_ts", now)
        self._active_poll_started_ts = None
        self._active_op_name = None
        self._watchdog_stop_event = threading.Event()
        self._watchdog_thread = None
        self._watchdog_budget_cleared = False
        self._watchdog_cap_notified = False
        self._restart_lock = threading.Lock()
        self._restarting = False
        self._restart_timer = None
        self._escalation_timer = None

    def _start_watchdog(self) -> None:
        self._watchdog_stop_event.clear()
        now = time.monotonic()
        self._watchdog_started_ts = now
        self._last_pg3_activity_ts = now
        self._worker_loop_ts = now
        if self._watchdog_thread is None or not self._watchdog_thread.is_alive():
            self._watchdog_thread = Thread(
                target=self._watchdog_loop,
                name="NetatmoWatchdog",
                daemon=True,
            )
            self._watchdog_thread.start()

    def _stop_watchdog(self) -> None:
        self._watchdog_stop_event.set()
        if self._restart_timer is not None:
            self._restart_timer.cancel()
            self._restart_timer = None
        if self._escalation_timer is not None:
            self._escalation_timer.cancel()
            self._escalation_timer = None

    def _mark_poll_start(self, polltype: str) -> None:
        now = time.monotonic()
        self._last_pg3_activity_ts = now
        self._active_poll_started_ts = now
        self._active_op_name = f"systemPoll({polltype})"

    def _mark_poll_end(self) -> None:
        self._active_poll_started_ts = None
        self._active_op_name = None
        self._last_pg3_activity_ts = time.monotonic()

    def _get_pg3_short_poll(self) -> int:
        try:
            config = self.poly.getConfig()
            if isinstance(config, dict) and config.get("shortPoll") is not None:
                return int(config["shortPoll"])
        except Exception:
            pass
        return 300

    def _get_watchdog_timeout_override(self):
        params = getattr(getattr(self, "myNetatmo", None), "customParameters", None)
        if params is None or "WATCHDOG_TIMEOUT" not in params:
            return None
        raw = params["WATCHDOG_TIMEOUT"]
        if raw is None or str(raw).strip() == "":
            return None
        try:
            return float(str(raw).strip())
        except (TypeError, ValueError):
            return None

    def _is_watchdog_disabled(self) -> bool:
        override = self._get_watchdog_timeout_override()
        return override is not None and override <= 0

    def _get_missed_poll_timeout(self) -> float:
        override = self._get_watchdog_timeout_override()
        if override is not None:
            return 0.0 if override <= 0 else float(override)
        short_poll = self._get_pg3_short_poll()
        if short_poll <= 0:
            return 0.0
        return float(max(3 * short_poll, 900))

    def _load_watchdog_restarts(self, now_wall: float = None) -> list:
        if now_wall is None:
            now_wall = time.time()
        try:
            if not self._watchdog_state_file.exists():
                return []
            data = json.loads(self._watchdog_state_file.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                return []
            return [
                float(ts)
                for ts in data
                if isinstance(ts, (int, float)) and 0 <= (now_wall - float(ts)) < 3600
            ]
        except Exception:
            return []

    def _record_watchdog_restart(self, now_wall: float = None) -> list:
        if now_wall is None:
            now_wall = time.time()
        recent = self._load_watchdog_restarts(now_wall)
        recent.append(float(now_wall))
        try:
            self._watchdog_state_file.write_text(
                json.dumps(recent), encoding="utf-8"
            )
        except Exception as err:
            logging.warning(f"[WATCHDOG] Could not persist restart state: {err}")
        return recent

    def _clear_watchdog_restarts(self) -> None:
        try:
            if self._watchdog_state_file.exists():
                self._watchdog_state_file.unlink()
        except Exception:
            pass
        self._watchdog_cap_notified = False
        notices = getattr(getattr(self, "poly", None), "Notices", None)
        if notices is not None and "watchdog" in notices:
            notices.delete("watchdog")

    def _check_watchdog_once(self, now_mono: float = None, now_wall: float = None):
        if now_mono is None:
            now_mono = time.monotonic()
        if now_wall is None:
            now_wall = time.time()
        if self._restarting or self._is_watchdog_disabled():
            return None
        if not getattr(self, "nodeDefineDone", False):
            return None
        if (
            hasattr(self, "myNetatmo")
            and hasattr(self.myNetatmo, "authendicated")
            and not self.myNetatmo.authendicated()
        ):
            self._last_pg3_activity_ts = now_mono
            return None
        if (
            not self._watchdog_budget_cleared
            and (now_mono - self._watchdog_started_ts)
            >= self._watchdog_healthy_reset_seconds
        ):
            self._clear_watchdog_restarts()
            self._watchdog_budget_cleared = True
        if (now_mono - self._watchdog_started_ts) < self._watchdog_startup_grace:
            return None

        # 1. Stuck in-flight poll
        if (
            self._active_poll_started_ts is not None
            and (now_mono - self._active_poll_started_ts) > self._watchdog_op_timeout
        ):
            elapsed = int(now_mono - self._active_poll_started_ts)
            return f"{self._active_op_name or 'systemPoll'} stuck for {elapsed}s"

        # 2. Dead or stuck webhook worker thread (independent of webhook arrival)
        msg_thread = getattr(self, "message_thread", None)
        if msg_thread is not None and not getattr(
            self, "stop_processing_messages", False
        ):
            if not msg_thread.is_alive():
                return "Webhook worker thread died unexpectedly"
            worker_ts = getattr(self, "_worker_loop_ts", None)
            if worker_ts is not None and (now_mono - worker_ts) > self._watchdog_op_timeout:
                elapsed = int(now_mono - worker_ts)
                return f"Webhook worker thread unresponsive for {elapsed}s"

        # 3. Missed PG3x polls (uses dynamic shortPoll; webhooks are bonus positive signal only)
        missed_poll_timeout = self._get_missed_poll_timeout()
        if missed_poll_timeout > 0 and (
            now_mono - self._last_pg3_activity_ts
        ) > missed_poll_timeout:
            elapsed = int(now_mono - self._last_pg3_activity_ts)
            return f"No PG3x poll activity for {elapsed}s (threshold {int(missed_poll_timeout)}s)"

        return None

    def _handle_watchdog_trigger(self, reason: str, now_wall: float = None) -> bool:
        recent = self._load_watchdog_restarts(now_wall)
        if len(recent) >= self._watchdog_max_restarts_per_hour:
            logging.error(
                f"[WATCHDOG] Restart cap reached ({len(recent)}/{self._watchdog_max_restarts_per_hour} "
                f"in past hour); not restarting for: {reason}"
            )
            if not self._watchdog_cap_notified:
                notices = getattr(getattr(self, "poly", None), "Notices", None)
                if notices is not None:
                    notices["watchdog"] = (
                        f"Watchdog paused after {self._watchdog_max_restarts_per_hour} restarts "
                        f"in 1 hour ({reason}). Check logs and restart manually."
                    )
                self._watchdog_cap_notified = True
            return False

        self._record_watchdog_restart(now_wall)
        logging.error(f"[WATCHDOG] Triggering plugin restart: {reason}")
        return self._schedule_restart(
            reason=f"watchdog: {reason}", escalate_on_hang=True
        )

    def _watchdog_loop(self) -> None:
        while not self._watchdog_stop_event.wait(self._watchdog_check_interval):
            try:
                reason = self._check_watchdog_once()
                if reason:
                    self._handle_watchdog_trigger(reason)
            except Exception as err:
                logging.error(f"[WATCHDOG] Error in watchdog loop: {err}")

    def restart(self, command=None) -> bool:
        logging.info("[RESTART] Restart Plugin command received")
        self._clear_watchdog_restarts()
        return self._schedule_restart(
            reason="IoX RESTART command", escalate_on_hang=False
        )

    def _schedule_restart(self, reason: str, escalate_on_hang: bool = False) -> bool:
        with self._restart_lock:
            if self._restarting:
                logging.info(
                    f"[RESTART] Restart already scheduled; ignoring request ({reason})"
                )
                return False
            self._restarting = True
        self._watchdog_stop_event.set()
        timer = threading.Timer(
            self._watchdog_restart_delay,
            self._execute_restart,
            args=(reason, escalate_on_hang),
        )
        timer.daemon = True
        self._restart_timer = timer
        timer.start()
        return True

    def _execute_restart(self, reason: str, escalate_on_hang: bool = False) -> None:
        logging.warning(f"[RESTART] Executing plugin restart ({reason})")
        restarter = getattr(getattr(self, "poly", None), "restart", None)
        if callable(restarter):
            if escalate_on_hang and self._watchdog_escalation_timeout > 0:
                esc_timer = threading.Timer(
                    self._watchdog_escalation_timeout,
                    self._execv_restart,
                    args=(f"escalation after poly.restart timeout: {reason}",),
                )
                esc_timer.daemon = True
                self._escalation_timer = esc_timer
                esc_timer.start()
            try:
                restarter()
            except Exception as err:
                logging.error(
                    f"[RESTART] poly.restart() failed ({err}); falling back to os.execv"
                )
                self._execv_restart(reason)
        else:
            self._execv_restart(reason)

    def _execv_restart(self, reason: str) -> None:
        logging.warning(f"[RESTART] Replacing process via os.execv ({reason})")
        stopper = getattr(self, "_stop_webhook_worker", None)
        if callable(stopper):
            try:
                stopper()
            except Exception:
                pass
        for stream in (sys.stdout, sys.stderr):
            try:
                if stream is not None:
                    stream.flush()
            except Exception:
                pass
        try:
            for handler in getattr(logging, "handlers", ()):
                try:
                    handler.flush()
                except Exception:
                    pass
        except Exception:
            pass
        os.execv(sys.executable, [sys.executable] + sys.argv)

