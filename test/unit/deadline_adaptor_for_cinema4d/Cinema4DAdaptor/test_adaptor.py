# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
from __future__ import annotations

# NOTE: All tests in this file use @pytest.mark.xdist_group(name="adaptor_tests")
# to run serially on the same worker. This is necessary because all tests share
# the same Cinema4DAdaptor action queue, which can cause race conditions and
# test failures when tests run in parallel across multiple workers.
import json
import logging
import re
import time
from pathlib import Path
from unittest.mock import Mock, PropertyMock, patch

import pytest
from jsonschema.exceptions import ValidationError

from deadline.cinema4d_adaptor._version import version as adaptor_version
from deadline.cinema4d_adaptor.Cinema4DAdaptor import Cinema4DAdaptor

_ARNOLD_ABORT_LINE = (
    "[c4dtoa] 00:00:10  2801MB ERROR   |   aborting render because this is a batch render "
    "and abort_on_license_fail option is enabled"
)

# Redshift prints this when it stops a render because of a license failure, whatever the
# reason. Cinema 4D then returns RENDERRESULT_OUTOFMEMORY. Note the tab after "Redshift Error:".
_REDSHIFT_RENDER_ABORTED_LINE = "Redshift Error: \tRendering aborted due to license failure"

# Real Cinema 4D output for the Redshift license aborts seen on Deadline Cloud.
# Every variant ends in _REDSHIFT_RENDER_ABORTED_LINE, then the client's render result error.
_REDSHIFT_MID_RENDER_LICENSE_FAILURES = {
    "license_mismatch": [
        (
            "Redshift Error: \tLicense mismatch. Please contact support@redshift3d.com and "
            "include this log file as well as your floating license file"
        ),
        _REDSHIFT_RENDER_ABORTED_LINE,
        "RuntimeError: Error: render result: Not enough memory.",
    ],
    "server_unreachable": [
        "Redshift Error: \tFailed to communicate with server! (11)",
        (
            "Redshift Error: \tPlease report this to your network/IT administrator or the "
            "person who manages the Redshift floating licenses for your organization"
        ),
        _REDSHIFT_RENDER_ABORTED_LINE,
        "RuntimeError: Error: render result: Not enough memory.",
    ],
    "blocked_ip": [
        (
            "Redshift Error: \tBlacklisted IP. Your IP address has been blacklisted due to too "
            "many failed license verification attempts. Please contact support@redshift3d.com "
            "and include your Redshift log file."
        ),
        _REDSHIFT_RENDER_ABORTED_LINE,
        "RuntimeError: Error: render result: Not enough memory.",
    ],
}


def _redshift_render_license_abort_message(line: str) -> str:
    return (
        "Redshift aborted the render due to a license failure.\n"
        "See the Redshift errors above this line for the reason, for example a license "
        "mismatch, an unreachable license server, or a blocked IP address.\n"
        f"Error: {line}"
    )


def _replay_output(adaptor: Cinema4DAdaptor, lines: list[str]) -> None:
    """Feeds lines to the adaptor's callbacks the way its stdout handler does.

    Every matching callback runs for each line, as in RegexHandler.emit.
    """
    for line in lines:
        for regex_callback in adaptor._get_regex_callbacks():
            if match := regex_callback.get_match(line):
                regex_callback.callback(match)


REFERENCE_INIT_DATA_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {
        "scene_file": {"type": "string"},
        "take": {"type": "string"},
        "output_path": {"type": "string"},
        "multi_pass_path": {"type": "string"},
        "activate_error_checking": {"type": "string"},
        "use_cached_text": {"type": "string"},
    },
    "required": ["scene_file"],
}

REFERENCE_RUN_DATA_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {
        "frame": {"type": "string"},
        "current_tile_column": {"type": "string"},
        "current_tile_row": {"type": "string"},
        "total_tiles_column": {"type": "integer"},
        "total_tiles_row": {"type": "integer"},
        "tile_action": {"type": "string", "enum": ["render", "assemble"]},
        "output_path": {"type": "string"},
        "multi_pass_path": {"type": "string"},
    },
    "required": ["frame"],
}


@pytest.fixture
def init_data() -> dict:
    """
    Pytest Fixture to return an init_data dictionary that passes validation

    Returns:
        dict: An init_data dictionary
    """
    return {
        "scene_file": "C:\\Users\\user123\\test.c4d",
        "take": "Main",
        "output_path": "C:\\Users\\user123\\test_render",
        "multi_pass_path": "",
        "activate_error_checking": "1",
        "use_cached_text": "0",
    }


def _regexes_for(regex_callbacks, handler):
    """Returns the regex list registered for a handler, so tests do not depend on order."""
    for callback in regex_callbacks:
        if callback.callback == handler:
            return callback.regex_list
    raise AssertionError(f"no RegexCallback registered for {handler}")


@pytest.mark.xdist_group(name="adaptor_tests")
class TestCinema4DAdaptor_errors_on_cleanup:
    @pytest.mark.parametrize(
        "stdout,error_expected",
        [
            # Critical stops should not fail the job.
            ("CRITICAL: Stop [ge_file.cpp(1172)]", False),
            # This error can be printed but the jobs are still successful.
            # Hence, this should not fail the job.
            ("CRITICAL: nullptr [text_object.cpp(1082)] [objectbase1.hxx(549)]", False),
            ("Project not found", True),
            ("Error rendering project", True),
            ("Error loading project", True),
            ("Error rendering document", True),
            ("Error loading document", True),
            ("Rendering failed", True),
            ("Asset missing", True),
            ("Asset Error", True),
            ("Files cannot be written", True),
            ("Unable to write file", True),
            ("RenderDocument failed with return code", True),
            ("Frame rendering aborted", True),
            ("Rendering was internally aborted", True),
            ('Cannot find procedure "rsPreference"', True),
            ("Description Error: ainode_image is already registered", False),
        ],
    )
    def test_handle_errors_on_error_stdout(
        self, init_data: dict, stdout: str, error_expected: bool
    ) -> None:
        """Tests that the _handle_error method throws a error runtime error correctly"""
        # GIVEN
        adaptor = Cinema4DAdaptor(init_data)
        regex_callbacks = adaptor._get_regex_callbacks()
        # Located by handler, not position: the generic handler is registered last.
        error_regexes = _regexes_for(regex_callbacks, adaptor._handle_error)

        # WHEN
        for regex in error_regexes:
            match = regex.search(stdout)
            if match:
                adaptor._handle_error(match)
                break

        # THEN
        if error_expected:
            assert match is not None
            assert str(adaptor._exc_info) == f"Cinema4D Encountered an Error: {stdout}"
        else:
            assert match is None

    @pytest.mark.parametrize(
        "stdout",
        [
            # Redshift errors should provide better message.
            ("Failed to allocate mem( 1045504 bytes)"),
        ],
    )
    def test_handle_insufficient_ram_on_stdout(self, init_data: dict, stdout: str) -> None:
        """Tests that the _handle_insufficient_ram method throws a error runtime error correctly"""
        # GIVEN
        adaptor = Cinema4DAdaptor(init_data)
        regex_callbacks = adaptor._get_regex_callbacks()
        regexes = _regexes_for(regex_callbacks, adaptor._handle_insufficient_ram)

        # WHEN
        for regex in regexes:
            match = regex.search(stdout)
            if match:
                adaptor._handle_insufficient_ram(match)
                break

        # THEN
        assert match is not None
        assert str(adaptor._exc_info) == (
            "Redshift requires more RAM to render. "
            "Please increase the worker's RAM to at least double the worker's GPU VRAM. For more info: "
            "https://help.maxon.net/c4d/s26/de-de/Content/_REDSHIFT_/html/Dealing+with+Out-Of-RAM+situations.html. "
            f"Error: {stdout}"
        )

    @pytest.mark.parametrize(
        "stdout,expected_message",
        [
            (
                "Redshift Error: Please make sure you have NVIDIA driver 551.78 or later installed.",
                (
                    "Redshift requires NVIDIA driver version 551.78 or later. "
                    "Please update the NVIDIA drivers on your worker fleet. "
                    "Error: Redshift Error: Please make sure you have NVIDIA driver 551.78 or later installed."
                ),
            ),
            (
                "Redshift Error: Tesla T4 requires driver 551.78 but has 539.64",
                (
                    "The worker has driver 539.64 but Redshift requires 551.78 or later. "
                    "Please update the NVIDIA drivers on your worker fleet. "
                    "Error: Redshift Error: Tesla T4 requires driver 551.78 but has 539.64"
                ),
            ),
        ],
    )
    def test_handle_nvidia_driver_error_on_stdout(
        self, init_data: dict, stdout: str, expected_message: str
    ) -> None:
        """Tests that the _handle_nvidia_driver_error method throws a runtime error correctly"""
        # GIVEN
        adaptor = Cinema4DAdaptor(init_data)
        regex_callbacks = adaptor._get_regex_callbacks()
        regexes = _regexes_for(regex_callbacks, adaptor._handle_nvidia_driver_error)

        # WHEN
        for regex in regexes:
            match = regex.search(stdout)
            if match:
                adaptor._handle_nvidia_driver_error(match)
                break

        # THEN
        assert match is not None
        assert str(adaptor._exc_info) == expected_message


@pytest.mark.xdist_group(name="adaptor_tests")
def test_adaptor_rejects_malformed_init_data():
    adapter = Cinema4DAdaptor({"invalid": "data"})
    with pytest.raises(ValidationError):
        adapter.on_start()


@pytest.mark.xdist_group(name="adaptor_tests")
def test_adaptor_rejects_malformed_run_data(init_data: dict):
    adapter = Cinema4DAdaptor(init_data)
    with pytest.raises(ValidationError):
        adapter.on_run({"invalid": "data"})


@pytest.mark.xdist_group(name="adaptor_tests")
def test_if_init_data_and_run_data_schema_are_changed_schema_version_is_bumped(init_data):
    """
    Test to validate that if the init data or run data schema are changed, we also bump the
    integration_data_interface_version
    """
    # Expected version for these reference schemas
    EXPECTED_MAJOR = 0
    EXPECTED_MINOR = 4

    # Get the current version from the adaptor
    adapter = Cinema4DAdaptor(init_data)
    semantic_version = adapter.integration_data_interface_version

    # Obtain current schema files
    root_directory_path = Path(__file__).parent.parent.parent.parent.parent
    schema_path = root_directory_path.joinpath(
        "src", "deadline", "cinema4d_adaptor", "Cinema4DAdaptor", "schemas"
    )
    init_data_path = schema_path.joinpath("init_data.schema.json")
    run_data_path = schema_path.joinpath("run_data.schema.json")

    # Assert current schemas to reference schemas
    with init_data_path.open() as init_data_schema_file:
        init_data_schema = json.load(init_data_schema_file)
        assert (
            init_data_schema == REFERENCE_INIT_DATA_SCHEMA
        ), "If the init_data.schema.json is changed, the integration_data_interface_version must be bumped"

    with run_data_path.open() as run_data_schema_file:
        run_data_schema = json.load(run_data_schema_file)
        assert (
            run_data_schema == REFERENCE_RUN_DATA_SCHEMA
        ), "If the run_data.schema.json is changed, the integration_data_interface_version must be bumped"

    # Assert that the semantic version matches the expected version
    assert semantic_version.major == EXPECTED_MAJOR and semantic_version.minor == EXPECTED_MINOR, (
        f"Expected version {EXPECTED_MAJOR}.{EXPECTED_MINOR} but got "
        f"{semantic_version.major}.{semantic_version.minor}. When updating schemas, "
        "both the reference schemas AND the expected version should be updated together."
    )


@pytest.mark.xdist_group(name="adaptor_tests")
def test_adaptor_prints_version_on_init(init_data, capfd):
    """
    Test that the adaptor prints its version during initialization
    """
    Cinema4DAdaptor(init_data)
    captured = capfd.readouterr()
    expected_output = f"Deadline Cloud for Cinema 4D adaptor version: {adaptor_version}"
    assert (
        expected_output in captured.out
    ), f"Expected output to contain {expected_output}, but got {captured.out}"


@pytest.mark.xdist_group(name="adaptor_tests")
def test_adaptor_prints_submitter_version_on_init(init_data, capfd, monkeypatch):
    """
    Test that the adaptor prints the submitter version during initialization
    when the SUBMITTER_INTEGRATION_VERSION environment variable is set
    """
    test_version = "1.2.3"
    monkeypatch.setenv("SUBMITTER_INTEGRATION_VERSION", test_version)
    Cinema4DAdaptor(init_data)
    captured = capfd.readouterr()
    expected_output = f"This job was submitted from submitter integration version: {test_version}"
    assert (
        expected_output in captured.out
    ), f"Expected output to contain {expected_output}, but got {captured.out}"


@pytest.mark.xdist_group(name="adaptor_tests")
@pytest.mark.parametrize("activate_error_checking", [0, 1])
def test_activate_error_checking(init_data: dict, activate_error_checking: int) -> None:
    """
    Tests that the activate_error_checking configuration controls whether error-handling
    regex callbacks are included in the adaptor's callback list.

    When activate_error_checking=0 (deactivate): Error regexes should be absent
    When activate_error_checking=1 (activate): Error regexes should be present
    """
    # GIVEN:
    init_data["activate_error_checking"] = str(activate_error_checking)
    adaptor = Cinema4DAdaptor(init_data)
    # Manually set the private variable to fix timing issue (normally set in on_start())
    adaptor._activate_error_checking = activate_error_checking

    # WHEN:
    callbacks = adaptor._get_regex_callbacks()

    # THEN: Check if `error_regexes` corresponding callback is present based on configuration
    # `error_regexes` has the callback function called `_handle_error`.
    has_handle_error_callback = any(
        regex_callback.callback == adaptor._handle_error for regex_callback in callbacks
    )

    if activate_error_checking == 1:
        assert (
            has_handle_error_callback
        ), "Error checking should be activated when activate_error_checking=1"
    else:
        assert (
            not has_handle_error_callback
        ), "Error checking should be deactivated when activate_error_checking=0"


@pytest.mark.xdist_group(name="adaptor_tests")
class TestCinema4DAdaptor_progress:
    @pytest.mark.parametrize(
        "stdout,regex_index,expected_progress",
        [
            ("ALF_PROGRESS 50", 0, 50),
            ("ALF_PROGRESS 50%", 0, 50),
            ("ALF_PROGRESS 50.5", 0, 50),
            ("ALF_PROGRESS 1e-05", 0, 0),
            ("ALF_PROGRESS 100", 0, 100),
            ("ALF_PROGRESS 101", 0, 100),
            ("Progress 42%", 1, 42),
        ],
    )
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.Cinema4DAdaptor.update_status")
    def test_handle_progress(
        self,
        mock_update_status: Mock,
        init_data: dict,
        stdout: str,
        regex_index: int,
        expected_progress: int,
    ) -> None:
        adaptor = Cinema4DAdaptor(init_data)
        progress_regex = adaptor._get_regex_callbacks()[1].regex_list[regex_index]

        match = progress_regex.search(stdout)

        assert match is not None
        adaptor._handle_progress(match)

        mock_update_status.assert_called_once_with(progress=expected_progress)

    def test_progress_regex_does_not_match_human_readable_diagnostic(self, init_data: dict) -> None:
        adaptor = Cinema4DAdaptor(init_data)
        progress_regexes = adaptor._get_regex_callbacks()[1].regex_list

        assert all(
            progress_regex.search("Progress update (during rendering): 50.0%") is None
            for progress_regex in progress_regexes
        )


@pytest.fixture()
def run_data() -> dict:
    return {"frame": "42"}


@pytest.mark.xdist_group(name="adaptor_tests")
class TestCinema4DAdaptor_on_start:
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.ActionsQueue.__len__", return_value=0)
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.LoggingSubprocess")
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.AdaptorServer")
    def test_no_error(
        self,
        mock_server: Mock,
        mock_logging_subprocess: Mock,
        mock_actions_queue: Mock,
        init_data: dict,
    ) -> None:
        """Tests that on_start completes without error"""
        adaptor = Cinema4DAdaptor(init_data)
        mock_server.return_value.server_path = "/tmp/9999"
        adaptor.on_start()

    @patch("time.sleep")
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.ActionsQueue.__len__", return_value=0)
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.LoggingSubprocess")
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.AdaptorServer")
    def test__wait_for_socket(
        self,
        mock_server: Mock,
        mock_logging_subprocess: Mock,
        mock_actions_queue: Mock,
        mock_sleep: Mock,
        init_data: dict,
    ) -> None:
        """Tests that the _wait_for_socket method sleeps until a socket is available"""
        # GIVEN
        adaptor = Cinema4DAdaptor(init_data)
        socket_mock = PropertyMock(
            side_effect=[None, None, None, "/tmp/9999", "/tmp/9999", "/tmp/9999"]
        )
        type(mock_server.return_value).server_path = socket_mock

        # WHEN
        adaptor.on_start()

        # THEN
        assert mock_sleep.call_count == 3

    @pytest.mark.parametrize(
        "product, license_error",
        [
            ("Redshift", "Redshift Error: Maxon licensing error: License not found (6)"),
            ("Redshift", "Redshift Error: \tMaxon licensing error: License not found (6)"),
            ("Arnold", _ARNOLD_ABORT_LINE),
            ("Arnold", "[rlm] abort_on_license_fail enabled"),
            ("Cinema 4D", "Invalid License"),
            ("Cinema 4D", "License Check error"),
            ("Cinema 4D", "Enter Registration Data"),
            ("Cinema 4D", "Enter the license method: 1) Maxon App"),
            ("Cinema 4D", "17:44:34 No license found"),
            ("Cinema 4D", "18:38:54 No available licenses to choose"),
        ],
    )
    def test_license_failure_from_stdout_interrupts_startup(
        self, init_data: dict, product: str, license_error: str
    ) -> None:
        """Tests that a licensing prompt fails startup without waiting for the timeout."""
        # General error checking is optional, but a licensing prompt cannot recover
        # without interactive input and must always stop the worker.
        init_data["activate_error_checking"] = "0"
        adaptor = Cinema4DAdaptor(init_data)
        expected_error = (
            f"{product} failed to acquire a license.\n"
            "If you are using bring your own license (BYOL), check your license configuration "
            "and availability.\n"
            "If you are using usage-based licensing (UBL) from AWS Deadline Cloud and need a "
            "higher 'License sessions per license endpoint' limit, contact the AWS Deadline Cloud "
            "team to request an increase.\n"
            f"Error: {license_error}"
        )

        def emit_license_error(*args, **kwargs):
            kwargs["stdout_handler"].emit(
                logging.LogRecord(
                    name="cinema4d",
                    level=logging.ERROR,
                    pathname="",
                    lineno=0,
                    msg=license_error,
                    args=(),
                    exc_info=None,
                )
            )
            process = Mock()
            process.is_running = True
            return process

        with (
            patch.object(adaptor, "_initialize_maxon_assets_db_connection"),
            patch.object(adaptor, "_start_cinema4d_server_thread"),
            patch.object(adaptor, "_populate_action_queue"),
            patch(
                "deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.LoggingSubprocess",
                side_effect=emit_license_error,
            ),
            pytest.raises(RuntimeError) as exc_info,
        ):
            adaptor.on_start()

        assert str(exc_info.value) == expected_error

    def test_unnamed_render_failure_alludes_to_vray_licensing(self, init_data: dict) -> None:
        """Render result 11 is unnamed by Cinema 4D and is what a V-Ray license failure gives."""
        adaptor = Cinema4DAdaptor(init_data)
        line = "RuntimeError: Error: unhandled render result: 11"
        matches = [
            regex.match(line)
            for callback in adaptor._get_regex_callbacks()
            if callback.callback == adaptor._handle_unnamed_render_failure
            for regex in callback.regex_list
        ]
        assert matches and matches[0] is not None
        adaptor._handle_unnamed_render_failure(matches[0])
        message = str(adaptor._exc_info)
        assert "V-Ray" in message and "license" in message

    def test_generic_handler_is_registered_last(self, init_data: dict) -> None:
        """Tests that every specific handler records before the generic one."""
        adaptor = Cinema4DAdaptor(init_data)

        handlers = [c.callback for c in adaptor._get_regex_callbacks()]

        assert handlers[-1] == adaptor._handle_error

    def test_generic_error_does_not_replace_a_license_error(self, init_data: dict) -> None:
        """Tests that fallout after a license failure does not overwrite the named cause."""
        adaptor = Cinema4DAdaptor(init_data)
        licence = re.match(".*", "Redshift Error: Maxon licensing error: License not found (6)")
        fallout = re.match(".*", "Rendering failed")
        assert licence is not None and fallout is not None

        adaptor._handle_redshift_license_error(licence)
        adaptor._handle_error(fallout)

        assert "Redshift failed to acquire a license." in str(adaptor._exc_info)


@pytest.mark.xdist_group(name="adaptor_tests")
class TestCinema4DAdaptor_on_run:
    @patch("time.sleep")
    def test_license_failure_survives_early_exit(
        self, mock_sleep: Mock, init_data: dict, run_data: dict
    ) -> None:
        """Tests that a license failure is reported when Cinema 4D exits during the render."""
        adaptor = Cinema4DAdaptor(init_data)
        client = Mock()
        # Cinema 4D exits after the license failure, short-circuiting the render loop.
        type(client).is_running = PropertyMock(side_effect=[True, False, False])
        adaptor._cinema4d_client = client
        match = re.match(".*", "Redshift Error: Maxon licensing error: License not found (6)")
        assert match is not None
        adaptor._handle_redshift_license_error(match)

        try:
            with pytest.raises(RuntimeError) as exc_info:
                adaptor.on_run(run_data)
        finally:
            # on_run enqueues into the class-level queue before it raises.
            while len(adaptor._action_queue) > 0:
                adaptor._action_queue.dequeue_action()

        assert "Redshift failed to acquire a license." in str(exc_info.value)

    @pytest.mark.parametrize("error_checking", ["0", "1"])
    @pytest.mark.parametrize("variant", sorted(_REDSHIFT_MID_RENDER_LICENSE_FAILURES))
    @patch("time.sleep")
    def test_redshift_mid_render_license_failure_is_not_reported_as_memory(
        self,
        mock_sleep: Mock,
        init_data: dict,
        run_data: dict,
        variant: str,
        error_checking: str,
    ) -> None:
        """Tests that Redshift aborting a render for licensing names the license failure.

        Cinema 4D reports this abort as RENDERRESULT_OUTOFMEMORY, so without a license cause
        the task fails as "exited early" with only "Not enough memory." in the log.
        """
        init_data["activate_error_checking"] = error_checking
        adaptor = Cinema4DAdaptor(init_data)
        # on_start reads this from init_data, and this test does not call on_start.
        adaptor._activate_error_checking = int(error_checking)
        client = Mock()
        # Cinema 4D exits after the render fails, short-circuiting the render loop.
        type(client).is_running = PropertyMock(side_effect=[True, False, False])
        adaptor._cinema4d_client = client

        _replay_output(adaptor, _REDSHIFT_MID_RENDER_LICENSE_FAILURES[variant])

        try:
            with pytest.raises(RuntimeError) as exc_info:
                adaptor.on_run(run_data)
        finally:
            # on_run enqueues into the class-level queue before it raises.
            while len(adaptor._action_queue) > 0:
                adaptor._action_queue.dequeue_action()

        assert str(exc_info.value) == _redshift_render_license_abort_message(
            _REDSHIFT_RENDER_ABORTED_LINE
        )

    @pytest.mark.parametrize(
        "line",
        [
            _REDSHIFT_RENDER_ABORTED_LINE,
            "Redshift Error: Rendering aborted due to license failure",
        ],
    )
    def test_redshift_render_license_abort_accepts_space_or_tab(
        self, init_data: dict, line: str
    ) -> None:
        """Tests that the abort line is recognised whichever separator Redshift uses."""
        adaptor = Cinema4DAdaptor(init_data)

        _replay_output(adaptor, [line])

        assert str(adaptor._exc_info) == _redshift_render_license_abort_message(line)

    def test_out_of_memory_without_redshift_license_line_is_unchanged(
        self, init_data: dict
    ) -> None:
        """Tests that a render result alone is not attributed to licensing.

        Cinema 4D reports several causes as RENDERRESULT_OUTOFMEMORY, so the license message
        is only used when Redshift's own license abort line is present.
        """
        adaptor = Cinema4DAdaptor(init_data)

        _replay_output(adaptor, ["RuntimeError: Error: render result: Not enough memory."])

        assert adaptor._exc_info is None

    def test_license_failure_survives_an_empty_action_queue(
        self, init_data: dict, run_data: dict
    ) -> None:
        """Tests that a cause recorded during startup is preferred when Cinema 4D has exited.

        The action queue empties when the client requests an action, not when it completes it,
        so a failure while performing the last init action leaves on_start with nothing to
        raise and on_run finding the process already gone.
        """
        adaptor = Cinema4DAdaptor(init_data)
        client = Mock()
        type(client).is_running = PropertyMock(return_value=False)
        adaptor._cinema4d_client = client
        match = re.match(".*", "Redshift Error: Maxon licensing error: License not found (6)")
        assert match is not None
        adaptor._handle_redshift_license_error(match)

        with pytest.raises(RuntimeError) as exc_info:
            adaptor.on_run(run_data)

        assert "Redshift failed to acquire a license." in str(exc_info.value)

    def test_unnamed_render_failure_respects_error_checking(self, init_data: dict) -> None:
        """Tests that the unnamed render failure callback is off when error checking is."""
        adaptor = Cinema4DAdaptor(init_data)
        adaptor._activate_error_checking = 0

        handlers = [c.callback for c in adaptor._get_regex_callbacks()]

        assert adaptor._handle_unnamed_render_failure not in handlers

    @patch("time.sleep")
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.ActionsQueue.__len__", return_value=0)
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.LoggingSubprocess")
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.AdaptorServer")
    def test_on_run(
        self,
        mock_server: Mock,
        mock_logging_subprocess: Mock,
        mock_actions_queue: Mock,
        mock_sleep: Mock,
        init_data: dict,
        run_data: dict,
    ) -> None:
        """Tests that on_run completes without error, and waits"""
        # GIVEN
        adaptor = Cinema4DAdaptor(init_data)
        mock_server.return_value.server_path = "/tmp/9999"
        # First side_effect value consumed by setter
        is_rendering_mock = PropertyMock(side_effect=[None, True, False])
        Cinema4DAdaptor._is_rendering = is_rendering_mock
        adaptor.on_start()

        # WHEN
        adaptor.on_run(run_data)

        # THEN
        mock_sleep.assert_called_once_with(0.1)

    @patch("time.sleep")
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.ActionsQueue.__len__", return_value=0)
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.LoggingSubprocess")
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.AdaptorServer")
    def test_on_run_with_chunk_range(
        self,
        mock_server: Mock,
        mock_logging_subprocess: Mock,
        mock_actions_queue: Mock,
        mock_sleep: Mock,
        init_data: dict,
    ) -> None:
        """Tests that on_run works with a chunk frame range like '1-10'"""
        # GIVEN
        adaptor = Cinema4DAdaptor(init_data)
        mock_server.return_value.server_path = "/tmp/9999"
        is_rendering_mock = PropertyMock(side_effect=[None, True, False])
        Cinema4DAdaptor._is_rendering = is_rendering_mock
        adaptor.on_start()

        # WHEN
        adaptor.on_run({"frame": "1-10"})

        # THEN
        # Verify the busy-wait loop ran (sleep is called while waiting for
        # _cinema4d_is_rendering to become False, ensuring on_run blocks
        # until the render completes)
        mock_sleep.assert_called_once_with(0.1)


@pytest.mark.xdist_group(name="adaptor_tests")
class TestCinema4DAdaptor_on_cleanup:
    @patch("time.sleep")
    @patch("deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor._logger")
    def test_on_cleanup_cinema4d_not_graceful_shutdown(
        self, mock_logger: Mock, mock_sleep: Mock, init_data: dict
    ) -> None:
        """Tests that on_cleanup reports when cinema4d does not gracefully shutdown"""
        # GIVEN
        adaptor = Cinema4DAdaptor(init_data)

        with (
            patch(
                "deadline.cinema4d_adaptor.Cinema4DAdaptor.adaptor.Cinema4DAdaptor._cinema4d_is_running",
                new_callable=lambda: True,
            ),
            patch.object(adaptor, "_CINEMA4D_END_TIMEOUT_SECONDS", 0.01),
            patch.object(adaptor, "_cinema4d_client") as mock_client,
        ):
            # WHEN
            adaptor.on_cleanup()

        # THEN
        mock_logger.error.assert_called_once_with(
            "Cinema4D did not complete cleanup actions and failed to gracefully shutdown. Terminating."
        )
        mock_client.terminate.assert_called_once()


@pytest.mark.xdist_group(name="adaptor_tests")
class TestCinema4DAdaptor_on_cancel:
    """Tests for Cinema4DAdaptor.on_cancel"""

    def test_terminates_cinema4d_client(self, init_data: dict, caplog: pytest.LogCaptureFixture):
        """Tests that the cinema4d client is terminated on cancel"""
        # GIVEN
        caplog.set_level(0)
        adaptor = Cinema4DAdaptor(init_data)
        adaptor._cinema4d_client = mock_client = Mock()

        # WHEN
        adaptor.on_cancel()

        # THEN
        mock_client.terminate.assert_called_once_with(grace_time_s=0)
        assert "CANCEL REQUESTED" in caplog.text

    def test_does_nothing_if_cinema4d_not_running(
        self, init_data: dict, caplog: pytest.LogCaptureFixture
    ):
        """Tests that nothing happens if a cancel is requested when cinema4d is not running"""
        # GIVEN
        caplog.set_level(0)
        adaptor = Cinema4DAdaptor(init_data)
        adaptor._cinema4d_client = None

        # WHEN
        adaptor.on_cancel()

        # THEN
        assert "CANCEL REQUESTED" in caplog.text
        assert "Nothing to cancel because Cinema4D is not running" in caplog.text


@pytest.mark.xdist_group(name="adaptor_tests")
class TestCinema4DAdaptor_populate_action_queue:
    """Tests for Cinema4DAdaptor._populate_action_queue"""

    @pytest.fixture(autouse=True)
    def cleanup_action_queue(self):
        """Fixture to clean up the shared action queue before and after each test"""
        # Create a temporary adaptor to access the shared action queue
        temp_adaptor = Cinema4DAdaptor({"scene_file": "test.c4d"})

        # Clear the queue before the test
        while len(temp_adaptor._action_queue) > 0:
            temp_adaptor._action_queue.dequeue_action()

        yield

        # Clear the queue after the test
        while len(temp_adaptor._action_queue) > 0:
            temp_adaptor._action_queue.dequeue_action()

    def test_populate_action_queue_with_all_actions(self):
        """Tests that _populate_action_queue adds all available actions from init_data"""
        # GIVEN
        init_data_with_all_actions = {
            "scene_file": "test.c4d",
            "take": "Main",
            "output_path": "/output",
            "multi_pass_path": "/multipass",
            "use_cached_text": "1",
            "activate_error_checking": "1",
        }
        adaptor = Cinema4DAdaptor(init_data_with_all_actions)

        # WHEN
        adaptor._populate_action_queue()

        # THEN
        # Verify that all expected actions are in the queue
        actions = []
        while len(adaptor._action_queue) > 0:
            action = adaptor._action_queue.dequeue_action()
            if action:
                actions.append(action)

        action_names = [action.name for action in actions]
        assert "scene_file" in action_names
        assert "take" in action_names
        assert "output_path" in action_names
        assert "multi_pass_path" in action_names
        assert "use_cached_text" in action_names

        # Verify the order matches _FIRST_CINEMA4D_ACTIONS
        expected_order = ["scene_file", "take", "output_path", "multi_pass_path", "use_cached_text"]
        assert action_names == expected_order

    def test_populate_action_queue_with_use_cached_text(self, init_data: dict):
        """Tests that _populate_action_queue includes use_cached_text when present in init_data"""
        # GIVEN
        init_data["use_cached_text"] = "1"
        adaptor = Cinema4DAdaptor(init_data)

        # WHEN
        adaptor._populate_action_queue()

        # THEN
        actions = []
        while len(adaptor._action_queue) > 0:
            action = adaptor._action_queue.dequeue_action()
            if action:
                actions.append(action)

        # Find the use_cached_text action
        use_cached_text_action = next((a for a in actions if a.name == "use_cached_text"), None)
        assert use_cached_text_action is not None, "use_cached_text action should be in the queue"
        assert use_cached_text_action.args == {"use_cached_text": "1"}

    def test_populate_action_queue_without_use_cached_text(self):
        """Tests that _populate_action_queue works when use_cached_text is not in init_data"""
        # GIVEN
        init_data_without_use_cached_text = {
            "scene_file": "test.c4d",
            "take": "Main",
            "activate_error_checking": "1",
        }
        adaptor = Cinema4DAdaptor(init_data_without_use_cached_text)

        # WHEN
        adaptor._populate_action_queue()

        # THEN
        actions = []
        while len(adaptor._action_queue) > 0:
            action = adaptor._action_queue.dequeue_action()
            if action:
                actions.append(action)

        action_names = [action.name for action in actions]
        assert "use_cached_text" not in action_names
        assert "scene_file" in action_names
        assert "take" in action_names

    def test_populate_action_queue_only_includes_first_actions(self):
        """Tests that _populate_action_queue only includes actions from _FIRST_CINEMA4D_ACTIONS"""
        # GIVEN
        init_data_with_extra = {
            "scene_file": "test.c4d",
            "take": "Main",
            "use_cached_text": "0",
            "activate_error_checking": "1",
            "frame": 42,  # This is a run action, not an init action
            "extra_field": "should_not_be_included",
        }
        adaptor = Cinema4DAdaptor(init_data_with_extra)

        # WHEN
        adaptor._populate_action_queue()

        # THEN
        actions = []
        while len(adaptor._action_queue) > 0:
            action = adaptor._action_queue.dequeue_action()
            if action:
                actions.append(action)

        action_names = [action.name for action in actions]
        # Should only include actions from _FIRST_CINEMA4D_ACTIONS
        assert "scene_file" in action_names
        assert "take" in action_names
        assert "use_cached_text" in action_names
        # Should NOT include run actions or extra fields
        assert "frame" not in action_names
        assert "extra_field" not in action_names
        assert "activate_error_checking" not in action_names

    def test_populate_action_queue_with_minimal_init_data(self):
        """Tests that _populate_action_queue works with minimal init_data (only scene_file)"""
        # GIVEN
        minimal_init_data = {
            "scene_file": "test.c4d",
        }
        adaptor = Cinema4DAdaptor(minimal_init_data)

        # WHEN
        adaptor._populate_action_queue()

        # THEN
        actions = []
        while len(adaptor._action_queue) > 0:
            action = adaptor._action_queue.dequeue_action()
            if action:
                actions.append(action)

        action_names = [action.name for action in actions]
        assert action_names == ["scene_file"]
        assert len(actions) == 1


@pytest.mark.xdist_group(name="adaptor_tests")
class TestCinema4DAdaptor_regex_callbacks:
    @pytest.mark.parametrize(
        "handler_name, line, expected_groups",
        [
            ("_handle_progress", "Progress 42%", ("42",)),
            ("_handle_progress", "ALF_PROGRESS 50%", ("50",)),
            ("_handle_complete", "Finished Rendering", ()),
            (
                "_handle_license_error",
                "Error running authentication: IsFloating query failed. No license found. [.(2023)]",
                (),
            ),
            ("_handle_arnold_license_error", _ARNOLD_ABORT_LINE, ()),
            ("_handle_redshift_render_license_abort", _REDSHIFT_RENDER_ABORTED_LINE, ()),
            (
                "_handle_nvidia_driver_error",
                "Redshift Error: Tesla T4 requires driver 551.78 but has 539.64",
                (None, "551.78", "539.64"),
            ),
            ("_handle_error", "Error rendering document: C:\\Users\\user123\\test.c4d", ()),
        ],
    )
    def test_match_covers_whole_line(
        self, init_data: dict, handler_name: str, line: str, expected_groups: tuple
    ) -> None:
        # The handlers report match.group(0), so a match must keep the whole line.
        adaptor = Cinema4DAdaptor(init_data)
        handler = getattr(adaptor, handler_name)
        callback = next(c for c in adaptor._get_regex_callbacks() if c.callback == handler)

        match = callback.get_match(line)

        assert match is not None
        assert match.group(0) == line
        assert match.groups() == expected_groups

    def test_long_line_without_match_is_fast(self, init_data: dict) -> None:
        # Cinema 4D and scene scripts can print long lines (e.g. object or path lists).
        # With unanchored ".*" patterns, checking a 10,000-character line took over 10 seconds.
        line = "Text objects found in scene: [" + (
            "<c4d.BaseObject object called Cube/Cube with ID 5159>, " * 180
        )
        adaptor = Cinema4DAdaptor(init_data)
        callbacks = adaptor._get_regex_callbacks()

        start = time.perf_counter()
        matches = [callback.get_match(line) for callback in callbacks]
        elapsed = time.perf_counter() - start

        assert matches == [None] * len(callbacks)
        assert elapsed < 1.0
