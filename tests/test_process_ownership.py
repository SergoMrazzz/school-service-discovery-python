from __future__ import annotations

from school_discovery.process_ownership import is_owned_service_process


def test_process_owner_requires_recorded_pid_token_and_service() -> None:
    record = {
        "serviceName": "student-service",
        "ownerToken": "0123456789abcdef",
        "rootProcessId": 100,
        "processIds": [100, 101],
    }
    command_line = (
        '"C:\\project\\.venv\\Scripts\\python.exe" -m school_discovery '
        "--service-name student-service --port 0 --process-token 0123456789abcdef"
    )

    assert is_owned_service_process(
        record, 101, command_line, "student-service"
    )
    assert not is_owned_service_process(
        record, 999, command_line, "student-service"
    )
    assert not is_owned_service_process(
        record, 101, command_line.replace("0123456789abcdef", "other-token"),
        "student-service",
    )
    assert not is_owned_service_process(
        record, 101, command_line, "grade-service"
    )


def test_process_owner_rejects_malformed_or_empty_ownership_records() -> None:
    command_line = (
        "python -m school_discovery --service-name student-service "
        "--process-token token-1"
    )

    assert not is_owned_service_process({}, 100, command_line, "student-service")
    assert not is_owned_service_process(
        {
            "serviceName": "student-service",
            "ownerToken": "token-1",
            "processIds": ["100"],
        },
        100,
        command_line,
        "student-service",
    )
