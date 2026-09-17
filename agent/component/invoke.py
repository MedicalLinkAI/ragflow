#
#  Copyright 2024 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
import hashlib
import json
import logging
import os
import random
import re
import time
from abc import ABC
from urllib.parse import urlparse

import requests

from agent.component.base import ComponentBase, ComponentParamBase
from common.connection_utils import timeout
from deepdoc.parser import HtmlParser


def _merge_headers(custom_headers, static_headers):
    merged = {}
    if isinstance(static_headers, dict):
        merged.update(static_headers)
    if isinstance(custom_headers, dict):
        merged.update(custom_headers)
    return merged


def _http_error_message(response, *, sync_request: bool = False) -> str:
    code = f"SYNC_HTTP_{response.status_code}" if sync_request else f"HTTP {response.status_code}"
    return f"{code}: {response.reason or 'request failed'}"


def _response_diagnostics(response) -> tuple[int, str]:
    body = (response.text or "").encode("utf-8", "replace")
    return len(body), hashlib.sha256(body).hexdigest()[:16]


def _is_retryable_http_status(status_code: int) -> bool:
    return status_code in {408, 425, 429} or 500 <= status_code <= 599


def _is_medlink_sync_request(url: str, args: dict) -> bool:
    path = urlparse(url).path.rstrip("/")
    return path.endswith("/api/v1/sync/chunks") and isinstance(args.get("chunks"), list)


def _request_is_retry_safe(method: str, headers: dict) -> bool:
    if method in {"get", "put"}:
        return True
    if method != "post":
        return False
    return any(str(key).lower() == "idempotency-key" and bool(value) for key, value in headers.items())


def _retry_delay(response, attempt: int, base_delay: float) -> float:
    if response is not None:
        retry_after = response.headers.get("Retry-After") if response.headers else None
        if retry_after is not None:
            try:
                return max(float(retry_after), 0.0)
            except (TypeError, ValueError):
                pass
    base_delay = max(float(base_delay), 0.0)
    backoff = base_delay * (2 ** attempt)
    return backoff + random.uniform(0.0, base_delay * 0.25)


def _validate_medlink_sync_response(response, submitted_count: int) -> str | None:
    try:
        payload = json.loads(response.text)
    except (json.JSONDecodeError, TypeError):
        return "SYNC_INVALID_RESPONSE: response body is not valid JSON"
    if not isinstance(payload, dict):
        return "SYNC_INVALID_RESPONSE: response body must be a JSON object"

    status = payload.get("status")
    failed = payload.get("failed")
    synced_chunks = payload.get("synced_chunks")
    if not isinstance(failed, list):
        return "SYNC_INVALID_RESPONSE: failed must be a JSON array"
    if status != "ok" or failed:
        return f"SYNC_APPLICATION_FAILURE: status={status!r}, failed_count={len(failed)}"
    if not isinstance(synced_chunks, int) or isinstance(synced_chunks, bool):
        return "SYNC_INVALID_RESPONSE: synced_chunks must be an integer"
    if synced_chunks != submitted_count:
        return f"SYNC_COUNT_MISMATCH: submitted={submitted_count}, synced={synced_chunks}"
    return None


class InvokeParam(ComponentParamBase):
    """
    Define the Crawler component parameters.
    """

    def __init__(self):
        super().__init__()
        self.proxy = None
        self.headers = ""
        self.method = "get"
        self.variables = []
        self.url = ""
        self.timeout = 60
        self.clean_html = False
        self.datatype = "json"  # New parameter to determine data posting type
        # None keeps legacy body-pass-through except for the MedLink sync
        # contract, which is detected from its stable endpoint and payload.
        self.fail_on_http_error = None

    def check(self):
        self.check_valid_value(self.method.lower(), "Type of content from the crawler", ["get", "post", "put"])
        self.check_empty(self.url, "End point URL")
        self.check_positive_integer(self.timeout, "Timeout time in second")
        self.check_boolean(self.clean_html, "Clean HTML")
        self.check_valid_value(self.datatype.lower(), "Data post type", ["json", "formdata"])  # Check for valid datapost value


class Invoke(ComponentBase, ABC):
    component_name = "Invoke"

    def get_input_form(self) -> dict[str, dict]:
        res = {}
        for item in self._param.variables or []:
            if not isinstance(item, dict):
                continue
            ref = (item.get("ref") or "").strip()
            if not ref or ref in res:
                continue

            elements = self.get_input_elements_from_text("{" + ref + "}")
            element = elements.get(ref, {})
            res[ref] = {
                "type": "line",
                "name": element.get("name") or item.get("key") or ref,
            }
        return res

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 3)))
    def _invoke(self, **kwargs):
        if self.check_if_canceled("Invoke processing"):
            return

        args = {}
        for para in self._param.variables:
            if para.get("value"):
                args[para["key"]] = para["value"]
            elif para.get("ref") in kwargs:
                args[para["key"]] = kwargs[para["ref"]]
                self.set_input_value(para["ref"], kwargs[para["ref"]])
            else:
                args[para["key"]] = self._canvas.get_variable_value(para["ref"])
                self.set_input_value(para["ref"], args[para["key"]])

        url = self._param.url.strip()

        def replace_variable(match):
            var_name = match.group(1)
            try:
                value = self._canvas.get_variable_value(var_name)
                return str(value or "")
            except Exception:
                return ""

        variable_pattern = r"\{([a-zA-Z_][a-zA-Z0-9_.@-]*)\}"

        # {base_url} or {component_id@variable_name}
        url = re.sub(variable_pattern, replace_variable, url)

        if url.find("http") != 0:
            url = "http://" + url

        method = self._param.method.lower()
        headers = {}
        if self._param.headers:
            try:
                parsed_headers = json.loads(self._param.headers)
            except json.JSONDecodeError as e:
                logging.warning(
                    "Invoke headers are not valid JSON, ignoring headers. raw=%r error=%s",
                    self._param.headers,
                    e,
                )
                parsed_headers = {}
            if not isinstance(parsed_headers, dict):
                logging.warning(
                    "Invoke headers JSON is of type %s, expected an object; ignoring headers.",
                    type(parsed_headers).__name__,
                )
                parsed_headers = {}
            headers = parsed_headers
        headers = _merge_headers(getattr(self._param, "custom_header", None), headers)
        for key, value in list(headers.items()):
            if isinstance(value, str):
                headers[key] = re.sub(variable_pattern, replace_variable, value)
        proxies = None
        if re.sub(r"https?:?/?/?", "", self._param.proxy):
            proxies = {"http": self._param.proxy, "https": self._param.proxy}

        sync_request = _is_medlink_sync_request(url, args)
        configured_strictness = getattr(self._param, "fail_on_http_error", None)
        strict_http_errors = configured_strictness if isinstance(configured_strictness, bool) else sync_request
        retry_safe = _request_is_retry_safe(method, headers)
        last_error = ""
        attempts = self._param.max_retries + 1
        for attempt in range(attempts):
            if self.check_if_canceled("Invoke processing"):
                return

            try:
                if method == "get":
                    response = requests.get(url=url, params=args, headers=headers, proxies=proxies, timeout=self._param.timeout)

                if method == "put":
                    if self._param.datatype.lower() == "json":
                        response = requests.put(url=url, json=args, headers=headers, proxies=proxies, timeout=self._param.timeout)
                    else:
                        response = requests.put(url=url, data=args, headers=headers, proxies=proxies, timeout=self._param.timeout)

                if method == "post":
                    if self._param.datatype.lower() == "json":
                        response = requests.post(url=url, json=args, headers=headers, proxies=proxies, timeout=self._param.timeout)
                    else:
                        response = requests.post(url=url, data=args, headers=headers, proxies=proxies, timeout=self._param.timeout)

                if strict_http_errors and not 200 <= response.status_code <= 299:
                    error_message = _http_error_message(response, sync_request=sync_request)
                    body_bytes, body_hash = _response_diagnostics(response)
                    logging.warning(
                        "Invoke HTTP failure attempt=%s/%s status=%s retryable=%s retry_safe=%s body_bytes=%s body_sha256=%s",
                        attempt + 1,
                        attempts,
                        response.status_code,
                        _is_retryable_http_status(response.status_code),
                        retry_safe,
                        body_bytes,
                        body_hash,
                    )
                    if _is_retryable_http_status(response.status_code) and retry_safe and attempt + 1 < attempts:
                        time.sleep(_retry_delay(response, attempt, self._param.delay_after_error))
                        last_error = error_message
                        continue
                    self.set_output("_ERROR", error_message)
                    return f"Http request error: {error_message}"

                if sync_request:
                    sync_error = _validate_medlink_sync_response(response, len(args["chunks"]))
                    if sync_error:
                        body_bytes, body_hash = _response_diagnostics(response)
                        logging.error(
                            "Invoke MedLink sync contract failure error=%s body_bytes=%s body_sha256=%s",
                            sync_error,
                            body_bytes,
                            body_hash,
                        )
                        self.set_output("_ERROR", sync_error)
                        return f"Http request error: {sync_error}"

                if self._param.clean_html:
                    sections = HtmlParser()(None, response.content)
                    self.set_output("result", "\n".join(sections))
                else:
                    self.set_output("result", response.text)

                return self.output("result")
            except Exception as e:
                if self.check_if_canceled("Invoke processing"):
                    return

                error_code = "SYNC_TRANSPORT_ERROR" if sync_request else "HTTP_TRANSPORT_ERROR"
                last_error = f"{error_code}: {type(e).__name__}"
                logging.exception("Invoke transport error attempt=%s/%s", attempt + 1, attempts)
                if retry_safe and attempt + 1 < attempts:
                    time.sleep(_retry_delay(None, attempt, self._param.delay_after_error))
                    continue
                self.set_output("_ERROR", last_error)
                return f"Http request error: {last_error}"

        if last_error:
            self.set_output("_ERROR", last_error)
            return f"Http request error: {last_error}"

        assert False, self.output()

    def thoughts(self) -> str:
        return "Waiting for the server respond..."
