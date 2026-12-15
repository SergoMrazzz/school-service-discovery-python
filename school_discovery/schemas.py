from __future__ import annotations

from pydantic import BaseModel, Field


class StudentResponse(BaseModel):
    student_id: int = Field(gt=0)
    first_name: str
    last_name: str
    class_name: str
    example: bool


class StudentLookupRequest(BaseModel):
    student_id: int = Field(gt=0)
    class_name: str | None = Field(default=None, min_length=1)


class GradeStudentResponse(BaseModel):
    request_id: str
    student: StudentResponse
