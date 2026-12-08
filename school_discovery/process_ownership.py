from __future__ import annotations

import re
from collections.abc import Mapping, Sequence


def is_owned_service_process(
    record: Mapping[str, object],
    process_id: int,
    command_line: str,
    service_name: str,
) -> bool:
    """Validate managed-state PID and launch token against a Windows command line."""
    token = record.get("ownerToken")
    if not isinstance(token, str) or not token:
        return False
    if record.get("serviceName") != service_name:
        return False

    process_ids: object = record.get("processIds", ())
    root_process_id = record.get("rootProcessId")
    allowed_ids: set[int] = set()
    if isinstance(process_ids, Sequence) and not isinstance(
        process_ids, (str, bytes)
    ):
        for value in process_ids:
            if isinstance(value, int) and not isinstance(value, bool):
                allowed_ids.add(value)
    if isinstance(root_process_id, int) and not isinstance(root_process_id, bool):
        allowed_ids.add(root_process_id)
    if process_id not in allowed_ids:
        return False

    escaped_token = re.escape(token)
    return bool(
        re.search(rf"(?<![A-Za-z0-9]){escaped_token}(?![A-Za-z0-9])", command_line)
        and "-m school_discovery" in command_line
        and f"--service-name {service_name}" in command_line
        and f"--process-token {token}" in command_line
    )
