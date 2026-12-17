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

import base64
import hashlib
import json
import re
import time
from collections.abc import Generator, Iterator
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from html import unescape
from itertools import chain
from logging import DEBUG, Filter, LogRecord, getLogger as get_standard_logger

from bs4 import BeautifulSoup
from pydantic import ValidationError
from soar_sdk.abstract import SOARClient
from soar_sdk.app import App
from soar_sdk.asset import AssetField, BaseAsset, FieldCategory
from soar_sdk.auth import (
    AuthorizationCodeFlow,
    ClientCredentialsFlow,
    OAuthConfig,
    SOARAssetOAuthClient,
)
from soar_sdk.exceptions import PollingError
from soar_sdk.extras.email.email_data import EmailData, extract_email_data
from soar_sdk.extras.email.processor import (
    HASH_REGEX,
    IP_REGEX,
    URI_REGEX,
)
from soar_sdk.extras.email.utils import clean_url, is_ip
from soar_sdk.logging import getLogger
from soar_sdk.models.artifact import Artifact
from soar_sdk.models.container import Container
from soar_sdk.models.finding import (
    Finding,
    FindingAttachment,
    FindingEmail,
    FindingEmailReporter,
)
from soar_sdk.params import OnESPollParams, OnPollParams
from soar_sdk.polling import diagnose_es_poll
from soar_sdk.webhooks.models import WebhookRequest, WebhookResponse

from .consts import (
    MSGOFFICE365_CONTAINER_DESCRIPTION,
    MSGOFFICE365_DEFAULT_FOLDER,
    MSGOFFICE365_DEFAULT_SCOPE,
    MSGOFFICE365_ORDERBY_RECEIVED_DESC,
    MSGOFFICE365_PER_PAGE_COUNT,
    MSGOFFICE365_SELECT_PARAMETER_LIST,
)
from .helper import GraphPaginationState, MsGraphHelper, encode_path_segment
from .poll_errors import _setup_reason


logger = getLogger()


class _EmailParserLogFilter(Filter):
    """Keep released SDK parser debug events without echoing message data."""

    def filter(self, record: LogRecord) -> bool:
        source = record.pathname.replace("\\", "/")
        parser_event = record.levelno == DEBUG and source.endswith(
            (
                "/soar_sdk/extras/email/utils.py",
                "/soar_sdk/extras/email/email_data.py",
            )
        )
        http_event = (
            record.name == "httpx2"
            and isinstance(record.msg, str)
            and record.msg.startswith("HTTP Request:")
        )
        if parser_event or http_event:
            args = record.args
            record.msg = (
                "SDK email parser debug event; message details omitted"
                if parser_event
                else "HTTP request completed; URL omitted"
            )
            record.args = ()
            if http_event and isinstance(args, tuple) and len(args) >= 4:
                method, status = args[0], args[3]
                if (
                    isinstance(method, str)
                    and method
                    in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
                    and type(status) is int
                    and 100 <= status <= 599
                ):
                    record.msg = "%s request returned HTTP %s; URL omitted"
                    record.args = (method, status)
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True


logger.addFilter(_EmailParserLogFilter())
get_standard_logger("httpx2").addFilter(_EmailParserLogFilter())


def _email_failure_reason(error: Exception) -> str:
    """Describe a failure using only allowlisted metadata, never exception text."""
    kind = type(error).__name__
    status = next(
        (
            value
            for value in (
                getattr(error, "status_code", None),
                getattr(getattr(error, "response", None), "status_code", None),
                getattr(getattr(error, "resp", None), "status", None),
            )
            if type(value) is int and 100 <= value <= 599
        ),
        None,
    )
    if status is None:
        # Graph wraps HTTP failures in ActionFailure. Read only its fixed status
        # prefix; never include the response body or remainder of the message.
        match = re.match(
            r"(?:API Error|Error|Empty response with status) ([1-5][0-9]{2})(?::|$)",
            str(error),
        )
        if match:
            status = int(match[1])
    if status is not None:
        reason = {
            400: "invalid_request",
            401: "authentication",
            403: "permission_denied",
            404: "not_found",
            410: "gone",
            413: "payload_too_large",
            422: "invalid_data",
            429: "rate_limited",
        }.get(status, "service_unavailable" if status >= 500 else "http_error")
        return f"HTTP {status} {reason} ({kind})"
    if isinstance(error, ValidationError):
        issue = error.errors(
            include_input=False, include_context=False, include_url=False
        )[0]
        field = next(iter(issue["loc"]), "payload")
        if field not in {
            "rule_title",
            "email",
            "attachments",
            "headers",
            "urls",
            "raw_email_link",
            "file_name",
            "data",
            "severity",
            "urgency",
            "finding_source",
            "security_domain",
        }:
            field = "payload"
        rule = issue["type"]
        if rule not in {
            "missing",
            "string_type",
            "string_too_long",
            "string_too_short",
            "int_parsing",
            "bool_parsing",
            "url_parsing",
            "list_type",
            "dict_type",
            "value_error",
            "bytes_type",
            "literal_error",
            "extra_forbidden",
        }:
            rule = "invalid_value"
        return f"validation field={field} rule={rule}"
    if kind in {
        "TimeoutError",
        "Timeout",
        "ReadTimeout",
        "ConnectTimeout",
        "WriteTimeout",
        "PoolTimeout",
    }:
        reason = "timeout"
    elif kind in {"SSLError", "SSLCertVerificationError", "CertificateError"}:
        reason = "tls_error"
    elif isinstance(error, ConnectionError) or kind in {
        "ConnectError",
        "gaierror",
        "IMAP4.abort",
        "abort",
    }:
        reason = "connection_failed"
    elif isinstance(error, UnicodeError) or type(error).__module__ == "binascii":
        reason = "invalid_encoding"
    elif kind == "JSONDecodeError":
        reason = "invalid_json"
    elif isinstance(error, (ValueError, TypeError)):
        reason = "invalid_data"
    else:
        reason = "processing_failed"
    return f"{reason} ({kind})"


_HOSTNAME_REGEX = re.compile(
    r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+$"
)

APP_ID = "cdcb0c71-162d-4fd5-8098-d6d93f36e90d"
APP_NAME = "Microsoft 365"

ADMIN_CONSENT_STATE_KEY = "admin_consent_granted"


def _poll_orderby(
    *, is_manual_poll: bool, is_first_run: bool, ingest_manner: str
) -> str:
    """Use oldest-first checkpoints after initial ingestion so capped polls cannot skip mail."""
    if not is_manual_poll and not is_first_run:
        return "receivedDateTime asc"
    return (
        MSGOFFICE365_ORDERBY_RECEIVED_DESC
        if ingest_manner == "latest first"
        else "receivedDateTime asc"
    )


def _recipient_addresses(recipients: list[dict] | None) -> list[str]:
    """Extract email addresses from a Graph recipient list (toRecipients/ccRecipients/etc)."""
    if not recipients:
        return []
    return [
        address
        for r in recipients
        if (address := r.get("emailAddress", {}).get("address"))
    ]


def _flatten_message_headers(headers: list[dict] | None) -> dict[str, str]:
    """Flatten Graph's internetMessageHeaders list into a single name->value dict."""
    if not headers:
        return {}
    return {h["name"]: h["value"] for h in headers if h.get("name") and h.get("value")}


def _email_artifact_cef(
    email_data: dict, message_id: str | None = None
) -> tuple[dict, dict]:
    """Build the Email Artifact cef/cef_types pair from a Graph message resource."""
    to_addresses = _recipient_addresses(email_data.get("toRecipients"))
    cc_addresses = _recipient_addresses(email_data.get("ccRecipients"))
    bcc_addresses = _recipient_addresses(email_data.get("bccRecipients"))
    cef = {
        "messageId": message_id or email_data.get("id"),
        "subject": email_data.get("subject"),
        "fromEmail": email_data.get("from", {}).get("emailAddress", {}).get("address"),
        "toEmail": to_addresses[0] if to_addresses else None,
        "toRecipients": to_addresses,
        "ccRecipients": cc_addresses,
        "bccRecipients": bcc_addresses,
        "senderEmail": email_data.get("sender", {})
        .get("emailAddress", {})
        .get("address"),
        "receivedDateTime": email_data.get("receivedDateTime"),
        "sentDateTime": email_data.get("sentDateTime"),
        "bodyPreview": email_data.get("bodyPreview"),
        "importance": email_data.get("importance"),
        "isRead": email_data.get("isRead"),
        "internetMessageId": email_data.get("internetMessageId"),
        "internetMessageHeaders": _flatten_message_headers(
            email_data.get("internetMessageHeaders")
        ),
    }
    cef_types = {
        "messageId": ["msgoffice365 message id"],
        "fromEmail": ["email"],
        "toEmail": ["email"],
        "toRecipients": ["email"],
        "ccRecipients": ["email"],
        "bccRecipients": ["email"],
        "senderEmail": ["email"],
    }
    return cef, cef_types


def _extract_urls_domains(
    body: str, extract_urls: bool, extract_domains: bool
) -> tuple[set[str], set[str]]:
    """Extract URLs and domains from email body using SDK utilities."""
    urls: set[str] = set()
    domains: set[str] = set()

    if not extract_urls and not extract_domains:
        return urls, domains

    try:
        soup = BeautifulSoup(body, "html.parser")
    except Exception as e:
        logger.debug("Email HTML parsing failed: %s", _email_failure_reason(e))
        return urls, domains

    uris = []
    mailto_hrefs: list[str] = []
    for link in soup.find_all(href=True):
        uris.append(clean_url(link.get_text()))
        href = str(link["href"])
        if href.startswith("mailto:"):
            mailto_hrefs.append(href)
        else:
            uris.append(href)

    for src in soup.find_all(src=True):
        uris.append(clean_url(src.get_text()))
        uris.append(src["src"])

    body_unescaped = unescape(body)
    regex_uris = re.findall(URI_REGEX, body_unescaped)
    uris.extend(clean_url(x) for x in regex_uris)

    for uri in uris:
        if extract_urls and uri.startswith(("http://", "https://")):
            urls.add(uri)
        if extract_domains:
            try:
                from urllib.parse import urlparse

                # Uris pulled from raw href/src attributes are not guaranteed to have
                # a scheme, in which case urlparse treats the whole value as a path.
                has_authority = "://" in uri or uri.startswith("//")
                parsed = urlparse(uri if has_authority else f"//{uri}")
                domain = parsed.netloc.split(":")[0]
                if domain and not is_ip(domain) and _HOSTNAME_REGEX.match(domain):
                    domains.add(domain)
            except Exception:
                pass

    if extract_domains:
        for mailto_href in mailto_hrefs:
            domain = mailto_href[mailto_href.find("@") + 1 :]
            if "?" in domain:
                domain = domain[: domain.find("?")]
            if domain and not is_ip(domain) and _HOSTNAME_REGEX.match(domain):
                domains.add(domain)

    return urls, domains


def _extract_ips(body: str) -> set[str]:
    """Extract IP addresses from email body using SDK utilities."""
    ips: set[str] = set()
    for match in re.finditer(IP_REGEX, body):
        ip_candidate = match.group(0).strip()
        if is_ip(ip_candidate):
            ips.add(ip_candidate)
    return ips


def _extract_hashes(body: str) -> set[str]:
    """Extract hashes from email body using SDK utilities."""
    return set(re.findall(HASH_REGEX, body))


class Asset(BaseAsset):
    # Connectivity fields
    tenant: str = AssetField(
        required=True,
        description="Tenant ID (e.g. 1e309abf-db6c-XXXX-a1d2-XXXXXXXXXXXX)",
        category=FieldCategory.CONNECTIVITY,
    )
    client_id: str = AssetField(
        required=True,
        description="Application ID",
        category=FieldCategory.CONNECTIVITY,
    )
    auth_type: str = AssetField(
        required=True,
        description="Authentication type to use for connectivity",
        default="Automatic",
        value_list=["Automatic", "OAuth", "Certificate Based Authentication(CBA)"],
        category=FieldCategory.CONNECTIVITY,
    )
    client_secret: str = AssetField(
        required=False,
        description="Application Secret (required for OAuth)",
        sensitive=True,
        category=FieldCategory.CONNECTIVITY,
    )
    certificate_thumbprint: str = AssetField(
        required=False,
        description="Certificate Thumbprint (required for CBA)",
        sensitive=True,
        category=FieldCategory.CONNECTIVITY,
    )
    certificate_private_key: str = AssetField(
        required=False,
        description="Certificate Private Key (.PEM)",
        sensitive=True,
        category=FieldCategory.CONNECTIVITY,
    )
    admin_access: bool = AssetField(
        required=False,
        description="Admin Access Required",
        default=True,
        category=FieldCategory.CONNECTIVITY,
    )
    admin_consent: bool = AssetField(
        required=False,
        description="Admin Consent Already Provided (Required checked for CBA)",
        default=False,
        category=FieldCategory.CONNECTIVITY,
    )
    scope: str = AssetField(
        required=False,
        description="Access Scope (for use with OAuth non-admin access; space-separated)",
        default="https://graph.microsoft.com/Calendars.Read https://graph.microsoft.com/User.Read",
        category=FieldCategory.CONNECTIVITY,
    )
    retry_count: int = AssetField(
        required=False,
        description="Maximum attempts to retry the API call (Default: 3)",
        default=3,
        category=FieldCategory.CONNECTIVITY,
    )
    retry_wait_time: int = AssetField(
        required=False,
        description="Delay in seconds between retries (Default: 60)",
        default=60,
        category=FieldCategory.CONNECTIVITY,
    )

    # Ingestion fields
    email_address: str = AssetField(
        required=False,
        description="Email Address of the User (On Poll)",
    )
    folder: str = AssetField(
        required=False,
        description="Mailbox folder name/folder path or the internal office365 folder ID to ingest (On Poll)",
    )
    get_folder_id: bool = AssetField(
        required=False,
        description="Retrieve the folder ID for the provided folder name/folder path automatically",
        default=True,
    )
    first_run_max_emails: int = AssetField(
        required=False,
        description="Maximum emails for scheduled polling first time",
        default=1000,
        category=FieldCategory.INGEST,
    )
    max_containers: int = AssetField(
        required=False,
        description="Maximum emails for scheduled polling",
        default=50,
    )
    extract_attachments: bool = AssetField(
        required=False,
        description="Extract Attachments",
        default=False,
        category=FieldCategory.INGEST,
    )
    extract_urls: bool = AssetField(
        required=False,
        description="Extract URLs",
        default=False,
        category=FieldCategory.INGEST,
    )
    extract_ips: bool = AssetField(
        required=False,
        description="Extract IPs",
        default=False,
        category=FieldCategory.INGEST,
    )
    extract_domains: bool = AssetField(
        required=False,
        description="Extract Domain Names",
        default=False,
        category=FieldCategory.INGEST,
    )
    extract_hashes: bool = AssetField(
        required=False,
        description="Extract Hashes",
        default=False,
        category=FieldCategory.INGEST,
    )
    ingest_eml: bool = AssetField(
        required=False,
        description="Ingest EML file for the itemAttachment",
        default=False,
        category=FieldCategory.INGEST,
    )
    ingest_manner: str = AssetField(
        required=False,
        description="How to Ingest",
        default="latest first",
        value_list=["oldest first", "latest first"],
    )
    extract_eml: bool = AssetField(
        required=False,
        description="Extract root (primary) email as Vault",
        default=False,
        category=FieldCategory.INGEST,
    )
    unwrap_jmr_reported_message: bool = AssetField(
        required=False,
        description="Unwrap Microsoft JMR reported messages for Enterprise Security",
        default=False,
        category=FieldCategory.CONNECTIVITY,
    )


app = App(
    name=APP_NAME,
    app_type="email",
    logo="logo_microsoftoffice365.svg",
    logo_dark="logo_microsoftoffice365_dark.svg",
    product_vendor="Microsoft",
    product_name="Microsoft 365 (MS Graph)",
    publisher="Splunk",
    appid=APP_ID,
    fips_compliant=True,
    asset_cls=Asset,
).enable_webhooks(default_requires_auth=False)


MS_GRAPH_AUTH_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize"
MS_GRAPH_TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
MS_GRAPH_ADMIN_CONSENT_URL = "https://login.microsoftonline.com/{tenant}/adminconsent"


@app.test_connectivity()
def test_connectivity(soar: SOARClient, asset: Asset) -> None:
    redirect_uri = app.get_webhook_url("result")
    logger.info("Using OAuth Redirect URL as:")
    logger.info(redirect_uri)

    auth_type = (asset.auth_type or "automatic").lower()
    is_cba = auth_type == "certificate based authentication(cba)" or (
        auth_type == "automatic" and not asset.client_secret
    )

    if is_cba:
        logger.info("Using Certificate Based Authentication...")
        helper = MsGraphHelper(soar, asset)
        helper.get_token()

    elif asset.admin_access:
        asset_id = str(soar.get_asset_id())
        if not asset.admin_consent:
            admin_consent_url = (
                f"{MS_GRAPH_ADMIN_CONSENT_URL.format(tenant=asset.tenant)}"
                f"?client_id={asset.client_id}"
                f"&redirect_uri={redirect_uri}"
                f"&state={asset_id}"
            )
            logger.info(
                "Please connect to the following URL from a different tab to continue the connectivity process"
            )
            logger.info(admin_consent_url)

            logger.info("Waiting for Admin Consent to complete")
            poll_timeout = 300
            poll_interval = 3
            start_time = time.time()

            while time.time() - start_time < poll_timeout:
                time.sleep(poll_interval)
                if asset.auth_state.get(ADMIN_CONSENT_STATE_KEY):
                    logger.info("Admin consent received successfully")
                    break
            else:
                raise TimeoutError(
                    f"Admin consent timed out after {poll_timeout} seconds. "
                    "Please ensure you complete the consent process in your browser."
                )

        flow = ClientCredentialsFlow(
            asset.auth_state,
            client_id=asset.client_id,
            client_secret=asset.client_secret,
            token_endpoint=MS_GRAPH_TOKEN_URL.format(tenant=asset.tenant),
            scope=[MSGOFFICE365_DEFAULT_SCOPE],
        )
        flow.get_token()
        logger.info("Successfully obtained token via client credentials")

    else:
        if not asset.scope:
            raise ValueError("Scope is required for non-admin access")

        scopes = asset.scope.split()
        if "offline_access" not in scopes:
            scopes.append("offline_access")
        flow = AuthorizationCodeFlow(
            asset.auth_state,
            str(soar.get_asset_id()),
            client_id=asset.client_id,
            client_secret=asset.client_secret,
            authorization_endpoint=MS_GRAPH_AUTH_URL.format(tenant=asset.tenant),
            token_endpoint=MS_GRAPH_TOKEN_URL.format(tenant=asset.tenant),
            redirect_uri=redirect_uri,
            scope=scopes,
        )

        auth_url = flow.get_authorization_url()
        logger.info(
            "Please connect to the following URL from a different tab to continue the connectivity process"
        )
        logger.info(auth_url)
        token = flow.wait_for_authorization()
        asset.auth_state["non_admin_auth"] = token.model_dump(
            mode="json", exclude_none=True
        )
        logger.info("Successfully obtained token via authorization code flow")

    helper = MsGraphHelper(soar, asset)
    helper.get_token()

    params = {"$top": "1"}
    if asset.admin_access or is_cba:
        logger.info("Getting info about all users to verify token")
        helper.make_rest_call_helper("/users", params=params)
    else:
        logger.info("Getting info about a single user to verify token")
        helper.make_rest_call_helper("/me", params=params)

    soar.set_message("Test Connectivity Passed")
    logger.info("Test Connectivity Passed")


@app.webhook("result")
def handle_oauth_result(request: WebhookRequest[Asset]) -> WebhookResponse:
    query_params = {k: v[0] if v else "" for k, v in request.query.items()}

    if "error" in query_params:
        reason = query_params.get("error_description", "Unknown error")
        return WebhookResponse.text_response(
            content=f"Authorization failed: {reason}",
            status_code=400,
        )

    # Admin consent callback - Microsoft returns admin_consent=True instead of a code
    if query_params.get("admin_consent", "").lower() == "true":
        request.asset.auth_state[ADMIN_CONSENT_STATE_KEY] = True
        return WebhookResponse.text_response(
            content="Admin consent received. You can close this window.",
            status_code=200,
        )

    # Authorization code callback
    code = query_params.get("code")
    if not code:
        return WebhookResponse.text_response(
            content="Missing authorization code", status_code=400
        )

    oauth_client = SOARAssetOAuthClient(
        OAuthConfig(
            client_id=request.asset.client_id,
            client_secret=request.asset.client_secret,
            authorization_endpoint=MS_GRAPH_AUTH_URL.format(
                tenant=request.asset.tenant
            ),
            token_endpoint=MS_GRAPH_TOKEN_URL.format(tenant=request.asset.tenant),
            scope=request.asset.scope.split() if request.asset.scope else [],
        ),
        request.asset.auth_state,
    )
    oauth_client.set_authorization_code(code)

    return WebhookResponse.text_response(
        content="Authorization successful! You can close this window.",
        status_code=200,
    )


def _extract_indicator_artifacts(body: str, asset: Asset) -> Iterator[Artifact]:
    """Yield URL, Domain, IP, and Hash artifacts extracted from an email body."""
    if asset.extract_urls or asset.extract_domains:
        urls, domains = _extract_urls_domains(
            body, asset.extract_urls, asset.extract_domains
        )
        for url in urls:
            yield Artifact(
                name="URL Artifact",
                label="url",
                cef={"requestURL": url},
                cef_types={"requestURL": ["url"]},
            )
        for domain in domains:
            yield Artifact(
                name="Domain Artifact",
                label="domain",
                cef={"destinationDnsDomain": domain},
                cef_types={"destinationDnsDomain": ["domain"]},
            )

    if asset.extract_ips:
        for ip in _extract_ips(body):
            yield Artifact(
                name="IP Artifact",
                label="ip",
                cef={"destinationAddress": ip},
                cef_types={"destinationAddress": ["ip"]},
            )

    if asset.extract_hashes:
        for file_hash in _extract_hashes(body):
            yield Artifact(
                name="Hash Artifact",
                label="hash",
                cef={"fileHash": file_hash},
                cef_types={"fileHash": ["hash"]},
            )


@app.on_poll()
def on_poll(
    params: OnPollParams, soar: SOARClient, asset: Asset
) -> Iterator[Container | Artifact]:
    helper = MsGraphHelper(soar, asset)
    helper.get_token()

    state = asset.ingest_state
    email_address = asset.email_address
    if not email_address:
        raise ValueError("Email address is required for polling")

    folder = asset.folder or MSGOFFICE365_DEFAULT_FOLDER
    folder_id = folder
    if asset.get_folder_id:
        resolved_id = helper.get_folder_id(folder, email_address)
        if resolved_id:
            folder_id = resolved_id

    is_first_run = state.get("first_run", True)
    is_poll_now = params.is_manual_poll()
    if is_poll_now:
        max_emails = params.container_count if params.container_count > 0 else 100
        last_time = None
    else:
        max_emails = (
            asset.first_run_max_emails if is_first_run else asset.max_containers
        )
        last_time = state.get("last_time")

    endpoint = (
        f"/users/{email_address}/mailFolders/{encode_path_segment(folder_id)}/messages"
    )
    select_fields = ",".join(MSGOFFICE365_SELECT_PARAMETER_LIST)
    api_params = {
        "$select": select_fields,
        "$top": str(min(max_emails, MSGOFFICE365_PER_PAGE_COUNT)),
        "$orderby": _poll_orderby(
            is_manual_poll=is_poll_now,
            is_first_run=is_first_run,
            ingest_manner=asset.ingest_manner,
        ),
    }

    if last_time and not is_poll_now:
        api_params["$filter"] = f"receivedDateTime gt {last_time}"

    emails_processed = 0
    latest_time = last_time
    next_link = None
    pagination_state = GraphPaginationState()

    while emails_processed < max_emails:
        resp = helper.make_rest_call_helper(
            endpoint,
            params=api_params if next_link is None else None,
            nextLink=next_link,
            pagination_state=pagination_state,
        )
        emails = resp.get("value", [])

        if not emails:
            break

        for email_data in emails:
            if emails_processed >= max_emails:
                break

            email_time = email_data.get("receivedDateTime")
            if email_time and (not latest_time or email_time > latest_time):
                latest_time = email_time

            email_id = email_data.get("id")
            container = Container(
                name=email_data.get("subject") or email_id,
                source_data_identifier=email_id,
                description=MSGOFFICE365_CONTAINER_DESCRIPTION.format(
                    last_modified_time=email_data.get("lastModifiedDateTime")
                ),
            )
            yield container

            cef, cef_types = _email_artifact_cef(email_data, email_id)
            artifact = Artifact(
                name="Email Artifact", label="email", cef=cef, cef_types=cef_types
            )
            yield artifact

            body = email_data.get("body", {}).get("content", "") or email_data.get(
                "bodyPreview", ""
            )
            yield from _extract_indicator_artifacts(body, asset)

            # extract_eml: Save the root email as EML file to vault
            if asset.extract_eml:
                try:
                    eml_content = helper.make_rest_call_helper(
                        f"/users/{email_address}/messages/{encode_path_segment(email_id)}/$value",
                        download=True,
                    )
                    if eml_content:
                        if isinstance(eml_content, str):
                            eml_content = eml_content.encode("utf-8")
                        file_hash = hashlib.sha256(eml_content).hexdigest()
                        subject = (
                            email_data.get("subject") or f"email_message_{email_id}"
                        )
                        file_name = f"{subject}.eml"
                        vault_id = soar.vault.create_attachment(
                            container.container_id, eml_content, file_name
                        )
                        yield Artifact(
                            name="Vault Artifact",
                            label="email attachment",
                            cef={
                                "vaultId": vault_id,
                                "fileName": file_name,
                                "fileHashSha256": file_hash,
                            },
                            cef_types={
                                "vaultId": ["vault id"],
                                "fileName": ["file name"],
                                "fileHashSha256": ["hash", "sha256"],
                            },
                        )
                except Exception as e:
                    logger.warning(f"Failed to extract root email as EML: {e}")

            if asset.extract_attachments and email_data.get("hasAttachments"):
                try:
                    attachments_resp = helper.make_rest_call_helper(
                        f"/users/{email_address}/messages/{encode_path_segment(email_id)}/attachments"
                    )
                    for att in attachments_resp.get("value", []):
                        att_type = att.get("@odata.type")

                        # Handle regular file attachments
                        if att_type == "#microsoft.graph.fileAttachment":
                            content_bytes = att.get("contentBytes")
                            if content_bytes:
                                try:
                                    file_content = base64.b64decode(content_bytes)
                                    file_hash = hashlib.sha256(file_content).hexdigest()
                                    vault_id = soar.vault.create_attachment(
                                        container.container_id,
                                        file_content,
                                        att.get("name", "attachment"),
                                    )
                                    yield Artifact(
                                        name="Vault Artifact",
                                        label="attachment",
                                        cef={
                                            "vaultId": vault_id,
                                            "fileName": att.get("name"),
                                            "fileSize": att.get("size"),
                                            "fileHashSha256": file_hash,
                                        },
                                        cef_types={
                                            "vaultId": ["vault id"],
                                            "fileName": ["file name"],
                                            "fileHashSha256": ["hash", "sha256"],
                                        },
                                    )
                                except Exception as e:
                                    logger.warning(
                                        f"Failed to save attachment to vault: {e}"
                                    )

                        # Handle itemAttachment (embedded/nested emails)
                        elif att_type == "#microsoft.graph.itemAttachment":
                            att_id = att.get("id")

                            # Nested email content is expanded and surfaced as its own
                            # Email Artifact regardless of the ingest_eml setting. A bare
                            # $expand is used since Graph rejects a nested $select on the
                            # itemAttachment/item cast segment.
                            try:
                                expand_resp = helper.make_rest_call_helper(
                                    f"/users/{email_address}/messages/{encode_path_segment(email_id)}"
                                    f"/attachments/{encode_path_segment(att_id)}"
                                    "?$expand=microsoft.graph.itemAttachment/item"
                                )
                                sub_email = expand_resp.get("item") or {}
                            except Exception as e:
                                logger.warning(
                                    f"Failed to expand nested email attachment {att_id}: {e}"
                                )
                                sub_email = {}

                            if sub_email:
                                sub_cef, sub_cef_types = _email_artifact_cef(sub_email)
                                yield Artifact(
                                    name="Email Artifact",
                                    label="email",
                                    cef=sub_cef,
                                    cef_types=sub_cef_types,
                                )
                                sub_body = sub_email.get("body", {}).get(
                                    "content", ""
                                ) or sub_email.get("bodyPreview", "")
                                yield from _extract_indicator_artifacts(sub_body, asset)

                            if not asset.ingest_eml:
                                continue

                            try:
                                eml_content = helper.make_rest_call_helper(
                                    f"/users/{email_address}/messages/{encode_path_segment(email_id)}/attachments/{encode_path_segment(att_id)}/$value",
                                    download=True,
                                )
                                if eml_content:
                                    if isinstance(eml_content, str):
                                        eml_content = eml_content.encode("utf-8")
                                    file_hash = hashlib.sha256(eml_content).hexdigest()
                                    att_name = att.get("name", "embedded_email")
                                    file_name = f"{att_name}.eml"
                                    vault_id = soar.vault.create_attachment(
                                        container.container_id, eml_content, file_name
                                    )
                                    yield Artifact(
                                        name="Vault Artifact",
                                        label="attachment",
                                        cef={
                                            "vaultId": vault_id,
                                            "fileName": file_name,
                                            "fileSize": att.get("size"),
                                            "lastModified": att.get(
                                                "lastModifiedDateTime"
                                            ),
                                            "mimeType": att.get("contentType"),
                                            "fileHashSha256": file_hash,
                                        },
                                        cef_types={
                                            "vaultId": ["vault id"],
                                            "fileName": ["file name"],
                                            "fileHashSha256": ["hash", "sha256"],
                                        },
                                    )
                            except Exception as e:
                                logger.warning(
                                    f"Failed to save item attachment to vault: {e}"
                                )

                except Exception as e:
                    logger.warning(
                        f"Failed to fetch attachments for email {email_id}: {e}"
                    )

            emails_processed += 1

        next_link = resp.get("@odata.nextLink")
        if not next_link or emails_processed >= max_emails:
            break
        api_params = None

    if not is_poll_now and latest_time:
        state["last_time"] = latest_time
        state["first_run"] = False


def _format_date_fallback(date_header: str | None) -> str:
    """Parse an email Date header into 'YYYY-MM-DD HH:mm UTC' format."""
    if date_header:
        try:
            dt = parsedate_to_datetime(date_header)
            utc_dt = dt.astimezone(UTC)
            return utc_dt.strftime("%Y-%m-%d %H:%M UTC")
        except (ValueError, TypeError):
            pass
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _extract_address(header_value: str | None) -> str | None:
    """Extract a single clean email address from a header value."""
    if not header_value:
        return None
    _, addr = parseaddr(header_value)
    return addr or None


def _is_cofense_report(message: EmailMessage) -> bool:
    """Look for the Reporter Agent block in the wrapper's own plain-text body."""
    body_part = message.get_body(preferencelist=("plain",))
    body = body_part.get_payload(decode=True) if body_part is not None else None
    return (
        isinstance(body, bytes)
        and re.match(
            rb"\s*-----BEGIN REPORTER AGENT-----[ \t]*\r?\n"
            rb"[ \t]*Reporter agent:[ \t]*Cofense Reporter(?: Service)?"
            rb"(?=[ \t]*(?:\||\r?\n|$))",
            body,
            flags=re.IGNORECASE,
        )
        is not None
    )


def _cofense_eml_attachments(message: EmailMessage) -> Iterator[bytes]:
    """Yield direct attached emails in wire order, preserving .eml file bytes."""
    for part in message.iter_attachments():
        filename = (part.get_filename() or "").lower()
        if filename and not filename.endswith(".eml"):
            continue
        if part.get_content_type() == "message/rfc822":
            messages = part.get_payload()
            if (
                isinstance(messages, list)
                and len(messages) == 1
                and isinstance(messages[0], Message)
            ):
                yield messages[0].as_bytes(policy=policy.SMTP)
        elif filename:
            content = part.get_payload(decode=True)
            if isinstance(content, bytes) and content:
                yield content


def _extract_inner_email(
    outer_parsed: EmailData,
    email_id: str | None,
    *,
    cofense_message: EmailMessage | None = None,
) -> tuple[EmailData, FindingEmailReporter, bytes, str | None] | None:
    """Extract the reported message and preserve the reporting email's metadata."""
    candidates: Iterator[tuple[bytes, str | None]]
    if cofense_message is not None:
        candidates = chain(
            ((content, None) for content in _cofense_eml_attachments(cofense_message)),
            (
                (att.content, att.filename)
                for att in outer_parsed.attachments
                if att.content and (att.filename or "").lower().endswith(".msg")
            ),
        )
    else:
        candidates = (
            (att.content, None)
            for att in outer_parsed.attachments
            if att.content and _is_embedded_email_attachment(att.filename)
        )
    for content, outlook_filename in candidates:
        try:
            inner_parsed = extract_email_data(
                content, email_id, include_attachment_content=True
            )
        except Exception as exc:
            logger.warning(
                "Attached email could not be parsed: %s", _email_failure_reason(exc)
            )
            continue

        # The MIME parser also accepts files with only generic MIME headers.
        headers = inner_parsed.headers
        if cofense_message is not None and not any(
            (
                headers.from_address,
                headers.to,
                headers.subject,
                headers.message_id,
                headers.date,
            )
        ):
            continue

        outer_headers = outer_parsed.headers
        body_text = outer_parsed.body.plain_text or outer_parsed.body.html or ""
        reporter = FindingEmailReporter(
            from_=_extract_address(outer_headers.from_address),
            to=_extract_address(outer_headers.to),
            cc=_extract_address(outer_headers.cc),
            bcc=_extract_address(outer_headers.bcc),
            subject=outer_headers.subject,
            message_id=outer_headers.message_id,
            id=email_id,
            body=body_text,
            date=outer_headers.date,
        )
        raw_email = content if cofense_message is not None else inner_parsed.raw_email
        if isinstance(raw_email, str):
            raw_email = raw_email.encode("utf-8")
        return inner_parsed, reporter, raw_email, outlook_filename

    return None


def _is_jmr_wrapper(message: Message | str | bytes) -> bool:
    """Return whether the outer MIME message is a Microsoft JMR wrapper."""
    if not isinstance(message, Message):
        raw_bytes = message.encode("utf-8") if isinstance(message, str) else message
        message = BytesParser(policy=policy.default).parsebytes(raw_bytes)
    message_id = message.get("Message-ID", "").strip().lstrip("<")
    return message_id.lower().startswith("jmr.")


def _get_original_email_id(inner_message: Message) -> str | None:
    """Return the best identifier carried by an embedded original email."""
    for header_name in (
        "X-MS-Exchange-Organization-Network-Message-Id",
        "Message-ID",
    ):
        value = inner_message.get(header_name)
        if value and (cleaned := str(value).strip()):
            return cleaned
    return None


def _download_jmr_original_email(
    helper: MsGraphHelper,
    email_address: str,
    email_id: str | None,
    *,
    immutable_ids: bool = False,
) -> bytes | None:
    """Download the MIME source for a JMR wrapper's unique message attachment."""
    if not email_id:
        return None

    message_endpoint = (
        f"/users/{email_address}/messages/{encode_path_segment(email_id)}"
    )
    try:
        response = helper.make_rest_call_helper(
            f"{message_endpoint}/attachments", immutable_ids=immutable_ids
        )
        message_attachments = [
            attachment
            for attachment in response.get("value", [])
            if attachment.get("@odata.type") == "#microsoft.graph.itemAttachment"
        ]
        if len(message_attachments) != 1:
            attachment_count = len(message_attachments)
            logger.warning(
                f"JMR wrapper must contain exactly one message attachment; found {attachment_count}"
            )
            return None

        attachment_id = message_attachments[0].get("id")
        if not attachment_id:
            logger.warning("JMR message attachment is missing an ID")
            return None

        raw_email = helper.make_rest_call_helper(
            f"{message_endpoint}/attachments/{encode_path_segment(attachment_id)}/$value",
            download=True,
            immutable_ids=immutable_ids,
        )
    except Exception as exc:
        logger.warning(
            "JMR embedded email download failed: %s", _email_failure_reason(exc)
        )
        return None

    return raw_email.encode("utf-8") if isinstance(raw_email, str) else raw_email


def _extract_jmr_inner_email(
    raw_eml: str | bytes,
    inner_raw: bytes,
    outer_parsed: EmailData,
    email_id: str | None,
) -> tuple[EmailData, FindingEmailReporter, bytes] | None:
    """Extract the direct RFC 822 child of a Microsoft JMR wrapper."""
    raw_bytes = raw_eml.encode("utf-8") if isinstance(raw_eml, str) else raw_eml
    outer_mime = BytesParser(policy=policy.default).parsebytes(raw_bytes)
    if not _is_jmr_wrapper(outer_mime) or not outer_mime.is_multipart():
        return None

    rfc822_parts = [
        part
        for part in outer_mime.iter_parts()
        if part.get_content_type() == "message/rfc822"
    ]
    if len(rfc822_parts) != 1:
        child_count = len(rfc822_parts)
        logger.warning(
            f"JMR wrapper must contain exactly one direct message/rfc822 child; found {child_count}"
        )
        return None

    inner_message = BytesParser(policy=policy.default).parsebytes(inner_raw)
    inner_email_id = _get_original_email_id(inner_message)
    try:
        inner_parsed = extract_email_data(
            inner_raw, inner_email_id, include_attachment_content=True
        )
    except Exception as exc:
        logger.warning(
            "JMR embedded email parsing failed: %s", _email_failure_reason(exc)
        )
        return None

    outer_headers = outer_parsed.headers
    reporter_from = _extract_address(outer_headers.from_address)
    if not reporter_from:
        logger.warning("JMR wrapper is missing a valid reporter From address")
        return None

    body_text = outer_parsed.body.plain_text or outer_parsed.body.html or ""
    reporter = FindingEmailReporter(
        from_=reporter_from,
        to=_extract_address(outer_headers.to),
        cc=_extract_address(outer_headers.cc),
        bcc=_extract_address(outer_headers.bcc),
        subject=outer_headers.subject,
        message_id=outer_headers.message_id,
        id=email_id,
        body=body_text,
        date=outer_headers.date,
    )
    return inner_parsed, reporter, inner_raw


def _merge_email_urls(inner_urls: list[str], outer_urls: list[str]) -> list[str]:
    """Preserve ordered URL evidence from both a reported email and its wrapper."""
    return list(dict.fromkeys([*inner_urls, *outer_urls]))


def _is_embedded_email_attachment(filename: str | None) -> bool:
    return (filename or "").lower().endswith((".eml", ".msg"))


def _build_es_finding(
    helper: MsGraphHelper,
    asset: Asset,
    email_data: dict,
    *,
    immutable_ids: bool = False,
) -> Finding:
    """Prepare one email without committing its ingestion checkpoint."""
    email_id = email_data.get("id")
    email_address = asset.email_address
    subject = email_data.get("subject") or email_id

    finding_email = None
    attachments: list[FindingAttachment] = []
    rule_title = subject[:100] if subject else f"Email ID: {email_id}"

    try:
        eml_content = helper.make_rest_call_helper(
            f"/users/{email_address}/messages/{encode_path_segment(email_id)}/$value",
            download=True,
            immutable_ids=immutable_ids,
        )
        if eml_content:
            raw_eml = (
                eml_content.encode("utf-8")
                if isinstance(eml_content, str)
                else eml_content
            )
            eml_str = (
                eml_content
                if isinstance(eml_content, str)
                else eml_content.decode("utf-8", errors="replace")
            )
            outer_email_attachment = FindingAttachment(
                file_name=f"{subject[:50]}.eml",
                data=raw_eml,
                is_raw_email=True,
            )
            attachments.append(outer_email_attachment)

            try:
                parsed = extract_email_data(
                    eml_str, email_id, include_attachment_content=True
                )

                sender = (
                    email_data.get("from", {})
                    .get("emailAddress", {})
                    .get("address", "")
                )

                reporter = None
                outer_parsed = parsed
                jmr_inner = None
                outer_message = BytesParser(policy=policy.default).parsebytes(raw_eml)
                is_jmr_wrapper = _is_jmr_wrapper(outer_message)
                cofense_message = (
                    outer_message
                    if not is_jmr_wrapper and _is_cofense_report(outer_message)
                    else None
                )
                if is_jmr_wrapper and getattr(
                    asset, "unwrap_jmr_reported_message", False
                ):
                    jmr_original = _download_jmr_original_email(
                        helper, email_address, email_id, immutable_ids=immutable_ids
                    )
                    if jmr_original:
                        jmr_inner = _extract_jmr_inner_email(
                            raw_eml,
                            jmr_original,
                            outer_parsed,
                            email_id,
                        )
                if is_jmr_wrapper:
                    inner = (*jmr_inner, None) if jmr_inner is not None else None
                else:
                    inner = _extract_inner_email(
                        outer_parsed, email_id, cofense_message=cofense_message
                    )
                if inner is not None:
                    parsed, reporter, inner_raw, outlook_filename = inner
                    inner_attachment = FindingAttachment(
                        file_name=outlook_filename
                        or f"{parsed.headers.subject or subject[:50]}.eml",
                        data=inner_raw,
                        is_raw_email=outlook_filename is None,
                    )
                    if cofense_message is not None:
                        # A usable .eml wins the preview. An Outlook file is evidence only.
                        attachments.append(inner_attachment)
                    elif jmr_inner is not None:
                        attachments = [inner_attachment]
                    else:
                        attachments.insert(0, inner_attachment)

                    original_sender = (
                        _extract_address(parsed.headers.from_address) or ""
                    )
                    inner_subject = parsed.headers.subject
                    if inner_subject:
                        rule_title = f"{sender} reported email from {original_sender} - {inner_subject}"
                    else:
                        date_str = _format_date_fallback(parsed.headers.date)
                        rule_title = f"{sender} reported email from {original_sender} - No subject ({date_str})"
                else:
                    outer_subject = email_data.get("subject")
                    if outer_subject:
                        rule_title = f"{sender} reported email - {outer_subject}"
                    else:
                        date_str = _format_date_fallback(parsed.headers.date)
                        rule_title = (
                            f"{sender} reported email - No subject ({date_str})"
                        )

                body_text = parsed.body.plain_text or parsed.body.html or ""
                email_headers = {
                    k: v for k, v in parsed.to_dict()["headers"].items() if v
                }
                finding_urls = parsed.urls
                if reporter and jmr_inner is None:
                    finding_urls = _merge_email_urls(parsed.urls, outer_parsed.urls)
                finding_email = FindingEmail(
                    headers=email_headers or None,
                    body=body_text or None,
                    urls=finding_urls or None,
                    reporter=reporter,
                )
                for att in parsed.attachments:
                    if att.content:
                        attachments.append(
                            FindingAttachment(
                                file_name=att.filename,
                                data=att.content,
                                is_raw_email=False,
                            )
                        )
                if reporter and jmr_inner is None:
                    # The SDK also lists files inside an attached message/rfc822
                    # as wrapper attachments. Keep the original's copy only.
                    original_files = (
                        {(att.filename, att.content) for att in parsed.attachments}
                        if cofense_message is not None
                        else set()
                    )
                    for att in outer_parsed.attachments:
                        if (
                            att.content
                            and not _is_embedded_email_attachment(att.filename)
                            and att.content != inner_raw
                            and (att.filename, att.content) not in original_files
                        ):
                            attachments.append(
                                FindingAttachment(
                                    file_name=att.filename,
                                    data=att.content,
                                    is_raw_email=False,
                                )
                            )
            except Exception as e:
                logger.warning(
                    "Failed to parse email %s at parse: %s; using fallback",
                    email_id,
                    _email_failure_reason(e),
                )
    except Exception as e:
        logger.warning(
            "Failed to fetch email %s at fetch: %s; using fallback",
            email_id,
            _email_failure_reason(e),
        )

    return Finding(
        rule_title=rule_title[:100],
        email=finding_email,
        attachments=attachments if attachments else None,
    )


@app.on_es_poll()
@diagnose_es_poll(_setup_reason)
def on_es_poll(
    params: OnESPollParams, soar: SOARClient, asset: Asset
) -> Generator[Finding, int | None]:
    """Poll for new emails and create ES findings for each email."""
    helper = MsGraphHelper(soar, asset)
    try:
        helper.get_token()
    except Exception as error:
        status = getattr(getattr(error, "response", None), "status_code", None)
        if type(status) is int and status in (400, 401, 403):
            raise PollingError("authentication", status) from None
        raise

    state = asset.ingest_state
    email_address = asset.email_address
    if not email_address:
        raise PollingError("mailbox")

    folder = asset.folder or MSGOFFICE365_DEFAULT_FOLDER
    folder_id = folder
    if asset.get_folder_id:
        resolved_id = helper.get_folder_id(folder, email_address)
        if not resolved_id:
            raise PollingError("mailbox")
        folder_id = resolved_id

    max_emails = asset.max_containers
    last_time = state.get("es_last_time")
    boundary_ids = set(state.get("es_boundary_ids", []))

    endpoint = (
        f"/users/{email_address}/mailFolders/{encode_path_segment(folder_id)}/messages"
    )
    select_fields = ",".join(MSGOFFICE365_SELECT_PARAMETER_LIST)
    api_params = {
        "$select": select_fields,
        "$top": str(min(max_emails, MSGOFFICE365_PER_PAGE_COUNT)),
        "$orderby": _poll_orderby(
            is_manual_poll=False,
            is_first_run=last_time is None,
            ingest_manner=asset.ingest_manner,
        ),
    }

    if last_time:
        api_params["$filter"] = f"receivedDateTime ge {last_time}"

    emails_processed = 0
    latest_time = last_time
    new_boundary_ids: set[str] = set(boundary_ids)
    pending_key = "es_pending_message_ids"
    next_link_key = "es_next_link"
    pending_ids = list(state.get(pending_key, []))
    skipped_key = "es_skipped_message_ids"
    skipped_ids = set(state.get(skipped_key, []))
    next_link = state.get(next_link_key)
    id_format_key = "es_graph_id_format"
    id_format = state.get(id_format_key)
    if id_format is None:
        # A saved checkpoint contains IDs in Graph's default format. Keep
        # that format for this asset, including on its first upgraded run.
        id_format = (
            "rest"
            if last_time or boundary_ids or pending_ids or skipped_ids or next_link
            else "immutable"
        )
        state[id_format_key] = id_format
    immutable_ids = id_format == "immutable"
    pagination_state = GraphPaginationState()

    while emails_processed < max_emails:
        if pending_ids:
            # Re-read metadata by ID: the saved timestamp may be newer than
            # unprocessed messages from a descending page.
            emails = []
            for message_id in pending_ids:
                try:
                    emails.append(
                        helper.make_rest_call_helper(
                            f"/users/{email_address}/messages/{encode_path_segment(message_id)}",
                            params={"$select": select_fields},
                            immutable_ids=immutable_ids,
                        )
                    )
                except Exception as error:
                    logger.warning(
                        "Skipping pending ES email %s at fetch: %s",
                        message_id,
                        _email_failure_reason(error),
                    )
                    skipped_ids.add(message_id)
                    state[skipped_key] = sorted(skipped_ids)
                    remaining = [
                        identifier
                        for identifier in state.get(pending_key, [])
                        if identifier != message_id
                    ]
                    if remaining:
                        state[pending_key] = remaining
                    else:
                        state.pop(pending_key, None)
            resp = {"value": emails, "@odata.nextLink": next_link}
            pending_ids = []
        else:
            resp = helper.make_rest_call_helper(
                endpoint,
                params=api_params if next_link is None else None,
                nextLink=next_link,
                pagination_state=pagination_state,
                immutable_ids=immutable_ids,
            )
        emails = resp.get("value", [])

        if not emails:
            break

        for position, email_data in enumerate(emails):
            if emails_processed >= max_emails:
                break

            email_id = email_data.get("id")
            email_time = email_data.get("receivedDateTime")

            if email_time == last_time and email_id in boundary_ids:
                continue

            if email_time and (not latest_time or email_time > latest_time):
                latest_time = email_time
                new_boundary_ids = set()
            if email_time == latest_time:
                new_boundary_ids.add(email_id)
            finding = None
            try:
                if email_id not in skipped_ids:
                    finding = _build_es_finding(
                        helper, asset, email_data, immutable_ids=immutable_ids
                    )
            except Exception as error:
                logger.warning(
                    "Skipping ES email %s at build: %s",
                    email_id,
                    _email_failure_reason(error),
                )

            emails_processed += 1

            if latest_time:
                state["es_last_time"] = latest_time
                state["es_first_run"] = False
                state["es_boundary_ids"] = list(new_boundary_ids)

            # Stage every remaining ID and continuation before yielding; the
            # SDK commits processed batches, including skipped findings.
            remaining_ids = [item["id"] for item in emails[position + 1 :]]
            if remaining_ids:
                state[pending_key] = remaining_ids
            else:
                state.pop(pending_key, None)
            if resp.get("@odata.nextLink"):
                state[next_link_key] = resp["@odata.nextLink"]
            else:
                state.pop(next_link_key, None)

            # Once metadata is available, the timestamp/boundary checkpoint
            # replaces the temporary skipped identity.
            if email_id in skipped_ids:
                skipped_ids.remove(email_id)
                if skipped_ids:
                    state[skipped_key] = sorted(skipped_ids)
                else:
                    state.pop(skipped_key, None)

            if finding is not None:
                if email_id:
                    finding.source_record_id = json.dumps(
                        [email_address.lower(), email_id]
                    )
                yield finding

        next_link = resp.get("@odata.nextLink")
        if emails_processed < max_emails:
            state.pop(pending_key, None)
            if next_link:
                state[next_link_key] = next_link
            else:
                state.pop(next_link_key, None)
        if not next_link or emails_processed >= max_emails:
            break
        api_params = None

    logger.info(f"Processed {emails_processed} emails for ES findings")


# Import action modules to register them with the app
from .actions import (  # noqa: F401
    block_sender,
    copy_email,
    create_folder,
    delete_email,
    delete_event,
    generate_token,
    get_email_properties,
    get_folder_id,
    get_mailbox_messages,
    list_folders,
    list_group_members,
    list_groups,
    list_users,
    make_request,
    move_email,
    oof_check,
    report_message,
    send_email,
    unblock_sender,
    update_email,
)

# Register actions that use custom views
from .actions.get_email import get_email, render_get_email


app.register_action(
    get_email,
    description="Get an email from the server",
    action_type="investigate",
    view_handler=render_get_email,
    view_template="office365_get_email.html",
    read_only=True,
)

from .actions.list_events import list_events, render_list_events


app.register_action(
    list_events,
    description="List events from user or group calendar",
    action_type="investigate",
    view_handler=render_list_events,
    view_template="office365_list_events.html",
    read_only=True,
)

from .actions.get_rule import get_rule, render_get_rule


app.register_action(
    get_rule,
    description="Get the properties and relationships of a messageRule object",
    action_type="investigate",
    view_handler=render_get_rule,
    view_template="office365_get_rule.html",
    read_only=True,
)

from .actions.list_rules import list_rules, render_list_rules


app.register_action(
    list_rules,
    description="Get all the messageRule objects defined for the user's inbox",
    action_type="investigate",
    view_handler=render_list_rules,
    view_template="office365_list_rules.html",
    read_only=True,
)

from .actions.resolve_name import render_resolve_name, resolve_name


app.register_action(
    resolve_name,
    description="Resolve a name to email addresses",
    action_type="investigate",
    view_handler=render_resolve_name,
    view_template="office365_resolve_name.html",
    read_only=True,
)

from .actions.run_query import render_run_query, run_query


app.register_action(
    run_query,
    description="Search emails in a mailbox",
    action_type="investigate",
    view_handler=render_run_query,
    view_template="office365_run_query.html",
    read_only=True,
)


if __name__ == "__main__":
    app.cli()
