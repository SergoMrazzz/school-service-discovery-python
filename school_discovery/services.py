from __future__ import annotations

from dataclasses import dataclass

from school_discovery.schemas import StudentResponse


@dataclass(frozen=True)
class ServiceDefinition:
    name: str
    endpoint: str
    data: tuple[dict[str, object], ...]


SERVICE_DEFINITIONS: dict[str, ServiceDefinition] = {
    "student-service": ServiceDefinition(
        name="student-service",
        endpoint="/students",
        data=(
            {
                "student_id": "student-demo-001",
                "name": "Uczeń Przykładowy",
                "class": "2A",
                "example": True,
            },
        ),
    ),
    "grade-service": ServiceDefinition(
        name="grade-service",
        endpoint="/grades",
        data=(
            {
                "student_id": "student-demo-001",
                "subject": "Matematyka",
                "grade": 5,
                "example": True,
            },
        ),
    ),
    "schedule-service": ServiceDefinition(
        name="schedule-service",
        endpoint="/lessons",
        data=(
            {
                "day": "poniedziałek",
                "time": "08:00",
                "subject": "Matematyka",
                "classroom": "A-12",
                "example": True,
            },
        ),
    ),
    "attendance-service": ServiceDefinition(
        name="attendance-service",
        endpoint="/attendance",
        data=(
            {
                "student_id": "student-demo-001",
                "date": "2026-12-01",
                "status": "present",
                "example": True,
            },
        ),
    ),
    "fee-service": ServiceDefinition(
        name="fee-service",
        endpoint="/fees",
        data=(
            {
                "student_id": "student-demo-001",
                "period": "2026-12",
                "amount": 250,
                "currency": "PLN",
                "example": True,
            },
        ),
    ),
}


SAMPLE_STUDENTS: dict[int, StudentResponse] = {
    1: StudentResponse(
        student_id=1,
        first_name="Anna",
        last_name="Kowalska",
        class_name="2A",
        example=True,
    ),
    2: StudentResponse(
        student_id=2,
        first_name="Jan",
        last_name="Nowak",
        class_name="3B",
        example=True,
    ),
}
