#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "playwright>=1.40.0",
# ]
# ///
"""
Automated CLI and Local Web UI to report illegal parking and missed trash/recycling
pickups to Pittsburgh 311:
https://pittsburghpa.my.site.com/311/s/
"""

from __future__ import annotations

import argparse
import base64
import http.cookiejar
import json
import mimetypes
import os
import re
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlencode, urlparse
from zoneinfo import ZoneInfo

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

BASE_URL = "https://pittsburghpa.my.site.com"
SITE_URL = f"{BASE_URL}/311/s/"
VF_PAGE_URL = f"{BASE_URL}/311/Incap311CZ__esriMapVF"
AURA_URL = f"{BASE_URL}/311/s/sfsites/aura"
APEX_REMOTE_URL = f"{BASE_URL}/311/apexremote"
SERVICE_CODE = "ILGLPARK"
MISSED_PICKUP_SERVICE_CODE = "MSSDPICKUP"
SERVICE_PARKING = "parking"
SERVICE_MISSED_PICKUP = "missed-pickup"
MISSED_PICKUP_TYPES = (
    "Refuse",
    "Recycling",
    "Bulk",
    "Yard Debris/Grass/Leaves",
)
PICKUP_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Not Sure")
CONTAINER_TYPES = ("Bins", "Bags", "Loose")
YES_NO_UNSURE = ("Yes", "No", "Unsure")
YES_NO = ("Yes", "No")
BULK_ITEM_COUNTS = ("1", "2", "More than 2")
YARD_SPECIAL_OPTIONS = ("Yes - Spring", "Yes - Fall", "No")
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
)
PITTSBURGH_TZ = ZoneInfo("America/New_York")
DEFAULT_CHROME_MAC = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
DEFAULT_PRESETS_PATH = Path(__file__).resolve().parent / "presets.json"
DEFAULT_LOCAL_PRESETS_PATH = Path(__file__).resolve().parent / "presets.local.json"

_SUBMIT_LOCK = threading.Lock()


def _read_raw_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"contact": {}, "presets": {}, "missed_pickup_defaults": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"contact": {}, "presets": {}, "missed_pickup_defaults": {}}
        return {
            "contact": data.get("contact") if isinstance(data.get("contact"), dict) else {},
            "presets": data.get("presets") if isinstance(data.get("presets"), dict) else {},
            "missed_pickup_defaults": (
                data.get("missed_pickup_defaults")
                if isinstance(data.get("missed_pickup_defaults"), dict)
                else {}
            ),
        }
    except Exception as exc:
        print(f"Warning: could not read config from {path}: {exc}", file=sys.stderr)
        return {"contact": {}, "presets": {}, "missed_pickup_defaults": {}}


def get_local_presets_path(path: Path = DEFAULT_PRESETS_PATH) -> Path:
    if path.resolve() == DEFAULT_PRESETS_PATH.resolve():
        return DEFAULT_LOCAL_PRESETS_PATH
    return path.with_name(f"{path.stem}.local{path.suffix}")


def load_config(path: Path = DEFAULT_PRESETS_PATH) -> dict[str, Any]:
    base = _read_raw_config(path)
    local_path = get_local_presets_path(path)
    local = (
        _read_raw_config(local_path)
        if local_path != path
        else {"contact": {}, "presets": {}, "missed_pickup_defaults": {}}
    )

    merged_contact: dict[str, Any] = {}
    for k in ("first_name", "last_name", "email", "phone"):
        val = local["contact"].get(k)
        if not val:
            val = base["contact"].get(k)
        merged_contact[k] = val or None

    merged_presets = dict(base["presets"])
    merged_presets.update(local["presets"])

    merged_missed_defaults = dict(base["missed_pickup_defaults"])
    for k, v in local["missed_pickup_defaults"].items():
        if v is not None:
            merged_missed_defaults[k] = v

    return {
        "contact": merged_contact,
        "presets": merged_presets,
        "missed_pickup_defaults": merged_missed_defaults,
    }


def save_contact_config(contact: dict[str, Any], path: Path = DEFAULT_PRESETS_PATH) -> Path:
    """Save personal contact details to the gitignored presets.local.json file."""
    local_path = get_local_presets_path(path)
    local = _read_raw_config(local_path)
    local["contact"] = {
        "first_name": contact.get("first_name") or None,
        "last_name": contact.get("last_name") or None,
        "email": contact.get("email") or None,
        "phone": contact.get("phone") or None,
    }
    if not local["missed_pickup_defaults"]:
        local.pop("missed_pickup_defaults", None)
    local_path.write_text(json.dumps(local, indent=2) + "\n", encoding="utf-8")
    return local_path


def save_presets_config(presets: dict[str, Any], path: Path = DEFAULT_PRESETS_PATH) -> None:
    """Save spot presets to presets.json while keeping presets.json contact fields redacted."""
    base = _read_raw_config(path)
    out: dict[str, Any] = {
        "contact": {
            "first_name": base["contact"].get("first_name") or None,
            "last_name": base["contact"].get("last_name") or None,
            "email": base["contact"].get("email") or None,
            "phone": base["contact"].get("phone") or None,
        },
        "presets": presets or {},
    }
    if base["missed_pickup_defaults"]:
        out["missed_pickup_defaults"] = base["missed_pickup_defaults"]
    path.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")


def find_browser_executable(custom_path: str | None = None) -> str | None:
    if custom_path:
        return custom_path
    if os.path.exists(DEFAULT_CHROME_MAC):
        return DEFAULT_CHROME_MAC
    return None


def wait_for_spinners_hidden(page: Page, timeout: int = 25000) -> None:
    """Wait until any active loading spinner overlays inside the modal disappear."""
    spinners = page.locator("c-web-spinner div.centred-overlay")
    count = spinners.count()
    for i in range(count):
        try:
            spinners.nth(i).wait_for(state="hidden", timeout=timeout)
        except PlaywrightTimeoutError:
            pass


def choose_best_address_suggestion(suggestions: list[str], query: str) -> int:
    """
    Pick the best matching address from the GIS suggestion list.
    Prefers standard street addresses (e.g. '414 GRANT ST, 15219') over parcel-prefixed
    entries (e.g. '2-J-2, 414 GRANT ST, PITTSBURGH, PA, 15219') when available.
    """
    parcel_pattern = re.compile(r"^\d+-[A-Z0-9]+-\d+\s*,", re.IGNORECASE)
    non_parcel_indices = [
        i for i, text in enumerate(suggestions) if not parcel_pattern.match(text.strip())
    ]
    if non_parcel_indices:
        return non_parcel_indices[0]
    return 0


def fill_text_question(page: Page, data_code: str, value: str) -> None:
    """Fill a single-line text question (c-base-input-new) and trigger blur to register the answer."""
    inp = page.locator(f'div[data-code="{data_code}"] input').first
    inp.wait_for(state="visible", timeout=10000)
    inp.fill(value)
    inp.blur()


def fill_textarea_question(page: Page, data_code: str, value: str) -> None:
    """Fill a multi-line textarea question (c-web-que-text-area)."""
    ta = page.locator(f'div[data-code="{data_code}"] textarea').first
    ta.wait_for(state="visible", timeout=10000)
    ta.fill(value)
    ta.blur()


def select_radio_question(page: Page, data_code: str, option_value: str) -> None:
    """Select an inline radio button option by its data-id attribute."""
    radio = page.locator(
        f'div[data-code="{data_code}"] input[type="radio"][data-id="{option_value}"]'
    ).first
    radio.wait_for(state="attached", timeout=10000)
    radio.click()


def select_dropdown_question(page: Page, data_code: str, option_value: str) -> None:
    """Select an option from a single-value dropdown question."""
    sel = page.locator(f'div[data-code="{data_code}"] select').first
    sel.wait_for(state="visible", timeout=10000)
    sel.select_option(option_value)


def select_multivalue_question(page: Page, data_code: str, option_values: list[str]) -> None:
    """Select one or more options in a multivaluelist checkbox question."""
    container = page.locator(f'div[data-code="{data_code}"]').first
    container.wait_for(state="visible", timeout=10000)
    for val in option_values:
        container.get_by_text(val, exact=True).first.click()


def normalize_phone_digits(phone: str) -> str:
    """Extract 10-digit US phone number for the PGH 311 phone input."""
    digits = re.sub(r"\D", "", phone)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        raise ValueError(
            f"Phone number must contain 10 digits (got '{phone}'). Example: 412-555-1234"
        )
    return digits


def format_phone_for_311(digits: str) -> str:
    return f"+1 ({digits[0:3]}) {digits[3:6]}-{digits[6:10]}"


def resolve_report_day_time(
    day_of_week: str | None, time_of_day: str | None
) -> tuple[str, str]:
    now = datetime.now(PITTSBURGH_TZ)

    def is_missing(value: str | None) -> bool:
        return value is None or not str(value).strip() or str(value).strip().lower() == "n/a"

    resolved_day = now.strftime("%A") if is_missing(day_of_week) else str(day_of_week)
    resolved_time = (
        now.strftime("%I:%M %p").lstrip("0")
        if is_missing(time_of_day)
        else str(time_of_day)
    )
    return resolved_day, resolved_time


def normalize_service(service: str | None) -> str:
    if not service:
        return SERVICE_PARKING
    key = str(service).strip().lower().replace("_", "-")
    if key in {"parking", "illegal-parking", "ilglpark"}:
        return SERVICE_PARKING
    if key in {"missed-pickup", "missed-trash", "trash", "refuse", "mssdpickup"}:
        return SERVICE_MISSED_PICKUP
    raise ValueError(
        f"Invalid service '{service}'. Valid values: {SERVICE_PARKING}, {SERVICE_MISSED_PICKUP}"
    )


def resolve_pickup_day(pickup_day: str | None) -> str:
    if pickup_day is None or not str(pickup_day).strip() or str(pickup_day).strip().lower() == "n/a":
        weekday = datetime.now(PITTSBURGH_TZ).strftime("%A")
        return weekday if weekday in PICKUP_DAYS else "Not Sure"
    cleaned = str(pickup_day).strip().lower()
    for valid in PICKUP_DAYS:
        if valid.lower() == cleaned:
            return valid
    raise ValueError(
        f"Invalid pickup day '{pickup_day}'. Valid values: {', '.join(PICKUP_DAYS)}"
    )


def normalize_container_types(containers: list[str] | str | None) -> list[str]:
    if containers is None:
        return ["Bins"]
    raw_items: list[str] = []
    if isinstance(containers, str):
        raw_items = [p.strip() for p in containers.split(",") if p.strip()]
    else:
        for item in containers:
            raw_items.extend(p.strip() for p in str(item).split(",") if p.strip())
    if not raw_items:
        return ["Bins"]
    normalized: list[str] = []
    for item in raw_items:
        match = next((v for v in CONTAINER_TYPES if v.lower() == item.lower()), None)
        if not match:
            raise ValueError(
                f"Invalid container type '{item}'. Valid values: {', '.join(CONTAINER_TYPES)}"
            )
        if match not in normalized:
            normalized.append(match)
    return normalized


def _validate_choice(value: str, valid: tuple[str, ...], label: str) -> str:
    match = next((v for v in valid if v.lower() == str(value).strip().lower()), None)
    if not match:
        raise ValueError(f"Invalid {label} '{value}'. Valid values: {', '.join(valid)}")
    return match


def _build_missed_pickup_attributes(
    pickup_type: str = "Refuse",
    pickup_day: str | None = None,
    container_types: list[str] | str | None = None,
    bins_over_35_gal: str = "No",
    bulk_on_pickup_day: str = "Yes",
    bulk_item_count: str = "1",
    bulk_description: str | None = None,
    yard_special_pickup: str = "No",
    yard_bagged_or_bundled: str = "Yes",
    yard_bag_count: str = "1",
    service_attributes: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    resolved_type = _validate_choice(pickup_type, MISSED_PICKUP_TYPES, "pickup type")
    attributes: dict[str, Any] = {"01PL-MISSPUTYPE": resolved_type}
    resolved_meta: dict[str, Any] = {"pickup_type": resolved_type}

    if resolved_type == "Refuse":
        day = resolve_pickup_day(pickup_day)
        containers = normalize_container_types(container_types)
        over_35 = _validate_choice(bins_over_35_gal, YES_NO_UNSURE, "bins_over_35_gal")
        attributes["01PL-REFPICKDAY"] = day
        attributes["01PL-REFBINBAG"] = containers
        attributes["01PL-REFBINSIZE"] = over_35
        resolved_meta.update(
            {"pickup_day": day, "container_types": containers, "bins_over_35_gal": over_35}
        )
    elif resolved_type == "Recycling":
        day = resolve_pickup_day(pickup_day)
        containers = normalize_container_types(container_types)
        over_35 = _validate_choice(bins_over_35_gal, YES_NO_UNSURE, "bins_over_35_gal")
        attributes["01PL-RECPICKDAY"] = day
        attributes["01PL-RECBINBAG"] = containers
        attributes["01PL-RECBINSIZE"] = over_35
        resolved_meta.update(
            {"pickup_day": day, "container_types": containers, "bins_over_35_gal": over_35}
        )
    elif resolved_type == "Bulk":
        on_day = _validate_choice(bulk_on_pickup_day, YES_NO, "bulk_on_pickup_day")
        count = _validate_choice(bulk_item_count, BULK_ITEM_COUNTS, "bulk_item_count")
        desc = (bulk_description or "").strip()
        if not desc:
            raise ValueError(
                "A description of the bulk items is required for Bulk missed pick up "
                "(pass a description or --bulk-description)."
            )
        attributes["01PL-BULPICKDAY"] = on_day
        attributes["01PL-BULITEMCNT"] = count
        attributes["01TX-BULKDESCRP"] = desc
        resolved_meta.update(
            {
                "bulk_on_pickup_day": on_day,
                "bulk_item_count": count,
                "bulk_description": desc,
            }
        )
    elif resolved_type == "Yard Debris/Grass/Leaves":
        special = _validate_choice(yard_special_pickup, YARD_SPECIAL_OPTIONS, "yard_special_pickup")
        day = resolve_pickup_day(pickup_day)
        bagged = _validate_choice(yard_bagged_or_bundled, YES_NO, "yard_bagged_or_bundled")
        bag_count = str(yard_bag_count or "1").strip() or "1"
        attributes["01PL-YRDSPRFALL"] = special
        attributes["01PL-YRDPICKDAY"] = day
        attributes["01PL-YRDBAGBUN"] = bagged
        attributes["01TX-YRDBAGCNT"] = bag_count
        resolved_meta.update(
            {
                "yard_special_pickup": special,
                "pickup_day": day,
                "yard_bagged_or_bundled": bagged,
                "yard_bag_count": bag_count,
            }
        )

    if service_attributes:
        attr_by_code = {a.get("code"): a for a in service_attributes if isinstance(a, dict)}
        for code, val in attributes.items():
            meta = attr_by_code.get(code)
            if not meta or not meta.get("values"):
                continue
            valid_keys = [v.get("key") for v in meta["values"] if v.get("key") is not None]
            if not valid_keys:
                continue
            if isinstance(val, list):
                for item in val:
                    if item not in valid_keys:
                        raise ValueError(
                            f"Invalid value '{item}' for {code}. Valid values: {', '.join(valid_keys)}"
                        )
            elif val not in valid_keys:
                raise ValueError(
                    f"Invalid value '{val}' for {code}. Valid values: {', '.join(valid_keys)}"
                )

    return attributes, resolved_meta


def _json_compact(data: Any) -> str:
    return json.dumps(data, separators=(",", ":"))


def _extract_balanced_json(text: str, start: int) -> str:
    if start < 0 or start >= len(text) or text[start] != "{":
        raise ValueError("Could not locate JSON object in response")
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise ValueError("Unterminated JSON object in response")


def _decode_aura_payload(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("*/"):
        text = text[2:]
    if text.endswith("/*ERROR*/"):
        text = text[: -len("/*ERROR*/")]
    return json.loads(text)


class Pgh311DirectClient:
    """Small HTTP client for PGH 311's Salesforce Aura / Visualforce endpoints."""

    def __init__(self) -> None:
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookie_jar)
        )
        self.request_counter = 0
        self.aura_context: dict[str, Any] | None = None
        self.vf_context: dict[str, Any] | None = None

    def bootstrap(self) -> None:
        html = self._get_text(SITE_URL)
        context_match = re.search(r"sfsites/l/([^/]+)/resources\.js", html)
        if not context_match:
            raise RuntimeError("Could not extract Salesforce Aura bootstrap context")
        raw_context = json.loads(unquote(context_match.group(1)))
        self.aura_context = {
            "mode": raw_context["mode"],
            "fwuid": raw_context["fwuid"],
            "app": raw_context["app"],
            "loaded": raw_context["loaded"],
            "dn": [],
            "globals": {},
            "uad": True,
        }

        vf_html = self._get_text(VF_PAGE_URL)
        marker = "Visualforce.remoting.Manager.add(new $VFRM.RemotingProviderImpl("
        marker_idx = vf_html.find(marker)
        if marker_idx < 0:
            raise RuntimeError("Could not extract Visualforce remoting context")
        provider = json.loads(
            _extract_balanced_json(vf_html, vf_html.find("{", marker_idx))
        )
        action = provider["actions"]["Incap311CZ.Base311CZ_JSOperationWrapper"]["ms"][0]
        self.vf_context = {
            "csrf": action["csrf"],
            "vid": provider["vf"]["vid"],
            "ns": action["ns"],
            "ver": int(action["ver"]),
            "authorization": action["authorization"],
        }

    def _get_text(self, url: str) -> str:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        return self._open(request).read().decode("utf-8", errors="replace")

    def _open(self, request: urllib.request.Request):
        try:
            return self.opener.open(request, timeout=30)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(
                f"HTTP {exc.code} from {request.full_url}: {body}"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Could not reach {request.full_url}: {exc}") from exc

    def _ensure_bootstrapped(self) -> None:
        if not self.aura_context or not self.vf_context:
            self.bootstrap()

    def aura_remote(
        self,
        wrapper_method: str,
        remote_method: str,
        params: list[Any],
    ) -> Any:
        self._ensure_bootstrapped()
        self.request_counter += 1
        message = {
            "actions": [
                {
                    "id": f"{self.request_counter};a",
                    "descriptor": "aura://ApexActionController/ACTION$execute",
                    "callingDescriptor": "UNKNOWN",
                    "params": {
                        "namespace": "Incap311CZ",
                        "classname": "Base311CZ_Service_Wrapper",
                        "method": wrapper_method,
                        "params": {
                            "method": remote_method,
                            "params": _json_compact(params),
                        },
                        "cacheable": False,
                        "isContinuation": False,
                    },
                }
            ]
        }
        post_data = urlencode(
            {
                "message": _json_compact(message),
                "aura.context": _json_compact(self.aura_context),
                "aura.pageURI": "/311/s/",
                "aura.token": "null",
            }
        ).encode("utf-8")
        url = f"{AURA_URL}?r={self.request_counter}&aura.ApexAction.execute=1"
        request = urllib.request.Request(
            url,
            data=post_data,
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Origin": BASE_URL,
                "Referer": SITE_URL,
                "X-SFDC-LDS-Endpoints": (
                    "ApexActionController.execute:Base311CZ_Service_Wrapper."
                    f"{wrapper_method}"
                ),
            },
        )
        response = _decode_aura_payload(
            self._open(request).read().decode("utf-8", errors="replace")
        )
        if "actions" not in response:
            message_text = (
                response.get("exceptionMessage")
                or response.get("event", {}).get("attributes", {}).get("values", {}).get("message")
                or str(response)[:500]
            )
            raise RuntimeError(f"Aura request failed: {message_text}")
        action = response["actions"][0]
        if action.get("state") != "SUCCESS":
            errors = action.get("error") or []
            message_text = "; ".join(
                str(e.get("message") or e) for e in errors if isinstance(e, dict) or e
            ) or str(errors)
            raise RuntimeError(f"{remote_method} failed: {message_text}")
        value = action.get("returnValue", {}).get("returnValue")
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value
        return value

    def vf_remote(self, remote_method: str, params: list[Any]) -> Any:
        self._ensure_bootstrapped()
        body = {
            "action": "Incap311CZ.Base311CZ_JSOperationWrapper",
            "method": "handleRemote",
            "data": [remote_method, _json_compact(params)],
            "type": "rpc",
            "tid": 2,
            "ctx": self.vf_context,
        }
        request = urllib.request.Request(
            APEX_REMOTE_URL,
            data=_json_compact(body).encode("utf-8"),
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": "application/json",
                "Origin": BASE_URL,
                "Referer": VF_PAGE_URL,
            },
        )
        response = json.loads(self._open(request).read().decode("utf-8"))
        result = response[0] if isinstance(response, list) and response else response
        if not isinstance(result, dict) or result.get("statusCode") != 200:
            raise RuntimeError(f"Visualforce {remote_method} failed: {result}")
        value = result.get("result")
        return json.loads(value) if isinstance(value, str) else value

    def fetch_addresses(self, address: str) -> list[dict[str, Any]]:
        results = self.vf_remote(
            "fetchAddress",
            [
                {
                    "location_endpoint": None,
                    "address_string": address,
                    "magic_key": None,
                    "language": "EN",
                }
            ],
        )
        if not isinstance(results, list):
            raise RuntimeError(f"Unexpected address lookup response: {results}")
        return results

    def get_geolayers(self, address_record: dict[str, Any]) -> Any:
        return self.aura_remote(
            "handleRemote",
            "getgeolayers",
            [
                {
                    "location_endpoint": None,
                    "lat": str(address_record["lat"]),
                    "lng": str(address_record["long"]),
                    "language": "EN",
                    "additionalOpParams": address_record,
                }
            ],
        )

    def get_service_type(self, service_code: str = SERVICE_CODE) -> dict[str, Any]:
        service = self.aura_remote(
            "handleRemoteWithoutCache",
            "getServiceTypeByCode",
            [{"serviceCode": service_code, "for_status": False, "language": "EN"}],
        )
        if not isinstance(service, dict):
            raise RuntimeError(f"Unexpected service configuration response: {service}")
        return service

    def get_file_upload_data(self) -> dict[str, Any]:
        data = self.aura_remote("handleRemote", "getFileUploadData", [{}])
        if not isinstance(data, dict):
            raise RuntimeError(f"Unexpected file upload configuration response: {data}")
        return data

    def get_311_settings(self) -> dict[str, Any]:
        settings = self.aura_remote("handleRemote", "get311Settings", [{}])
        if not isinstance(settings, dict):
            raise RuntimeError(f"Unexpected 311 settings response: {settings}")
        return settings

    def get_origin_ip(self, settings: dict[str, Any]) -> str | None:
        if str(settings.get("Capture_IP") or "").lower() != "true":
            return None
        community_url = str(settings.get("Community_Url") or f"{BASE_URL}/311")
        endpoint = community_url.replace("/s/", "/").rstrip("/") + (
            "/services/apexrest/Incap311CZ/userip"
        )
        value = json.loads(self._get_text(endpoint))
        return str(value) if value else None

    def upload_photo(self, path: Path, upload_data: dict[str, Any]) -> str:
        metadata = upload_data.get("custom_metadata") or {}
        settings = metadata.get("FileLInk__Filelink_Setting__mdt") or []
        endpoints = metadata.get("FileLInk__File_Upload_Setting__mdt") or []
        endpoint = next(
            (e for e in endpoints if e.get("FileLInk__Is_Default__c")),
            endpoints[0] if endpoints else None,
        )
        if not endpoint:
            raise RuntimeError("PGH 311 did not return a file upload endpoint")
        api_key = endpoint.get("FileLInk__API_Key__c")
        if not api_key and endpoint.get("FileLInk__Service_JSON__c"):
            api_key = json.loads(endpoint["FileLInk__Service_JSON__c"]).get("API_Key__c")
        upload_url = endpoint.get("FileLInk__URL__c")
        if not api_key or not upload_url:
            raise RuntimeError("PGH 311 returned incomplete file upload settings")

        max_mb = 5.0
        allowed_extensions: set[str] = set()
        for row in settings:
            name = row.get("DeveloperName")
            value = str(row.get("FileLInk__Value__c") or "")
            if name in {"Citizen_Portal_Max_File_Upload_Size", "Max_File_Upload_Size"}:
                match = re.search(r"(\d+(?:\.\d+)?)\s*MB", value, re.IGNORECASE)
                if match:
                    max_mb = float(match.group(1))
            elif name in {
                "Citizen_Portal_Allowed_File_Extensions",
                "Allowed_File_Extensions",
            }:
                allowed_extensions.update(
                    ext.strip().lower() for ext in value.split(",") if ext.strip()
                )

        file_size = path.stat().st_size
        if file_size > int(max_mb * 1024 * 1024):
            raise ValueError(f"Photo exceeds PGH 311's {max_mb:g} MB limit: {path}")
        extension = path.suffix.lstrip(".").lower()
        if allowed_extensions and extension not in allowed_extensions:
            allowed = ", ".join(sorted(allowed_extensions))
            raise ValueError(f"File type '.{extension}' is not allowed by PGH 311 ({allowed})")

        boundary = f"----pgh311-{uuid.uuid4().hex}"
        filename = path.name
        mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="api_key"\r\n\r\n'
            f"{api_key}\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="cFile"; filename="{filename}"\r\n'
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode("utf-8") + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")
        request = urllib.request.Request(
            upload_url,
            data=body,
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Origin": BASE_URL,
                "Referer": SITE_URL,
            },
        )
        response = json.loads(self._open(request).read().decode("utf-8"))
        public_url = response.get("public_url")
        if not public_url:
            raise RuntimeError(f"PGH 311 photo upload did not return a public URL: {response}")
        return public_url

    def create_service_request(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        result = self.aura_remote(
            "handleRemoteWithoutCache", "createServiceRequest", [state]
        )
        if result == "QueryException":
            result = self.aura_remote(
                "handleRemoteWithoutCache", "createServiceRequestNew", [state]
            )
        if isinstance(result, str):
            result = json.loads(result)
        if not isinstance(result, list):
            raise RuntimeError(f"Unexpected service request response: {result}")
        return result


def _metadata_value(settings: list[dict[str, Any]], name: str) -> str | None:
    for row in settings:
        if row.get("DeveloperName") == name:
            value = row.get("FileLInk__Value__c")
            return str(value) if value is not None else None
    return None


def _build_direct_service_request_state(
    service_code: str,
    address_record: dict[str, Any],
    attributes: dict[str, Any],
    media_urls: list[str],
    additional_info: str | None,
    location_details: str | None,
    contact: dict[str, str],
    origin_ip: str | None,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "attribute": attributes,
        "service_code": service_code,
        "language": "EN",
        "reported_lat": float(address_record["lat"]),
        "reported_lng": float(address_record["long"]),
        "address_string": address_record["address"],
        "Dynamic_Questions": [],
        "contact": contact,
        "user_consent": False,
        "consent_message": "",
    }
    if origin_ip:
        state["origin_ip"] = origin_ip
    if media_urls:
        state["media_url"] = media_urls
    if location_details:
        state["address_details"] = location_details
    if additional_info:
        state["description"] = additional_info
    return state


def submit_parking_report_direct(
    address: str,
    description: str,
    photo_paths: list[str] | None = None,
    report_type: str = "Illegal Parking",
    day_of_week: str = "N/A",
    time_of_day: str = "N/A",
    has_plate: str = "Unsure",
    plate_number: str | None = None,
    vehicle_description: str = "N/A",
    duration: str = "N/A",
    additional_info: str | None = None,
    location_details: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    dry_run: bool = False,
    verbose: bool = True,
) -> dict[str, Any]:
    def log(msg: str) -> None:
        if verbose:
            print(msg, file=sys.stderr)

    validated_photos: list[Path] = []
    if photo_paths:
        for p in photo_paths:
            path_obj = Path(p).expanduser().resolve()
            if not path_obj.is_file():
                raise FileNotFoundError(f"Photo file not found: {p}")
            validated_photos.append(path_obj)

    if plate_number and has_plate == "Unsure":
        has_plate = "Yes"
    day_of_week, time_of_day = resolve_report_day_time(day_of_week, time_of_day)

    has_any_contact = any([first_name, last_name, email, phone])
    effective_last_name = last_name or ("Resident" if has_any_contact else None)
    clean_phone = normalize_phone_digits(phone) if phone else None
    direct_contact: dict[str, str] = {}
    if first_name:
        direct_contact["first_name"] = first_name
    if effective_last_name:
        direct_contact["last_name"] = effective_last_name
    if email:
        direct_contact["email"] = email
    if clean_phone:
        direct_contact["phone"] = format_phone_for_311(clean_phone)

    with _SUBMIT_LOCK:
        client = Pgh311DirectClient()
        log("[1/5] Bootstrapping PGH 311 direct session...")
        client.bootstrap()

        log("[2/5] Loading Illegal Parking service configuration...")
        service_config = client.get_service_type()
        pgh_settings = client.get_311_settings()
        origin_ip = client.get_origin_ip(pgh_settings)
        service_attributes = service_config.get("attributes") or []
        report_type_attr = next(
            (a for a in service_attributes if a.get("code") == "01PL-ILGLPRKTYP"),
            {},
        )
        valid_report_types = [v.get("key") for v in report_type_attr.get("values") or []]
        if valid_report_types and report_type not in valid_report_types:
            raise ValueError(
                f"Invalid report type '{report_type}'. Valid values: {', '.join(valid_report_types)}"
            )

        log(f"[3/5] Resolving Pittsburgh address '{address}'...")
        address_records = client.fetch_addresses(address)
        if not address_records:
            raise RuntimeError(f"No matching Pittsburgh address found for '{address}'.")
        address_candidates = [r for r in address_records if r.get("address")]
        suggestions_text = [str(r["address"]).strip() for r in address_candidates]
        if not suggestions_text:
            raise RuntimeError(f"No matching Pittsburgh address found for '{address}'.")
        chosen_idx = choose_best_address_suggestion(suggestions_text, address)
        address_record = address_candidates[chosen_idx]
        chosen_address = str(address_record["address"])
        log(f"      Matched address: {chosen_address}")
        geolayers = client.get_geolayers(address_record)

        media_urls: list[str] = []
        if validated_photos:
            log(f"[4/5] Uploading {len(validated_photos)} attachment(s)...")
            upload_data = client.get_file_upload_data()
            upload_settings = (upload_data.get("custom_metadata") or {}).get(
                "FileLInk__Filelink_Setting__mdt", []
            )
            portal_limit_text = _metadata_value(
                upload_settings, "Citizen_Portal_Max_File_Upload_Number"
            )
            try:
                portal_limit = int(portal_limit_text) if portal_limit_text else 6
            except ValueError:
                portal_limit = 6
            if len(validated_photos) > portal_limit:
                raise ValueError(
                    f"PGH 311 allows at most {portal_limit} attachments via the citizen portal."
                )
            for photo in validated_photos:
                media_urls.append(client.upload_photo(photo, upload_data))
            log("      Upload complete.")
        else:
            log("[4/5] No attachments to upload.")

        attributes = {
            "01PL-ILGLPRKTYP": report_type,
            "01TA-ILGLPRKDES": description,
            "01TX-NOISEDAY": day_of_week,
            "01TX-NOISETIME": time_of_day,
            "01PL-ILGLPRKPLT": has_plate,
            "01TA-ILGLPRKVEH": vehicle_description,
            "01TX-ILGLPRKDUR": duration,
        }
        if has_plate == "Yes":
            attributes["01TX-ILGLPRKNUM"] = plate_number or "N/A"

        state = _build_direct_service_request_state(
            SERVICE_CODE,
            address_record,
            attributes,
            media_urls,
            additional_info,
            location_details,
            direct_contact,
            origin_ip,
        )
        result: dict[str, Any] = {
            "status": "dry_run" if dry_run else "submitting",
            "mode": "direct",
            "matched_address": chosen_address,
            "description": description,
            "report_type": report_type,
            "day_of_week": day_of_week,
            "time_of_day": time_of_day,
            "photos_uploaded": [p.name for p in validated_photos],
            "contact": {
                "first_name": first_name,
                "last_name": effective_last_name,
                "email": email,
                "phone": clean_phone,
            }
            if has_any_contact
            else None,
            "request_payload": state,
        }
        if isinstance(geolayers, list) and geolayers:
            result["geo_layers"] = {
                str(layer.get("layerName")): layer.get("value")
                for layer in geolayers
                if isinstance(layer, dict) and layer.get("layerName")
            }

        if dry_run:
            log("[5/5] Dry-run enabled: request built and validated without submitting.")
            return result

        log("[5/5] Submitting service request...")
        created = client.create_service_request(state)
        if not created or not isinstance(created[0], dict) or not created[0].get("id"):
            raise RuntimeError(f"Service request submission failed on server: {created}")
        confirmation = created[0]
        result.update(
            {
                "status": "submitted",
                "service_request_id": confirmation.get("service_request_id"),
                "expected_resolution_date": confirmation.get("expected_datetime"),
                "confirmation_text": json.dumps(confirmation, indent=2),
                "case_details": {
                    k: confirmation.get(k)
                    for k in (
                        "id",
                        "service_request_id",
                        "status",
                        "service_name",
                        "address_string",
                        "requested_datetime",
                        "expected_datetime",
                    )
                    if k in confirmation
                },
            }
        )
        log(f"      Success! Confirmation ID: {result['service_request_id']}")
        return result


def submit_parking_report(
    address: str,
    description: str,
    photo_paths: list[str] | None = None,
    report_type: str = "Illegal Parking",
    day_of_week: str = "N/A",
    time_of_day: str = "N/A",
    has_plate: str = "Unsure",
    plate_number: str | None = None,
    vehicle_description: str = "N/A",
    duration: str = "N/A",
    additional_info: str | None = None,
    location_details: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    headless: bool = True,
    dry_run: bool = False,
    screenshot_path: str | None = None,
    browser_executable: str | None = None,
    verbose: bool = True,
) -> dict[str, Any]:
    def log(msg: str) -> None:
        if verbose:
            print(msg, file=sys.stderr)

    validated_photos: list[str] = []
    if photo_paths:
        for p in photo_paths:
            path_obj = Path(p).expanduser().resolve()
            if not path_obj.is_file():
                raise FileNotFoundError(f"Photo file not found: {p}")
            validated_photos.append(str(path_obj))

    if plate_number and has_plate == "Unsure":
        has_plate = "Yes"
    day_of_week, time_of_day = resolve_report_day_time(day_of_week, time_of_day)

    # PGH 311's contact step requires Last Name whenever any contact field (email/phone/first_name) is provided
    has_any_contact = any([first_name, last_name, email, phone])
    effective_last_name = last_name or ("Resident" if has_any_contact else None)
    clean_phone = normalize_phone_digits(phone) if phone else None

    exec_path = find_browser_executable(browser_executable)

    with _SUBMIT_LOCK:
        with sync_playwright() as pw:
            launch_kwargs: dict[str, Any] = {"headless": headless}
            if exec_path:
                launch_kwargs["executable_path"] = exec_path

            browser = pw.chromium.launch(**launch_kwargs)
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()

            try:
                log(f"[1/6] Loading PGH 311 portal ({SITE_URL})...")
                page.goto(SITE_URL, wait_until="networkidle", timeout=45000)

                illegal_parking_btn = page.get_by_text("Illegal Parking", exact=True).first
                illegal_parking_btn.wait_for(state="visible", timeout=20000)
                illegal_parking_btn.click()

                req_service_btn = page.get_by_text("Request This Service", exact=True).first
                req_service_btn.wait_for(state="visible", timeout=15000)
                req_service_btn.click()

                # Step 1 of 5: File Upload
                log("[2/6] Step 1 of 5: Attachments...")
                continue_btn = page.locator("button.Continue").first
                continue_btn.wait_for(state="visible", timeout=15000)
                wait_for_spinners_hidden(page)

                if validated_photos:
                    log(f"      Uploading {len(validated_photos)} file(s)...")
                    page.locator('input[type="file"][name="filename"][accept*="."]').first.wait_for(
                        state="attached", timeout=15000
                    )
                    with page.expect_file_chooser(timeout=10000) as fc_info:
                        page.locator(".inner-dotrd-area").first.click()
                    fc_info.value.set_files(validated_photos)

                    page.locator("c-web-file-upload-preview-new .attached").first.wait_for(
                        state="visible", timeout=30000
                    )
                    wait_for_spinners_hidden(page)
                    log("      Upload complete.")

                continue_btn.click()

                # Handle optional EXIF location suggestion popup if photo had GPS metadata
                try:
                    loc_popup_cancel = page.locator(
                        "c-web-location-suggestion-popup img.file-error-popup-btn"
                    ).first
                    if loc_popup_cancel.is_visible(timeout=1500):
                        log("      Dismissing photo EXIF location suggestion popup...")
                        loc_popup_cancel.click()
                except PlaywrightTimeoutError:
                    pass

                # Step 2 of 5: Location
                log(f"[3/6] Step 2 of 5: Selecting location for '{address}'...")
                search_input = page.get_by_placeholder("Search", exact=True).first
                search_input.wait_for(state="visible", timeout=20000)

                # Wait for the Esri map iframe to finish initializing (which hides c-esri-map's spinner)
                map_spinner = page.locator("c-esri-map c-web-spinner div.centred-overlay").first
                try:
                    map_spinner.wait_for(state="visible", timeout=3000)
                except PlaywrightTimeoutError:
                    pass
                map_spinner.wait_for(state="hidden", timeout=25000)
                wait_for_spinners_hidden(page, timeout=15000)

                search_input.fill(address)

                suggestion_items = page.locator("li.loc-set")
                try:
                    suggestion_items.first.wait_for(state="visible", timeout=15000)
                except PlaywrightTimeoutError:
                    raise RuntimeError(
                        f"No matching Pittsburgh address suggestions found for '{address}'."
                    )

                suggestions_text = [
                    t.strip() for t in suggestion_items.all_inner_texts() if t.strip()
                ]
                if not suggestions_text:
                    raise RuntimeError(
                        f"No matching Pittsburgh address suggestions found for '{address}'."
                    )

                chosen_idx = choose_best_address_suggestion(suggestions_text, address)
                chosen_address = suggestions_text[chosen_idx]
                log(f"      Matched address: {chosen_address}")
                suggestion_items.nth(chosen_idx).click()

                enabled_continue = page.locator(
                    "button.Continue:not([disabled]):not(.disabled-btn)"
                ).first
                enabled_continue.wait_for(state="visible", timeout=15000)

                if location_details:
                    add_loc_inp = page.locator("input.ladd-info").first
                    if add_loc_inp.is_visible():
                        add_loc_inp.fill(location_details)
                        add_loc_inp.blur()

                enabled_continue.click()

                # Step 3 of 5: Details
                log("[4/6] Step 3 of 5: Filling issue details...")
                page.locator('div[data-code="01PL-ILGLPRKTYP"]').first.wait_for(
                    state="visible", timeout=15000
                )
                wait_for_spinners_hidden(page)

                select_radio_question(page, "01PL-ILGLPRKTYP", report_type)
                fill_textarea_question(page, "01TA-ILGLPRKDES", description)
                fill_text_question(page, "01TX-NOISEDAY", day_of_week)
                fill_text_question(page, "01TX-NOISETIME", time_of_day)
                select_radio_question(page, "01PL-ILGLPRKPLT", has_plate)

                if has_plate == "Yes":
                    fill_text_question(page, "01TX-ILGLPRKNUM", plate_number or "N/A")

                fill_textarea_question(page, "01TA-ILGLPRKVEH", vehicle_description)
                fill_text_question(page, "01TX-ILGLPRKDUR", duration)

                if additional_info:
                    add_info_ta = page.locator(
                        'div[data-name="add-info"] textarea[placeholder="Additional Information"]'
                    ).first
                    add_info_ta.fill(additional_info)
                    add_info_ta.blur()

                enabled_continue.wait_for(state="visible", timeout=10000)
                enabled_continue.click()

                # Step 4 of 5: Contact
                page.get_by_text("How can we reach you?", exact=True).first.wait_for(
                    state="visible", timeout=15000
                )
                wait_for_spinners_hidden(page)

                if has_any_contact:
                    log("[5/6] Step 4 of 5: Filling contact information...")
                    if first_name:
                        fn_inp = page.locator("c-web-primary-contact-new .firstNameClass input").first
                        fn_inp.fill(first_name)
                        fn_inp.blur()
                    if effective_last_name:
                        ln_inp = page.locator("c-web-primary-contact-new .lastNameClass input").first
                        ln_inp.fill(effective_last_name)
                        ln_inp.blur()
                    if email:
                        em_inp = page.locator("c-web-primary-contact-new .emailClass input").first
                        em_inp.fill(email)
                        em_inp.blur()
                    if clean_phone:
                        ph_inp = page.locator("c-web-primary-contact-new .phoneClass input").first
                        ph_inp.fill(clean_phone)
                        ph_inp.blur()
                else:
                    log("[5/6] Step 4 of 5: Leaving contact information blank...")

                enabled_continue.wait_for(state="visible", timeout=10000)
                enabled_continue.click()

                # Step 5 of 5: Review
                log("[6/6] Step 5 of 5: Review...")
                submit_btn = page.get_by_role("button", name="Submit Request").first
                submit_btn.wait_for(state="visible", timeout=15000)
                wait_for_spinners_hidden(page)

                result: dict[str, Any] = {
                    "status": "dry_run" if dry_run else "submitting",
                    "mode": "browser",
                    "matched_address": chosen_address,
                    "description": description,
                    "report_type": report_type,
                    "day_of_week": day_of_week,
                    "time_of_day": time_of_day,
                    "photos_uploaded": [os.path.basename(p) for p in validated_photos],
                    "contact": {
                        "first_name": first_name,
                        "last_name": effective_last_name,
                        "email": email,
                        "phone": clean_phone,
                    }
                    if has_any_contact
                    else None,
                }

                if dry_run:
                    log("      Dry-run enabled: stopping at Review screen without submitting.")
                    if screenshot_path:
                        page.screenshot(path=screenshot_path, full_page=False)
                        result["screenshot"] = screenshot_path
                    return result

                log("      Submitting service request...")
                submit_btn.click()

                outcome_locator = page.locator(
                    "c-web-s-r-submit-summary-new, c-web-s-r-submit-error-state-new"
                ).first
                outcome_locator.wait_for(state="visible", timeout=30000)

                error_locator = page.locator("c-web-s-r-submit-error-state-new").first
                if error_locator.is_visible():
                    err_text = error_locator.inner_text().strip()
                    raise RuntimeError(f"Service request submission failed on server: {err_text}")

                sr_num_locator = page.locator(
                    "c-web-s-r-submit-summary-new .sr-number-section"
                ).first
                sr_num_locator.wait_for(state="visible", timeout=15000)
                sr_number = sr_num_locator.inner_text().strip()

                summary_comp = page.locator("c-web-s-r-submit-summary-new").first
                expected_date = None
                cal_locator = summary_comp.locator(".sr-calender .file-length").first
                if cal_locator.count() > 0 and cal_locator.is_visible():
                    expected_date = cal_locator.inner_text().strip()

                raw_details = summary_comp.evaluate("el => el.submittedCaseDetails || null")

                if screenshot_path:
                    page.screenshot(path=screenshot_path, full_page=False)

                result.update(
                    {
                        "status": "submitted",
                        "service_request_id": sr_number,
                        "expected_resolution_date": expected_date,
                        "confirmation_text": summary_comp.inner_text().strip(),
                    }
                )
                if raw_details and isinstance(raw_details, dict):
                    result["case_details"] = {
                        k: raw_details.get(k)
                        for k in (
                            "id",
                            "service_request_id",
                            "status",
                            "service_name",
                            "address_string",
                            "requested_datetime",
                            "expected_datetime",
                        )
                        if k in raw_details
                    }
                if screenshot_path:
                    result["screenshot"] = screenshot_path

                log(f"      Success! Confirmation ID: {sr_number}")
                return result

            finally:
                context.close()
                browser.close()


def submit_missed_pickup_report_direct(
    address: str,
    description: str | None = None,
    photo_paths: list[str] | None = None,
    pickup_type: str = "Refuse",
    pickup_day: str | None = None,
    container_types: list[str] | str | None = None,
    bins_over_35_gal: str = "No",
    bulk_on_pickup_day: str = "Yes",
    bulk_item_count: str = "1",
    bulk_description: str | None = None,
    yard_special_pickup: str = "No",
    yard_bagged_or_bundled: str = "Yes",
    yard_bag_count: str = "1",
    additional_info: str | None = None,
    location_details: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    dry_run: bool = False,
    verbose: bool = True,
) -> dict[str, Any]:
    def log(msg: str) -> None:
        if verbose:
            print(msg, file=sys.stderr)

    validated_photos: list[Path] = []
    if photo_paths:
        for p in photo_paths:
            path_obj = Path(p).expanduser().resolve()
            if not path_obj.is_file():
                raise FileNotFoundError(f"Photo file not found: {p}")
            validated_photos.append(path_obj)

    effective_bulk_desc = bulk_description or description
    effective_additional_info = additional_info
    if not effective_additional_info and description and pickup_type.strip().lower() != "bulk":
        effective_additional_info = description

    has_any_contact = any([first_name, last_name, email, phone])
    effective_last_name = last_name or ("Resident" if has_any_contact else None)
    clean_phone = normalize_phone_digits(phone) if phone else None
    direct_contact: dict[str, str] = {}
    if first_name:
        direct_contact["first_name"] = first_name
    if effective_last_name:
        direct_contact["last_name"] = effective_last_name
    if email:
        direct_contact["email"] = email
    if clean_phone:
        direct_contact["phone"] = format_phone_for_311(clean_phone)

    with _SUBMIT_LOCK:
        client = Pgh311DirectClient()
        log("[1/5] Bootstrapping PGH 311 direct session...")
        client.bootstrap()

        log("[2/5] Loading Missed Pick Up service configuration...")
        service_config = client.get_service_type(MISSED_PICKUP_SERVICE_CODE)
        pgh_settings = client.get_311_settings()
        origin_ip = client.get_origin_ip(pgh_settings)
        service_attributes = service_config.get("attributes") or []

        attributes, resolved_meta = _build_missed_pickup_attributes(
            pickup_type=pickup_type,
            pickup_day=pickup_day,
            container_types=container_types,
            bins_over_35_gal=bins_over_35_gal,
            bulk_on_pickup_day=bulk_on_pickup_day,
            bulk_item_count=bulk_item_count,
            bulk_description=effective_bulk_desc,
            yard_special_pickup=yard_special_pickup,
            yard_bagged_or_bundled=yard_bagged_or_bundled,
            yard_bag_count=yard_bag_count,
            service_attributes=service_attributes,
        )

        log(f"[3/5] Resolving Pittsburgh address '{address}'...")
        address_records = client.fetch_addresses(address)
        if not address_records:
            raise RuntimeError(f"No matching Pittsburgh address found for '{address}'.")
        address_candidates = [r for r in address_records if r.get("address")]
        suggestions_text = [str(r["address"]).strip() for r in address_candidates]
        if not suggestions_text:
            raise RuntimeError(f"No matching Pittsburgh address found for '{address}'.")
        chosen_idx = choose_best_address_suggestion(suggestions_text, address)
        address_record = address_candidates[chosen_idx]
        chosen_address = str(address_record["address"])
        log(f"      Matched address: {chosen_address}")
        geolayers = client.get_geolayers(address_record)

        media_urls: list[str] = []
        if validated_photos:
            log(f"[4/5] Uploading {len(validated_photos)} attachment(s)...")
            upload_data = client.get_file_upload_data()
            upload_settings = (upload_data.get("custom_metadata") or {}).get(
                "FileLInk__Filelink_Setting__mdt", []
            )
            portal_limit_text = _metadata_value(
                upload_settings, "Citizen_Portal_Max_File_Upload_Number"
            )
            try:
                portal_limit = int(portal_limit_text) if portal_limit_text else 6
            except ValueError:
                portal_limit = 6
            if len(validated_photos) > portal_limit:
                raise ValueError(
                    f"PGH 311 allows at most {portal_limit} attachments via the citizen portal."
                )
            for photo in validated_photos:
                media_urls.append(client.upload_photo(photo, upload_data))
            log("      Upload complete.")
        else:
            log("[4/5] No attachments to upload.")

        state = _build_direct_service_request_state(
            MISSED_PICKUP_SERVICE_CODE,
            address_record,
            attributes,
            media_urls,
            effective_additional_info,
            location_details,
            direct_contact,
            origin_ip,
        )
        summary_desc = (
            effective_additional_info
            or resolved_meta.get("bulk_description")
            or f"Missed {resolved_meta['pickup_type']} pickup"
        )
        result: dict[str, Any] = {
            "status": "dry_run" if dry_run else "submitting",
            "mode": "direct",
            "service": SERVICE_MISSED_PICKUP,
            "service_code": MISSED_PICKUP_SERVICE_CODE,
            "matched_address": chosen_address,
            "description": summary_desc,
            **resolved_meta,
            "photos_uploaded": [p.name for p in validated_photos],
            "contact": {
                "first_name": first_name,
                "last_name": effective_last_name,
                "email": email,
                "phone": clean_phone,
            }
            if has_any_contact
            else None,
            "request_payload": state,
        }
        if isinstance(geolayers, list) and geolayers:
            result["geo_layers"] = {
                str(layer.get("layerName")): layer.get("value")
                for layer in geolayers
                if isinstance(layer, dict) and layer.get("layerName")
            }

        if dry_run:
            log("[5/5] Dry-run enabled: request built and validated without submitting.")
            return result

        log("[5/5] Submitting service request...")
        created = client.create_service_request(state)
        if not created or not isinstance(created[0], dict) or not created[0].get("id"):
            raise RuntimeError(f"Service request submission failed on server: {created}")
        confirmation = created[0]
        result.update(
            {
                "status": "submitted",
                "service_request_id": confirmation.get("service_request_id"),
                "expected_resolution_date": confirmation.get("expected_datetime"),
                "confirmation_text": json.dumps(confirmation, indent=2),
                "case_details": {
                    k: confirmation.get(k)
                    for k in (
                        "id",
                        "service_request_id",
                        "status",
                        "service_name",
                        "address_string",
                        "requested_datetime",
                        "expected_datetime",
                    )
                    if k in confirmation
                },
            }
        )
        log(f"      Success! Confirmation ID: {result['service_request_id']}")
        return result


def submit_missed_pickup_report(
    address: str,
    description: str | None = None,
    photo_paths: list[str] | None = None,
    pickup_type: str = "Refuse",
    pickup_day: str | None = None,
    container_types: list[str] | str | None = None,
    bins_over_35_gal: str = "No",
    bulk_on_pickup_day: str = "Yes",
    bulk_item_count: str = "1",
    bulk_description: str | None = None,
    yard_special_pickup: str = "No",
    yard_bagged_or_bundled: str = "Yes",
    yard_bag_count: str = "1",
    additional_info: str | None = None,
    location_details: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    headless: bool = True,
    dry_run: bool = False,
    screenshot_path: str | None = None,
    browser_executable: str | None = None,
    verbose: bool = True,
) -> dict[str, Any]:
    def log(msg: str) -> None:
        if verbose:
            print(msg, file=sys.stderr)

    validated_photos: list[str] = []
    if photo_paths:
        for p in photo_paths:
            path_obj = Path(p).expanduser().resolve()
            if not path_obj.is_file():
                raise FileNotFoundError(f"Photo file not found: {p}")
            validated_photos.append(str(path_obj))

    effective_bulk_desc = bulk_description or description
    effective_additional_info = additional_info
    if not effective_additional_info and description and pickup_type.strip().lower() != "bulk":
        effective_additional_info = description

    attributes, resolved_meta = _build_missed_pickup_attributes(
        pickup_type=pickup_type,
        pickup_day=pickup_day,
        container_types=container_types,
        bins_over_35_gal=bins_over_35_gal,
        bulk_on_pickup_day=bulk_on_pickup_day,
        bulk_item_count=bulk_item_count,
        bulk_description=effective_bulk_desc,
        yard_special_pickup=yard_special_pickup,
        yard_bagged_or_bundled=yard_bagged_or_bundled,
        yard_bag_count=yard_bag_count,
    )

    has_any_contact = any([first_name, last_name, email, phone])
    effective_last_name = last_name or ("Resident" if has_any_contact else None)
    clean_phone = normalize_phone_digits(phone) if phone else None
    exec_path = find_browser_executable(browser_executable)

    with _SUBMIT_LOCK:
        with sync_playwright() as pw:
            launch_kwargs: dict[str, Any] = {"headless": headless}
            if exec_path:
                launch_kwargs["executable_path"] = exec_path

            browser = pw.chromium.launch(**launch_kwargs)
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()

            try:
                log(f"[1/6] Loading PGH 311 portal ({SITE_URL})...")
                page.goto(SITE_URL, wait_until="networkidle", timeout=45000)

                missed_btn = page.get_by_text("Missed Pick Up", exact=True).first
                if not missed_btn.is_visible():
                    search_svc = page.locator(
                        'input[placeholder*="Search"], input[placeholder*="search"]'
                    ).first
                    if search_svc.is_visible():
                        search_svc.fill("Missed Pick Up")
                missed_btn.wait_for(state="visible", timeout=20000)
                missed_btn.click()

                req_service_btn = page.get_by_text("Request This Service", exact=True).first
                req_service_btn.wait_for(state="visible", timeout=15000)
                req_service_btn.click()

                # Step 1 of 5: File Upload
                log("[2/6] Step 1 of 5: Attachments...")
                continue_btn = page.locator("button.Continue").first
                continue_btn.wait_for(state="visible", timeout=15000)
                wait_for_spinners_hidden(page)

                if validated_photos:
                    log(f"      Uploading {len(validated_photos)} file(s)...")
                    page.locator('input[type="file"][name="filename"][accept*="."]').first.wait_for(
                        state="attached", timeout=15000
                    )
                    with page.expect_file_chooser(timeout=10000) as fc_info:
                        page.locator(".inner-dotrd-area").first.click()
                    fc_info.value.set_files(validated_photos)

                    page.locator("c-web-file-upload-preview-new .attached").first.wait_for(
                        state="visible", timeout=30000
                    )
                    wait_for_spinners_hidden(page)
                    log("      Upload complete.")

                continue_btn.click()

                try:
                    loc_popup_cancel = page.locator(
                        "c-web-location-suggestion-popup img.file-error-popup-btn"
                    ).first
                    if loc_popup_cancel.is_visible(timeout=1500):
                        log("      Dismissing photo EXIF location suggestion popup...")
                        loc_popup_cancel.click()
                except PlaywrightTimeoutError:
                    pass

                # Step 2 of 5: Location
                log(f"[3/6] Step 2 of 5: Selecting location for '{address}'...")
                search_input = page.get_by_placeholder("Search", exact=True).first
                search_input.wait_for(state="visible", timeout=20000)

                map_spinner = page.locator("c-esri-map c-web-spinner div.centred-overlay").first
                try:
                    map_spinner.wait_for(state="visible", timeout=3000)
                except PlaywrightTimeoutError:
                    pass
                map_spinner.wait_for(state="hidden", timeout=25000)
                wait_for_spinners_hidden(page, timeout=15000)

                search_input.fill(address)

                suggestion_items = page.locator("li.loc-set")
                try:
                    suggestion_items.first.wait_for(state="visible", timeout=15000)
                except PlaywrightTimeoutError:
                    raise RuntimeError(
                        f"No matching Pittsburgh address suggestions found for '{address}'."
                    )

                suggestions_text = [
                    t.strip() for t in suggestion_items.all_inner_texts() if t.strip()
                ]
                if not suggestions_text:
                    raise RuntimeError(
                        f"No matching Pittsburgh address suggestions found for '{address}'."
                    )

                chosen_idx = choose_best_address_suggestion(suggestions_text, address)
                chosen_address = suggestions_text[chosen_idx]
                log(f"      Matched address: {chosen_address}")
                suggestion_items.nth(chosen_idx).click()

                enabled_continue = page.locator(
                    "button.Continue:not([disabled]):not(.disabled-btn)"
                ).first
                enabled_continue.wait_for(state="visible", timeout=15000)

                if location_details:
                    add_loc_inp = page.locator("input.ladd-info").first
                    if add_loc_inp.is_visible():
                        add_loc_inp.fill(location_details)
                        add_loc_inp.blur()

                enabled_continue.click()

                # Step 3 of 5: Details
                log("[4/6] Step 3 of 5: Filling missed pick up details...")
                page.locator('div[data-code="01PL-MISSPUTYPE"]').first.wait_for(
                    state="visible", timeout=15000
                )
                wait_for_spinners_hidden(page)

                resolved_type = resolved_meta["pickup_type"]
                select_radio_question(page, "01PL-MISSPUTYPE", resolved_type)

                if resolved_type == "Refuse":
                    select_dropdown_question(page, "01PL-REFPICKDAY", attributes["01PL-REFPICKDAY"])
                    select_multivalue_question(page, "01PL-REFBINBAG", attributes["01PL-REFBINBAG"])
                    select_radio_question(page, "01PL-REFBINSIZE", attributes["01PL-REFBINSIZE"])
                elif resolved_type == "Recycling":
                    select_dropdown_question(page, "01PL-RECPICKDAY", attributes["01PL-RECPICKDAY"])
                    select_multivalue_question(page, "01PL-RECBINBAG", attributes["01PL-RECBINBAG"])
                    select_radio_question(page, "01PL-RECBINSIZE", attributes["01PL-RECBINSIZE"])
                elif resolved_type == "Bulk":
                    select_radio_question(page, "01PL-BULPICKDAY", attributes["01PL-BULPICKDAY"])
                    select_radio_question(page, "01PL-BULITEMCNT", attributes["01PL-BULITEMCNT"])
                    fill_text_question(page, "01TX-BULKDESCRP", attributes["01TX-BULKDESCRP"])
                elif resolved_type == "Yard Debris/Grass/Leaves":
                    select_radio_question(page, "01PL-YRDSPRFALL", attributes["01PL-YRDSPRFALL"])
                    select_dropdown_question(page, "01PL-YRDPICKDAY", attributes["01PL-YRDPICKDAY"])
                    select_radio_question(page, "01PL-YRDBAGBUN", attributes["01PL-YRDBAGBUN"])
                    fill_text_question(page, "01TX-YRDBAGCNT", attributes["01TX-YRDBAGCNT"])

                if effective_additional_info:
                    add_info_ta = page.locator(
                        'div[data-name="add-info"] textarea[placeholder="Additional Information"]'
                    ).first
                    add_info_ta.fill(effective_additional_info)
                    add_info_ta.blur()

                enabled_continue.wait_for(state="visible", timeout=10000)
                enabled_continue.click()

                # Step 4 of 5: Contact
                page.get_by_text("How can we reach you?", exact=True).first.wait_for(
                    state="visible", timeout=15000
                )
                wait_for_spinners_hidden(page)

                if has_any_contact:
                    log("[5/6] Step 4 of 5: Filling contact information...")
                    if first_name:
                        fn_inp = page.locator("c-web-primary-contact-new .firstNameClass input").first
                        fn_inp.fill(first_name)
                        fn_inp.blur()
                    if effective_last_name:
                        ln_inp = page.locator("c-web-primary-contact-new .lastNameClass input").first
                        ln_inp.fill(effective_last_name)
                        ln_inp.blur()
                    if email:
                        em_inp = page.locator("c-web-primary-contact-new .emailClass input").first
                        em_inp.fill(email)
                        em_inp.blur()
                    if clean_phone:
                        ph_inp = page.locator("c-web-primary-contact-new .phoneClass input").first
                        ph_inp.fill(clean_phone)
                        ph_inp.blur()
                else:
                    log("[5/6] Step 4 of 5: Leaving contact information blank...")

                enabled_continue.wait_for(state="visible", timeout=10000)
                enabled_continue.click()

                # Step 5 of 5: Review
                log("[6/6] Step 5 of 5: Review...")
                submit_btn = page.get_by_role("button", name="Submit Request").first
                submit_btn.wait_for(state="visible", timeout=15000)
                wait_for_spinners_hidden(page)

                summary_desc = (
                    effective_additional_info
                    or resolved_meta.get("bulk_description")
                    or f"Missed {resolved_meta['pickup_type']} pickup"
                )
                result: dict[str, Any] = {
                    "status": "dry_run" if dry_run else "submitting",
                    "mode": "browser",
                    "service": SERVICE_MISSED_PICKUP,
                    "service_code": MISSED_PICKUP_SERVICE_CODE,
                    "matched_address": chosen_address,
                    "description": summary_desc,
                    **resolved_meta,
                    "photos_uploaded": [os.path.basename(p) for p in validated_photos],
                    "contact": {
                        "first_name": first_name,
                        "last_name": effective_last_name,
                        "email": email,
                        "phone": clean_phone,
                    }
                    if has_any_contact
                    else None,
                }

                if dry_run:
                    log("      Dry-run enabled: stopping at Review screen without submitting.")
                    if screenshot_path:
                        page.screenshot(path=screenshot_path, full_page=False)
                        result["screenshot"] = screenshot_path
                    return result

                log("      Submitting service request...")
                submit_btn.click()

                outcome_locator = page.locator(
                    "c-web-s-r-submit-summary-new, c-web-s-r-submit-error-state-new"
                ).first
                outcome_locator.wait_for(state="visible", timeout=30000)

                error_locator = page.locator("c-web-s-r-submit-error-state-new").first
                if error_locator.is_visible():
                    err_text = error_locator.inner_text().strip()
                    raise RuntimeError(f"Service request submission failed on server: {err_text}")

                sr_num_locator = page.locator(
                    "c-web-s-r-submit-summary-new .sr-number-section"
                ).first
                sr_num_locator.wait_for(state="visible", timeout=15000)
                sr_number = sr_num_locator.inner_text().strip()

                summary_comp = page.locator("c-web-s-r-submit-summary-new").first
                expected_date = None
                cal_locator = summary_comp.locator(".sr-calender .file-length").first
                if cal_locator.count() > 0 and cal_locator.is_visible():
                    expected_date = cal_locator.inner_text().strip()

                raw_details = summary_comp.evaluate("el => el.submittedCaseDetails || null")

                if screenshot_path:
                    page.screenshot(path=screenshot_path, full_page=False)

                result.update(
                    {
                        "status": "submitted",
                        "service_request_id": sr_number,
                        "expected_resolution_date": expected_date,
                        "confirmation_text": summary_comp.inner_text().strip(),
                    }
                )
                if raw_details and isinstance(raw_details, dict):
                    result["case_details"] = {
                        k: raw_details.get(k)
                        for k in (
                            "id",
                            "service_request_id",
                            "status",
                            "service_name",
                            "address_string",
                            "requested_datetime",
                            "expected_datetime",
                        )
                        if k in raw_details
                    }
                if screenshot_path:
                    result["screenshot"] = screenshot_path

                log(f"      Success! Confirmation ID: {sr_number}")
                return result

            finally:
                context.close()
                browser.close()


WEB_UI_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>PGH 311 One-Click Reporter</title>
<style>
  :root {
    --bg: #0f172a;
    --panel: #1e293b;
    --panel-hover: #263449;
    --border: #334155;
    --text: #f8fafc;
    --muted: #94a3b8;
    --accent: #eab308;
    --accent-hover: #facc15;
    --accent-fg: #0f172a;
    --success: #22c55e;
    --danger: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 24px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    max-width: 960px;
    margin-inline: auto;
  }
  header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding-bottom: 20px;
    border-bottom: 1px solid var(--border);
    margin-bottom: 24px;
  }
  h1 {
    margin: 0;
    font-size: 1.5rem;
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .badge {
    background: var(--accent);
    color: var(--accent-fg);
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 6px;
    font-size: 0.85rem;
  }
  .controls-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 16px;
    background: var(--panel);
    padding: 12px 16px;
    border-radius: 10px;
    border: 1px solid var(--border);
    margin-bottom: 24px;
  }
  .controls-bar label {
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 0.9rem;
    cursor: pointer;
  }
  .file-picker {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-left: auto;
    font-size: 0.9rem;
  }
  .section-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 14px;
  }
  h2 {
    margin: 0;
    font-size: 1.15rem;
    color: var(--text);
  }
  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
    gap: 16px;
    margin-bottom: 32px;
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 18px;
    display: flex;
    flex-direction: column;
    gap: 10px;
    transition: border-color 0.15s, background 0.15s;
  }
  .card:hover {
    border-color: #475569;
    background: var(--panel-hover);
  }
  .card-header {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 8px;
  }
  .card-title {
    font-weight: 600;
    font-size: 1.05rem;
    margin: 0;
  }
  .card-key {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 0.75rem;
    color: var(--muted);
    background: #0f172a;
    padding: 2px 6px;
    border-radius: 4px;
  }
  .card-address {
    font-size: 0.9rem;
    color: var(--accent);
    font-weight: 500;
  }
  .card-desc {
    font-size: 0.88rem;
    color: var(--muted);
    line-height: 1.4;
    flex-grow: 1;
  }
  .card-actions {
    display: flex;
    gap: 8px;
    margin-top: 8px;
  }
  button {
    cursor: pointer;
    border: none;
    border-radius: 8px;
    font-weight: 600;
    font-size: 0.9rem;
    padding: 10px 14px;
    transition: opacity 0.15s, background 0.15s;
  }
  button:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }
  .btn-primary {
    background: var(--accent);
    color: var(--accent-fg);
    flex: 1;
  }
  .btn-primary:hover:not(:disabled) {
    background: var(--accent-hover);
  }
  .btn-secondary {
    background: transparent;
    color: var(--muted);
    border: 1px solid var(--border);
    padding: 8px 12px;
  }
  .btn-secondary:hover:not(:disabled) {
    color: var(--text);
    border-color: var(--muted);
  }
  .btn-danger {
    background: transparent;
    color: #f87171;
    border: 1px solid #7f1d1d;
    padding: 8px 10px;
  }
  .btn-danger:hover:not(:disabled) {
    background: #7f1d1d33;
  }
  .status-box {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px 20px;
    margin-bottom: 24px;
    display: none;
  }
  .status-box.active { display: block; }
  .status-box.success { border-color: var(--success); }
  .status-box.error { border-color: var(--danger); }
  .status-title {
    font-weight: 600;
    margin-bottom: 6px;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .status-details {
    font-size: 0.9rem;
    color: var(--muted);
    white-space: pre-wrap;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .panel-form {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 20px;
    margin-bottom: 28px;
  }
  .form-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 14px;
    margin-bottom: 14px;
  }
  .field {
    display: flex;
    flex-direction: column;
    gap: 5px;
  }
  .field label {
    font-size: 0.82rem;
    color: var(--muted);
    font-weight: 500;
  }
  .field input, .field textarea, .field select {
    background: #0f172a;
    border: 1px solid var(--border);
    border-radius: 6px;
    color: var(--text);
    padding: 9px 11px;
    font-size: 0.9rem;
    font-family: inherit;
  }
  .field textarea {
    min-height: 68px;
    resize: vertical;
  }
  .card-badges {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: center;
  }
  .service-tag {
    font-size: 0.72rem;
    font-weight: 600;
    padding: 2px 7px;
    border-radius: 999px;
    background: #334155;
    color: #e2e8f0;
  }
  .service-tag.missed-pickup {
    background: #14532d;
    color: #86efac;
  }
  .checkbox-row {
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    padding: 8px 10px;
    background: #0f172a;
    border: 1px solid var(--border);
    border-radius: 6px;
  }
  .checkbox-row label {
    display: flex;
    align-items: center;
    gap: 6px;
    font-size: 0.88rem;
    color: var(--text);
    cursor: pointer;
  }
  .hidden { display: none !important; }
  .spinner {
    display: inline-block;
    width: 14px;
    height: 14px;
    border: 2px solid currentColor;
    border-right-color: transparent;
    border-radius: 50%;
    animation: spin 0.75s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
</style>
</head>
<body>
  <header>
    <h1><span class="badge">PGH 311</span> One-Click Reporter</h1>
  </header>

  <div class="controls-bar">
    <label title="Build and validate the request without submitting it to PGH 311">
      <input type="checkbox" id="dryRunToggle" />
      Dry-run mode (test without submitting)
    </label>
    <label title="Use the slower Playwright/Chrome browser workflow instead of direct HTTP">
      <input type="checkbox" id="browserModeToggle" />
      Browser fallback
    </label>
    <div class="file-picker">
      <label for="photoInput">Optional Photo:</label>
      <input type="file" id="photoInput" accept="image/*" />
      <button type="button" class="btn-secondary" id="clearPhotoBtn" style="display:none;padding:4px 8px;font-size:0.8rem;">Clear</button>
    </div>
  </div>

  <div id="statusBox" class="status-box">
    <div id="statusTitle" class="status-title"></div>
    <div id="statusDetails" class="status-details"></div>
  </div>

  <div class="section-header">
    <h2>Saved Recurring Spots (One-Click Report)</h2>
  </div>
  <div id="presetsGrid" class="grid"></div>

  <div class="panel-form">
    <h2 style="margin-bottom:6px;">Default Contact Profile (Step 4 of 5)</h2>
    <p style="margin:0 0 14px 0;font-size:0.84rem;color:var(--muted);">
      Leave blank to submit anonymously. If you provide an email or phone number, PGH 311 requires a Last Name (defaults to "Resident" if left blank).
    </p>
    <form id="contactForm">
      <div class="form-grid">
        <div class="field">
          <label for="cFirstName">First Name (optional)</label>
          <input id="cFirstName" placeholder="John" />
        </div>
        <div class="field">
          <label for="cLastName">Last Name (auto-fills "Resident" if needed)</label>
          <input id="cLastName" placeholder="Doe" />
        </div>
        <div class="field">
          <label for="cEmail">Email (optional)</label>
          <input id="cEmail" type="email" placeholder="you@example.com" />
        </div>
        <div class="field">
          <label for="cPhone">Phone Number (optional, 10 digits)</label>
          <input id="cPhone" placeholder="412-555-1234" />
        </div>
      </div>
      <div style="display:flex;gap:10px;">
        <button type="submit" class="btn-secondary">Save Default Contact Info</button>
        <button type="button" id="clearContactBtn" class="btn-danger">Clear (Report Anonymously)</button>
      </div>
    </form>
  </div>

  <div class="panel-form">
    <h2 style="margin-bottom:14px;">Save New / Update Report Preset</h2>
    <form id="presetForm">
      <div class="form-grid">
        <div class="field">
          <label for="pService">Service Type*</label>
          <select id="pService">
            <option value="parking">Illegal Parking</option>
            <option value="missed-pickup">Missed Trash / Recycling Pick Up</option>
          </select>
        </div>
        <div class="field">
          <label for="pKey">Preset ID (short slug, e.g. home-trash)*</label>
          <input id="pKey" required placeholder="penn-bikelane" />
        </div>
        <div class="field">
          <label for="pLabel">Display Label*</label>
          <input id="pLabel" required placeholder="Penn Ave Bike Lane" />
        </div>
        <div class="field">
          <label for="pAddress">Pittsburgh Address*</label>
          <input id="pAddress" required placeholder="900 Penn Ave" />
        </div>
      </div>

      <div id="parkingFields">
        <div class="field" style="margin-bottom:14px;">
          <label for="pDesc">Issue Description*</label>
          <textarea id="pDesc" placeholder="Vehicles parked in the bike lane blocking traffic."></textarea>
        </div>
        <div class="form-grid">
          <div class="field">
            <label for="pVehicle">Vehicle Description (optional, default N/A)</label>
            <input id="pVehicle" placeholder="N/A" />
          </div>
          <div class="field">
            <label for="pPlate">License Plate (optional)</label>
            <input id="pPlate" placeholder="Leave blank if unsure" />
          </div>
          <div class="field">
            <label for="pDay">Day of Week (default: current report day)</label>
            <input id="pDay" placeholder="Current report day" />
          </div>
          <div class="field">
            <label for="pTime">Time of Day (default: current report time)</label>
            <input id="pTime" placeholder="Current report time" />
          </div>
        </div>
      </div>

      <div id="missedPickupFields" class="hidden">
        <div class="form-grid">
          <div class="field">
            <label for="mPickupType">Missed Pick Up Type*</label>
            <select id="mPickupType">
              <option value="Refuse">Refuse (Trash)</option>
              <option value="Recycling">Recycling</option>
              <option value="Bulk">Bulk Items</option>
              <option value="Yard Debris/Grass/Leaves">Yard Debris/Grass/Leaves</option>
            </select>
          </div>
          <div class="field" id="mPickupDayWrap">
            <label for="mPickupDay">Usual Pick Up Day (blank = today if Mon-Fri)</label>
            <select id="mPickupDay">
              <option value="">Auto (current Pittsburgh weekday)</option>
              <option value="Monday">Monday</option>
              <option value="Tuesday">Tuesday</option>
              <option value="Wednesday">Wednesday</option>
              <option value="Thursday">Thursday</option>
              <option value="Friday">Friday</option>
              <option value="Not Sure">Not Sure</option>
            </select>
          </div>
          <div class="field" id="mBinsOver35Wrap">
            <label for="mBinsOver35">Bins Larger Than 35 Gallons?</label>
            <select id="mBinsOver35">
              <option value="No">No</option>
              <option value="Yes">Yes</option>
              <option value="Unsure">Unsure</option>
            </select>
          </div>
        </div>

        <div class="field" id="mContainersWrap" style="margin-bottom:14px;">
          <label>Placed Out In (select at least one)*</label>
          <div class="checkbox-row">
            <label><input type="checkbox" class="mContainer" value="Bins" checked /> Bins</label>
            <label><input type="checkbox" class="mContainer" value="Bags" /> Bags</label>
            <label><input type="checkbox" class="mContainer" value="Loose" /> Loose</label>
          </div>
        </div>

        <div id="mBulkWrap" class="hidden">
          <div class="form-grid">
            <div class="field">
              <label for="mBulkOnDay">Placed Out on Usual Pick Up Day?</label>
              <select id="mBulkOnDay">
                <option value="Yes">Yes</option>
                <option value="No">No</option>
              </select>
            </div>
            <div class="field">
              <label for="mBulkCount">Number of Bulk Items</label>
              <select id="mBulkCount">
                <option value="1">1</option>
                <option value="2">2</option>
                <option value="More than 2">More than 2</option>
              </select>
            </div>
          </div>
          <div class="field" style="margin-bottom:14px;">
            <label for="mBulkDesc">Bulk Items Description*</label>
            <input id="mBulkDesc" placeholder="e.g. Old mattress and chair at curb" />
          </div>
        </div>

        <div id="mYardWrap" class="hidden">
          <div class="form-grid">
            <div class="field">
              <label for="mYardSpecial">Part of Spring/Fall Special Yard Debris Pick Up?</label>
              <select id="mYardSpecial">
                <option value="No">No</option>
                <option value="Yes - Spring">Yes - Spring</option>
                <option value="Yes - Fall">Yes - Fall</option>
              </select>
            </div>
            <div class="field">
              <label for="mYardBagged">Bagged or Bundled?</label>
              <select id="mYardBagged">
                <option value="Yes">Yes</option>
                <option value="No">No</option>
              </select>
            </div>
            <div class="field">
              <label for="mYardCount">How Many Bags/Bundles?</label>
              <input id="mYardCount" value="1" placeholder="1" />
            </div>
          </div>
        </div>

        <div class="field" style="margin-bottom:14px;">
          <label for="mAdditionalInfo">Additional Information (optional)</label>
          <textarea id="mAdditionalInfo" placeholder="Optional details, e.g. placed at alley curb before 6am"></textarea>
        </div>
      </div>

      <div style="display:flex;gap:10px;">
        <button type="submit" class="btn-primary" style="flex:0 0 auto;padding:10px 20px;">Save Preset</button>
        <button type="button" id="submitAdhocBtn" class="btn-secondary">Submit Once Without Saving</button>
      </div>
    </form>
  </div>

<script>
let presets = {};
let contact = {};
let isBusy = false;

const photoInput = document.getElementById('photoInput');
const clearPhotoBtn = document.getElementById('clearPhotoBtn');
photoInput.addEventListener('change', () => {
  clearPhotoBtn.style.display = photoInput.files.length ? 'inline-block' : 'none';
});
clearPhotoBtn.addEventListener('click', () => {
  photoInput.value = '';
  clearPhotoBtn.style.display = 'none';
});

function setStatus(type, title, details) {
  const box = document.getElementById('statusBox');
  const t = document.getElementById('statusTitle');
  const d = document.getElementById('statusDetails');
  box.className = 'status-box active ' + (type || '');
  t.innerHTML = title;
  d.textContent = details || '';
}

function setBusy(busy) {
  isBusy = busy;
  document.querySelectorAll('button').forEach(b => {
    if (b.id !== 'clearPhotoBtn') b.disabled = busy;
  });
}

async function readSelectedPhoto() {
  if (!photoInput.files || !photoInput.files[0]) return null;
  const file = photoInput.files[0];
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const base64 = reader.result.split(',')[1];
      resolve({ name: file.name, data_base64: base64 });
    };
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}

let missedDefaultsApplied = false;

async function loadState() {
  const res = await fetch('/api/presets');
  const data = await res.json();
  presets = data.presets || {};
  contact = data.contact || {};
  const mdef = data.missed_pickup_defaults || {};
  document.getElementById('cFirstName').value = contact.first_name || '';
  document.getElementById('cLastName').value = contact.last_name || '';
  document.getElementById('cEmail').value = contact.email || '';
  document.getElementById('cPhone').value = contact.phone || '';
  if (!missedDefaultsApplied && Object.keys(mdef).length > 0) {
    if (mdef.pickup_type) mPickupTypeEl.value = mdef.pickup_type;
    if (mdef.pickup_day) document.getElementById('mPickupDay').value = mdef.pickup_day;
    if (mdef.container_types) setSelectedContainers(mdef.container_types);
    if (mdef.bins_over_35_gal) document.getElementById('mBinsOver35').value = mdef.bins_over_35_gal;
    if (mdef.additional_info) document.getElementById('mAdditionalInfo').value = mdef.additional_info;
    updateFormVisibility();
    missedDefaultsApplied = true;
  }
  renderPresets();
}

const pServiceEl = document.getElementById('pService');
const mPickupTypeEl = document.getElementById('mPickupType');

function updateFormVisibility() {
  const svc = pServiceEl.value;
  document.getElementById('parkingFields').classList.toggle('hidden', svc !== 'parking');
  document.getElementById('missedPickupFields').classList.toggle('hidden', svc !== 'missed-pickup');
  const ptype = mPickupTypeEl.value;
  const isRefuseOrRec = ptype === 'Refuse' || ptype === 'Recycling';
  const isBulk = ptype === 'Bulk';
  const isYard = ptype === 'Yard Debris/Grass/Leaves';
  document.getElementById('mPickupDayWrap').classList.toggle('hidden', isBulk);
  document.getElementById('mBinsOver35Wrap').classList.toggle('hidden', !isRefuseOrRec);
  document.getElementById('mContainersWrap').classList.toggle('hidden', !isRefuseOrRec);
  document.getElementById('mBulkWrap').classList.toggle('hidden', !isBulk);
  document.getElementById('mYardWrap').classList.toggle('hidden', !isYard);
}

pServiceEl.addEventListener('change', updateFormVisibility);
mPickupTypeEl.addEventListener('change', updateFormVisibility);

function getSelectedContainers() {
  return Array.from(document.querySelectorAll('.mContainer:checked')).map(cb => cb.value);
}

function setSelectedContainers(values) {
  const set = new Set(Array.isArray(values) && values.length ? values : ['Bins']);
  document.querySelectorAll('.mContainer').forEach(cb => {
    cb.checked = set.has(cb.value);
  });
}

function buildFormPayload(includeKey) {
  const service = pServiceEl.value;
  const address = document.getElementById('pAddress').value.trim();
  const base = { service, address };
  if (includeKey) {
    const key = document.getElementById('pKey').value.trim();
    base.key = key;
    base.label = document.getElementById('pLabel').value.trim() || key;
  }
  if (service === 'missed-pickup') {
    const pickup_type = mPickupTypeEl.value;
    const containers = getSelectedContainers();
    return {
      ...base,
      pickup_type,
      pickup_day: document.getElementById('mPickupDay').value || null,
      container_types: containers.length ? containers : ['Bins'],
      bins_over_35_gal: document.getElementById('mBinsOver35').value,
      bulk_on_pickup_day: document.getElementById('mBulkOnDay').value,
      bulk_item_count: document.getElementById('mBulkCount').value,
      bulk_description: document.getElementById('mBulkDesc').value.trim() || null,
      yard_special_pickup: document.getElementById('mYardSpecial').value,
      yard_bagged_or_bundled: document.getElementById('mYardBagged').value,
      yard_bag_count: document.getElementById('mYardCount').value.trim() || '1',
      additional_info: document.getElementById('mAdditionalInfo').value.trim() || null,
      description: document.getElementById('mAdditionalInfo').value.trim() || document.getElementById('mBulkDesc').value.trim() || null,
    };
  }
  return {
    ...base,
    description: document.getElementById('pDesc').value.trim(),
    vehicle: document.getElementById('pVehicle').value.trim() || 'N/A',
    plate: document.getElementById('pPlate').value.trim() || null,
    day: document.getElementById('pDay').value.trim() || 'N/A',
    time: document.getElementById('pTime').value.trim() || 'N/A',
  };
}

function formatPresetSummary(p) {
  if ((p.service || 'parking') === 'missed-pickup') {
    const ptype = p.pickup_type || 'Refuse';
    const parts = [ptype];
    if (ptype === 'Refuse' || ptype === 'Recycling') {
      parts.push(`Day: ${p.pickup_day || 'Auto'}`);
      parts.push((p.container_types || ['Bins']).join(' + '));
      parts.push(`>35 gal: ${p.bins_over_35_gal || 'No'}`);
    } else if (ptype === 'Bulk') {
      parts.push(`Items: ${p.bulk_item_count || '1'}`);
      if (p.bulk_description || p.description) parts.push(p.bulk_description || p.description);
    } else if (ptype === 'Yard Debris/Grass/Leaves') {
      parts.push(`Day: ${p.pickup_day || 'Auto'}`);
      parts.push(`Bags: ${p.yard_bag_count || '1'}`);
    }
    if (p.additional_info) parts.push(p.additional_info);
    return parts.join(' · ');
  }
  return p.description || '';
}

function renderPresets() {
  const grid = document.getElementById('presetsGrid');
  grid.innerHTML = '';
  const keys = Object.keys(presets);
  if (keys.length === 0) {
    grid.innerHTML = '<div style="color:var(--muted);">No saved presets yet. Add one below!</div>';
    return;
  }
  for (const key of keys) {
    const p = presets[key];
    const svc = p.service || 'parking';
    const card = document.createElement('div');
    card.className = 'card';
    card.innerHTML = `
      <div class="card-header">
        <h3 class="card-title"></h3>
        <div class="card-badges">
          <span class="service-tag"></span>
          <span class="card-key"></span>
        </div>
      </div>
      <div class="card-address"></div>
      <div class="card-desc"></div>
      <div class="card-actions">
        <button class="btn-primary report-btn">Report Now</button>
        <button class="btn-secondary edit-btn" title="Load into form below">Edit</button>
        <button class="btn-danger delete-btn" title="Delete preset">✕</button>
      </div>
    `;
    card.querySelector('.card-title').textContent = p.label || key;
    const tag = card.querySelector('.service-tag');
    if (svc === 'missed-pickup') {
      tag.textContent = `Missed ${p.pickup_type || 'Refuse'}`;
      tag.classList.add('missed-pickup');
    } else {
      tag.textContent = 'Illegal Parking';
    }
    card.querySelector('.card-key').textContent = key;
    card.querySelector('.card-address').textContent = p.address;
    card.querySelector('.card-desc').textContent = formatPresetSummary(p);

    card.querySelector('.report-btn').addEventListener('click', () => triggerReport({ preset: key }));
    card.querySelector('.edit-btn').addEventListener('click', () => {
      pServiceEl.value = svc;
      document.getElementById('pKey').value = key;
      document.getElementById('pLabel').value = p.label || key;
      document.getElementById('pAddress').value = p.address || '';
      if (svc === 'missed-pickup') {
        mPickupTypeEl.value = p.pickup_type || 'Refuse';
        document.getElementById('mPickupDay').value = p.pickup_day || '';
        setSelectedContainers(p.container_types);
        document.getElementById('mBinsOver35').value = p.bins_over_35_gal || 'No';
        document.getElementById('mBulkOnDay').value = p.bulk_on_pickup_day || 'Yes';
        document.getElementById('mBulkCount').value = p.bulk_item_count || '1';
        document.getElementById('mBulkDesc').value = p.bulk_description || p.description || '';
        document.getElementById('mYardSpecial').value = p.yard_special_pickup || 'No';
        document.getElementById('mYardBagged').value = p.yard_bagged_or_bundled || 'Yes';
        document.getElementById('mYardCount').value = p.yard_bag_count || '1';
        document.getElementById('mAdditionalInfo').value = p.additional_info || '';
      } else {
        document.getElementById('pDesc').value = p.description || '';
        document.getElementById('pVehicle').value = p.vehicle && p.vehicle !== 'N/A' ? p.vehicle : '';
        document.getElementById('pPlate').value = p.plate || '';
        document.getElementById('pDay').value = p.day && p.day !== 'N/A' ? p.day : '';
        document.getElementById('pTime').value = p.time && p.time !== 'N/A' ? p.time : '';
      }
      updateFormVisibility();
      document.getElementById('pKey').focus();
    });
    card.querySelector('.delete-btn').addEventListener('click', async () => {
      if (!confirm(`Delete preset "${p.label || key}"?`)) return;
      await fetch(`/api/presets/${encodeURIComponent(key)}`, { method: 'DELETE' });
      await loadState();
    });
    grid.appendChild(card);
  }
}

async function triggerReport(payload) {
  if (isBusy) return;
  const dryRun = document.getElementById('dryRunToggle').checked;
  const useBrowser = document.getElementById('browserModeToggle').checked;
  const photo = await readSelectedPhoto();
  const body = { ...payload, dry_run: dryRun, use_browser: useBrowser };
  if (photo) body.photo = photo;

  setBusy(true);
  const targetName = payload.preset ? (presets[payload.preset]?.label || payload.preset) : payload.address;
  setStatus(
    '',
    `<span class="spinner"></span> Submitting PGH 311 report for "${targetName}"...`,
    useBrowser
      ? 'Launching headless Chrome, matching GIS address, and filling steps 1-5 (~20-30s)...'
      : 'Calling PGH 311 backend endpoints directly—no browser or map tiles (~1-3s)...'
  );

  try {
    const res = await fetch('/api/report', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok || data.status === 'error') {
      throw new Error(data.error || 'Submission failed');
    }
    if (data.status === 'submitted') {
      setStatus(
        'success',
        `Submitted! Confirmation ID: ${data.service_request_id}`,
        `Matched Address : ${data.matched_address}\\nDescription     : ${data.description}` +
        (data.expected_resolution_date ? `\\nEst. Resolution : ${data.expected_resolution_date}` : '')
      );
    } else {
      setStatus(
        'success',
        `Dry-Run Complete (Stopped at Step 5 Review)`,
        `Matched Address : ${data.matched_address}\\nDescription     : ${data.description}` +
        (data.contact ? `\\nContact         : ${[data.contact.first_name, data.contact.last_name, data.contact.email, data.contact.phone].filter(Boolean).join(' | ')}` : '\\nContact         : Anonymous') +
        (data.photos_uploaded?.length ? `\\nPhotos Uploaded : ${data.photos_uploaded.join(', ')}` : '')
      );
    }
  } catch (err) {
    setStatus('error', 'Error Submitting Report', err.message || String(err));
  } finally {
    setBusy(false);
  }
}

document.getElementById('contactForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const payload = {
    first_name: document.getElementById('cFirstName').value.trim() || null,
    last_name: document.getElementById('cLastName').value.trim() || null,
    email: document.getElementById('cEmail').value.trim() || null,
    phone: document.getElementById('cPhone').value.trim() || null,
  };
  await fetch('/api/contact', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  await loadState();
  setStatus('success', 'Saved Default Contact Profile', JSON.stringify(payload, null, 2));
});

document.getElementById('clearContactBtn').addEventListener('click', async () => {
  const payload = { first_name: null, last_name: null, email: null, phone: null };
  await fetch('/api/contact', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  await loadState();
  setStatus('success', 'Cleared Default Contact Profile (Anonymous Mode)', '');
});

document.getElementById('presetForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const payload = buildFormPayload(true);
  if (!payload.key || !payload.address) return;
  if (payload.service === 'parking' && !payload.description) {
    alert('Please enter an Issue Description for an Illegal Parking preset.');
    return;
  }
  if (payload.service === 'missed-pickup' && payload.pickup_type === 'Bulk' && !payload.bulk_description) {
    alert('Please describe the bulk items for a Bulk missed pick up.');
    return;
  }
  const res = await fetch('/api/presets', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (!res.ok || data.status === 'error') {
    setStatus('error', 'Error Saving Preset', data.error || 'Could not save preset');
    return;
  }
  await loadState();
  setStatus('success', `Saved preset "${payload.label}" (${payload.key})`, `CLI usage: ./report_parking.py --preset ${payload.key}`);
});

document.getElementById('submitAdhocBtn').addEventListener('click', () => {
  const payload = buildFormPayload(false);
  if (!payload.address) {
    alert('Please enter a Pittsburgh Address.');
    return;
  }
  if (payload.service === 'parking' && !payload.description) {
    alert('Please enter an Issue Description.');
    return;
  }
  if (payload.service === 'missed-pickup' && payload.pickup_type === 'Bulk' && !payload.bulk_description) {
    alert('Please describe the bulk items.');
    return;
  }
  triggerReport(payload);
});

updateFormVisibility();
loadState();
</script>
</body>
</html>
"""


def run_web_server(
    host: str = "127.0.0.1",
    port: int = 8311,
    presets_path: Path = DEFAULT_PRESETS_PATH,
    open_browser: bool = False,
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"[web] {self.address_string()} - {fmt % args}\n")

        def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(data, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/":
                body = WEB_UI_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/presets":
                self._send_json(load_config(presets_path))
                return
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/api/contact":
                data = self._read_json()
                contact_data = {
                    "first_name": (data.get("first_name") or "").strip() or None,
                    "last_name": (data.get("last_name") or "").strip() or None,
                    "email": (data.get("email") or "").strip() or None,
                    "phone": (data.get("phone") or "").strip() or None,
                }
                save_contact_config(contact_data, presets_path)
                self._send_json({"status": "ok", "contact": contact_data})
                return

            if parsed.path == "/api/presets":
                data = self._read_json()
                key = str(data.get("key", "")).strip()
                address = str(data.get("address", "")).strip()
                description = str(data.get("description") or "").strip()
                try:
                    service = normalize_service(data.get("service"))
                except ValueError as exc:
                    self._send_json(
                        {"status": "error", "error": str(exc)},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                if not key or not address or (service == SERVICE_PARKING and not description):
                    msg = (
                        "key and address are required"
                        if service == SERVICE_MISSED_PICKUP
                        else "key, address, and description are required"
                    )
                    self._send_json(
                        {"status": "error", "error": msg},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                full_cfg = load_config(presets_path)
                presets = full_cfg["presets"]
                if service == SERVICE_MISSED_PICKUP:
                    try:
                        _, resolved_meta = _build_missed_pickup_attributes(
                            pickup_type=data.get("pickup_type") or "Refuse",
                            pickup_day=data.get("pickup_day"),
                            container_types=data.get("container_types"),
                            bins_over_35_gal=data.get("bins_over_35_gal") or "No",
                            bulk_on_pickup_day=data.get("bulk_on_pickup_day") or "Yes",
                            bulk_item_count=data.get("bulk_item_count") or "1",
                            bulk_description=data.get("bulk_description") or description,
                            yard_special_pickup=data.get("yard_special_pickup") or "No",
                            yard_bagged_or_bundled=data.get("yard_bagged_or_bundled") or "Yes",
                            yard_bag_count=data.get("yard_bag_count") or "1",
                        )
                    except ValueError as exc:
                        self._send_json(
                            {"status": "error", "error": str(exc)},
                            status=HTTPStatus.BAD_REQUEST,
                        )
                        return
                    presets[key] = {
                        "service": SERVICE_MISSED_PICKUP,
                        "label": str(data.get("label") or key).strip(),
                        "address": address,
                        "description": description or None,
                        "pickup_type": resolved_meta["pickup_type"],
                        "pickup_day": data.get("pickup_day") or None,
                        "container_types": normalize_container_types(data.get("container_types")),
                        "bins_over_35_gal": data.get("bins_over_35_gal") or "No",
                        "bulk_on_pickup_day": data.get("bulk_on_pickup_day") or "Yes",
                        "bulk_item_count": data.get("bulk_item_count") or "1",
                        "bulk_description": data.get("bulk_description") or None,
                        "yard_special_pickup": data.get("yard_special_pickup") or "No",
                        "yard_bagged_or_bundled": data.get("yard_bagged_or_bundled") or "Yes",
                        "yard_bag_count": str(data.get("yard_bag_count") or "1"),
                        "additional_info": data.get("additional_info") or None,
                        "location_details": data.get("location_details") or None,
                    }
                else:
                    presets[key] = {
                        "service": SERVICE_PARKING,
                        "label": str(data.get("label") or key).strip(),
                        "address": address,
                        "description": description,
                        "report_type": data.get("report_type") or "Illegal Parking",
                        "day": data.get("day") or "N/A",
                        "time": data.get("time") or "N/A",
                        "has_plate": "Yes" if data.get("plate") else (data.get("has_plate") or "Unsure"),
                        "plate": data.get("plate") or None,
                        "vehicle": data.get("vehicle") or "N/A",
                        "duration": data.get("duration") or "N/A",
                        "additional_info": data.get("additional_info") or None,
                        "location_details": data.get("location_details") or None,
                    }
                save_presets_config(presets, presets_path)
                self._send_json({"status": "ok", "presets": presets})
                return

            if parsed.path == "/api/report":
                data = self._read_json()
                preset_key = data.get("preset")
                full_cfg = load_config(presets_path)
                presets = full_cfg["presets"]
                contact_cfg = full_cfg["contact"]
                if preset_key:
                    if preset_key not in presets:
                        self._send_json(
                            {"status": "error", "error": f"Unknown preset: {preset_key}"},
                            status=HTTPStatus.BAD_REQUEST,
                        )
                        return
                    cfg = dict(presets[preset_key])
                else:
                    cfg = data

                temp_photo_path: str | None = None
                photo_paths: list[str] = []
                try:
                    service = normalize_service(cfg.get("service"))
                    photo_obj = data.get("photo")
                    if isinstance(photo_obj, dict) and photo_obj.get("data_base64"):
                        raw_bytes = base64.b64decode(photo_obj["data_base64"])
                        orig_name = os.path.basename(photo_obj.get("name") or "upload.jpg")
                        _, ext = os.path.splitext(orig_name)
                        ext = ext or ".jpg"
                        fd, temp_photo_path = tempfile.mkstemp(suffix=ext, prefix="pgh311_")
                        with os.fdopen(fd, "wb") as f:
                            f.write(raw_bytes)
                        photo_paths.append(temp_photo_path)

                    common_contact = {
                        "first_name": cfg.get("first_name") or contact_cfg.get("first_name"),
                        "last_name": cfg.get("last_name") or contact_cfg.get("last_name"),
                        "email": cfg.get("email") or contact_cfg.get("email"),
                        "phone": cfg.get("phone") or contact_cfg.get("phone"),
                        "dry_run": bool(data.get("dry_run", False)),
                        "verbose": True,
                    }
                    if service == SERVICE_MISSED_PICKUP:
                        mdef = full_cfg.get("missed_pickup_defaults") or {}
                        missed_kwargs = {
                            "address": cfg["address"],
                            "description": cfg.get("description"),
                            "photo_paths": photo_paths,
                            "pickup_type": cfg.get("pickup_type") or mdef.get("pickup_type") or "Refuse",
                            "pickup_day": cfg.get("pickup_day") or mdef.get("pickup_day"),
                            "container_types": cfg.get("container_types") or mdef.get("container_types"),
                            "bins_over_35_gal": cfg.get("bins_over_35_gal") or mdef.get("bins_over_35_gal") or "No",
                            "bulk_on_pickup_day": cfg.get("bulk_on_pickup_day") or mdef.get("bulk_on_pickup_day") or "Yes",
                            "bulk_item_count": cfg.get("bulk_item_count") or mdef.get("bulk_item_count") or "1",
                            "bulk_description": cfg.get("bulk_description") or mdef.get("bulk_description"),
                            "yard_special_pickup": cfg.get("yard_special_pickup") or mdef.get("yard_special_pickup") or "No",
                            "yard_bagged_or_bundled": cfg.get("yard_bagged_or_bundled") or mdef.get("yard_bagged_or_bundled") or "Yes",
                            "yard_bag_count": str(cfg.get("yard_bag_count") or mdef.get("yard_bag_count") or "1"),
                            "additional_info": cfg.get("additional_info") or mdef.get("additional_info"),
                            "location_details": cfg.get("location_details") or mdef.get("location_details"),
                            **common_contact,
                        }
                        if data.get("use_browser"):
                            res = submit_missed_pickup_report(**missed_kwargs, headless=True)
                        else:
                            res = submit_missed_pickup_report_direct(**missed_kwargs)
                    else:
                        report_kwargs = {
                            "address": cfg["address"],
                            "description": cfg["description"],
                            "photo_paths": photo_paths,
                            "report_type": cfg.get("report_type") or "Illegal Parking",
                            "day_of_week": cfg.get("day") or "N/A",
                            "time_of_day": cfg.get("time") or "N/A",
                            "has_plate": cfg.get("has_plate") or "Unsure",
                            "plate_number": cfg.get("plate"),
                            "vehicle_description": cfg.get("vehicle") or "N/A",
                            "duration": cfg.get("duration") or "N/A",
                            "additional_info": cfg.get("additional_info"),
                            "location_details": cfg.get("location_details"),
                            **common_contact,
                        }
                        if data.get("use_browser"):
                            res = submit_parking_report(**report_kwargs, headless=True)
                        else:
                            res = submit_parking_report_direct(**report_kwargs)
                    self._send_json(res)
                except Exception as exc:
                    self._send_json(
                        {"status": "error", "error": str(exc)},
                        status=HTTPStatus.INTERNAL_SERVER_ERROR,
                    )
                finally:
                    if temp_photo_path and os.path.exists(temp_photo_path):
                        try:
                            os.unlink(temp_photo_path)
                        except OSError:
                            pass
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_DELETE(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path.startswith("/api/presets/"):
                from urllib.parse import unquote

                key = unquote(parsed.path[len("/api/presets/") :])
                full_cfg = load_config(presets_path)
                presets = full_cfg["presets"]
                if key in presets:
                    del presets[key]
                    save_presets_config(presets, presets_path)
                self._send_json({"status": "ok", "presets": presets})
                return
            self.send_error(HTTPStatus.NOT_FOUND)

    server = ThreadingHTTPServer((host, port), Handler)
    url = f"http://{host}:{port}"
    print(f"PGH 311 One-Click Web UI running at {url}", file=sys.stderr)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server.", file=sys.stderr)
        server.server_close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Report illegal parking or missed trash/recycling pickups to Pittsburgh 311 "
            "(https://pittsburghpa.my.site.com/311/s/)."
        )
    )
    parser.add_argument(
        "address",
        nargs="?",
        default=None,
        help="Street address or intersection in Pittsburgh (or omit when using --preset / --serve).",
    )
    parser.add_argument(
        "description",
        nargs="?",
        default=None,
        help="Short description (required for parking and bulk missed pick up; optional additional info for refuse/recycling/yard debris).",
    )
    parser.add_argument(
        "--service",
        choices=[SERVICE_PARKING, SERVICE_MISSED_PICKUP],
        default=None,
        help="PGH 311 service type: 'parking' (default) or 'missed-pickup' (inherited from --preset if set).",
    )
    parser.add_argument(
        "--missed-pickup",
        "--trash",
        action="store_true",
        dest="missed_pickup",
        help="Shorthand for --service missed-pickup.",
    )
    parser.add_argument(
        "-P",
        "--preset",
        default=None,
        help="Submit using a saved preset name from presets.json.",
    )
    parser.add_argument(
        "--list-presets",
        action="store_true",
        help="List all saved presets and default contact info from presets.json and exit.",
    )
    parser.add_argument(
        "--save-preset",
        default=None,
        metavar="NAME",
        help="Save the provided address/description/options as a named preset in presets.json.",
    )
    parser.add_argument(
        "--preset-label",
        default=None,
        help="Optional human-readable display label when using --save-preset.",
    )
    parser.add_argument(
        "--delete-preset",
        default=None,
        metavar="NAME",
        help="Delete a named preset from presets.json and exit.",
    )
    parser.add_argument(
        "--save-contact",
        action="store_true",
        help="Save --email, --phone, --first-name, --last-name as the default contact profile in presets.local.json.",
    )
    parser.add_argument(
        "--clear-contact",
        action="store_true",
        help="Clear the saved default contact profile in presets.local.json (revert to anonymous).",
    )
    parser.add_argument(
        "--anonymous",
        action="store_true",
        help="Ignore any saved contact profile for this run and submit anonymously.",
    )
    parser.add_argument(
        "--first-name",
        default=None,
        help="Step 4 Contact: First name.",
    )
    parser.add_argument(
        "--last-name",
        default=None,
        help="Step 4 Contact: Last name (auto-fills 'Resident' if email/phone is set without last name).",
    )
    parser.add_argument(
        "--email",
        default=None,
        help="Step 4 Contact: Email address.",
    )
    parser.add_argument(
        "--phone",
        default=None,
        help="Step 4 Contact: 10-digit US phone number (e.g. '412-555-1234').",
    )
    parser.add_argument(
        "--presets-file",
        default=str(DEFAULT_PRESETS_PATH),
        help=f"Path to presets JSON file (default: {DEFAULT_PRESETS_PATH}).",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Start the local one-click Web UI server.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8311,
        help="Port for --serve Web UI (default: 8311).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host for --serve Web UI (default: 127.0.0.1).",
    )
    parser.add_argument(
        "-p",
        "--photo",
        action="append",
        dest="photos",
        default=[],
        help="Optional path to a photo/attachment to upload (can be specified multiple times).",
    )
    parser.add_argument(
        "--report-type",
        choices=["Illegal Parking", "Boat or Trailer Parked on Street"],
        default=None,
        help="Question 1: Type of violation (default: 'Illegal Parking').",
    )
    parser.add_argument(
        "--day",
        default=None,
        help="Question 3: Day of the week when issue occurs (blank or 'N/A' uses the current Pittsburgh day).",
    )
    parser.add_argument(
        "--time",
        default=None,
        help="Question 4: Time of day/night when issue occurs (blank or 'N/A' uses the current Pittsburgh time).",
    )
    parser.add_argument(
        "--has-plate",
        choices=["Yes", "No", "Unsure"],
        default=None,
        help="Question 5: Does the vehicle have a license plate? (default: 'Unsure').",
    )
    parser.add_argument(
        "--plate",
        default=None,
        help="License plate number (automatically sets --has-plate to 'Yes').",
    )
    parser.add_argument(
        "--vehicle",
        default=None,
        help="Question 6: Vehicle/boat/trailer description (default: 'N/A').",
    )
    parser.add_argument(
        "--duration",
        default=None,
        help="Question 7: How long the vehicle has been in place (default: 'N/A').",
    )
    parser.add_argument(
        "--pickup-type",
        choices=list(MISSED_PICKUP_TYPES),
        default=None,
        help="Missed Pick Up Q1: Type of missed pick up (default: 'Refuse').",
    )
    parser.add_argument(
        "--pickup-day",
        choices=list(PICKUP_DAYS),
        default=None,
        help="Missed Pick Up: Usual pick up day for this address (default: current Pittsburgh weekday, or 'Not Sure' on weekends).",
    )
    parser.add_argument(
        "--container",
        action="append",
        dest="containers",
        default=None,
        help="Missed Pick Up (Refuse/Recycling): Placed out in Bins, Bags, and/or Loose (repeatable or comma-separated; default: 'Bins').",
    )
    parser.add_argument(
        "--bins-over-35",
        choices=list(YES_NO_UNSURE),
        default=None,
        help="Missed Pick Up (Refuse/Recycling): Are the bin(s) larger than 35 gallons? (default: 'No').",
    )
    parser.add_argument(
        "--bulk-on-pickup-day",
        choices=list(YES_NO),
        default=None,
        help="Missed Pick Up (Bulk): Placed out on usual scheduled pick up day? (default: 'Yes').",
    )
    parser.add_argument(
        "--bulk-item-count",
        choices=list(BULK_ITEM_COUNTS),
        default=None,
        help="Missed Pick Up (Bulk): Number of bulk items placed out (default: '1').",
    )
    parser.add_argument(
        "--bulk-description",
        default=None,
        help="Missed Pick Up (Bulk): Description of the bulk items placed at the curb (defaults to positional description).",
    )
    parser.add_argument(
        "--yard-special",
        choices=list(YARD_SPECIAL_OPTIONS),
        default=None,
        help="Missed Pick Up (Yard Debris): Part of Spring/Fall Special Yard Debris Pick Up? (default: 'No').",
    )
    parser.add_argument(
        "--yard-bagged",
        choices=list(YES_NO),
        default=None,
        help="Missed Pick Up (Yard Debris): Was the debris bagged or bundled? (default: 'Yes').",
    )
    parser.add_argument(
        "--yard-bag-count",
        default=None,
        help="Missed Pick Up (Yard Debris): How many bags/bundles? (default: '1').",
    )
    parser.add_argument(
        "--additional-info",
        default=None,
        help="Optional 'Additional Information' field on the Details step.",
    )
    parser.add_argument(
        "--location-details",
        default=None,
        help="Optional 'Additional Information' field on the Location step.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build and validate the report without submitting it to PGH 311.",
    )
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Use the slower Playwright/Chrome workflow instead of direct HTTP.",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Run browser in visible (non-headless) mode (implies --browser).",
    )
    parser.add_argument(
        "--screenshot",
        default=None,
        help="Optional browser-mode screenshot path (implies --browser).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output result as JSON.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress progress logs on stderr.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    presets_path = Path(args.presets_file).expanduser().resolve()

    if args.serve:
        run_web_server(host=args.host, port=args.port, presets_path=presets_path)
        return 0

    full_cfg = load_config(presets_path)
    presets = full_cfg["presets"]
    contact_cfg = full_cfg["contact"]

    if args.clear_contact:
        local_path = save_contact_config(
            {
                "first_name": None,
                "last_name": None,
                "email": None,
                "phone": None,
            },
            presets_path,
        )
        print(f"Cleared saved contact profile in {local_path}.")
        return 0

    if args.save_contact:
        new_contact = {
            "first_name": args.first_name if args.first_name is not None else contact_cfg.get("first_name"),
            "last_name": args.last_name if args.last_name is not None else contact_cfg.get("last_name"),
            "email": args.email if args.email is not None else contact_cfg.get("email"),
            "phone": args.phone if args.phone is not None else contact_cfg.get("phone"),
        }
        local_path = save_contact_config(new_contact, presets_path)
        contact_cfg = new_contact
        print(f"Saved default contact profile to {local_path} (gitignored):")
        print(f"  First Name : {contact_cfg.get('first_name') or '(none)'}")
        print(f"  Last Name  : {contact_cfg.get('last_name') or '(auto: Resident)'}")
        print(f"  Email      : {contact_cfg.get('email') or '(none)'}")
        print(f"  Phone      : {contact_cfg.get('phone') or '(none)'}")
        if not args.preset and not args.address:
            return 0

    if args.list_presets:
        if args.json:
            print(json.dumps(full_cfg, indent=2))
        else:
            has_contact = any(contact_cfg.values())
            local_path = get_local_presets_path(presets_path)
            print(f"Default Contact ({local_path}):")
            if has_contact:
                print(
                    f"  Name: {contact_cfg.get('first_name') or ''} {contact_cfg.get('last_name') or '(auto: Resident)'}".strip()
                )
                print(f"  Email: {contact_cfg.get('email') or '(none)'} | Phone: {contact_cfg.get('phone') or '(none)'}")
            else:
                print("  Anonymous (all contact fields blank)")
            print()
            if not presets:
                print("No presets saved.")
            else:
                print(f"Saved Presets ({presets_path}):")
                for k, v in presets.items():
                    label = v.get("label") or k
                    svc = normalize_service(v.get("service"))
                    if svc == SERVICE_MISSED_PICKUP:
                        ptype = v.get("pickup_type") or "Refuse"
                        print(f"  {k:<18} | [missed-pickup: {ptype}] {label} — {v.get('address')}")
                        extra = v.get("additional_info") or v.get("bulk_description") or v.get("description")
                        if extra:
                            print(f"  {'':<18}   \"{extra}\"")
                    else:
                        print(f"  {k:<18} | [parking] {label} — {v.get('address')}")
                        print(f"  {'':<18}   \"{v.get('description')}\"")
        return 0

    if args.delete_preset:
        if args.delete_preset not in presets:
            print(f"Error: Preset '{args.delete_preset}' not found.", file=sys.stderr)
            return 1
        del presets[args.delete_preset]
        save_presets_config(presets, presets_path)
        print(f"Deleted preset '{args.delete_preset}'.")
        return 0

    # Resolve fields from preset + CLI overrides
    preset_cfg: dict[str, Any] = {}
    if args.preset:
        if args.preset not in presets:
            available = ", ".join(presets.keys()) or "none"
            print(
                f"Error: Unknown preset '{args.preset}'. Available presets: {available}",
                file=sys.stderr,
            )
            return 1
        preset_cfg = presets[args.preset]

    has_missed_flag = any(
        [
            args.missed_pickup,
            args.pickup_type is not None,
            args.pickup_day is not None,
            args.containers is not None,
            args.bins_over_35 is not None,
            args.bulk_on_pickup_day is not None,
            args.bulk_item_count is not None,
            args.bulk_description is not None,
            args.yard_special is not None,
            args.yard_bagged is not None,
            args.yard_bag_count is not None,
        ]
    )
    if args.service:
        service = normalize_service(args.service)
    elif has_missed_flag:
        service = SERVICE_MISSED_PICKUP
    else:
        service = normalize_service(preset_cfg.get("service"))

    address = args.address or preset_cfg.get("address")
    description = args.description or preset_cfg.get("description")
    report_type = args.report_type or preset_cfg.get("report_type") or "Illegal Parking"
    day = args.day or preset_cfg.get("day") or "N/A"
    time_of_day = args.time or preset_cfg.get("time") or "N/A"
    has_plate = args.has_plate or preset_cfg.get("has_plate") or "Unsure"
    plate = args.plate if args.plate is not None else preset_cfg.get("plate")
    vehicle = args.vehicle or preset_cfg.get("vehicle") or "N/A"
    duration = args.duration or preset_cfg.get("duration") or "N/A"

    missed_defaults = full_cfg.get("missed_pickup_defaults") or {}
    pickup_type = (
        args.pickup_type
        or preset_cfg.get("pickup_type")
        or missed_defaults.get("pickup_type")
        or "Refuse"
    )
    pickup_day = (
        args.pickup_day
        if args.pickup_day is not None
        else (preset_cfg.get("pickup_day") or missed_defaults.get("pickup_day"))
    )
    container_types = (
        args.containers
        if args.containers is not None
        else (preset_cfg.get("container_types") or missed_defaults.get("container_types"))
    )
    bins_over_35_gal = (
        args.bins_over_35
        or preset_cfg.get("bins_over_35_gal")
        or missed_defaults.get("bins_over_35_gal")
        or "No"
    )
    bulk_on_pickup_day = (
        args.bulk_on_pickup_day
        or preset_cfg.get("bulk_on_pickup_day")
        or missed_defaults.get("bulk_on_pickup_day")
        or "Yes"
    )
    bulk_item_count = (
        args.bulk_item_count
        or preset_cfg.get("bulk_item_count")
        or missed_defaults.get("bulk_item_count")
        or "1"
    )
    bulk_description = (
        args.bulk_description
        if args.bulk_description is not None
        else (preset_cfg.get("bulk_description") or missed_defaults.get("bulk_description"))
    )
    yard_special_pickup = (
        args.yard_special
        or preset_cfg.get("yard_special_pickup")
        or missed_defaults.get("yard_special_pickup")
        or "No"
    )
    yard_bagged_or_bundled = (
        args.yard_bagged
        or preset_cfg.get("yard_bagged_or_bundled")
        or missed_defaults.get("yard_bagged_or_bundled")
        or "Yes"
    )
    yard_bag_count = (
        args.yard_bag_count
        or preset_cfg.get("yard_bag_count")
        or missed_defaults.get("yard_bag_count")
        or "1"
    )

    additional_info = (
        args.additional_info
        if args.additional_info is not None
        else (
            preset_cfg.get("additional_info")
            or (
                missed_defaults.get("additional_info")
                if service == SERVICE_MISSED_PICKUP
                else None
            )
        )
    )
    location_details = (
        args.location_details
        if args.location_details is not None
        else (
            preset_cfg.get("location_details")
            or (
                missed_defaults.get("location_details")
                if service == SERVICE_MISSED_PICKUP
                else None
            )
        )
    )

    if args.anonymous:
        first_name = last_name = email = phone = None
    else:
        first_name = args.first_name or preset_cfg.get("first_name") or contact_cfg.get("first_name")
        last_name = args.last_name or preset_cfg.get("last_name") or contact_cfg.get("last_name")
        email = args.email or preset_cfg.get("email") or contact_cfg.get("email")
        phone = args.phone or preset_cfg.get("phone") or contact_cfg.get("phone")

    if args.save_preset:
        if service == SERVICE_MISSED_PICKUP:
            if not address:
                print(
                    "Error: Address is required when using --save-preset.",
                    file=sys.stderr,
                )
                return 1
            try:
                _, resolved_meta = _build_missed_pickup_attributes(
                    pickup_type=pickup_type,
                    pickup_day=pickup_day,
                    container_types=container_types,
                    bins_over_35_gal=bins_over_35_gal,
                    bulk_on_pickup_day=bulk_on_pickup_day,
                    bulk_item_count=bulk_item_count,
                    bulk_description=bulk_description or description,
                    yard_special_pickup=yard_special_pickup,
                    yard_bagged_or_bundled=yard_bagged_or_bundled,
                    yard_bag_count=yard_bag_count,
                )
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
            presets[args.save_preset] = {
                "service": SERVICE_MISSED_PICKUP,
                "label": args.preset_label or preset_cfg.get("label") or args.save_preset,
                "address": address,
                "description": description,
                "pickup_type": resolved_meta["pickup_type"],
                "pickup_day": pickup_day,
                "container_types": normalize_container_types(container_types),
                "bins_over_35_gal": bins_over_35_gal,
                "bulk_on_pickup_day": bulk_on_pickup_day,
                "bulk_item_count": bulk_item_count,
                "bulk_description": bulk_description,
                "yard_special_pickup": yard_special_pickup,
                "yard_bagged_or_bundled": yard_bagged_or_bundled,
                "yard_bag_count": str(yard_bag_count),
                "additional_info": additional_info,
                "location_details": location_details,
            }
        else:
            if not address or not description:
                print(
                    "Error: Both address and description are required when using --save-preset.",
                    file=sys.stderr,
                )
                return 1
            presets[args.save_preset] = {
                "service": SERVICE_PARKING,
                "label": args.preset_label or preset_cfg.get("label") or args.save_preset,
                "address": address,
                "description": description,
                "report_type": report_type,
                "day": day,
                "time": time_of_day,
                "has_plate": "Yes" if plate else has_plate,
                "plate": plate,
                "vehicle": vehicle,
                "duration": duration,
                "additional_info": additional_info,
                "location_details": location_details,
            }
        save_presets_config(presets, presets_path)
        print(f"Saved preset '{args.save_preset}' to {presets_path}.")
        if not args.preset and not args.dry_run:
            return 0

    if not address or (service == SERVICE_PARKING and not description):
        if service == SERVICE_MISSED_PICKUP:
            print(
                "Error: Please provide <address>, or use --preset <name>, or --serve.",
                file=sys.stderr,
            )
        else:
            print(
                "Error: Please provide <address> and <description>, or use --preset <name>, or --serve.",
                file=sys.stderr,
            )
        return 1

    use_browser = args.browser or args.headed or bool(args.screenshot)
    try:
        if service == SERVICE_MISSED_PICKUP:
            missed_kwargs = {
                "address": address,
                "description": description,
                "photo_paths": args.photos,
                "pickup_type": pickup_type,
                "pickup_day": pickup_day,
                "container_types": container_types,
                "bins_over_35_gal": bins_over_35_gal,
                "bulk_on_pickup_day": bulk_on_pickup_day,
                "bulk_item_count": bulk_item_count,
                "bulk_description": bulk_description,
                "yard_special_pickup": yard_special_pickup,
                "yard_bagged_or_bundled": yard_bagged_or_bundled,
                "yard_bag_count": str(yard_bag_count),
                "additional_info": additional_info,
                "location_details": location_details,
                "first_name": first_name,
                "last_name": last_name,
                "email": email,
                "phone": phone,
                "dry_run": args.dry_run,
                "verbose": not args.quiet,
            }
            if use_browser:
                res = submit_missed_pickup_report(
                    **missed_kwargs,
                    headless=not args.headed,
                    screenshot_path=args.screenshot,
                )
            else:
                res = submit_missed_pickup_report_direct(**missed_kwargs)
        else:
            report_kwargs = {
                "address": address,
                "description": description,
                "photo_paths": args.photos,
                "report_type": report_type,
                "day_of_week": day,
                "time_of_day": time_of_day,
                "has_plate": has_plate,
                "plate_number": plate,
                "vehicle_description": vehicle,
                "duration": duration,
                "additional_info": additional_info,
                "location_details": location_details,
                "first_name": first_name,
                "last_name": last_name,
                "email": email,
                "phone": phone,
                "dry_run": args.dry_run,
                "verbose": not args.quiet,
            }
            if use_browser:
                res = submit_parking_report(
                    **report_kwargs,
                    headless=not args.headed,
                    screenshot_path=args.screenshot,
                )
            else:
                res = submit_parking_report_direct(**report_kwargs)
    except Exception as exc:
        if args.json:
            print(json.dumps({"status": "error", "error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        if res["status"] == "submitted":
            print("Report Submitted Successfully!")
            print(f"  Confirmation ID : {res['service_request_id']}")
            print(f"  Matched Address : {res['matched_address']}")
            if res.get("expected_resolution_date"):
                print(f"  Est. Resolution : {res['expected_resolution_date']}")
            if res.get("screenshot"):
                print(f"  Screenshot      : {res['screenshot']}")
        else:
            print("Dry Run Complete (Stopped at Step 5 of 5: Review)")
            print(f"  Matched Address : {res['matched_address']}")
            print(f"  Description     : {res['description']}")
            if res.get("contact"):
                c = res["contact"]
                print(
                    f"  Contact         : {' '.join(filter(None, [c.get('first_name'), c.get('last_name')]))} | "
                    f"Email: {c.get('email') or 'none'} | Phone: {c.get('phone') or 'none'}"
                )
            if res.get("photos_uploaded"):
                print(f"  Photos Uploaded : {', '.join(res['photos_uploaded'])}")
            if res.get("screenshot"):
                print(f"  Screenshot      : {res['screenshot']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
