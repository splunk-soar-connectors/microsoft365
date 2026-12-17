# Copyright (c) 2017-2026 Splunk Inc.

import base64
import importlib
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from soar_sdk.models.container import Container


app_module = importlib.import_module("src.app")


def _email(message_id, received, has_attachments=False):
    return {
        "id": message_id,
        "subject": message_id,
        "receivedDateTime": received,
        "lastModifiedDateTime": received,
        "from": {"emailAddress": {"address": "sender@example.com"}},
        "body": {"content": ""},
        "hasAttachments": has_attachments,
    }


def _asset(**overrides):
    defaults = dict(
        ingest_state={"first_run": False, "last_time": "2026-07-16T00:00:00Z"},
        email_address="mailbox@example.com",
        folder="Inbox",
        get_folder_id=False,
        first_run_max_emails=100,
        max_containers=2,
        ingest_manner="latest first",
        extract_urls=False,
        extract_domains=False,
        extract_ips=False,
        extract_hashes=False,
        extract_eml=False,
        extract_attachments=False,
        ingest_eml=False,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_scheduled_poll_consumes_next_link_and_uses_checkpoint_safe_order(mocker):
    helper = Mock()
    helper.make_rest_call_helper.side_effect = [
        {
            "value": [_email("one", "2026-07-16T01:00:00Z")],
            "@odata.nextLink": "https://graph.microsoft.com/v1.0/next",
        },
        {"value": [_email("two", "2026-07-16T02:00:00Z")]},
    ]
    mocker.patch.object(app_module, "MsGraphHelper", return_value=helper)
    params = Mock(container_count=4294967295)
    params.is_manual_poll.return_value = False
    state = {"first_run": False, "last_time": "2026-07-16T00:00:00Z"}
    asset = SimpleNamespace(
        ingest_state=state,
        email_address="mailbox@example.com",
        folder="Inbox",
        get_folder_id=False,
        first_run_max_emails=100,
        max_containers=2,
        ingest_manner="latest first",
        extract_urls=False,
        extract_domains=False,
        extract_ips=False,
        extract_hashes=False,
        extract_eml=False,
        extract_attachments=False,
        ingest_eml=False,
    )

    output = list(app_module.on_poll.__wrapped__(params, Mock(), asset))

    assert len(output) == 4
    assert (
        helper.make_rest_call_helper.call_args_list[0].kwargs["params"]["$orderby"]
        == "receivedDateTime asc"
    )
    first_page_kwargs = helper.make_rest_call_helper.call_args_list[0].kwargs
    next_page_kwargs = helper.make_rest_call_helper.call_args_list[1].kwargs
    assert next_page_kwargs["params"] is None
    assert next_page_kwargs["nextLink"] == "https://graph.microsoft.com/v1.0/next"
    assert next_page_kwargs["pagination_state"] is first_page_kwargs["pagination_state"]
    assert state["last_time"] == "2026-07-16T02:00:00Z"
    assert state["first_run"] is False


def test_on_poll_extract_attachments_adds_to_vault_using_container_id(mocker):
    content_bytes = base64.b64encode(b"attachment payload").decode("utf-8")
    helper = Mock()
    helper.make_rest_call_helper.side_effect = [
        {"value": [_email("one", "2026-07-16T01:00:00Z", has_attachments=True)]},
        {
            "value": [
                {
                    "@odata.type": "#microsoft.graph.fileAttachment",
                    "name": "report.pdf",
                    "size": 1234,
                    "contentBytes": content_bytes,
                }
            ]
        },
    ]
    mocker.patch.object(app_module, "MsGraphHelper", return_value=helper)

    soar = Mock()
    soar.vault.create_attachment.return_value = "vault-id-xyz"

    params = Mock(container_count=4294967295)
    params.is_manual_poll.return_value = False
    asset = _asset(extract_attachments=True)

    output = []
    for item in app_module.on_poll.__wrapped__(params, soar, asset):
        if isinstance(item, Container):
            item.container_id = 55
        output.append(item)

    soar.vault.create_attachment.assert_called_once_with(
        55, b"attachment payload", "report.pdf"
    )
    vault_artifacts = [
        item for item in output if getattr(item, "name", None) == "Vault Artifact"
    ]
    assert len(vault_artifacts) == 1
    assert vault_artifacts[0].cef["vaultId"] == "vault-id-xyz"


def test_on_poll_extract_eml_adds_root_email_to_vault_using_container_id(mocker):
    helper = Mock()
    helper.make_rest_call_helper.side_effect = [
        {"value": [_email("one", "2026-07-16T01:00:00Z")]},
        b"raw eml bytes",
    ]
    mocker.patch.object(app_module, "MsGraphHelper", return_value=helper)

    soar = Mock()
    soar.vault.create_attachment.return_value = "vault-id-eml"

    params = Mock(container_count=4294967295)
    params.is_manual_poll.return_value = False
    asset = _asset(extract_eml=True)

    output = []
    for item in app_module.on_poll.__wrapped__(params, soar, asset):
        if isinstance(item, Container):
            item.container_id = 99
        output.append(item)

    soar.vault.create_attachment.assert_called_once_with(
        99, b"raw eml bytes", "one.eml"
    )
    vault_artifacts = [
        item for item in output if getattr(item, "name", None) == "Vault Artifact"
    ]
    assert len(vault_artifacts) == 1
    assert vault_artifacts[0].cef["vaultId"] == "vault-id-eml"


def test_on_poll_encodes_message_id_when_fetching_eml(mocker):
    helper = Mock()
    helper.make_rest_call_helper.side_effect = [
        {"value": [_email("one/two+three=", "2026-07-16T01:00:00Z")]},
        b"raw eml bytes",
    ]
    mocker.patch.object(app_module, "MsGraphHelper", return_value=helper)

    params = Mock(container_count=4294967295)
    params.is_manual_poll.return_value = False
    asset = _asset(extract_eml=True)

    list(app_module.on_poll.__wrapped__(params, Mock(), asset))

    eml_endpoint = helper.make_rest_call_helper.call_args_list[1].args[0]
    assert eml_endpoint == (
        "/users/mailbox@example.com/messages/one%2Ftwo%2Bthree%3D/$value"
    )


def test_on_poll_email_artifact_includes_full_field_set(mocker):
    email_data = {
        "id": "msg-1",
        "subject": "Test",
        "receivedDateTime": "2026-07-16T01:00:00Z",
        "sentDateTime": "2026-07-16T00:59:00Z",
        "lastModifiedDateTime": "2026-07-16T01:00:00Z",
        "from": {"emailAddress": {"address": "sender@example.com"}},
        "sender": {"emailAddress": {"address": "sender@example.com"}},
        "toRecipients": [{"emailAddress": {"address": "to@example.com"}}],
        "ccRecipients": [{"emailAddress": {"address": "cc@example.com"}}],
        "bccRecipients": [{"emailAddress": {"address": "bcc@example.com"}}],
        "body": {"content": ""},
        "bodyPreview": "preview",
        "hasAttachments": False,
        "importance": "high",
        "isRead": True,
        "internetMessageId": "<abc@example.com>",
        "internetMessageHeaders": [{"name": "X-Custom", "value": "1"}],
    }
    helper = Mock()
    helper.make_rest_call_helper.side_effect = [{"value": [email_data]}]
    mocker.patch.object(app_module, "MsGraphHelper", return_value=helper)

    params = Mock(container_count=4294967295)
    params.is_manual_poll.return_value = False
    asset = _asset()

    output = list(app_module.on_poll.__wrapped__(params, Mock(), asset))

    artifact = next(
        item for item in output if getattr(item, "name", None) == "Email Artifact"
    )
    assert artifact.cef["toEmail"] == "to@example.com"
    assert artifact.cef["toRecipients"] == ["to@example.com"]
    assert artifact.cef["ccRecipients"] == ["cc@example.com"]
    assert artifact.cef["bccRecipients"] == ["bcc@example.com"]
    assert artifact.cef["senderEmail"] == "sender@example.com"
    assert artifact.cef["sentDateTime"] == "2026-07-16T00:59:00Z"
    assert artifact.cef["importance"] == "high"
    assert artifact.cef["isRead"] is True
    assert artifact.cef["internetMessageId"] == "<abc@example.com>"
    assert artifact.cef["internetMessageHeaders"] == {"X-Custom": "1"}


def test_on_poll_item_attachment_creates_nested_email_artifact_without_ingest_eml(
    mocker,
):
    helper = Mock()
    helper.make_rest_call_helper.side_effect = [
        {"value": [_email("one", "2026-07-16T01:00:00Z", has_attachments=True)]},
        {
            "value": [
                {
                    "@odata.type": "#microsoft.graph.itemAttachment",
                    "id": "att-1",
                    "name": "Fwd: report",
                }
            ]
        },
        {
            "item": {
                "id": "nested-1",
                "subject": "Nested subject",
                "from": {"emailAddress": {"address": "nested@example.com"}},
            }
        },
    ]
    mocker.patch.object(app_module, "MsGraphHelper", return_value=helper)

    params = Mock(container_count=4294967295)
    params.is_manual_poll.return_value = False
    asset = _asset(extract_attachments=True, ingest_eml=False)

    output = list(app_module.on_poll.__wrapped__(params, Mock(), asset))

    assert helper.make_rest_call_helper.call_count == 3
    expand_endpoint = helper.make_rest_call_helper.call_args_list[2].args[0]
    assert expand_endpoint.endswith(
        "/attachments/att-1?$expand=microsoft.graph.itemAttachment/item"
    )

    email_artifacts = [
        item for item in output if getattr(item, "name", None) == "Email Artifact"
    ]
    assert len(email_artifacts) == 2
    assert email_artifacts[1].cef["subject"] == "Nested subject"
    assert email_artifacts[1].cef["fromEmail"] == "nested@example.com"

    vault_artifacts = [
        item for item in output if getattr(item, "name", None) == "Vault Artifact"
    ]
    assert vault_artifacts == []


def test_on_poll_item_attachment_extracts_domains_from_nested_body(mocker):
    helper = Mock()
    helper.make_rest_call_helper.side_effect = [
        {"value": [_email("one", "2026-07-16T01:00:00Z", has_attachments=True)]},
        {
            "value": [
                {
                    "@odata.type": "#microsoft.graph.itemAttachment",
                    "id": "att-1",
                    "name": "Fwd: report",
                }
            ]
        },
        {
            "item": {
                "id": "nested-1",
                "subject": "Nested subject",
                "from": {"emailAddress": {"address": "nested@example.com"}},
                "body": {
                    "content": (
                        '<a href="mailto:phish@evil-domain.com">Report Phishing</a>'
                    )
                },
            }
        },
    ]
    mocker.patch.object(app_module, "MsGraphHelper", return_value=helper)

    params = Mock(container_count=4294967295)
    params.is_manual_poll.return_value = False
    asset = _asset(extract_attachments=True, ingest_eml=False, extract_domains=True)

    output = list(app_module.on_poll.__wrapped__(params, Mock(), asset))

    domains = {
        item.cef["destinationDnsDomain"]
        for item in output
        if getattr(item, "name", None) == "Domain Artifact"
    }
    assert domains == {"evil-domain.com"}


def test_on_poll_item_attachment_saves_eml_to_vault_when_ingest_eml_enabled(mocker):
    helper = Mock()
    helper.make_rest_call_helper.side_effect = [
        {"value": [_email("one", "2026-07-16T01:00:00Z", has_attachments=True)]},
        {
            "value": [
                {
                    "@odata.type": "#microsoft.graph.itemAttachment",
                    "id": "att-1",
                    "name": "Fwd: report",
                }
            ]
        },
        {
            "item": {
                "id": "nested-1",
                "subject": "Nested subject",
                "from": {"emailAddress": {"address": "nested@example.com"}},
            }
        },
        b"nested eml bytes",
    ]
    mocker.patch.object(app_module, "MsGraphHelper", return_value=helper)

    soar = Mock()
    soar.vault.create_attachment.return_value = "vault-id-nested"

    params = Mock(container_count=4294967295)
    params.is_manual_poll.return_value = False
    asset = _asset(extract_attachments=True, ingest_eml=True)

    output = []
    for item in app_module.on_poll.__wrapped__(params, soar, asset):
        if isinstance(item, Container):
            item.container_id = 66
        output.append(item)

    soar.vault.create_attachment.assert_called_once_with(
        66, b"nested eml bytes", "Fwd: report.eml"
    )

    vault_artifacts = [
        item for item in output if getattr(item, "name", None) == "Vault Artifact"
    ]
    assert len(vault_artifacts) == 1
    assert vault_artifacts[0].cef["vaultId"] == "vault-id-nested"


def test_on_poll_extract_domains_includes_mailto_and_schemeless_links(mocker):
    email_data = _email("one", "2026-07-16T01:00:00Z")
    email_data["body"] = {
        "content": (
            '<a href="mailto:phish@evil-domain.com">Report Phishing</a>'
            '<a href="bare-domain.com/path">Bare link</a>'
        )
    }
    helper = Mock()
    helper.make_rest_call_helper.side_effect = [{"value": [email_data]}]
    mocker.patch.object(app_module, "MsGraphHelper", return_value=helper)

    params = Mock(container_count=4294967295)
    params.is_manual_poll.return_value = False
    asset = _asset(extract_domains=True)

    output = list(app_module.on_poll.__wrapped__(params, Mock(), asset))

    domains = {
        item.cef["destinationDnsDomain"]
        for item in output
        if getattr(item, "name", None) == "Domain Artifact"
    }
    assert domains == {"evil-domain.com", "bare-domain.com"}


_COFENSE_REPORT_BODY = (
    "-----BEGIN REPORTER AGENT-----\n"
    "Reporter agent: Cofense Reporter Service|4.3|Outlook\n"
    "-----END REPORTER AGENT-----"
)


def _report_message(body=_COFENSE_REPORT_BODY):
    report = EmailMessage()
    report["From"] = "reporter@example.com"
    report["To"] = "abuse@example.com"
    report["Subject"] = "Report wrapper"
    report.set_content(body)
    return report


def _attach_file(message, content, filename):
    message.add_attachment(
        content, maintype="application", subtype="octet-stream", filename=filename
    )


def _es_poll_one(mocker, raw_message):
    helper = Mock()
    helper.make_rest_call_helper.side_effect = [
        {"value": [_email("one", "2026-07-16T01:00:00Z", has_attachments=True)]},
        raw_message,
    ]
    mocker.patch.object(app_module, "MsGraphHelper", return_value=helper)
    [finding] = app_module.on_es_poll.__wrapped__(Mock(), Mock(), _asset())
    return finding


@pytest.mark.parametrize(
    ("report_body", "include_original", "promote_original"),
    [
        pytest.param(_COFENSE_REPORT_BODY, True, True, id="cofense-original"),
        pytest.param(_COFENSE_REPORT_BODY, False, False, id="cofense-fallback"),
        pytest.param(
            "This forwarded message mentions Cofense Reporter Service.",
            True,
            False,
            id="ordinary-message",
        ),
    ],
)
def test_on_es_poll_selects_cofense_original_for_preview(
    mocker, report_body, include_original, promote_original
):
    original = (
        b"From: original@example.com\r\n"
        b"Subject: Original message\r\n"
        b"Content-Type: text/plain; charset=windows-1252\r\n"
        b"Content-Transfer-Encoding: 8bit\r\n"
        b"\r\nOriginal body with a smart quote: \x92\r\n"
    )
    report = _report_message(report_body)
    _attach_file(
        report, b"Content-Type: text/plain\r\n\r\nNo message headers", "mislabeled.eml"
    )
    _attach_file(report, b"Not a valid message", "invalid.EML")
    if include_original:
        _attach_file(
            report,
            b"From: another@example.com\r\nSubject: Outlook attachment\r\n\r\nOutlook body",
            "earlier.msg",
        )
        _attach_file(report, original, "original.EML")
        _attach_file(
            report,
            b"From: another@example.com\r\nSubject: Later attachment\r\n\r\nLater body",
            "later.eml",
        )
    raw_report = report.as_bytes()

    finding = _es_poll_one(mocker, raw_report)
    raw_attachments = [att.data for att in finding.attachments if att.is_raw_email]

    if promote_original:
        assert finding.email.headers["subject"] == "Original message"
        assert finding.email.body.startswith("Original body")
        assert finding.email.reporter.from_ == "reporter@example.com"
        assert finding.email.reporter.subject == "Report wrapper"
        assert raw_attachments == [raw_report, original]
    else:
        assert raw_attachments[-1] == raw_report
        if not include_original:
            assert raw_attachments == [raw_report]
            assert finding.email.headers["subject"] == "Report wrapper"


@pytest.mark.parametrize(
    "include_unusable_eml", [False, True], ids=["msg-only", "invalid-eml-and-msg"]
)
def test_on_es_poll_keeps_cofense_msg_body_and_wrapper_preview(
    mocker, include_unusable_eml
):
    original_msg = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1Outlook MSG test payload"
    original_body = "Original Outlook body"
    report = _report_message()
    if include_unusable_eml:
        _attach_file(
            report, b"Content-Type: text/plain\r\n\r\nNo message headers", "invalid.eml"
        )
    _attach_file(report, original_msg, "original.msg")
    raw_report = report.as_bytes()

    extract_email_data = app_module.extract_email_data

    def parse_email(content, email_id, *, include_attachment_content):
        if content == original_msg:
            decoded = extract_email_data(
                f"From: original@example.com\r\nSubject: Original Outlook message\r\n\r\n{original_body}",
                email_id,
            )
            decoded.raw_email = original_msg.decode("utf-8", errors="replace")
            return decoded
        return extract_email_data(
            content, email_id, include_attachment_content=include_attachment_content
        )

    mocker.patch.object(app_module, "extract_email_data", side_effect=parse_email)
    finding = _es_poll_one(mocker, raw_report)

    assert finding.email.headers["subject"] == "Original Outlook message"
    assert finding.email.body == original_body
    assert finding.email.reporter.from_ == "reporter@example.com"
    assert finding.email.reporter.subject == "Report wrapper"
    assert [att.data for att in finding.attachments if att.is_raw_email] == [raw_report]
    [outlook_attachment] = [
        att for att in finding.attachments if att.file_name == "original.msg"
    ]
    assert not outlook_attachment.is_raw_email
    assert outlook_attachment.data == original_msg


def test_on_es_poll_does_not_apply_cofense_handling_to_an_attached_report(mocker):
    reported_email = (
        b"From: original@example.com\r\nSubject: Reported email\r\n\r\nOriginal body"
    )
    report = _report_message()
    _attach_file(report, reported_email, "reported.eml")
    forward = EmailMessage()
    forward["From"] = "forwarder@example.com"
    forward["Subject"] = "Ordinary forward"
    forward.set_content("<p>Attached for discussion.</p>", subtype="html")
    forward.add_attachment(report, filename="report.eml")
    raw_forward = forward.as_bytes()

    finding = _es_poll_one(mocker, raw_forward)

    raw_attachments = [att.data for att in finding.attachments if att.is_raw_email]
    assert raw_attachments == [reported_email, raw_forward]


def test_on_es_poll_selects_direct_rfc822_attachment_before_nested_email(mocker):
    original = EmailMessage()
    original["From"] = "original@example.com"
    original["Subject"] = "Direct original"
    original.set_content("Direct original body")
    _attach_file(
        original,
        b"From: nested@example.com\r\nSubject: Nested message\r\n\r\nNested body",
        "nested.eml",
    )
    _attach_file(original, b"Original evidence", "evidence.bin")
    report = _report_message()
    report.add_attachment(original, filename="original.eml")
    _attach_file(
        report,
        b"From: another@example.com\r\nSubject: Later attachment\r\n\r\nLater body",
        "later.eml",
    )

    raw_report = report.as_bytes()
    finding = _es_poll_one(mocker, raw_report)

    assert finding.email.headers["subject"] == "Direct original"
    assert finding.email.body.strip() == "Direct original body"
    wrapper, selected = [att for att in finding.attachments if att.is_raw_email]
    assert wrapper.data == raw_report
    assert b"Subject: Direct original" in selected.data
    assert [att.file_name for att in finding.attachments].count("evidence.bin") == 1


def test_on_es_poll_does_not_unwrap_jmr_messages_unless_enabled(mocker):
    helper = Mock()
    helper.make_rest_call_helper.side_effect = [
        {"value": [_email("one", "2026-07-16T01:00:00Z")]},
        b"Message-ID: <JMR.report@microsoft.com>\n\nWrapper body",
    ]
    mocker.patch.object(app_module, "MsGraphHelper", return_value=helper)

    outer = SimpleNamespace(
        body=SimpleNamespace(plain_text="Wrapper body", html=None),
        urls=[],
        attachments=[],
        headers=SimpleNamespace(subject="Wrapper subject", date=None),
        to_dict=lambda: {"headers": {"subject": "Wrapper subject"}},
    )
    mocker.patch.object(app_module, "extract_email_data", return_value=outer)
    jmr_extract = mocker.patch.object(app_module, "_extract_jmr_inner_email")
    generic_extract = mocker.patch.object(
        app_module, "_extract_inner_email", return_value=None
    )

    findings = list(
        app_module.on_es_poll.__wrapped__(
            Mock(), Mock(), _asset(unwrap_jmr_reported_message=False)
        )
    )

    assert len(findings) == 1
    assert findings[0].email.headers == {"subject": "Wrapper subject"}
    assert len(findings[0].attachments) == 1
    assert findings[0].attachments[0].data.startswith(b"Message-ID: <JMR.")
    assert findings[0].attachments[0].is_raw_email
    jmr_extract.assert_not_called()
    generic_extract.assert_not_called()


def test_on_es_poll_uses_jmr_original_email_when_enabled(mocker):
    raw_wrapper = b"Message-ID: <JMR.report@microsoft.com>\n\nWrapper body"
    raw_original = b"original raw email"
    wrapper_email = _email("one", "2026-07-16T01:00:00Z")
    wrapper_email["from"]["emailAddress"]["address"] = "reporter@example.com"
    helper = Mock()
    helper.make_rest_call_helper.side_effect = [
        {"value": [wrapper_email]},
        raw_wrapper,
        {
            "value": [
                {
                    "@odata.type": "#microsoft.graph.itemAttachment",
                    "id": "attachment-one",
                }
            ]
        },
        raw_original,
    ]
    mocker.patch.object(app_module, "MsGraphHelper", return_value=helper)

    outer = SimpleNamespace(
        body=SimpleNamespace(plain_text="Wrapper body", html=None),
        urls=["https://example.test/wrapper"],
        attachments=[
            SimpleNamespace(
                filename="wrapper-metadata.txt", content=b"wrapper metadata"
            )
        ],
        headers=SimpleNamespace(subject="Wrapper subject", date=None),
        to_dict=lambda: {"headers": {"subject": "Wrapper subject"}},
    )
    original = SimpleNamespace(
        body=SimpleNamespace(plain_text="Original body", html=None),
        urls=["https://example.test/original"],
        attachments=[],
        headers=SimpleNamespace(
            from_address="Original Sender <sender@example.com>",
            subject="Original subject",
            date=None,
        ),
        to_dict=lambda: {
            "headers": {
                "from": "Original Sender <sender@example.com>",
                "to": "recipient@example.com",
            }
        },
    )
    reporter = app_module.FindingEmailReporter(
        from_="reporter@example.com",
        to="mailbox@example.com",
        subject="Wrapper subject",
        message_id="<JMR.report@microsoft.com>",
        id="one",
        body="Wrapper body",
    )
    mocker.patch.object(app_module, "extract_email_data", return_value=outer)
    jmr_extract = mocker.patch.object(
        app_module,
        "_extract_jmr_inner_email",
        return_value=(original, reporter, raw_original),
    )
    generic_extract = mocker.patch.object(app_module, "_extract_inner_email")

    findings = list(
        app_module.on_es_poll.__wrapped__(
            Mock(), Mock(), _asset(unwrap_jmr_reported_message=True)
        )
    )

    assert len(findings) == 1
    assert findings[0].email.headers == {
        "from": "Original Sender <sender@example.com>",
        "to": "recipient@example.com",
    }
    assert findings[0].email.body == "Original body"
    assert findings[0].email.urls == ["https://example.test/original"]
    assert findings[0].email.reporter.model_dump(by_alias=True) == {
        "from": "reporter@example.com",
        "to": "mailbox@example.com",
        "cc": None,
        "bcc": None,
        "subject": "Wrapper subject",
        "message_id": "<JMR.report@microsoft.com>",
        "id": "one",
        "body": "Wrapper body",
        "date": None,
    }
    assert len(findings[0].attachments) == 1
    assert findings[0].attachments[0].data == raw_original
    assert findings[0].attachments[0].is_raw_email
    jmr_extract.assert_called_once_with(raw_wrapper, raw_original, outer, "one")
    assert helper.make_rest_call_helper.call_count == 4
    download_call = helper.make_rest_call_helper.call_args_list[-1]
    assert download_call.args[0].endswith(
        "/messages/one/attachments/attachment-one/$value"
    )
    assert download_call.kwargs == {"download": True, "immutable_ids": True}
    generic_extract.assert_not_called()


def test_on_es_poll_falls_back_to_wrapper_when_jmr_original_is_invalid(mocker):
    raw_wrapper = b"Message-ID: <JMR.report@microsoft.com>\n\nWrapper body"
    helper = Mock()
    helper.make_rest_call_helper.side_effect = [
        {"value": [_email("one", "2026-07-16T01:00:00Z")]},
        raw_wrapper,
        {
            "value": [
                {
                    "@odata.type": "#microsoft.graph.itemAttachment",
                    "id": "attachment-one",
                }
            ]
        },
        b"invalid original",
    ]
    mocker.patch.object(app_module, "MsGraphHelper", return_value=helper)

    outer = SimpleNamespace(
        body=SimpleNamespace(plain_text="Wrapper body", html=None),
        urls=[],
        attachments=[],
        headers=SimpleNamespace(subject="Wrapper subject", date=None),
        to_dict=lambda: {"headers": {"subject": "Wrapper subject"}},
    )
    mocker.patch.object(app_module, "extract_email_data", return_value=outer)
    jmr_extract = mocker.patch.object(
        app_module, "_extract_jmr_inner_email", return_value=None
    )
    generic_extract = mocker.patch.object(app_module, "_extract_inner_email")
    asset = _asset(unwrap_jmr_reported_message=True)

    findings = list(app_module.on_es_poll.__wrapped__(Mock(), Mock(), asset))

    assert len(findings) == 1
    assert findings[0].email.headers == {"subject": "Wrapper subject"}
    assert findings[0].email.body == "Wrapper body"
    assert len(findings[0].attachments) == 1
    assert findings[0].attachments[0].data == raw_wrapper
    assert findings[0].attachments[0].is_raw_email
    assert asset.ingest_state["es_last_time"] == "2026-07-16T01:00:00Z"
    assert asset.ingest_state["es_boundary_ids"] == ["one"]
    jmr_extract.assert_called_once_with(raw_wrapper, b"invalid original", outer, "one")
    generic_extract.assert_not_called()
