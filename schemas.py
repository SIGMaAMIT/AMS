from pydantic import BaseModel
from typing import Optional

# -------- Student --------

class StudentCreate(BaseModel):
    name: str
    roll_no: str


class StudentResponse(BaseModel):
    id: int
    name: str
    roll_no: str

    class Config:
        from_attributes = True


# -------- Attendance --------

class AttendanceCreate(BaseModel):
    student_id: int
    date: str
    status: str


class AttendanceResponse(BaseModel):
    id: int
    student_id: int
    date: str
    status: str

    class Config:
        from_attributes = True