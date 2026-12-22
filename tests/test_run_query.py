# Copyright (c) 2017-2026 Splunk Inc.

import importlib
from unittest.mock import Mock

import pytest
from soar_sdk.exceptions import ActionFailure

from src.actions.run_query import RunQueryParams
from src.consts import MSGOFFICE365_RECOVERABLE_ITEMS_FOLDERS_FILTER
from src.helper import GraphTokenRejected


run_query_module = importlib.import_module("src.actions.run_query")
MAILBOX = "analyst@example.com"


def _folder(endpoint):
    return endpoint.split("/")[-2]


def _helper(mocker, results):
    """Mock Graph: `results` maps folder name to message ids or an exception."""

    def make_rest_call_helper(endpoint, **kwargs):
        value = results.get(_folder(endpoint), [])
        if isinstance(value, Exception):
            raise value
        return {"value": [{"id": message_id} for message_id in value]}

    helper = Mock()
    helper.make_rest_call_helper.side_effect = make_rest_call_helper
    mocker.patch.object(run_query_module, "MsGraphHelper", return_value=helper)
    return helper


def _run(folder="Inbox", search_recoverable_items_folders=True, limit=10):
    soar = Mock()
    params = RunQueryParams(
        email_address=MAILBOX,
        folder=folder,
        get_folder_id=False,
        limit=limit,
        search_recoverable_items_folders=search_recoverable_items_folders,
    )
    result = run_query_module.run_query(params, soar, Mock())
    return [email.id for email in result], soar.set_message.call_args.args[0]


def test_flag_off_searches_only_selected_folder(mocker):
    helper = _helper(mocker, {"Inbox": ["i1"]})

    ids, message = _run(search_recoverable_items_folders=False)

    assert ids == ["i1"]
    assert message == "Successfully retrieved 1 emails"
    helper.make_rest_call_helper.assert_called_once()


def test_flag_on_searches_every_recoverable_items_folder(mocker):
    helper = _helper(
        mocker,
        {
            "Inbox": ["i1"],
            "recoverableitemsdeletions": ["d1"],
            "recoverableitemspurges": ["p1"],
        },
    )

    ids, message = _run()

    assert ids == ["i1", "d1", "p1"]
    assert message == "Successfully retrieved 3 emails"
    searched = [_folder(c.args[0]) for c in helper.make_rest_call_helper.call_args_list]
    assert searched == ["Inbox", *MSGOFFICE365_RECOVERABLE_ITEMS_FOLDERS_FILTER]


def test_limit_applies_per_folder(mocker):
    _helper(mocker, {"Inbox": ["i1", "i2"], "recoverableitemsdeletions": ["d1", "d2"]})

    ids, _ = _run(limit=1)

    assert ids == ["i1", "d1"]


def test_failing_recoverable_items_folder_is_skipped_with_reason(mocker):
    _helper(
        mocker,
        {
            "Inbox": ["i1"],
            "recoverableitemspurges": ActionFailure("API Error 403: Access denied"),
        },
    )

    ids, message = _run()

    assert ids == ["i1"]
    assert message == (
        "Successfully retrieved 1 emails (skipped Recoverable Items folders: "
        "recoverableitemspurges (Action failure: API Error 403: Access denied))"
    )


def test_selected_folder_failure_fails_action(mocker):
    _helper(mocker, {"Inbox": ActionFailure("API Error 404: Not found")})

    with pytest.raises(ActionFailure, match="404"):
        _run()


def test_token_rejection_in_recoverable_items_folder_is_not_skipped(mocker):
    _helper(
        mocker,
        {
            "Inbox": ["i1"],
            "recoverableitemsversions": GraphTokenRejected("API Error 401"),
        },
    )

    with pytest.raises(GraphTokenRejected):
        _run()


def test_message_found_in_selected_and_recoverable_items_folder_is_returned_once(
    mocker,
):
    _helper(mocker, {"recoverableitemsdeletions": ["d1"]})

    ids, message = _run(folder="recoverableitemsdeletions")

    assert ids == ["d1"]
    assert message == "Successfully retrieved 1 emails"
