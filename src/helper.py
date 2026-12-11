# Copyright (c) 2017-2026 Splunk Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software distributed under
# the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND,
# either express or implied. See the License for the specific language governing permissions
# and limitations under the License.

import json
import math
import time
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

import requests
from soar_sdk.abstract import SOARClient
from soar_sdk.exceptions import ActionFailure
from soar_sdk.logging import getLogger

from .consts import (
    MSGOFFICE365_AUTH_TYPES,
    MSGOFFICE365_AUTHORITY_URL,
    MSGOFFICE365_CBA_KEY_ERROR,
    MSGOFFICE365_DEFAULT_REQUEST_TIMEOUT,
    MSGOFFICE365_DEFAULT_RETRY_WAIT_TIME,
    MSGOFFICE365_DEFAULT_SCOPE,
    MSGOFFICE365_MAX_PAGES,
    MSGOFFICE365_WELL_KNOWN_FOLDERS_FILTER,
    MSGRAPH_API_URL,
    SERVER_TOKEN_URL,
)


logger = getLogger()


class GraphTokenRejected(ActionFailure):
    """Graph rejected the access token used for this request."""


def escape_odata_string(value: str) -> str:
    """Escape a value embedded inside an OData single-quoted string literal."""
    return value.replace("'", "''")


def quote_graph_search_phrase(value: str) -> str:
    """Quote a caller value as one Microsoft Graph search phrase."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def encode_path_segment(value: str) -> str:
    """Percent-encode a value for safe use as a Microsoft Graph URL path segment.

    Graph message/attachment IDs are base64url-derived and can contain '/', '+',
    and '=', which requests will not encode when embedded directly in a URL path.
    """
    return quote(value, safe="")


def validate_graph_next_link(next_link: str) -> str:
    """Reject pagination links that would carry the asset token off Microsoft Graph."""
    parsed = urlsplit(next_link)
    trusted = urlsplit(MSGRAPH_API_URL)
    if (
        parsed.scheme.casefold() != trusted.scheme.casefold()
        or (parsed.hostname or "").casefold() != (trusted.hostname or "").casefold()
        or parsed.port != trusted.port
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or not parsed.path.startswith(("/v1.0/", "/beta/"))
    ):
        raise ActionFailure("Microsoft Graph returned an untrusted pagination URL")
    return next_link


def validate_attachment_upload_url(upload_url: str) -> str:
    """Validate the preauthenticated Outlook URL returned by Graph."""
    parsed = urlsplit(upload_url)
    try:
        port = parsed.port
    except ValueError:
        raise ActionFailure(
            "Microsoft Graph returned an untrusted attachment upload URL"
        ) from None
    if (
        parsed.scheme.casefold() != "https"
        or (parsed.hostname or "").casefold() != "outlook.office.com"
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or not parsed.path.startswith("/")
    ):
        raise ActionFailure(
            "Microsoft Graph returned an untrusted attachment upload URL"
        )
    return upload_url


def validate_graph_page_count(page_count: int) -> None:
    """Bound pagination even when an upstream keeps returning continuation links."""
    if page_count > MSGOFFICE365_MAX_PAGES:
        raise ActionFailure(
            f"Microsoft Graph pagination exceeded the {MSGOFFICE365_MAX_PAGES}-page safety limit"
        )


@dataclass
class GraphPaginationState:
    page_count: int = 0
    seen_next_links: set[str] = field(default_factory=set)

    def record_page(self, next_link: str | None) -> str | None:
        self.page_count += 1
        validate_graph_page_count(self.page_count)
        if next_link is None:
            return None

        validated_link = validate_graph_next_link(next_link)
        if validated_link in self.seen_next_links:
            raise ActionFailure("Microsoft Graph returned a repeated pagination URL")
        self.seen_next_links.add(validated_link)
        return validated_link


class MsGraphHelper:
    def __init__(self, soar: SOARClient, asset):
        self.soar = soar
        self.asset = asset
        self._access_token = None
        self._refresh_token = None
        self._auth_type = MSGOFFICE365_AUTH_TYPES.get(asset.auth_type, "auto")
        self._number_of_retries = asset.retry_count or 3
        self._retry_wait_time = (
            asset.retry_wait_time or MSGOFFICE365_DEFAULT_RETRY_WAIT_TIME
        )

    def _get_auth_state(self) -> dict:
        return dict(self.asset.auth_state.get_all())

    def _save_auth_state(self, state: dict):
        self.asset.auth_state.put_all(state)

    def _generate_cba_access_token(self):
        import msal  # Lazy import due to BOM issue in msal package

        logger.info("Generating token using Certificate Based Authentication...")
        authority = MSGOFFICE365_AUTHORITY_URL.format(tenant=self.asset.tenant)
        try:
            app_client = msal.ConfidentialClientApplication(
                client_id=self.asset.client_id,
                authority=authority,
                client_credential={
                    "thumbprint": self.asset.certificate_thumbprint,
                    "private_key": self.asset.certificate_private_key,
                },
            )
        except ValueError as e:
            if "private_key" in str(e).lower():
                raise ActionFailure(MSGOFFICE365_CBA_KEY_ERROR) from None
            raise

        res_json = app_client.acquire_token_for_client(
            scopes=[MSGOFFICE365_DEFAULT_SCOPE]
        )
        if error := res_json.get("error"):
            error_message = f"{error}: {res_json.get('error_description')}"
            raise ActionFailure(error_message)
        return res_json

    def _generate_oauth_access_token(self):
        logger.info("Generating token using OAuth Authentication...")
        req_url = SERVER_TOKEN_URL.format(self.asset.tenant)
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        state = self._get_auth_state()

        data = {
            "client_id": self.asset.client_id,
            "client_secret": self.asset.client_secret,
            "grant_type": "client_credentials",
        }

        if not self.asset.admin_access:
            data["scope"] = "offline_access " + (self.asset.scope or "")
            if state.get("code"):
                data["redirect_uri"] = state.get("redirect_uri")
                data["code"] = state.get("code")
                data["grant_type"] = "authorization_code"
            elif self._refresh_token:
                data["refresh_token"] = self._refresh_token
                data["grant_type"] = "refresh_token"
        else:
            data["scope"] = MSGOFFICE365_DEFAULT_SCOPE

        resp = requests.post(
            req_url,
            headers=headers,
            data=data,
            timeout=MSGOFFICE365_DEFAULT_REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()

    def get_token(self, force=False):
        state = self._get_auth_state()
        auth_key = (
            "admin_auth" if self.asset.admin_access else "non_admin_auth"
        )  # pragma: allowlist secret
        auth_state = state.get(auth_key, {})
        if self.asset.admin_access:
            self._access_token = auth_state.get("access_token")
        else:
            self._access_token = auth_state.get("access_token")
            self._refresh_token = auth_state.get("refresh_token")

        expires_at = auth_state.get("expires_at")
        try:
            if isinstance(expires_at, bool):
                raise ValueError
            expires_at = float(expires_at)
            if not math.isfinite(expires_at) or expires_at <= 0:
                expires_at = None
        except (TypeError, ValueError, OverflowError):
            expires_at = None

        if (
            self._access_token
            and not force
            and (expires_at is None or time.time() < expires_at)
        ):
            return

        started_at = time.time()
        if self._auth_type == "cba" or not self.asset.client_secret:
            resp_json = self._generate_cba_access_token()
            state["auth_type"] = "cba"
        else:
            resp_json = self._generate_oauth_access_token()
            state["auth_type"] = "oauth"

        if not resp_json.get("access_token"):
            raise ActionFailure("Token response did not include an access token")

        if (
            not self.asset.admin_access
            and not resp_json.get("refresh_token")
            and self._refresh_token
        ):
            resp_json["refresh_token"] = self._refresh_token

        try:
            expires_in = resp_json.get("expires_in")
            if isinstance(expires_in, bool):
                raise ValueError
            expires_in = float(expires_in)
            if not math.isfinite(expires_in) or expires_in <= 0:
                raise ValueError
            resp_json["expires_at"] = started_at + expires_in
        except (TypeError, ValueError, OverflowError):
            resp_json.pop("expires_at", None)

        if self.asset.admin_access:
            if self.asset.admin_consent:
                state["admin_consent"] = True
            state[auth_key] = resp_json
        else:
            state[auth_key] = resp_json

        self._access_token = resp_json.get("access_token")
        self._refresh_token = resp_json.get("refresh_token")
        self._save_auth_state(state)

    def _make_rest_call(
        self, url, method="get", headers=None, params=None, data=None, download=False
    ):
        if headers is None:
            headers = {}
        headers.update(
            {
                "Authorization": f"Bearer {self._access_token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )

        request_func = getattr(requests, method)
        for _ in range(self._number_of_retries):
            resp = request_func(
                url,
                headers=headers,
                params=params,
                data=data,
                timeout=MSGOFFICE365_DEFAULT_REQUEST_TIMEOUT,
            )
            if resp.status_code == 429:
                retry_after = int(
                    resp.headers.get("Retry-After", self._retry_wait_time)
                )
                time.sleep(min(retry_after, 60))
                continue
            if resp.status_code != 502:
                break
            time.sleep(self._retry_wait_time)

        if download:
            if 200 <= resp.status_code < 399:
                return resp.text

        if resp.status_code == 204:
            return {}

        if not resp.text:
            if 200 <= resp.status_code < 399:
                return {}
            raise ActionFailure(f"Empty response with status {resp.status_code}")

        if "json" in resp.headers.get("Content-Type", ""):
            resp_json = resp.json()
            if 200 <= resp.status_code < 399:
                return resp_json
            error = resp_json.get("error", {})
            if (
                resp.status_code == 401
                and isinstance(error, dict)
                and error.get("code")
                in {
                    "InvalidAuthenticationToken",
                    "ExpiredAuthenticationToken",
                    "TokenExpired",
                }
            ):
                raise GraphTokenRejected(
                    f"API Error {resp.status_code}: {error['code']}"
                )
            error_msg = (
                error.get("message", resp.text)
                if isinstance(error, dict)
                else str(error)
            )
            raise ActionFailure(f"API Error {resp.status_code}: {error_msg}")

        if resp.status_code >= 400:
            raise ActionFailure(f"Error {resp.status_code}: {resp.text[:500]}")
        return {}

    def make_rest_call_helper(
        self,
        endpoint,
        method="get",
        params=None,
        data=None,
        nextLink=None,
        pagination_state: GraphPaginationState | None = None,
        download=False,
        beta=False,
        immutable_ids=False,
        headers: dict | None = None,
    ):
        if pagination_state is not None:
            nextLink = pagination_state.record_page(nextLink)
        elif nextLink is not None:
            raise ActionFailure("Microsoft Graph pagination state is required")

        if nextLink:
            url = nextLink
        else:
            api_version = "beta" if beta else "v1.0"
            url = f"{MSGRAPH_API_URL}/{api_version}{endpoint}"

        def call():
            # Fresh dict per call: _make_rest_call adds auth headers to the dict it receives.
            request_headers = dict(headers or {})
            if immutable_ids:
                # Multiple Prefer values are comma-separated in one header.
                prefer = [request_headers.get("Prefer"), 'IdType="ImmutableId"']
                request_headers["Prefer"] = ", ".join(p for p in prefer if p)
            options = {"headers": request_headers} if request_headers else {}
            return self._make_rest_call(
                url,
                method=method,
                params=params,
                data=data,
                download=download,
                **options,
            )

        try:
            return call()
        except GraphTokenRejected:
            logger.info("Graph rejected the access token; renewing once")
            self.get_token(force=True)
            return call()

    def upload_attachment_chunk(
        self, upload_url: str, content: bytes, content_range: str
    ) -> None:
        """Upload one chunk to a Graph-provided preauthenticated URL."""
        validate_attachment_upload_url(upload_url)
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(content)),
            "Content-Range": content_range,
        }

        attempts = max(1, self._number_of_retries)
        for attempt in range(attempts):
            try:
                response = requests.put(
                    upload_url,
                    headers=headers,
                    data=content,
                    timeout=MSGOFFICE365_DEFAULT_REQUEST_TIMEOUT,
                    allow_redirects=False,
                )
            except requests.RequestException as e:
                raise ActionFailure("Attachment upload request failed") from e

            if response.status_code not in (429, 502):
                break
            if attempt + 1 == attempts:
                break

            retry_after = self._retry_wait_time
            if response.status_code == 429:
                try:
                    retry_after = int(response.headers.get("Retry-After", retry_after))
                except (TypeError, ValueError):
                    retry_after = self._retry_wait_time
            time.sleep(min(max(retry_after, 0), 60))

        if response.status_code not in (200, 201, 202):
            raise ActionFailure(
                f"Attachment upload failed with status {response.status_code}"
            )

    def get_folder_id(self, folder_name: str, email_address: str) -> str | None:
        if not folder_name:
            return None

        if folder_name.lower() in MSGOFFICE365_WELL_KNOWN_FOLDERS_FILTER:
            return folder_name.lower()

        folders = folder_name.split("/")
        parent_folder_id = None

        for folder in folders:
            if not folder:
                continue
            if parent_folder_id:
                endpoint = f"/users/{email_address}/mailFolders/{encode_path_segment(parent_folder_id)}/childFolders"
            else:
                endpoint = f"/users/{email_address}/mailFolders"

            params = {"$filter": f"displayName eq '{escape_odata_string(folder)}'"}
            resp = self.make_rest_call_helper(endpoint, params=params)
            value = resp.get("value", [])
            if not value:
                return None
            parent_folder_id = value[0].get("id")

        return parent_folder_id


def serialize_complex_fields(resp: dict, fields: list[str]) -> dict:
    """Serialize complex fields (dict/list) to JSON strings for ActionOutput."""
    for field in fields:
        if field in resp and resp[field] is not None:
            if isinstance(resp[field], dict | list):
                resp[field] = json.dumps(resp[field])
    return resp
